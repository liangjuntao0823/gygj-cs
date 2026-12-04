//
//  HouseSyncEngine.swift
//  公寓管家 · 房源板块服务器权威同步引擎
//
//  职责：把本地 SwiftData House（缓存/UI 数据源）与服务器权威库双向同步。
//  本地保存与本地通知文案保持不变（修改人本机沿用现有文案）；本引擎把变更推到服务器，
//  服务器产生 outbox 并广播到其他接入设备，再由本引擎拉取他人变更应用到本地。
//  媒体实体在服务器本地磁盘，这里只同步媒体引用；媒体文件下载走现有媒体流程。
//

import Foundation
import SwiftData

/// b82：媒体下载分片进度节流。URLSession 的 didWriteData 在 20MB 视频上会回调
/// 600-1200 次；每次都包装 MainActor Task + 改 4 个 @Published 会把主线程打满。
/// 这里按“文件切换必发、文件内 150ms 或 1% 才发”收敛，结束时 100% 必发。
private final class MediaProgressThrottle: @unchecked Sendable {
    private let lock = NSLock()
    private var lastFileIndex = -1
    private var lastAt = Date.distantPast
    private var lastFraction = -1.0

    func shouldEmit(fileIndex: Int, fraction: Double) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        let clean = max(0, min(1, fraction))
        if fileIndex != lastFileIndex {
            lastFileIndex = fileIndex
            lastAt = Date()
            lastFraction = clean
            return true
        }
        if clean >= 1.0 { lastAt = Date(); lastFraction = clean; return true }
        let now = Date()
        if clean - lastFraction >= 0.01 || now.timeIntervalSince(lastAt) >= 0.15 {
            lastAt = now
            lastFraction = clean
            return true
        }
        return false
    }
}

/// 一轮服务器→本地拉取的结果：房源元数据变化 + 媒体回补进度，供列表页和任务中心结算。
struct HousePullResult {
    let changed: Int
    let mediaTotal: Int
    let mediaDownloaded: Int
    let mediaFailed: Int
    let mediaTaskID: UUID?
    /// b55：本次真正落库的变化明细，任务中心直接展示「哪套房、哪个字段从什么改成什么」。
    var details: [String] = []
    /// b55：用户中途暂停时返回 true；completedKeys 是已经完整处理完的房号，续跑时跳过。
    var paused: Bool = false
    var completedKeys: [String] = []
    var done: Int = 0
    var total: Int = 0
    /// 本次拉取里有多少套因字段冲突被跳过；>0 时任务中心必须记失败，不能算同步成功。
    var conflictCount: Int = 0
    /// b79：详情拉取/应用失败、已进入 dirty 队列的房数。自动同步不把它说成成功。
    var detailFailed: Int = 0

    var didChangeStore: Bool {
        changed > 0 || mediaDownloaded > 0
    }

    var mediaNote: String? {
        guard mediaTotal > 0 else { return nil }
        let ok = mediaDownloaded
        if mediaFailed > 0 {
            return "媒体 \(ok)/\(mediaTotal) 已下载，\(mediaFailed) 个失败"
        }
        return "媒体 \(ok)/\(mediaTotal) 已下载"
    }
}

/// 手动总刷新的变化预览：先列出服务器变化，再由用户确认应用。
struct HouseChangePreview {
    let newKeys: [String]
    let updatedKeys: [String]
    let deletedKeys: [String]
    let hiddenCount: Int

    private func line(_ label: String, _ keys: [String]) -> String {
        let head = keys.prefix(8).joined(separator: "、")
        let more = keys.count > 8 ? " 等 \(keys.count) 套" : ""
        return "• \(label) \(keys.count) 套：\(head)\(more)"
    }

    var isEmpty: Bool {
        newKeys.isEmpty && updatedKeys.isEmpty && deletedKeys.isEmpty && hiddenCount == 0
    }

    /// 同步完成提示：必须区分新增/修改/服务器删除，避免把“跟随服务器删除”说成“新增”。
    var resultText: String {
        var parts: [String] = []
        if !newKeys.isEmpty { parts.append("新增 \(newKeys.count) 套") }
        if !updatedKeys.isEmpty { parts.append("更新 \(updatedKeys.count) 套") }
        if !deletedKeys.isEmpty { parts.append("服务器删除 \(deletedKeys.count) 套，本机已同步删除") }
        return parts.isEmpty ? "已刷新，无变化" : "已同步：" + parts.joined(separator: "，")
    }

    var summary: String {
        var parts: [String] = []
        if !newKeys.isEmpty { parts.append(line("新增", newKeys)) }
        if !updatedKeys.isEmpty { parts.append(line("修改", updatedKeys)) }
        if !deletedKeys.isEmpty { parts.append(line("服务器删除", deletedKeys)) }
        if parts.isEmpty {
            return "服务器暂无新增、修改或删除；仍会核对一次，并补齐本机缺失的媒体。"
        }
        var text = "服务器变化：\n" + parts.joined(separator: "\n")
        if hiddenCount > 0 {
            text += "\n另有 \(hiddenCount) 套仅删除了本地，本机继续隐藏。"
        }
        text += "\n\n只同步服务器→本机；本机未上传的改动会保留在任务中心，不会自动补传。"
        return text
    }
}

@MainActor
final class HouseSyncEngine: ObservableObject {
    static let shared = HouseSyncEngine()
    /// 全量同步会逐套解析 updatedAt，每次 new 一个 formatter 纯属浪费。
    private static let isoFormatter = ISO8601DateFormatter()
    /// 手动刷新先 preview 拉过一次 /keys；15 秒内正式同步直接复用，别刚拉完又拉一遍。
    private var lastKeysSnapshot: RemoteHouseKeys?
    private var lastKeysSnapshotAt: Date?

    @Published var busy = false
    @Published var statusText: String?
    /// 本轮拉取时，服务器有、但被用户“仅删本地”隐藏的房源数量。
    /// 手动刷新用它做恢复确认；自动对账只跳过，不弹窗、不自动带回。
    @Published private(set) var hiddenCloudCount = 0

    // 账号隔离：revMap/topRevision 必须跟服务器账号（令牌哈希）绑定，不能按用户名。
    // 用户名相同不代表同一个账号；按用户名会漏拉/误判删除。
    private var topKey: String { "house.sync.topRevision.v2." + CloudUser.storeFileComponent }
    private var revMapKey: String { "house.sync.revMap.v2." + CloudUser.storeFileComponent }
    /// b41：服务器墓碑上线后，先做一次全量对账吃掉历史删除；之后才允许增量。
    private var incrementalReadyKey: String { "house.sync.incrementalReady.v2." + CloudUser.storeFileComponent }
    private let defaults = UserDefaults.standard

    private init() {
        Self.migrateAccountScopedKeys()
    }

    /// 老版本把 topRevision/revMap 存在无账号前缀的键里；升级后首次运行把当前账号
    /// 的历史进度迁到新键，避免一升级就全量重拉或把待传改动当成“无修订号新房价”。
    private static func migrateAccountScopedKeys() {
        let d = UserDefaults.standard
        let current = CloudUser.storeFileComponent
        let markerKey = "house.sync.accountScope.v2"
        let marker = d.string(forKey: markerKey)
        // 首次跑 v2：把旧版（按用户名/无前缀）的进度迁到当前账号。
        // 之后如果换了账号（marker 与 current 不同），绝不把别的账号游标搬过来。
        if marker == nil {
            let safe = CloudUser.safeName
            let topCandidates = ["house.sync.topRevision.v1." + safe,
                                 "house.sync.topRevision.v1"]
            let revCandidates = ["house.sync.revMap.v1." + safe,
                                 "house.sync.revMap.v1"]
            let readyCandidates = ["house.sync.incrementalReady.v1." + safe,
                                   "house.sync.incrementalReady.v1"]
            let topNew = "house.sync.topRevision.v2." + current
            let revNew = "house.sync.revMap.v2." + current
            let readyNew = "house.sync.incrementalReady.v2." + current
            if d.object(forKey: topNew) == nil {
                for key in topCandidates {
                    if let old = d.object(forKey: key) { d.set(old, forKey: topNew); break }
                }
            }
            if d.object(forKey: revNew) == nil {
                for key in revCandidates {
                    if let old = d.dictionary(forKey: key) { d.set(old, forKey: revNew); break }
                }
            }
            if d.object(forKey: readyNew) == nil {
                for key in readyCandidates {
                    if let old = d.object(forKey: key) { d.set(old, forKey: readyNew); break }
                }
            }
        }
        d.set(current, forKey: markerKey)
    }

    // MARK: - 版本号管理

    private var topRevision: Int {
        defaults.integer(forKey: topKey)
    }
    /// b42：SSE 建连时带给服务器的已追平版本；也用于判断 hello 是否需要补拉。
    var currentTopRevision: Int { topRevision }
    private func setTop(_ v: Int) {
        defaults.set(v, forKey: topKey)
    }
    private var revMap: [String: Int] {
        (defaults.dictionary(forKey: revMapKey) as? [String: Int]) ?? [:]
    }
    /// 媒体删除等接口会推进服务器 revision，成功后只回写这套房的基线，绝不推进拉取游标。
    /// 拉取游标表示“服务器 ≤ N 的变更本机都已看过”，单次写入只证明这一套房，
    /// 中间可能还夹着别人的修改；把游标直接推到 rev 会永久跳过 (旧游标, rev) 的房源。
    func noteServerRevision(_ rev: Int, forKey key: String) {
        setServerRevision(rev, forKey: key)
    }

    private func setServerRevision(_ rev: Int, forKey key: String) {
        var m = revMap
        m[key] = rev
        defaults.set(m, forKey: revMapKey)
    }
    private func removeServerRevision(forKey key: String) {
        var m = revMap
        m.removeValue(forKey: key)
        defaults.set(m, forKey: revMapKey)
    }

    // MARK: - 媒体名映射

    /// 本地 MediaItem -> 服务器磁盘相对引用。
    /// 视频本地名可能是 .mov，但服务器统一落 .mp4，避免安卓/微信不识别 QuickTime 容器。
    static func objectKey(roomKey: String, fileName: String, kind: String) -> String {
        "houses/\(roomKey)/\(MediaNaming.remoteName(fileName: fileName, kind: kind))"
    }

    /// 服务器媒体 objectKey -> 本地 MediaItem.fileName
    /// 优先查上传时记录的映射；没有映射时按服务器真实文件名落盘（不再无条件把视频改成 .mov，
    /// 否则「本地 .mp4、服务器 .mp4」会被当成 .mov 重复登记）。历史本地 .mov 仍能通过映射/存在性命中。
    static func localFileName(objectKey: String, kind: String, roomKey: String? = nil) -> String {
        let serverName = (objectKey as NSString).lastPathComponent
        if let roomKey, let mapped = HouseMediaNameMap.localName(roomKey: roomKey, objectKey: objectKey) {
            return mapped
        }
        if let roomKey {
            // 没有映射时，先看服务器名对应的本地文件是否存在；视频再看同名 .mov（历史分享入库）
            let direct = MediaStore.url(for: serverName, roomKey: roomKey)
            if FileManager.default.fileExists(atPath: direct.path) { return serverName }
            if kind == "video" {
                let mov = MediaStore.url(for: ((serverName as NSString).deletingPathExtension) + ".mov",
                                         roomKey: roomKey)
                if FileManager.default.fileExists(atPath: mov.path) {
                    return (serverName as NSString).deletingPathExtension + ".mov"
                }
            }
        }
        return serverName
    }

    // MARK: - 拉取（服务器 → 本地）

    /// 拉取服务器全量清单并对账应用；返回实际变化的房源数与媒体回补结果。
    /// - Parameter reportMediaTask: 手动总刷新传 true，把媒体回补挂进任务中心；
    ///   自动对账传 false，不占任务中心，但卡片进度仍然显示。
    @discardableResult
    func pull(context: ModelContext, reportMediaTask: Bool = false, deep: Bool = false,
              forceFull: Bool = false, seedKeys: Set<String> = [],
              taskID: UUID? = nil, resumeKeys: Set<String> = [],
              onHouseProgress: ((_ done: Int, _ total: Int, _ roomKey: String) -> Void)? = nil) async throws -> HousePullResult {
        // b41：服务器有墓碑后，日常只拉 revision > 上次追平版本的变化 + 墓碑；
        // 首次升级/长按深度刷新仍走全量，兼顾历史删除对账和逐套详情校验。
        // b56：本机一条房源都没有时强制全量。否则本地库被误清后，增量 since 还停在高位，
        // 自动/手动同步都只拿到“无变化”，App 会一直空着，媒体文件却还在磁盘里。
        let localHasAny = ((try? context.fetch(FetchDescriptor<House>()))?.isEmpty == false)
        let needFull = forceFull || deep || !defaults.bool(forKey: incrementalReadyKey) || !localHasAny
        let since = needFull ? nil : topRevision
        let etag = needFull ? nil : HouseRemoteClient.shared.lastListETag
        // 新增房号不必全量：增量清单之外，按 key 单套取权威详情补进来。
        // 首次安装/本机无房/没有增量游标时仍走全量，避免历史数据漏拉。
        var seeds = needFull ? Set<String>() : seedKeys
        let list = try await HouseRemoteClient.shared.listHouses(since: since, ifNoneMatch: etag)
        let serverNotModified = list.notModified == true
        if serverNotModified && seeds.isEmpty && resumeKeys.isEmpty {
            return HousePullResult(changed: 0, mediaTotal: 0, mediaDownloaded: 0,
                                   mediaFailed: 0, mediaTaskID: nil,
                                   details: ["服务器无变化"],
                                   paused: false, completedKeys: [], done: 0,
                                   total: 0, conflictCount: 0, detailFailed: 0)
        }
        // 旧暂停任务遇 304：不能把 resumeKeys 当成“已完成”，否则任务显示成功但一套没拉。
        // 改把这些房号作为 seeds 逐套 GET，拉到多少算多少；未拉到的仍留在进度里。
        if serverNotModified && seeds.isEmpty {
            seeds = resumeKeys
        }
        let completedAtStart = serverNotModified ? Set<String>() : resumeKeys
        var remoteHouses = list.houses
        var tombstones = list.deleted ?? []
        var topRevision = list.topRevision
        if !seeds.isEmpty {
            var known = Set(remoteHouses.map { $0.roomKey })
            for key in seeds.sorted() where !known.contains(key) {
                if let latest = try await HouseRemoteClient.shared.getHouse(key) {
                    remoteHouses.append(latest)
                    known.insert(key)
                    // 不把游标推到单套最新 revision：清单生成后其他房源可能还有变化，
                    // 下一次 since=list.topRevision 会把它们一起补齐。
                }
            }
        }
        var snapshotStable = (list.complete != false)
            && ((list.currentTopRevision ?? list.topRevision) == list.topRevision)
        if deep {
            // b32：长按深度刷新 = 逐套再取一次权威详情，不用清单里的摘要直接落库。
            // 房源数量级很小，逐套 GET 能抓到“清单生成后又被别的设备改过”的竞态；
            // GET 返回 404 说明这期间服务器已删掉，直接省略，后面按服务器删除处理。
            var verified: [RemoteHouse] = []
            for item in list.houses {
                if let latest = try await HouseRemoteClient.shared.getHouse(item.roomKey) {
                    verified.append(latest)
                    // 不要把 topRevision 推到单房最新 revision：否则会跳过清单快照之后
                    // 其他房源落在 (top, latest] 区间的变化。下一次 since=top 会补齐。
                    if latest.revision > list.topRevision { snapshotStable = false }
                } else {
                    // 清单生成后这套被删：本次不是稳定快照，禁止按 remoteHouses 做孤儿 prune。
                    snapshotStable = false
                }
            }
            remoteHouses = verified
            tombstones = []  // 全量逐套 GET 已覆盖删除：404 的房不在 verified 里
        }
        let fullSnapshot = needFull || deep
        if fullSnapshot, let total = list.total, remoteHouses.count != total {
            // 翻页期间有人新增/删除，或服务端返回不完整；本轮不 prune，下一轮会按 revision 补齐。
            snapshotStable = false
        }
        // 本机根本没有这套房时，待补传/字段冲突不可能还有“本机内容要保护”；
        // 它们只会让 applyRemote 永远跳过这套房，造成“服务器有、列表没有”。
        // 仅在本轮服务器确实返回该房时清理，不动纯本机的离线新房。
        let localKeysBeforeApply = Set(((try? context.fetch(FetchDescriptor<House>())) ?? [])
            .map { $0.mediaRoomKey })
        let stalePending = HousePendingRegistry.keys()
        let staleConflicts = HouseConflictStore.keys()
        var details: [String] = []
        var repairedStale = 0
        for r in remoteHouses where !localKeysBeforeApply.contains(r.roomKey) {
            if stalePending.contains(r.roomKey) {
                HousePendingRegistry.remove(r.roomKey)
                repairedStale += 1
            }
            if staleConflicts.contains(r.roomKey) {
                HouseConflictStore.remove(r.roomKey)
                repairedStale += 1
            }
        }
        if repairedStale > 0 {
            // 清理后重新走一遍本地索引，避免 applyRemote 继续拿旧集合跳过。
            details.append("清理 \(repairedStale) 条本机已无房源的待传/冲突残留")
        }
        // b54：一套房一套房地跑——当前房元数据落库后，立刻补齐这套房缺的媒体，
        // 再进入下一套。任务中心只在“这套房的账本+媒体都处理完”时 +1，
        // 所以任务 100% 一定等于本次清单里的房全部完成；房源卡片只显示当前这套房的媒体进度。
        hiddenCloudCount = 0
        let total = max(1, remoteHouses.count + tombstones.count)
        var done = completedAtStart.count
        var completedKeys = completedAtStart
        var changed = 0
        var mediaTotal = 0
        var mediaDownloaded = 0
        var mediaFailed = 0
        var conflictCount = 0
        var firstMediaTaskID: UUID?
        func pauseRequested() -> Bool {
            guard let taskID else { return false }
            return SyncTaskCenter.shared.isPauseRequested(taskID)
        }
        func pausedResult() -> HousePullResult {
            HousePullResult(changed: changed, mediaTotal: mediaTotal,
                            mediaDownloaded: mediaDownloaded, mediaFailed: mediaFailed,
                            mediaTaskID: firstMediaTaskID, details: details,
                            paused: true, completedKeys: Array(completedKeys).sorted(),
                            done: done, total: total, conflictCount: conflictCount)
        }
        // 墓碑先逐条处理，每处理一条也算完成一套（没有卡片进度）。
        for t in tombstones {
            if completedKeys.contains(t.roomKey) {
                onHouseProgress?(done, total, t.roomKey)
                continue
            }
            if pauseRequested() { return pausedResult() }
            let beforeChanged = changed
            changed += try await applyRemote([], context: context, tombstones: [t],
                                             fullSnapshot: false, notifyStore: false)
            if changed > beforeChanged { details.append("服务器删除 \(t.roomKey)") }
            completedKeys.insert(t.roomKey)
            done += 1
            onHouseProgress?(done, total, t.roomKey)
            await Task.yield()
        }
        for r in remoteHouses {
            if completedKeys.contains(r.roomKey) {
                onHouseProgress?(done, total, r.roomKey)
                continue
            }
            if HouseConflictStore.has(r.roomKey) {
                // 用户还没选“覆盖/放弃”，本机内容不能被服务器值盖掉；
                // 这套不算完成，任务中心最后按 conflictCount 报失败。
                conflictCount += 1
                details.append("\(r.roomKey)：字段冲突待处理，本次未覆盖本机")
                onHouseProgress?(done, total, r.roomKey)
                continue
            }
            if pauseRequested() { return pausedResult() }
            var appliedNew = false
            var appliedLines: [String] = []
            changed += try await applyRemote([r], context: context, tombstones: [],
                                             fullSnapshot: false, notifyStore: false) { key, isNew, lines in
                appliedNew = isNew
                appliedLines = lines
                if isNew {
                    details.append(contentsOf: lines.map { $0 })
                } else if !lines.isEmpty {
                    details.append("\(key)：\(lines.joined(separator: "；"))")
                }
            }
            // 元数据先落盘，再补这套房的媒体；列表只在整轮结束后统一刷新一次。
            let media = await backfillMissingMedia(context: context, reportTask: false,
                                                    roomKeys: [r.roomKey],
                                                    shouldPause: pauseRequested)
            mediaTotal += media.total
            mediaDownloaded += media.downloaded
            mediaFailed += media.failed
            if firstMediaTaskID == nil { firstMediaTaskID = media.taskID }
            if pauseRequested() || media.paused { return pausedResult() }
            if media.total == 0 {
                // 这套没有缺媒体，也让卡片亮一下“这套房已同步”，不拿任务总进度去跑。
                let token = HouseSyncProgress.shared.begin(
                    roomKey: r.roomKey, direction: .download,
                    progress: 1, label: "这套房已同步")
                HouseSyncProgress.shared.update(roomKey: r.roomKey, direction: .download,
                                                progress: 1, label: "这套房已同步",
                                                token: token)
                HouseSyncProgress.shared.end(token: token)
            }
            // b54：这套房有媒体没下载成功就不算完成，任务进度不能走到 100%；
            // 所有房跑完后 autoPull/手动同步会按 mediaFailed 把任务标失败。
            if media.failed == 0 {
                completedKeys.insert(r.roomKey)
                done += 1
                onHouseProgress?(done, total, r.roomKey)
            }
            await Task.yield()
        }
        if pauseRequested() { return pausedResult() }
        if fullSnapshot {
            if snapshotStable {
                changed += try pruneLocalOrphans(remoteKeys: Set(remoteHouses.map { $0.roomKey }),
                                                 context: context)
            } else {
                details.append("服务器快照在同步期间发生变化或未翻完，本轮跳过本机孤儿清理")
            }
        }
        // 全量拉取后再核对一次“服务器有、本机没有”的房号。
        // 只有确实落不下来的房才阻止游标前进；否则一次跳号会让这些房永久漏拉。
        var missingKeys: [String] = []
        if fullSnapshot {
            let localAll = (try? context.fetch(FetchDescriptor<House>())) ?? []
            let localKeys = Set(localAll.map { $0.mediaRoomKey })
            missingKeys = remoteHouses.map { $0.roomKey }.filter {
                !localKeys.contains($0) && !HouseLocalDeletionStore.contains($0)
            }
            if !missingKeys.isEmpty {
                let head = missingKeys.prefix(10).joined(separator: "、")
                let more = missingKeys.count > 10 ? " 等 \(missingKeys.count) 套" : ""
                details.append("服务器有 \(missingKeys.count) 套未落本机：\(head)\(more)；本轮不推进增量游标")
            }
        }
        let cursorSafe = !fullSnapshot || (snapshotStable && missingKeys.isEmpty)
        if cursorSafe {
            setTop(max(topRevision, list.topRevision))
            defaults.set(true, forKey: incrementalReadyKey)
        } else {
            // 保留旧游标/关闭增量，下一次刷新会重新全量核对，避免“预览看得到新增、执行永远拉不到”。
            defaults.set(false, forKey: incrementalReadyKey)
        }
        // 全部房处理完后再通知一次列表重建，确保最后一套的媒体缩略图也能刷新。
        NotificationCenter.default.post(name: HouseListView.houseStoreChanged, object: nil)
        return HousePullResult(changed: changed,
                               mediaTotal: mediaTotal,
                               mediaDownloaded: mediaDownloaded,
                               mediaFailed: mediaFailed,
                               mediaTaskID: firstMediaTaskID, details: details,
                               paused: false, completedKeys: Array(completedKeys).sorted(),
                               done: done, total: total, conflictCount: conflictCount)
    }

    /// b79 统一增量入口：自动/手动/单房/深度全部走这里。
    ///
    /// 和旧版 server 同步的本质区别：
    /// - 只先拿 changes 摘要（哪套房 revision 变了），不再每次 listHouses(since:nil) 拉全量详情；
    /// - 全局游标只负责“我扫到哪个版本”，某套详情失败时写 dirty，游标仍可前进，下次优先补这套；
    /// - 应用一批详情只保存/通知列表一次，缩略图不会因为逐套 reload 被反复清掉；
    /// - 启动或满 24 小时用 keys 快照做一次兜底房号对账，防墓碑过期/游标跳号。
    @discardableResult
    func syncDelta(context: ModelContext, trigger: HouseSyncTrigger,
                   filterKeys: Set<String>? = nil,
                   taskID: UUID? = nil,
                   onHouseProgress: ((_ done: Int, _ total: Int, _ roomKey: String) -> Void)? = nil
    ) async throws -> HousePullResult {
        // 自动同步可能正在跑。用户手动/单房/深度刷新不能静默等 30 秒，
        // 更不能直接返回“无变化”；立即告诉用户已排队，结束后再点一次或由自动轮询补跑。
        if busy && trigger != .automatic {
            return HousePullResult(changed: 0, mediaTotal: 0, mediaDownloaded: 0,
                                   mediaFailed: 0, mediaTaskID: nil,
                                   details: ["自动同步正在跑，本次已排队；稍后会自动补上"],
                                   paused: false, completedKeys: [], done: 0,
                                   total: 0, conflictCount: 0, detailFailed: 0)
        }
        guard !busy else {
            return HousePullResult(changed: 0, mediaTotal: 0, mediaDownloaded: 0,
                                   mediaFailed: 0, mediaTaskID: nil,
                                   details: ["正在同步，请稍后再试"],
                                   paused: false, completedKeys: [], done: 0,
                                   total: 0, conflictCount: 0, detailFailed: 0)
        }
        busy = true
        defer { busy = false }

        let locals = (try? context.fetch(FetchDescriptor<House>())) ?? []
        var localByKey: [String: House] = [:]
        for h in locals { localByKey[h.mediaRoomKey] = h }

        // 首次装 App / 从旧版迁移：本机没有任何可对照的 revision，也没有游标。
        // 这种一次性场景走原全量详情（服务端本来就要把每套内容给客户端），
        // 之后永远走摘要增量；单房刷新不触发这条。
        if filterKeys == nil && trigger != .keyCheck, localByKey.isEmpty {
            // 本机一套都没有就必须走一次全量：不管是首次安装、换账号新库，
            // 还是本机 SwiftData 被清掉但游标还停在高位，都不能让 App 空着。
            var result = try await pull(context: context, reportMediaTask: false,
                                         deep: trigger == .deep, forceFull: true,
                                         taskID: taskID,
                                         onHouseProgress: onHouseProgress)
            defaults.set(true, forKey: incrementalReadyKey)
            result.details.insert("首次同步：已建立本机基线", at: 0)
            return result
        }

        // 先判断走 changes 还是 keys。keys 是兜底，不参与日常。
        // 手动刷新也拿一次 keys：用户主动点刷新时要把“同数量但磁盘有残留”的情况一起核对，
        // 不能只看 changes 摘要（摘要没变化就直接返回，孤儿媒体永远清不掉）。
        var useKeys = trigger == .deep || trigger == .keyCheck || trigger == .manual
            || HouseSyncDeltaStore.needsKeyCheck()
        var summaries: [RemoteHouseChange] = []
        var tombstones: [RemoteTombstone] = []
        var snapshotTop = topRevision
        var snapshotComplete = true

        if !useKeys {
            do {
                let changes = try await HouseRemoteClient.shared.changes(
                    since: topRevision,
                    ifNoneMatch: HouseRemoteClient.shared.lastChangesETag)
                // 单房刷新即使全局摘要没变化也要强制看这一套；不能在这里提前返回。
                if changes.notModified == true && filterKeys == nil {
                    let dirty = HouseSyncDeltaStore.keys()
                    let pending = HousePendingRegistry.keys()
                    let conflicts = HouseConflictStore.keys()
                    if dirty.isEmpty && pending.isEmpty && conflicts.isEmpty {
                        return HousePullResult(changed: 0, mediaTotal: 0, mediaDownloaded: 0,
                                               mediaFailed: 0, mediaTaskID: nil, details: ["服务器无变化"],
                                               paused: false, completedKeys: [], done: 0,
                                               total: 0, conflictCount: 0, detailFailed: 0)
                    }
                    // 摘要没变化不等于本机都同步完了：媒体失败/待补传/冲突还在，
                    // 必须继续走到 detailKeys，否则这些房永远轮不到补拉。
                }
                if changes.resetRequired || !changes.complete
                    || changes.deletedHasMore == true {
                    // 游标不可信/墓碑超页：不能把“没拉到”当成“没变化”，改走 keys 全量房号对账。
                    useKeys = true
                } else {
                    summaries = changes.houses
                    tombstones = changes.deleted
                    snapshotTop = changes.topRevision
                }
            } catch {
                // 摘要接口失败（分页不完整/网络瞬断）不能当“没变化”，改走更权威的 keys 对账；
                // keys 也失败才把错误抛给上层，下一轮自动重试。
                useKeys = true
            }
        }

        if useKeys {
            let snapshot: RemoteHouseKeys
            if trigger != .automatic, let cached = lastKeysSnapshot,
               let at = lastKeysSnapshotAt, Date().timeIntervalSince(at) < 15 {
                // preview 刚拉过 keys，别刚拉完又拉一遍；15 秒内复用，
                // 超时或自动同步则重新拉，避免拿旧快照漏掉刚新增的房。
                snapshot = cached
                lastKeysSnapshot = nil
                lastKeysSnapshotAt = nil
            } else {
                snapshot = try await HouseRemoteClient.shared.houseKeys()
            }
            snapshotTop = snapshot.topRevision
            // 一次枚举搞定所有房号的文件数；逐套列目录在 245 套时是 735 次 IO。
            // b82：磁盘枚举移到后台，避免 keys 对账时 500 套 2500 个文件把主线程卡住。
            let diskCounts = await Task.detached(priority: .utility) {
                MediaStore.fileCountsByRoom()
            }.value
            var activeKeys = Set<String>()
            var baselineMediaRevs: [String: Int] = [:]
            let pendingAll = Set(HouseMediaUploadQueue.pendingItems().map { $0.roomKey })
            for k in snapshot.houses {
                activeKeys.insert(k.roomKey)
                let local = localByKey[k.roomKey]
                let metaMismatch = serverRevision(forKey: k.roomKey) != k.revision
                let uidMismatch: Bool = {
                    guard let ru = k.houseUid, !ru.isEmpty,
                          let lu = local?.houseUid, !lu.isEmpty else { return false }
                    return ru != lu
                }()
                let remoteCount = k.mediaCount ?? 0
                let diskCount = diskCounts[k.roomKey] ?? 0
                let recordCount = local?.mediaItems.count ?? 0
                let hasPending = pendingAll.contains(k.roomKey)
                let countMismatch = !hasPending
                    && (diskCount != remoteCount || (local != nil && recordCount != remoteCount))
                let storedMediaRev = HouseSyncDeltaStore.mediaRev(for: k.roomKey)
                var mediaStale = false
                if let storedMediaRev {
                    mediaStale = storedMediaRev != k.revision
                } else if local != nil && !metaMismatch && !uidMismatch && !countMismatch {
                    // b79 首次升级：老库里没有 mediaRev 记录，但元数据 revision、
                    // 磁盘文件数、记录数都和服务器一致，直接补写基线，不再把 245 套全拉一遍。
                    baselineMediaRevs[k.roomKey] = k.revision
                } else if local != nil {
                    mediaStale = true
                }
                if countMismatch {
                    HouseSyncDeltaStore.mark(k.roomKey, reason: .media,
                                             revision: serverRevision(forKey: k.roomKey))
                }
                if local == nil || metaMismatch || uidMismatch || mediaStale || countMismatch {
                    summaries.append(RemoteHouseChange(
                        roomKey: k.roomKey, houseUid: k.houseUid,
                        revision: k.revision, isDeleted: k.isDeleted ?? false,
                        mediaCount: k.mediaCount, updatedAt: k.updatedAt,
                        updatedBy: nil))
                }
            }
            HouseSyncDeltaStore.setMediaRevs(baselineMediaRevs)
            // keys 含未硬删除的房（含回收站）；本机曾同步过、服务器已不在的房号，按墓碑处理。
            // b82：快照之后才在本机产生、且还有待上传改动的房不能被当成墓碑删除，
            // 否则“新建/编辑后立刻 keys 对账”会误删本机数据。
            let pendingForTombstone = Set(HousePendingRegistry.keys())
            for (key, local) in localByKey
            where !activeKeys.contains(key) && !local.isTrashed
                && serverRevision(forKey: key) != nil {
                let rev = max(serverRevision(forKey: key) ?? 1, 1)
                if rev > snapshotTop && pendingForTombstone.contains(key) {
                    continue
                }
                tombstones.append(RemoteTombstone(
                    roomKey: key, houseUid: local.houseUid,
                    deletedRevision: rev, deletedAt: nil,
                    reason: "key_snapshot_missing", movedTo: nil))
            }
            snapshotComplete = true
            HouseSyncDeltaStore.markKeyCheckNow()
        }

        // 单房刷新：只处理这一套，服务器摘要里没有它也要主动 GET 一次（可能是本地游标已越过）。
        if let filterKeys {
            summaries = summaries.filter { filterKeys.contains($0.roomKey) }
            tombstones = tombstones.filter { filterKeys.contains($0.roomKey) }
            for key in filterKeys
            where !summaries.contains(where: { $0.roomKey == key })
                && !tombstones.contains(where: { $0.roomKey == key }) {
                summaries.append(RemoteHouseChange(
                    roomKey: key, houseUid: localByKey[key]?.houseUid,
                    revision: serverRevision(forKey: key) ?? 0,
                    isDeleted: false, mediaCount: nil, updatedAt: nil, updatedBy: nil))
            }
        }

        let pendingKeys = HousePendingRegistry.keys()
        let conflictKeys = HouseConflictStore.keys()
        let dirtyKeys = HouseSyncDeltaStore.keys()
        var detailKeys = Set(summaries.map { $0.roomKey })
        if let filterKeys {
            // 单房刷新只动这一套；其他房的 dirty 留给自动/手动同步补，不能顺手全跑。
            detailKeys.formUnion(filterKeys)
        } else {
            detailKeys.formUnion(dirtyKeys)
        }
        // 304 但仍有待补传/冲突时，只让上面的 304 判断放行；它们不是“要下载的详情”，
        // 不再塞进 detailKeys 当成每次同步失败，上传补传由 HouseAutoSyncCoordinator 负责。
        // 摘要里 revision/媒体版本都一致且没有 dirty 的房，不再拉详情。
        for s in summaries where !dirtyKeys.contains(s.roomKey) {
            // 单房刷新语义就是“把这一套按服务器重新对一遍”，即使 revision 没变也要
            // 亲眼看一次详情和磁盘，否则用户点了刷新也清不掉同数量的旧文件。
            if filterKeys?.contains(s.roomKey) == true { continue }
            guard let local = localByKey[s.roomKey] else { continue }
            let uidSame: Bool = {
                guard let ru = s.houseUid, !ru.isEmpty,
                      let lu = local.houseUid, !lu.isEmpty else { return true }
                return ru == lu
            }()
            let metaSame = serverRevision(forKey: s.roomKey) == s.revision
            let mediaSame = HouseSyncDeltaStore.mediaRev(for: s.roomKey) == s.revision
            if metaSame && mediaSame && uidSame && !pendingKeys.contains(s.roomKey)
                && !conflictKeys.contains(s.roomKey) {
                detailKeys.remove(s.roomKey)
            }
        }

        var changed = 0
        var details: [String] = []
        var mediaTotal = 0
        var mediaDownloaded = 0
        var mediaFailed = 0
        var detailFailed = 0
        var conflictCount = 0
        var firstMediaTaskID: UUID?
        var completedKeys: [String] = []
        let totalUnits = detailKeys.count + tombstones.count
        var done = 0

        // 1) 删除/改号墓碑先落，避免旧号和新号同时存在。
        for t in tombstones.sorted(by: { $0.deletedRevision < $1.deletedRevision }) {
            if pendingKeys.contains(t.roomKey) {
                HouseServerMissingStore.mark(t.roomKey)
                HouseSyncDeltaStore.mark(t.roomKey, reason: .deletion,
                                         revision: t.deletedRevision)
                conflictCount += 1
                done += 1
                onHouseProgress?(done, max(totalUnits, 1), t.roomKey)
                continue
            }
            let before = changed
            changed += try await applyRemote([], context: context, tombstones: [t],
                                             fullSnapshot: false, notifyStore: false)
            if changed > before {
                details.append("服务器删除 \(t.roomKey)")
            }
            removeServerRevision(forKey: t.roomKey)
            HouseSyncDeltaStore.clear(t.roomKey)
            HouseSyncDeltaStore.removeMediaRev(t.roomKey)
            completedKeys.append(t.roomKey)
            done += 1
            onHouseProgress?(done, max(totalUnits, 1), t.roomKey)
            await Task.yield()
        }

        // 2) 只对“真的变了/上次没同步完”的房号逐套取详情。
        for key in detailKeys.sorted() {
            if tombstones.contains(where: { $0.roomKey == key }) { continue }
            if pendingKeys.contains(key) {
                HouseSyncDeltaStore.mark(key, reason: .pendingUpload)
                conflictCount += 1
                done += 1
                onHouseProgress?(done, max(totalUnits, 1), key)
                continue
            }
            if conflictKeys.contains(key) {
                HouseSyncDeltaStore.mark(key, reason: .conflict)
                conflictCount += 1
                done += 1
                onHouseProgress?(done, max(totalUnits, 1), key)
                continue
            }
            do {
                guard let remote = try await HouseRemoteClient.shared.getHouse(key) else {
                    // 变化清单说它存在，单套 GET 却 404：按删除处理，并记 dirty 让下次复核。
                    let rev = max(serverRevision(forKey: key) ?? 1, 1)
                    let t = RemoteTombstone(roomKey: key, houseUid: localByKey[key]?.houseUid,
                                            deletedRevision: rev, deletedAt: nil,
                                            reason: "detail_404", movedTo: nil)
                    changed += try await applyRemote([], context: context, tombstones: [t],
                                                     fullSnapshot: false, notifyStore: false)
                    // 404 已经是“这套在服务器不存在”的确定结论，墓碑落完就清掉 dirty；
                    // 否则每次同步都会再 GET 一次 404，永远显示一条失败。
                    HouseSyncDeltaStore.clear(key)
                    details.append("\(key)：服务器已删除")
                    done += 1
                    onHouseProgress?(done, max(totalUnits, 1), key)
                    continue
                }
                let isNew = localByKey[key] == nil
                var lines: [String] = []
                let diskBefore = MediaStore.existingFileNames(roomKey: key).count
                let changedBefore = changed
                changed += try await applyRemote([remote], context: context,
                                                 fullSnapshot: false, notifyStore: false) {
                    _, appliedNew, appliedLines in
                    if appliedNew { lines = appliedLines }
                }
                let diskAfter = MediaStore.existingFileNames(roomKey: key).count
                let prunedMedia = max(0, diskBefore - diskAfter)
                if prunedMedia > 0 {
                    if changed == changedBefore { changed += 1 }
                    details.append("\(key)：清理 \(prunedMedia) 个多余媒体文件")
                }
                setServerRevision(remote.revision, forKey: key)
                HouseBaseSnapshotStore.save(remote)
                if isNew {
                    details.append(contentsOf: lines.isEmpty ? ["新增 \(key)"] : lines)
                } else if let first = lines.first {
                    details.append(first)
                }

                let media = await backfillMissingMedia(context: context, reportTask: false,
                                                        roomKeys: [key])
                mediaTotal += media.total
                mediaDownloaded += media.downloaded
                mediaFailed += media.failed
                if firstMediaTaskID == nil { firstMediaTaskID = media.taskID }

                // 下载后再按磁盘真实文件核对一次：服务器 6 个、本机记录 6 条，
                // 但磁盘残留 13 个旧文件时，这里会把 extras 一并清掉。
                let refreshed = (try? context.fetch(FetchDescriptor<House>()))?
                    .first { $0.mediaRoomKey == key }
                let mediaPending = Set(HouseMediaUploadQueue.pendingItems()
                    .filter { $0.roomKey == key }
                    .map { $0.fileName })
                if let house = refreshed, mediaPending.isEmpty,
                   let remoteMedia = remote.media {
                    let wanted = Set(remoteMedia.map {
                        Self.localFileName(objectKey: $0.objectKey, kind: $0.kind,
                                           roomKey: key)
                    })
                    MediaStore.pruneMediaFiles(roomKey: key, keeping: wanted)
                }
                let missing = refreshed.map {
                    mediaNeedsAttention($0, remote: remote, roomKey: key)
                } ?? true
                if media.failed == 0 && !missing {
                    HouseSyncDeltaStore.setMediaRev(remote.revision, for: key)
                    HouseSyncDeltaStore.clearReason(key, reason: .metadata)
                    HouseSyncDeltaStore.clearReason(key, reason: .media)
                    HouseSyncDeltaStore.clearReason(key, reason: .detail)
                    HouseSyncDeltaStore.clearReason(key, reason: .generation)
                    // 待传/冲突处理完后再落一次详情，脏标记才算真正清掉。
                    HouseSyncDeltaStore.clearReason(key, reason: .pendingUpload)
                    HouseSyncDeltaStore.clearReason(key, reason: .conflict)
                } else {
                    HouseSyncDeltaStore.mark(key, reason: .media,
                                             revision: remote.revision)
                    detailFailed += 1
                }
                completedKeys.append(key)
                done += 1
                onHouseProgress?(done, max(totalUnits, 1), key)
                await Task.yield()
            } catch {
                HouseSyncDeltaStore.mark(key, reason: .detail,
                                         revision: serverRevision(forKey: key))
                detailFailed += 1
                details.append("\(key)：详情同步失败，下次自动补")
                done += 1
                onHouseProgress?(done, max(totalUnits, 1), key)
            }
        }

        if snapshotComplete {
            setTop(max(topRevision, snapshotTop))
            defaults.set(true, forKey: incrementalReadyKey)
        }
        // 只有真正存在“没落下来的房”才把游标停住；dirty 已保证逐套重试。
        let allLocal = (try? context.fetch(FetchDescriptor<House>())) ?? []
        let localKeys = Set(allLocal.map { $0.mediaRoomKey })
        let tombstoneKeys = Set(tombstones.map { $0.roomKey })
        let unresolved = detailKeys.filter { !localKeys.contains($0)
            && !HouseLocalDeletionStore.contains($0)
            && !tombstoneKeys.contains($0) }
        if !unresolved.isEmpty {
            defaults.set(false, forKey: incrementalReadyKey)
            details.append("有 \(unresolved.count) 套未落本机，下次会优先补拉")
        }

        // 批量应用只通知一次；列表只 reload 一次，缩略图不会逐套闪没。
        NotificationCenter.default.post(name: HouseListView.houseStoreChanged, object: nil)
        return HousePullResult(changed: changed, mediaTotal: mediaTotal,
                               mediaDownloaded: mediaDownloaded,
                               mediaFailed: mediaFailed, mediaTaskID: firstMediaTaskID,
                               details: details, paused: false,
                               completedKeys: completedKeys.sorted(), done: done,
                               total: totalUnits, conflictCount: conflictCount,
                               detailFailed: detailFailed)
    }

    /// 磁盘审计：服务器清单里的文件必须同时有记录、有实际文件；否则算这套没同步完。
    private func mediaNeedsAttention(_ house: House, remote: RemoteHouse,
                                     roomKey: String) -> Bool {
        guard let remoteMedia = remote.media else { return false }
        let wanted = Set(remoteMedia.map {
            MediaNaming.canonicalKey(Self.localFileName(objectKey: $0.objectKey,
                                                        kind: $0.kind,
                                                        roomKey: roomKey))
        })
        let records = Set(house.mediaItems.map { MediaNaming.canonicalKey($0.fileName) })
        let disk = Set(MediaStore.existingFileNames(roomKey: roomKey)
            .map { MediaNaming.canonicalKey($0) })
        let pending = Set(HouseMediaUploadQueue.pendingItems()
            .filter { $0.roomKey == roomKey }
            .map { MediaNaming.canonicalKey($0.fileName) })
        let missingRecords = wanted.subtracting(records).subtracting(pending)
        let missingFiles = wanted.subtracting(disk).subtracting(pending)
        if !missingRecords.isEmpty || !missingFiles.isEmpty { return true }
        // 服务器没有的多余磁盘文件也要算“需要清理”，下次打开/同步会清。
        let extras = disk.subtracting(wanted).subtracting(pending)
        return !extras.isEmpty
    }

    /// 手动总刷新前先算服务器变化，供确认框列出“新增/修改/删除”套数。
    /// b79：只读轻量房号快照（roomKey/revision/uid/媒体数），不再为了一次预览
    /// 把 245 套房的密码和全部媒体数组拉回本机。
    func preview(context: ModelContext) async throws -> HouseChangePreview {
        let snapshot = try await HouseRemoteClient.shared.houseKeys()
        lastKeysSnapshot = snapshot
        lastKeysSnapshotAt = Date()
        let locals = (try? context.fetch(FetchDescriptor<House>())) ?? []
        var localByKey: [String: House] = [:]
        for h in locals { localByKey[h.mediaRoomKey] = h }
        let remoteKeys = Set(snapshot.houses.map { $0.roomKey })
        var newKeys: [String] = []
        var updatedKeys: [String] = []
        let pendingRenameOlds = Set(HousePendingRenameStore.all().compactMap { entry in
            localByKey[entry.key] != nil ? entry.value : nil
        })
        for r in snapshot.houses {
            if pendingRenameOlds.contains(r.roomKey) { continue }
            if HouseLocalDeletionStore.contains(r.roomKey) { continue }
            if r.isDeleted == true { continue }
            guard let local = localByKey[r.roomKey] else {
                newKeys.append(r.roomKey)
                continue
            }
            let knownRevision = serverRevision(forKey: r.roomKey)
            let uidMismatch: Bool = {
                guard let ru = r.houseUid, !ru.isEmpty,
                      let lu = local.houseUid, !lu.isEmpty else { return false }
                return ru != lu
            }()
            if knownRevision != r.revision || uidMismatch {
                updatedKeys.append(r.roomKey)
            }
        }
        var deletedKeys: [String] = []
        for (key, local) in localByKey where !remoteKeys.contains(key) && !local.isTrashed {
            if serverRevision(forKey: key) != nil { deletedKeys.append(key) }
        }
        return HouseChangePreview(newKeys: newKeys.sorted(),
                                  updatedKeys: updatedKeys.sorted(),
                                  deletedKeys: deletedKeys.sorted(),
                                  hiddenCount: HouseLocalDeletionStore.count())
    }

    private func remoteMatches(_ local: House, remote r: RemoteHouse) -> Bool {
        guard local.roomNo == pureRoomNo(r.roomNo, tower: r.tower),
              local.tower == r.tower,
              local.landlord == r.landlord,
              local.layout == r.layout,
              local.price == r.price,
              local.password == r.password,
              local.remark == r.remark,
              local.statusRaw == r.status,
              local.isTrashed == r.trashed else { return false }
        let localMedia = Set(local.mediaItems.map { MediaNaming.canonicalKey($0.fileName) })
        guard let remoteList = r.media else { return true }
        let remoteMedia = Set(remoteList.map {
            MediaNaming.canonicalKey(Self.localFileName(objectKey: $0.objectKey,
                                                        kind: $0.kind,
                                                        roomKey: r.roomKey))
        })
        return localMedia == remoteMedia
    }

    func serverRevision(forKey key: String) -> Int? {
        revMap[key]
    }

    /// 修复历史版本留下的旧徽章：本机已记录服务器修订号，说明这套房至少成功推送过，
    /// 但推送成功路径过去没有立刻写 `.both`，且后续 preview 因“无变化”不会回补。
    /// 启动时按 revMap 做一次兜底修正，避免这些房永远显示灰色“本地”。
    func repairStaleLocalBadges(context: ModelContext) {
        let houses = (try? context.fetch(FetchDescriptor<House>())) ?? []
        var changed = 0
        for house in houses where house.cloudStatus == .local {
            let key = house.mediaRoomKey
            guard serverRevision(forKey: key) != nil,
                  !HouseServerMissingStore.contains(key) else { continue }
            house.cloudStatus = .both
            changed += 1
        }
        if changed > 0 {
            try? context.save()
            NotificationCenter.default.post(name: HouseListView.houseStoreChanged, object: nil)
        }
    }

    /// 遍历在册房源，回补本地磁盘缺失但服务器有的媒体文件。
    /// - Parameter reportTask: true 时创建任务中心 `mediaDownload` 任务，可失败重试；
    ///   false 时只更新卡片进度，用于自动对账。
    private func backfillMissingMedia(context: ModelContext,
                                      reportTask: Bool,
                                      roomKeys: Set<String>? = nil,
                                      shouldPause: (() -> Bool)? = nil) async -> (total: Int, downloaded: Int, failed: Int, taskID: UUID?, paused: Bool) {
        let houses = (try? context.fetch(FetchDescriptor<House>())) ?? []
        var jobs: [(house: House, records: [(fileName: String, kind: String)])] = []
        for h in houses where !h.isTrashed {
            if let roomKeys, !roomKeys.contains(h.mediaRoomKey) { continue }
            let onDisk = Set(MediaStore.existingFileNames(roomKey: h.mediaRoomKey)
                .map { MediaNaming.canonicalKey($0) })
            let missing = h.mediaItems.filter {
                !onDisk.contains(MediaNaming.canonicalKey($0.fileName))
            }
            guard !missing.isEmpty else { continue }
            jobs.append((h, missing.map { ($0.fileName, $0.kind) }))
        }
        let total = jobs.reduce(0) { $0 + $1.records.count }
        guard total > 0 else { return (0, 0, 0, nil, false) }

        var taskID: UUID?
        if reportTask {
            taskID = SyncTaskCenter.shared.begin(
                kind: .mediaDownload,
                title: "下载服务器房源媒体",
                roomKeys: jobs.map { $0.house.mediaRoomKey },
                total: total,
                note: "准备下载 \(total) 个媒体",
                detail: "涉及 \(jobs.count) 套房，共缺 \(total) 个媒体",
                source: "服务器对账"
            )
        }

        var downloaded = 0
        var failed = 0
        var jobOffset = 0
        var paused = false
        for job in jobs {
            if shouldPause?() == true {
                paused = true
                break
            }
            let roomKey = job.house.mediaRoomKey
            let offset = jobOffset
            let progressToken = HouseSyncProgress.shared.begin(
                roomKey: roomKey, direction: .download,
                progress: 0, label: "这套房媒体 0/\(job.records.count)")
            let fileTotal = job.records.count
            let records = job.records
            let progressThrottle = MediaProgressThrottle()
            func kindLabel(name: String, kind: String = "") -> String {
                // 本地记录 kind 偶尔会被旧数据写成 image；扩展名是更可靠的兜底，
                // 避免任务中心明明在下载视频却显示“图片”。
                let lower = name.lowercased()
                let videoExt = ["mov", "m4v", "mp4", "avi"].contains {
                    lower.hasSuffix("." + $0)
                }
                return kind == "video" || videoExt ? "视频" : "图片"
            }
            let result = await HouseRemoteClient.shared.downloadMissingMedia(
                roomKey: roomKey,
                records: records,
                shouldPause: shouldPause,
                onProgress: { fileDone, _, name in
                    let label = kindLabel(name: name)
                    Task { @MainActor in
                        // b54：卡片进度只表示这套房自己的媒体，例如 1/3、2/3，不再用全任务总数。
                        HouseSyncProgress.shared.update(
                            roomKey: roomKey, direction: .download,
                            progress: fileTotal > 0 ? Double(fileDone) / Double(fileTotal) : 1,
                            label: "这套房\(label) \(fileDone)/\(fileTotal)",
                            token: progressToken)
                        if let taskID {
                            SyncTaskCenter.shared.advance(
                                id: taskID, done: offset + fileDone,
                                note: "已下载\(label) \(name)（\(fileDone)/\(fileTotal)）")
                        }
                    }
                },
                onFileProgress: { index, name, fraction in
                    guard progressThrottle.shouldEmit(fileIndex: index, fraction: fraction) else {
                        return
                    }
                    let recordKind = index >= 0 && index < records.count
                        ? records[index].kind : ""
                    let label = kindLabel(name: name, kind: recordKind)
                    let percent = Int(max(0, min(1, fraction)) * 100)
                    Task { @MainActor in
                        HouseSyncProgress.shared.update(
                            roomKey: roomKey, direction: .download,
                            progress: fileTotal > 0
                                ? (Double(index) + max(0, min(1, fraction))) / Double(fileTotal)
                                : 0,
                            label: "下载\(label) \(percent)%",
                            token: progressToken)
                        if let taskID {
                            // 文件内进度必须落在“当前文件序号”上，done 不能提前加 1；
                            // 否则进度条会先跳到下一个文件，下载完又回退。
                            SyncTaskCenter.shared.advanceWithinFile(
                                id: taskID, fileIndex: offset + index,
                                fraction: fraction,
                                note: "下载\(label) \(percent)%")
                        }
                    }
                })
            downloaded += result.files.count
            failed += result.failedFiles.count
            if result.paused {
                paused = true
                HouseSyncProgress.shared.end(token: progressToken)
                break
            }
            jobOffset += job.records.count
            HouseSyncProgress.shared.end(token: progressToken)
        }

        if let taskID, !paused {
            if failed == 0 {
                SyncTaskCenter.shared.finish(id: taskID, success: true,
                                             note: "已下载 \(downloaded)/\(total) 个媒体",
                                             result: "已补齐 \(downloaded) 个媒体，涉及 \(jobs.count) 套房")
            } else {
                SyncTaskCenter.shared.finish(id: taskID, success: false,
                                             failure: "媒体下载失败 \(failed) 个，点重试")
            }
        }
        return (total, downloaded, failed, taskID, paused)
    }

    /// 单房刷新确认后应用一套服务器权威记录；只影响这一套，不跑全量孤儿对账。
    @discardableResult
    func applyRemoteSingle(_ remote: RemoteHouse, context: ModelContext) async throws -> Int {
        try await applyRemote([remote], context: context, fullSnapshot: false,
                              showCardProgress: false)
    }

    private func applyRemote(_ remoteHouses: [RemoteHouse], context: ModelContext,
                             tombstones: [RemoteTombstone] = [],
                             fullSnapshot: Bool = true,
                             notifyStore: Bool = true,
                             onHouseProgress: ((_ done: Int, _ total: Int, _ roomKey: String) -> Void)? = nil,
                             showCardProgress: Bool = false,
                             onApplied: ((_ roomKey: String, _ isNew: Bool, _ lines: [String]) -> Void)? = nil) async throws -> Int {
        let allHouses = try context.fetch(FetchDescriptor<House>())
        var byKey: [String: House] = [:]
        for h in allHouses {
            byKey[h.mediaRoomKey] = h
        }
        var changed = 0
        var unreadKeys: [String] = []
        // 本机有还没推上去的改动：服务器清单不能直接盖回来，否则弱网/冲突时
        // 用户刚改的租金、状态、媒体会被下一次自动对账静默回滚。
        let pendingKeys = HousePendingRegistry.keys()
        // 字段冲突破用户明确选择前，自动同步不能把服务器值盖回本机。
        let conflictKeys = HouseConflictStore.keys()
        // 改号冲突未处理：本机是 newKey，服务器仍返回 oldKey。若再按 oldKey 建一条，
        // 就是两套重复房源；这里只跳过“本机确实存在对应新记录”的旧 key。
        let pendingRenameOlds = Set(HousePendingRenameStore.all().compactMap { entry in
            byKey[entry.key] != nil ? entry.value : nil
        })
        // 增量删除/改号墓碑：必须在 upsert 新房源之前处理旧号。
        // 改号墓碑带 movedTo，新房源同一响应里会有新房号并标红未读；旧号本地删掉即无僵尸。
        var deletedKeys = Set<String>()
        // 逐套进度：任务中心按“已处理/总套数”推进，卡片进度条按当前房号置顶。
        // 一次只亮一套，和旧版媒体的逐套动画保持一致，避免多套同时抢进度条。
        var progressDone = 0
        let progressTotal = max(1, remoteHouses.count)
        func settleProgress(token: Int?, key: String, applied: Bool) async {
            onHouseProgress?(progressDone, progressTotal, key)
            if let token, applied {
                HouseSyncProgress.shared.update(roomKey: key, direction: .download,
                                                progress: 1, label: "已同步 \(key)",
                                                token: token)
            }
            // 让 SwiftUI 把当前这套的卡片置顶和进度条画出来，再切下一套。
            await Task.yield()
            if let token { HouseSyncProgress.shared.end(token: token) }
        }
        for t in tombstones {
            let oldKey = t.roomKey
            // 本机改号冲突还没处理：本机已有 newKey、服务器仍按 oldKey 删除，
            // 不能把用户刚改的新房也删掉；保留待处理状态，由冲突弹窗决定。
            if pendingRenameOlds.contains(oldKey) { continue }
            if let local = byKey[oldKey] {
                // 墓碑也带代际：旧代际的删除墓碑不能删掉同房号重录后的新房源。
                if let tombUid = t.houseUid, !tombUid.isEmpty,
                   let localUid = local.houseUid, !localUid.isEmpty,
                   tombUid != localUid {
                    continue
                }
                if pendingKeys.contains(oldKey) {
                    // 本机还有未上传改动：服务器已删，保留本地并标记“服务器已删除”，
                    // 交由详情页让用户决定彻底删除/重新上传，不能静默丢改动。
                    HouseServerMissingStore.mark(oldKey)
                    continue
                }
                context.delete(local)
                byKey.removeValue(forKey: oldKey)
                removeServerRevision(forKey: oldKey)
                HouseBaseSnapshotStore.remove(oldKey)
                HouseServerMissingStore.remove(oldKey)
                HouseLocalDeletionStore.remove(oldKey)
                HouseMediaUploadQueue.removeRoom(oldKey)
                HouseMediaNameMap.removeRoom(oldKey)
                MediaStore.deleteHouseDirectory(roomKey: oldKey)
                deletedKeys.insert(oldKey)
                changed += 1
            } else {
                HouseLocalDeletionStore.remove(oldKey)
            }
        }
        for r in remoteHouses {
            progressDone += 1
            // 仅对真正会落到本机的房启动卡片进度；跳过本机隐藏/待补传的房。
            let shouldApply = !HouseLocalDeletionStore.contains(r.roomKey)
                && !pendingKeys.contains(r.roomKey)
                && !conflictKeys.contains(r.roomKey)
                && !pendingRenameOlds.contains(r.roomKey)
            let cardToken: Int? = (showCardProgress && shouldApply)
                ? HouseSyncProgress.shared.begin(
                    roomKey: r.roomKey, direction: .download,
                    progress: 0, label: "同步房源 \(progressDone)/\(progressTotal)")
                : nil
            // 用户明确选择「仅删本地」：服务器仍有这套房，但本机不再自动带回。
            // 手动刷新时由列表页弹窗询问是否恢复；自动对账只跳过。
            if HouseLocalDeletionStore.contains(r.roomKey) {
                hiddenCloudCount += 1
                if let local = byKey[r.roomKey] {
                    context.delete(local)
                    byKey.removeValue(forKey: r.roomKey)
                    // “仅删本地”也要把磁盘媒体清掉，否则列表没了、文件还在。
                    MediaStore.deleteHouseDirectory(roomKey: r.roomKey)
                    changed += 1
                }
                await settleProgress(token: cardToken, key: r.roomKey, applied: false)
                continue
            }
            // 服务器又出现了这套房：清除“服务器已删除”标记。
            HouseServerMissingStore.remove(r.roomKey)
            if pendingKeys.contains(r.roomKey) || conflictKeys.contains(r.roomKey)
                || pendingRenameOlds.contains(r.roomKey) {
                await settleProgress(token: cardToken, key: r.roomKey, applied: false)
                continue
            }
            let isNewForLocal = byKey[r.roomKey] == nil
            var needsFreshInsert = isNewForLocal
            // b79：同房号但 houseUid 代际不同，说明服务器已“删旧重建”。
            // 不能把新代际字段合并到旧记录上，否则旧媒体、旧基线、旧冲突会串房。
            if !needsFreshInsert, let local = byKey[r.roomKey],
               let remoteUid = r.houseUid, !remoteUid.isEmpty,
               let localUid = local.houseUid, !localUid.isEmpty,
               remoteUid != localUid {
                context.delete(local)
                byKey.removeValue(forKey: r.roomKey)
                removeServerRevision(forKey: r.roomKey)
                HouseSyncDeltaStore.removeMediaRev(r.roomKey)
                HouseBaseSnapshotStore.remove(r.roomKey)
                HouseMediaNameMap.removeRoom(r.roomKey)
                HouseMediaUploadQueue.removeRoom(r.roomKey)
                HouseConflictStore.remove(r.roomKey)
                MediaStore.deleteHouseDirectory(roomKey: r.roomKey)
                needsFreshInsert = true
                changed += 1
            }
            let target = byKey[r.roomKey] ?? House()
            if needsFreshInsert {
                context.insert(target)
            }
            let before = snapshot(target)
            // 房号：去掉座号前缀存纯房号，座号由 tower 决定
            target.roomNo = pureRoomNo(r.roomNo, tower: r.tower)
            target.tower = r.tower
            if let uid = r.houseUid, !uid.isEmpty { target.houseUid = uid }
            target.landlord = r.landlord
            target.layout = r.layout
            target.price = r.price
            target.password = r.password
            target.remark = r.remark
            target.statusRaw = r.status
            target.isDeleted = r.trashed
            // 只要服务器权威库返回这套房，徽章就应是“双端”；不能沿用本地旧值。
            target.cloudStatus = .both
            target.deletedAt = r.trashed ? Date() : nil
            if let updated = r.updatedAt {
                target.lastUpdatedAt = Self.isoFormatter.date(from: updated) ?? Date()
            }
            reconcileMedia(target, remote: r, context: context)
            let after = snapshot(target)
            let fieldLines = needsFreshInsert
                ? ["新增 \(r.roomKey)（\(target.layout.isEmpty ? "户型未填" : target.layout) · \(target.price)元 · \(target.landlord.isEmpty ? "房东未填" : target.landlord)）"]
                : diffLines(before: before, after: after)
            if after != before { changed += 1 }
            if needsFreshInsert || !fieldLines.isEmpty {
                onApplied?(r.roomKey, needsFreshInsert, fieldLines)
            }
            // b31：手动同步后，新插入或被服务器改动的房源恢复红框未读提示。
            // 自动检测只挂横幅、不写本地，因此不会产生未读；进入详情页后照旧清除。
            if !r.trashed && (needsFreshInsert || after != before) {
                unreadKeys.append(r.roomKey)
            }
            setServerRevision(r.revision, forKey: r.roomKey)
            // 保存一份服务器快照：下次编辑提交时作为字段级合并的 base
            HouseBaseSnapshotStore.save(r)
            await settleProgress(token: cardToken, key: r.roomKey, applied: true)
        }
        if !unreadKeys.isEmpty {
            UnreadCloudHouseStore.mark(unreadKeys)
        }
        // 全量孤儿清理由 pull 在确认“快照完整且未漂移”后统一做；
        // applyRemote 不再自己 prune，避免绕过 snapshot 完整性保护。
        try context.save()
        if notifyStore {
            NotificationCenter.default.post(name: HouseListView.houseStoreChanged, object: nil)
        }
        return changed
    }

    /// b54：全量对账时清理服务器已硬删的本地孤儿。逐套同步时最后统一跑一次。
    private func pruneLocalOrphans(remoteKeys: Set<String>, context: ModelContext) throws -> Int {
        let allHouses = try context.fetch(FetchDescriptor<House>())
        // b56：服务器返回空清单/明显不完整清单时，绝不能按“孤儿”清空本机。
        // 这是本次“App 房源全没了、媒体还在”的直接原因：一次空全量被当成服务器全删。
        // 只对“曾经同步过”的本地房源做保护；纯本地未上传的房源本来就不该被删。
        let syncedHouses = allHouses.filter { revMap[$0.mediaRoomKey] != nil }
        if !syncedHouses.isEmpty {
            if remoteKeys.isEmpty {
                throw HouseAPIError(message: "服务器返回空房源清单，已保护本机房源，请稍后重试")
            }
            if syncedHouses.count >= 5 && remoteKeys.count * 10 < syncedHouses.count * 7 {
                throw HouseAPIError(message: "服务器清单仅 \(remoteKeys.count)/\(syncedHouses.count) 套，疑似不完整，已停止清理本机")
            }
        }
        var changed = 0
        let pendingKeys = HousePendingRegistry.keys()
        let conflictKeys = HouseConflictStore.keys()
        // 服务器已经不存在这套房（被其他设备双端删除）时，清掉本地“隐藏”墓碑；
        // 否则以后服务器重新收录同房号，会被旧墓碑永久挡住。
        for key in HouseLocalDeletionStore.keys() where !remoteKeys.contains(key) {
            HouseLocalDeletionStore.remove(key)
        }
        for h in allHouses where !remoteKeys.contains(h.mediaRoomKey) {
            let key = h.mediaRoomKey
            // 本机待补传房：服务器已没有它（曾同步过、revMap 有记录）时，标记为
            // “服务器已删除”，由详情页给用户一个“彻底删除本机房源”按钮；
            // 不在自动对账里静默删掉本机改动。纯本地未提交房（revMap 无记录）不标记。
            if pendingKeys.contains(key) {
                if revMap[key] != nil { HouseServerMissingStore.mark(key) }
                continue
            }
            if conflictKeys.contains(key) { continue }
            if revMap[key] != nil {
                context.delete(h)
                removeServerRevision(forKey: key)
                HouseBaseSnapshotStore.remove(key)
                HouseMediaNameMap.removeRoom(key)
                HouseSyncDeltaStore.removeMediaRev(key)
                HouseSyncDeltaStore.clear(key)
                MediaStore.deleteHouseDirectory(roomKey: key)
                changed += 1
            } else if h.cloudStatus != .local {
                h.cloudStatus = .local
                changed += 1
            }
        }
        return changed
    }

    private func reconcileMedia(_ house: House, remote: RemoteHouse, context: ModelContext) {
        // 清单没带 media 字段（旧服务端/裁剪响应）时不能当成“服务器没有媒体”，
        // 否则首次进列表会把本地媒体关系全删掉，缩略图集体消失。
        guard let remoteMedia = remote.media else { return }
        let wantedNames = Set(remoteMedia.map {
            Self.localFileName(objectKey: $0.objectKey, kind: $0.kind,
                               roomKey: house.mediaRoomKey)
        })
        // 本地已登记、但还没传成功的媒体不能因为服务器清单暂时没有就删掉：
        // 它们还在待上传队列里，删了本地记录会让后补传的图片/视频“人间蒸发”。
        let pendingNames = Set(HouseMediaUploadQueue.pendingItems()
            .filter { $0.roomKey == house.mediaRoomKey }
            .map { $0.fileName })
        // 删除本地不再引用的媒体记录；被删记录对应的磁盘文件也要一起清掉，
        // 否则服务器/App 已经只剩 6 个媒体，本机「文件」目录还留着被删的 6 个旧文件。
        var staleNames = Set<String>()
        for old in house.mediaItems where !wantedNames.contains(old.fileName)
            && !pendingNames.contains(old.fileName) {
            staleNames.insert(old.fileName)
            context.delete(old)
        }
        let existing = Set(house.mediaItems.map { $0.fileName })
        for m in remoteMedia {
            let localName = Self.localFileName(objectKey: m.objectKey, kind: m.kind,
                                               roomKey: house.mediaRoomKey)
            guard !existing.contains(localName) else { continue }
            let item = MediaItem(fileName: localName, kind: m.kind)
            item.house = house
            context.insert(item)
        }
        // 服务器已确认这套房、且没有待上传队列时，再清「磁盘存在但任何记录都不引用」的孤儿。
        // 保留当前记录 + 待上传文件，避免误删用户刚拍还没同步的素材。
        // b79：服务器明确返回空 media 时也要能清空磁盘（旧逻辑 !wantedNames.isEmpty
        // 让 1-2131下 这种“服务器已删光、本机还留 13 个文件”永远清不掉）。
        if house.cloudStatus == .both && pendingNames.isEmpty {
            var keep = wantedNames
            keep.formUnion(pendingNames)
            for item in house.mediaItems where !staleNames.contains(item.fileName) {
                keep.insert(item.fileName)
            }
            MediaStore.pruneMediaFiles(roomKey: house.mediaRoomKey, keeping: keep)
        }
    }

    // MARK: - 推送（本地 → 服务器）

    /// 推送单套房的新增/编辑。
    /// - Parameter mediaFileNames: 本次允许写进服务器 media_refs 的本地文件名集合；
    ///   传 nil 表示全部。上传失败的媒体不应写进服务器，否则会在服务器留下 404 幽灵引用。
    @discardableResult
    func pushHouse(_ house: House, mediaFileNames: Set<String>? = nil,
                   changedFields: Set<String>? = nil,
                   oldRoomKey: String? = nil, force: Bool = false) async throws -> RemoteHouse {
        let newRoomKey = house.mediaRoomKey
        // 改名时媒体先传到旧 key。服务器 move 会在同一事务里把整个目录/引用迁到新 key；
        // 这样不会出现“新名已建、旧记录删失败”的僵尸房源。
        // 改号冲突后若用户还没处理，本机 newKey 仍挂着 oldKey 映射，后续保存继续走 move，
        // 不能因为 revMap 为空而按“新建”再建一套。
        let explicitOld = (oldRoomKey?.isEmpty == false ? oldRoomKey! : nil)
        let aliasedOld = HousePendingRenameStore.alias(for: newRoomKey)
        let effectiveOldKey = explicitOld ?? aliasedOld
        let uploadRoomKey = effectiveOldKey ?? newRoomKey
        // 任何入口 pushHouse 都自动排除仍在待上传队列里的媒体：
        // 状态切换、批量导入等路径不会把“本地有、服务器还没有”的文件写进 media_refs。
        let pendingNames = Set(HouseMediaUploadQueue.pendingItems()
            .filter { $0.roomKey == uploadRoomKey }
            .map { $0.fileName })
        let effectiveNames: Set<String>? = {
            if let mediaFileNames { return mediaFileNames.subtracting(pendingNames) }
            guard !pendingNames.isEmpty else { return nil }
            return Set(house.mediaItems.map { $0.fileName }).subtracting(pendingNames)
        }()
        let mediaPayload = mediaArray(house, roomKey: uploadRoomKey, onlyNames: effectiveNames)
        let base = HouseBaseSnapshotStore.load(uploadRoomKey)
        // 代际 UID：新房由 House.init 生成；老库/老快照没有就沿用 base 的 uid。
        // 绝不能在这里给“老库已有服务器 revision、却没 uid”的记录临时编一个 uid：
        // 服务器会把它当成上一代旧页面直接 409。没有 uid 时先不带，用 revision CAS
        // 或同房号合并迁移一次，成功后服务器回写的 uid 再落本地。
        let houseUid = house.houseUid ?? base?.houseUid
        if let houseUid { house.houseUid = houseUid }
        let currentKeys = Set(mediaPayload.compactMap { $0["objectKey"] as? String })
        let removedKeys = (base?.mediaKeys ?? []).filter { !currentKeys.contains($0) }
        let payload = HouseSyncPayload(
            roomKey: newRoomKey, houseUid: houseUid,
            roomNo: house.roomNo, tower: house.tower,
            landlord: house.landlord, layout: house.layout, price: house.price,
            password: house.password, remark: house.remark,
            status: house.statusRaw, media: mediaPayload,
            base: base?.fields, baseMedia: base?.mediaKeys,
            removedMedia: removedKeys,
            changedFields: changedFields.map { Array($0).sorted() },
            force: force, baseRevision: base?.revision ?? revMap[uploadRoomKey])
        let expected = revMap[uploadRoomKey]
        // 新增/本机从未拿到服务器修订号：按“创建”提交，服务器已同房号时直接拒绝，
        // 不能把别人的房源当成本机旧版本覆盖掉。
        let createOnly = (expected == nil)
        let remote: RemoteHouse
        do {
            if uploadRoomKey != newRoomKey {
                remote = try await HouseRemoteClient.shared.moveHouse(
                    oldRoomKey: uploadRoomKey, payload: payload,
                    expectedRevision: expected)
            } else {
                remote = try await HouseRemoteClient.shared.upsert(
                    payload, expectedRevision: expected, createOnly: createOnly,
                    mergeDuplicate: createOnly)
            }
        } catch let error as HouseAPIError where error.fieldConflict {
            if uploadRoomKey != newRoomKey {
                HousePendingRenameStore.set(newKey: newRoomKey, oldKey: uploadRoomKey)
            }
            // 同字段两边都改：服务器拒绝覆盖并返回明细。本机改动保留，但不再自动重试，
            // 避免每轮补传都撞同一冲突；提示用户按明细决定保留哪边。
            let lines = error.fieldConflicts.map { c in
                "\(c.displayLabel)：服务器「\(c.server ?? "")」/ 本机「\(c.client ?? "")」（\(c.whoText)）"
            }.joined(separator: "；")
            BackupLogStore.log(category: "房源", action: "字段冲突", result: "冲突",
                               detail: lines.isEmpty ? error.message : lines,
                               room: newRoomKey, cloud: true)
            // 冲突落盘：在用户选“仍然覆盖”或“放弃本机”之前，自动同步必须跳过这套房；
            // 不能只 clearPending 后让下一次拉取把服务器值静默盖掉本机内容。
            HouseConflictStore.save(roomKey: newRoomKey, houseUid: houseUid,
                                    conflicts: error.fieldConflicts,
                                    changedFields: Array(changedFields ?? []).sorted())
            HousePendingUploader.shared.clearPending(newRoomKey)
            throw error
        } catch let error as HouseAPIError where error.staleHouse {
            // 旧页面（同一房号的上一代）不能再改当前新房源。保留本机旧记录，
            // 标记当前服务器已有另一条，交由详情页刷新/彻底删除本机，绝不误删新房。
            HousePendingUploader.shared.clearPending(newRoomKey)
            HouseServerMissingStore.mark(newRoomKey)
            BackupLogStore.log(category: "房源", action: "代际冲突", result: "冲突",
                               detail: error.message, room: newRoomKey, cloud: true)
            throw error
        } catch let error as HouseAPIError where error.revisionConflict {
            // 冲突后先拉一次服务器当前 revision 更新本地基线；本次仍抛给调用方提示/保留本机改动。
            // 不能用 try? 把「404 = 服务器确实已删」和「网络错误 = 不知道」混成 nil，
            // 否则一次弱网抖动就会被 UI 当成服务器已删，诱导用户彻底删本机房源。
            do {
                if let fresh = try await HouseRemoteClient.shared.getHouse(uploadRoomKey) {
                    setServerRevision(fresh.revision, forKey: uploadRoomKey)
                    HouseBaseSnapshotStore.save(fresh)
                    BackupLogStore.log(category: "房源", action: "同步冲突", result: "冲突",
                                       detail: "服务器已更新到修订 \(fresh.revision)；本机改动保留，下一次提交按字段合并",
                                       room: uploadRoomKey, cloud: true)
                } else {
                    HouseServerMissingStore.mark(uploadRoomKey)
                    BackupLogStore.log(category: "房源", action: "同步冲突", result: "冲突",
                                       detail: "服务器已无此房源（可能被其他设备删除）；本机改动保留，可在详情页彻底删除本机",
                                       room: uploadRoomKey, cloud: true)
                }
            } catch {
                // 网络/鉴权失败：状态未知，不标记服务器删除，交给下一轮补传
                BackupLogStore.log(category: "房源", action: "同步冲突", result: "待重试",
                                   detail: "冲突后无法确认服务器状态（\(error.localizedDescription)），本机改动保留，稍后自动重试",
                                   room: uploadRoomKey, cloud: true)
            }
            throw error
        }
        if uploadRoomKey != newRoomKey {
            // 本地索引整体从旧 key 切到新 key，失败补传/媒体重试不会回到已删目录。
            HouseBaseSnapshotStore.remove(uploadRoomKey)
            HouseServerMissingStore.remove(uploadRoomKey)
            HouseMediaUploadQueue.moveRoom(from: uploadRoomKey, to: newRoomKey)
            HouseMediaNameMap.moveRoom(from: uploadRoomKey, to: newRoomKey)
            HousePendingRegistry.moveRoom(from: uploadRoomKey, to: newRoomKey)
            HouseConflictStore.moveRoom(from: uploadRoomKey, to: newRoomKey)
            HouseLocalDeletionStore.remove(uploadRoomKey)
            UnreadCloudHouseStore.clear(uploadRoomKey)
            removeServerRevision(forKey: uploadRoomKey)
        }
        if uploadRoomKey != newRoomKey {
            HousePendingRenameStore.clear(newKey: newRoomKey)
        }
        setServerRevision(remote.revision, forKey: newRoomKey)
        house.houseUid = remote.houseUid ?? house.houseUid
        HouseBaseSnapshotStore.save(remote)
        HouseConflictStore.remove(newRoomKey)
        HouseServerMissingStore.remove(newRoomKey)
        if remote.mergedDuplicate == true {
            // 真新建撞了同房号：服务器已把两边合并，不能当成“删除后重录”报错。
            let summary = remote.mergeSummary ?? "同房号已存在，服务器保留原字段，媒体已并集"
            BackupLogStore.log(category: "房源", action: "同房号合并", result: "成功",
                               detail: summary, room: newRoomKey, cloud: true)
        }
        return remote
    }

    /// 批量导入专用：新收录房源一次 `:batch` 提交，返回失败房号→错误。
    /// 已有服务器 revision 的房源不走批量（回单条 pushHouse，保留 base 字段合并语义）。
    func pushHousesBatch(_ houses: [House]) async throws -> [String: Error] {
        let fresh = houses.filter { revMap[$0.mediaRoomKey] == nil }
        guard !fresh.isEmpty else { return [:] }
        var payloads: [HouseSyncPayload] = []
        for house in fresh {
            let roomKey = house.mediaRoomKey
            let pendingNames = Set(HouseMediaUploadQueue.pendingItems()
                .filter { $0.roomKey == roomKey }
                .map { $0.fileName })
            let allowed: Set<String>? = pendingNames.isEmpty
                ? nil
                : Set(house.mediaItems.map { $0.fileName }).subtracting(pendingNames)
            let mediaPayload = mediaArray(house, roomKey: roomKey, onlyNames: allowed)
            payloads.append(HouseSyncPayload(
                roomKey: roomKey, houseUid: house.houseUid, roomNo: house.roomNo, tower: house.tower,
                landlord: house.landlord, layout: house.layout, price: house.price,
                password: house.password, remark: house.remark,
                status: house.statusRaw, media: mediaPayload,
                base: nil, baseMedia: nil, removedMedia: nil))
        }
        let outcomes = try await HouseRemoteClient.shared.upsertBatch(
            payloads,
            expectedRevisions: Array(repeating: nil, count: payloads.count),
            createOnly: Array(repeating: true, count: payloads.count),
            mergeDuplicate: true)
        var failures: [String: Error] = [:]
        for outcome in outcomes {
            if let remote = outcome.house {
                if let source = houses.first(where: { $0.mediaRoomKey == outcome.roomKey }) {
                    source.houseUid = remote.houseUid ?? source.houseUid
                }
                setServerRevision(remote.revision, forKey: outcome.roomKey)
                HouseBaseSnapshotStore.save(remote)
                HouseServerMissingStore.remove(outcome.roomKey)
            } else if let error = outcome.error {
                failures[outcome.roomKey] = error
            }
        }
        // 已有 revision 的房源保留单条字段合并；批量导入通常是新房，不常走这里。
        for house in houses where revMap[house.mediaRoomKey] != nil {
            do {
                try await pushHouse(house)
            } catch {
                failures[house.mediaRoomKey] = error
            }
        }
        return failures
    }

    /// 服务器已硬删、本机仍残留待补传时，按“服务器为准”彻底清掉本机房源。
    /// 只动本地，不再请求服务器（避免已删除房源被二次操作）；返回实际清理套数。
    @discardableResult
    func purgeLocalHouses(_ roomKeys: [String], context: ModelContext) -> Int {
        let keys = Set(roomKeys.filter { !$0.isEmpty })
        guard !keys.isEmpty else { return 0 }
        let houses = (try? context.fetch(FetchDescriptor<House>())) ?? []
        var deleted = 0
        for house in houses where keys.contains(house.mediaRoomKey) {
            let key = house.mediaRoomKey
            MediaStore.deleteHouseDirectory(roomKey: key)
            HousePendingUploader.shared.clearPending(key)
            SyncFailStore.clear(key)
            HouseMediaUploadQueue.removeRoom(key)
            HouseLocalDeletionStore.remove(key)
            HouseServerMissingStore.remove(key)
            HouseBaseSnapshotStore.remove(key)
            HouseMediaNameMap.removeRoom(key)
            UnreadCloudHouseStore.clear(key)
            HouseConflictStore.remove(key)
            HousePendingRenameStore.clear(newKey: key)
            // b68 根因：以前漏了 revMap，重录同房号会带旧 revision 按“编辑旧房”提交，
            // 服务器没有这套房就直接 RevisionConflict。彻底删除必须把这代编号清掉。
            removeServerRevision(forKey: key)
            context.delete(house)
            deleted += 1
            BackupLogStore.log(category: "房源", action: "彻底删除本机房源", result: "成功",
                               detail: "服务器已删除，按服务器为准清理本机，不再保留本机改动",
                               room: key, cloud: true)
        }
        if deleted > 0 {
            try? context.save()
            NotificationCenter.default.post(name: HouseListView.houseStoreChanged, object: nil)
        }
        return deleted
    }

    /// b68：删除房源后清掉这一代的所有客户端状态。
    /// 重建同房号必须从全新代际开始：不能带旧 revision、旧 base、旧冲突、旧改名别名、
    /// 旧媒体名映射或旧“服务器已删除”标记，否则会走成编辑旧房或删了又复活。
    func clearGenerationState(roomKey: String) {
        guard !roomKey.isEmpty else { return }
        removeServerRevision(forKey: roomKey)
        HouseBaseSnapshotStore.remove(roomKey)
        HouseConflictStore.remove(roomKey)
        HousePendingRenameStore.clear(newKey: roomKey)
        HouseMediaNameMap.removeRoom(roomKey)
        HouseServerMissingStore.remove(roomKey)
        HouseLocalDeletionStore.remove(roomKey)
        HouseLedgerStore.clearDirty(roomKey)
    }

    /// 硬删：通知服务器物理移除（不进回收站）；本地记录由调用方在成功后 ctx.delete 清除。
    /// force=true 只在用户看过 revision_conflict 提示并确认“仍然删除”后传，服务端仍校验 UID。
    func pushDelete(_ house: House, force: Bool = false) async throws {
        let roomKey = house.mediaRoomKey
        // 改号冲突未处理时服务器还是旧 key；删本机新房号必须删掉真正的服务端记录。
        let remoteKey = HousePendingRenameStore.alias(for: roomKey) ?? roomKey
        let uid = house.houseUid ?? HouseBaseSnapshotStore.load(remoteKey)?.houseUid
        let revision = revMap[remoteKey]
        do {
            try await HouseRemoteClient.shared.delete(remoteKey, houseUid: uid,
                                                      expectedRevision: revision,
                                                      forceDelete: force)
        } catch let error as HouseAPIError where error.staleHouse && !error.revisionConflict {
            // 同房号已经重录成新一代：旧页面删不得，清掉本机待删状态但保留记录。
            HousePendingUploader.shared.clearPending(roomKey)
            HouseServerMissingStore.mark(roomKey)
            throw error
        }
        HousePendingRenameStore.clear(newKey: roomKey)
        HouseConflictStore.remove(roomKey)
        // 服务器硬删成功后，本机这套房的旧代际状态一律作废：
        // 同房号重建必须按全新房源 createOnly 提交，不能带旧 revision/UID/base/mediaNameMap。
        clearGenerationState(roomKey: roomKey)
    }

    func pushRestore(_ house: House) async throws {
        let roomKey = house.mediaRoomKey
        let remote = try await HouseRemoteClient.shared.restore(
            roomKey, houseUid: house.houseUid, expectedRevision: revMap[roomKey])
        house.isDeleted = false
        house.deletedAt = nil
        house.houseUid = remote.houseUid ?? house.houseUid
        setServerRevision(remote.revision, forKey: roomKey)
    }

    private func mediaArray(_ house: House, roomKey: String,
                            onlyNames: Set<String>? = nil) -> [[String: Any]] {
        house.mediaItems.compactMap { item in
            if let onlyNames, !onlyNames.contains(item.fileName) { return nil }
            // 上传时可能被服务器唯一化/转码；优先用映射里的真实 objectKey，
            // 没有映射才按本地名推导。fileName 用服务器落盘名，账本才能和磁盘对上。
            let key = HouseMediaNameMap.objectKey(roomKey: roomKey,
                                                 localFileName: item.fileName)
                ?? Self.objectKey(roomKey: roomKey, fileName: item.fileName,
                                  kind: item.kind)
            let remoteName = (key as NSString).lastPathComponent
            return ["objectKey": key, "fileName": remoteName,
                    "kind": item.kind]
        }
    }

    // MARK: - 全量同步（先推后拉）

    func syncAll(context: ModelContext) async throws {
        busy = true
        defer { busy = false }
        // 本地未提交（无服务器 revision）的房源先推
        let houses = try context.fetch(FetchDescriptor<House>())
        for h in houses where !h.isTrashed && revMap[h.mediaRoomKey] == nil {
            try await pushHouse(h)
        }
        _ = try await pull(context: context)
        await HouseLedgerStore.flushPendingAll()
        statusText = "同步完成 · \(DateFormatter.localizedString(from: Date(), dateStyle: .none, timeStyle: .short))"
    }

    // MARK: - 工具

    private func pureRoomNo(_ roomNo: String, tower: Int) -> String {
        var s = roomNo
        for p in ["1-", "2-", "1－", "2－"] where s.hasPrefix(p) {
            s = String(s.dropFirst(p.count))
        }
        return s
    }

    private func snapshot(_ h: House) -> [String: String] {
        ["roomNo": h.roomNo, "tower": String(h.tower), "landlord": h.landlord,
         "layout": h.layout, "price": String(h.price), "password": h.password,
         "remark": h.remark, "status": h.statusRaw, "deleted": String(h.isTrashed),
         "media": h.mediaItems.map { $0.fileName }.sorted().joined(separator: "|")]
    }

    /// b55：把一套房的字段前后快照转成用户能看懂的具体改动，供任务中心和本机日志展示。
    private func diffLines(before: [String: String], after: [String: String]) -> [String] {
        func text(_ raw: String?) -> String {
            let s = (raw ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            return s.isEmpty ? "（空）" : s
        }
        func statusText(_ raw: String?) -> String {
            HouseStatus(rawValue: raw ?? "")?.label ?? text(raw)
        }
        var lines: [String] = []
        if before["roomNo"] != after["roomNo"] {
            lines.append("房号 \(text(before["roomNo"]))→\(text(after["roomNo"]))")
        }
        if before["tower"] != after["tower"] {
            lines.append("座号 \(text(before["tower"]))座→\(text(after["tower"]))座")
        }
        if before["landlord"] != after["landlord"] {
            lines.append("房东 \(text(before["landlord"]))→\(text(after["landlord"]))")
        }
        if before["layout"] != after["layout"] {
            lines.append("户型 \(text(before["layout"]))→\(text(after["layout"]))")
        }
        if before["price"] != after["price"] {
            lines.append("租金 \(text(before["price"]))→\(text(after["price"]))")
        }
        if before["password"] != after["password"] {
            lines.append("密码 \(text(before["password"]))→\(text(after["password"]))")
        }
        if before["remark"] != after["remark"] {
            lines.append("备注 \(text(before["remark"]))→\(text(after["remark"]))")
        }
        if before["status"] != after["status"] {
            lines.append("状态 \(statusText(before["status"]))→\(statusText(after["status"]))")
        }
        if before["deleted"] != after["deleted"] {
            lines.append(after["deleted"] == "true" ? "移入回收站" : "从回收站恢复")
        }
        if before["media"] != after["media"] {
            let old = Set((before["media"] ?? "").split(separator: "|").map(String.init))
            let new = Set((after["media"] ?? "").split(separator: "|").map(String.init))
            if old.isEmpty && !new.isEmpty {
                lines.append("新增实拍媒体 \(new.count) 个")
            } else if !old.isEmpty && new.isEmpty {
                lines.append("删除全部实拍媒体（\(old.count) 个）")
            } else {
                lines.append("实拍媒体 \(old.count) 个→\(new.count) 个")
            }
        }
        return lines
    }
}

/// “仅删本地”墓碑：记录用户明确从本机删除、但服务器仍保留的房源。
/// 作用：自动同步/手动同步不再把它们静默带回；只有用户在总刷新确认框里点“恢复”才清除。
enum HouseLocalDeletionStore {
    private static let legacyKey = "house.localDeletion.roomKeys.v1"
    /// 同一台手机可能切换账号；墓碑必须按账号隔离，否则 A 账号仅删本地的房
    /// 会让 B 账号登录后也看不到这套房。
    private static var key: String {
        legacyKey + "." + CloudUser.safeName
    }

    static func keys() -> Set<String> {
        migrateLegacyIfNeeded()
        return Set(UserDefaults.standard.stringArray(forKey: key) ?? [])
    }

    private static func migrateLegacyIfNeeded() {
        let defaults = UserDefaults.standard
        guard defaults.object(forKey: key) == nil,
              let legacy = defaults.stringArray(forKey: legacyKey),
              !legacy.isEmpty else { return }
        defaults.set(legacy, forKey: key)
        defaults.removeObject(forKey: legacyKey)
    }

    static func count() -> Int { keys().count }

    static func contains(_ roomKey: String) -> Bool {
        keys().contains(roomKey)
    }

    static func mark(_ roomKey: String) {
        guard !roomKey.isEmpty else { return }
        var set = keys()
        set.insert(roomKey)
        UserDefaults.standard.set(Array(set), forKey: key)
    }

    static func remove(_ roomKey: String) {
        var set = keys()
        set.remove(roomKey)
        UserDefaults.standard.set(Array(set), forKey: key)
    }

    static func clearAll() {
        UserDefaults.standard.removeObject(forKey: key)
    }
}

/// 改房号遇到同字段冲突：本机已是新房号、服务器仍是旧房号。
/// 记录 newKey -> oldKey，避免下一次全量拉取把旧房号当成“服务器新增”再建一条，
/// 也保证用户再次保存时仍按 move 语义提交，而不是 create 出第二套。
enum HousePendingRenameStore {
    private static var key: String {
        "house.pendingRename.v1." + CloudUser.safeName
    }

    static func all() -> [String: String] {
        (UserDefaults.standard.dictionary(forKey: key) as? [String: String]) ?? [:]
    }

    static func alias(for newKey: String) -> String? {
        let old = all()[newKey] ?? ""
        return old.isEmpty ? nil : old
    }

    static func set(newKey: String, oldKey: String) {
        guard !newKey.isEmpty, !oldKey.isEmpty, newKey != oldKey else { return }
        var map = all()
        map[newKey] = oldKey
        UserDefaults.standard.set(map, forKey: key)
    }

    static func clear(newKey: String) {
        var map = all()
        guard map.removeValue(forKey: newKey) != nil else { return }
        UserDefaults.standard.set(map, forKey: key)
    }
}

/// 服务器上已经不存在（被其他设备硬删）的房源标记。
/// 仅用于 UI 给出「彻底删除本机房源」入口；不自动静默删除本地待补传改动。
enum HouseServerMissingStore {
    static let didChange = Notification.Name("houseServerMissingChanged")
    private static let baseKey = "house.serverMissing.roomKeys.v1"
    private static var key: String { baseKey + "." + CloudUser.safeName }

    static func keys() -> Set<String> {
        Set(UserDefaults.standard.stringArray(forKey: key) ?? [])
    }

    static func contains(_ roomKey: String) -> Bool {
        keys().contains(roomKey)
    }

    static func mark(_ roomKey: String) {
        guard !roomKey.isEmpty else { return }
        var set = keys()
        guard set.insert(roomKey).inserted else { return }
        UserDefaults.standard.set(Array(set), forKey: key)
        NotificationCenter.default.post(name: didChange, object: nil)
    }

    static func remove(_ roomKey: String) {
        var set = keys()
        guard set.remove(roomKey) != nil else { return }
        UserDefaults.standard.set(Array(set), forKey: key)
        NotificationCenter.default.post(name: didChange, object: nil)
    }
}

// MARK: - b41 自动同步（多设备实时）
/// b42：SSE 推送到达立即增量对账；同时保留每 60 秒轮询兜底。
/// 服务器已支持 since + 304，正常无变化时只回一个 304，不再每次下载全量清单。
@MainActor
final class HouseAutoSyncCoordinator: ObservableObject {
    static let shared = HouseAutoSyncCoordinator()
    private var timer: Timer?
    private var running = false
    private var pendingSSE = false
    /// v1.2：自动同步进行中给列表页的实时进度。只有真正有房要同步时 total 才会 >0，
    /// 每 60 秒空轮询不会弹横幅。
    @Published private(set) var isSyncing = false
    @Published private(set) var currentRoom = ""
    @Published private(set) var syncedDone = 0
    @Published private(set) var syncedTotal = 0
    var progressPercent: Int {
        guard syncedTotal > 0 else { return 0 }
        return min(100, max(0, Int(Double(syncedDone) / Double(syncedTotal) * 100)))
    }
    private var eventDebounce: Task<Void, Never>?
    /// 温和补传：一轮最多 3 套；失败退避 1/2/5/15 分钟，成功即复位。
    private var autoUploadBackoff: TimeInterval = 0
    private var lastAutoUploadAt: Date = .distantPast

    private init() {}

    func start() {
        HouseEventStream.shared.start()
        guard timer == nil else { return }
        let t = Timer(timeInterval: 60, repeats: true) { [weak self] _ in
            Task { @MainActor in self?.syncNowIfPossible() }
        }
        RunLoop.main.add(t, forMode: .common)
        timer = t
    }

    func stop() {
        timer?.invalidate()
        timer = nil
        HouseEventStream.shared.stop()
    }

    /// SSE 收到服务器修订号变化时调用；300ms 防抖合并短时间内的连续写入，
    /// 再进入 syncDelta。正在同步则记一笔，结束后补跑一次。
    func syncFromServerEvent() {
        eventDebounce?.cancel()
        eventDebounce = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .milliseconds(300))
            guard !Task.isCancelled else { return }
            self?.syncNowIfPossible()
        }
    }

    func syncNowIfPossible() {
        guard !running else { pendingSSE = true; return }
        guard HouseServerMode.ready else { return }
        guard !SyncTaskCenter.shared.hasPausedAutoSync() else { return }
        guard !HouseSyncEngine.shared.busy else { pendingSSE = true; return }
        running = true
        isSyncing = true
        currentRoom = ""
        syncedDone = 0
        syncedTotal = 0
        Task { @MainActor in
            defer {
                self.running = false
                self.isSyncing = false
                if self.pendingSSE {
                    self.pendingSSE = false
                    // 给上一轮落库留一点时间，再补一次增量
                    Task { @MainActor in
                        try? await Task.sleep(for: .milliseconds(300))
                        self.syncNowIfPossible()
                    }
                }
            }
            do {
                let result = try await HouseRepository.shared.autoPull { [weak self] done, total, roomKey in
                    guard let self else { return }
                    self.syncedDone = done
                    self.syncedTotal = total
                    self.currentRoom = roomKey
                }
                // 失败/暂停才让列表页挂黄色横幅；成功由 autoPull 自己发绿色横幅。
                if result.paused {
                    NotificationCenter.default.post(
                        name: .houseAutoSyncInterrupted, object: nil,
                        userInfo: ["reason": "自动同步已暂停，请点左上角刷新继续"])
                } else if result.conflictCount > 0 {
                    NotificationCenter.default.post(
                        name: .houseAutoSyncInterrupted, object: nil,
                        userInfo: ["reason": "有 \(result.conflictCount) 套房字段冲突，请手动处理"])
                } else if result.mediaFailed > 0 || result.detailFailed > 0 {
                    NotificationCenter.default.post(
                        name: .houseAutoSyncInterrupted, object: nil,
                        userInfo: ["reason": "有 \(max(result.mediaFailed, result.detailFailed)) 套房没同步完，请点刷新重试"])
                }
            } catch {
                // 自动同步失败就挂黄色提示，哪怕本轮还没拿到房号也要让用户知道没同步成功；
                // 空轮询成功时不会走这里，不会每 60 秒打扰。
                NotificationCenter.default.post(
                    name: .houseAutoSyncInterrupted, object: nil,
                    userInfo: ["reason": "自动同步失败：\(error.localizedDescription)"])
            }
            // 下行同步已结束：先收起黄色进度条，再慢慢补传本机待上传；
            // 否则成功绿条出现后，黄色“正在自动同步 100%”还会挂到补传结束。
            self.isSyncing = false
            self.currentRoom = ""
            await self.autoFlushPendingIfNeeded()
        }
    }

    /// 回网/回前台的温和补传：不跟下行抢带宽，一次最多 3 套。
    /// 只在自动轮询/回前台触发；失败静默，指数退避 1/2/5/15 分钟。
    private func autoFlushPendingIfNeeded() async {
        let hasPending = HousePendingUploader.shared.hasPending
            || !HouseMediaUploadQueue.pendingItems().isEmpty
        guard hasPending else {
            autoUploadBackoff = 0
            return
        }
        guard Date().timeIntervalSince(lastAutoUploadAt) >= autoUploadBackoff else { return }
        lastAutoUploadAt = Date()
        let done = await HouseRepository.shared.flushPending(maxHouses: 3)
        if done > 0 {
            autoUploadBackoff = 0
        } else {
            let next = autoUploadBackoff == 0 ? 60
                : min(900, autoUploadBackoff * 2)
            autoUploadBackoff = next
        }
    }
}

// MARK: - b42 房源变更 SSE 长连接

/// 前台保持一条 `/api/house/events` 长连接：
/// - 服务端收到房源写入后把全库版本号推进，SSE 立即下发 `houses`；
/// - 客户端收到后交给 HouseAutoSyncCoordinator 做增量对账；
/// - 服务端每 60 秒发 `: ping` 心跳，断线自动退避重连；
/// - HouseAutoSyncCoordinator 的 60 秒轮询继续保留，作为 SSE 被系统挂起/断网时的兜底。
@MainActor
final class HouseEventStream {
    static let shared = HouseEventStream()
    private var task: Task<Void, Never>?
    private var connected = false

    private init() {}

    func start() {
        guard task == nil, HouseServerMode.ready else { return }
        task = Task { [weak self] in await self?.run() }
    }

    func stop() {
        task?.cancel()
        task = nil
        connected = false
    }

    private func run() async {
        var backoff: UInt64 = 2
        while !Task.isCancelled {
            guard HouseServerMode.ready else {
                try? await Task.sleep(for: .seconds(5))
                continue
            }
            let since = HouseSyncEngine.shared.currentTopRevision
            guard let req = HouseRemoteClient.shared.makeEventStreamRequest(since: since) else {
                try? await Task.sleep(for: .seconds(5))
                continue
            }
            do {
                let (bytes, response) = try await URLSession.shared.bytes(for: req)
                guard let http = response as? HTTPURLResponse else {
                    throw HouseAPIError(message: "SSE 无响应")
                }
                guard http.statusCode == 200 else {
                    // 401/403 不重试太快，避免后台被刷；等 30 秒再试。
                    try? await Task.sleep(for: .seconds(Int64(max(30, backoff))))
                    backoff = min(60, backoff * 2)
                    continue
                }
                connected = true
                backoff = 2
                var eventName = ""
                var data = ""
                for try await line in bytes.lines {
                    if Task.isCancelled { break }
                    if line.hasPrefix(":") { continue }          // 心跳注释行
                    if line.hasPrefix("event:") {
                        eventName = String(line.dropFirst(6)).trimmingCharacters(in: .whitespaces)
                    } else if line.hasPrefix("data:") {
                        let value = String(line.dropFirst(5)).trimmingCharacters(in: .whitespaces)
                        data += (data.isEmpty ? "" : "\n") + value
                    } else if line.isEmpty {
                        handle(event: eventName, data: data)
                        eventName = ""
                        data = ""
                    }
                }
            } catch is CancellationError {
                break
            } catch {
                // 断网/切后台/服务器重启：退避后重连；轮询兜底仍会继续拉。
            }
            connected = false
            if Task.isCancelled { break }
            try? await Task.sleep(for: .seconds(Int64(backoff)))
            backoff = min(60, backoff * 2)
        }
    }

    private func handle(event: String, data: String) {
        guard event == "houses" || event == "hello" else { return }
        guard let obj = try? JSONSerialization.jsonObject(with: Data(data.utf8)) as? [String: Any],
              let top = obj["topRevision"] as? Int else { return }
        guard top > HouseSyncEngine.shared.currentTopRevision else { return }
        HouseAutoSyncCoordinator.shared.syncFromServerEvent()
    }
}
