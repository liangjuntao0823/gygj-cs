//
//  HouseRepository.swift
//  公寓管家 · 房源板块统一仓库层（b29）
//
//  视图只通过本仓库读写房源数据与服务器；HouseSyncEngine / HouseRemoteClient 退到仓库内部，
//  不再被各个 View 直接调用。这样“保存到本机、推服务器、挂补传、写日志”只有一套口径。
//

import Foundation
import SwiftData

/// b55：自动同步成功横幅。房源页收到通知后挂横幅，点一下进任务中心看具体新增/更新了哪套房。
extension Notification.Name {
    static let houseAutoSyncSucceeded = Notification.Name("houseAutoSyncSucceeded")
}

enum HouseAutoSyncNotice {
    static let bannerTaskKey = "house.autoSync.bannerTaskID"
    static let bannerDetailKey = "house.autoSync.bannerDetail"
}

@MainActor
final class HouseRepository {
    static let shared = HouseRepository()
    private init() {}

    /// HouseStore 容器的主 context，由 App 启动时注入。
    private var context: ModelContext?

    func configure(context: ModelContext) {
        self.context = context
    }

    private func requireContext() -> ModelContext? { context }

    // MARK: - 本地读

    func fetchAll(includeTrashed: Bool = false) throws -> [House] {
        guard let context = requireContext() else { return [] }
        let all = try context.fetch(FetchDescriptor<House>())
        return includeTrashed ? all : all.filter { !$0.isTrashed }
    }

    /// 列表用：创建时间倒序（替代 @Query 的 sort）
    func fetchAllSorted() -> [House] {
        (try? fetchAll())?.sorted { $0.createdAt > $1.createdAt } ?? []
    }

    func processPendingChanges() {
        context?.processPendingChanges()
    }

    func fetch(roomKey: String) -> House? {
        try? fetchAll(includeTrashed: true).first { $0.mediaRoomKey == roomKey }
    }

    // MARK: - 本地写（视图落库统一入口）

    func insert<T: PersistentModel>(_ model: T) {
        context?.insert(model)
    }

    func delete<T: PersistentModel>(_ model: T) {
        context?.delete(model)
    }

    func save() throws {
        try context?.save()
    }

    // MARK: - 待补传登记

    func markPending(_ roomKey: String, action: String = "", detail: String = "",
                     changedFields: Set<String>? = nil) {
        HousePendingUploader.shared.markPending(roomKey, action: action, detail: detail,
                                                changedFields: changedFields)
    }

    func clearPending(_ roomKey: String) {
        HousePendingUploader.shared.clearPending(roomKey)
    }

    /// 字段冲突里用户选“放弃本机”：先清冲突锁，再按服务器当前值整房回写本机。
    /// 返回 false 表示服务器已经没这套房（404），由调用方提示。
    @discardableResult
    func abandonLocalConflict(roomKey: String) async throws -> Bool {
        guard let context = requireContext() else { return false }
        HouseConflictStore.remove(roomKey)
        HousePendingUploader.shared.clearPending(roomKey)
        // 放弃本机后，这次没保存成功的新媒体也不该继续往服务器补传。
        HouseMediaUploadQueue.removeRoom(roomKey)
        guard let remote = try await HouseRemoteClient.shared.getHouse(roomKey) else {
            HouseServerMissingStore.mark(roomKey)
            return false
        }
        _ = try await HouseSyncEngine.shared.applyRemoteSingle(remote, context: context)
        try? context.save()
        return true
    }

    func pendingChange(for roomKey: String) -> HousePendingChange? {
        HousePendingRegistry.change(for: roomKey)
    }

    func completePending(_ roomKey: String, remoteKey: String? = nil, note: String = "") {
        HousePendingUploader.shared.completePending(roomKey, remoteKey: remoteKey, note: note)
    }

    func pendingKeys() -> [String] { HousePendingUploader.shared.pendingKeys }
    func hasPending() -> Bool { HousePendingUploader.shared.hasPending }

    /// 启动时修正旧版本遗留的“已上传却显示本地”徽章。
    func repairStaleLocalBadges() {
        guard let context else { return }
        HouseSyncEngine.shared.repairStaleLocalBadges(context: context)
    }

    // MARK: - 服务器同步（视图不直接碰引擎/客户端）

    func push(_ house: House, mediaFileNames: Set<String>? = nil,
              changedFields: Set<String>? = nil,
              oldRoomKey: String? = nil, force: Bool = false) async throws -> RemoteHouse {
        let remote = try await HouseSyncEngine.shared.pushHouse(
            house, mediaFileNames: mediaFileNames,
            changedFields: changedFields,
            oldRoomKey: oldRoomKey, force: force)
        // 推送成功即代表服务器已有这条房源，徽章必须立刻变“双端”。
        // 不能等下一轮拉取：pushHouse 已把 revMap 写到服务器新修订号，autoPull 的
        // preview 会因“修订号相同且字段一致”提前判定无变化，永远不会回来补这个状态。
        house.cloudStatus = .both
        try? context?.save()
        return remote
    }

    func pushHousesBatch(_ houses: [House]) async throws -> [String: Error] {
        let failures = try await HouseSyncEngine.shared.pushHousesBatch(houses)
        for house in houses where failures[house.mediaRoomKey] == nil {
            house.cloudStatus = .both
        }
        if !houses.isEmpty { try? context?.save() }
        return failures
    }

    func pull(reportMediaTask: Bool = false, deep: Bool = false,
              forceFull: Bool = false, seedKeys: Set<String> = [],
              taskID: UUID? = nil, resumeKeys: Set<String> = [],
              onHouseProgress: ((_ done: Int, _ total: Int, _ roomKey: String) -> Void)? = nil) async throws -> HousePullResult {
        guard let context = requireContext() else {
            return HousePullResult(changed: 0, mediaTotal: 0, mediaDownloaded: 0,
                                   mediaFailed: 0, mediaTaskID: nil)
        }
        return try await HouseSyncEngine.shared.pull(context: context, reportMediaTask: reportMediaTask,
                                                     deep: deep, forceFull: forceFull,
                                                     seedKeys: seedKeys,
                                                     taskID: taskID,
                                                     resumeKeys: resumeKeys,
                                                     onHouseProgress: onHouseProgress)
    }

    /// 单房刷新：只取这一套的服务器权威记录，返回给详情页做新旧值对比；
    /// 用户确认后再调用 applySingleRemote 落本机。
    func fetchRemoteSingle(roomKey: String) async throws -> RemoteHouse? {
        try await HouseRemoteClient.shared.getHouse(roomKey)
    }

    func applySingleRemote(_ remote: RemoteHouse) async throws -> Int {
        guard let context = requireContext() else { return 0 }
        return try await HouseSyncEngine.shared.applyRemoteSingle(remote, context: context)
    }

    func preview() async throws -> HouseChangePreview {
        guard let context = requireContext() else {
            return HouseChangePreview(newKeys: [], updatedKeys: [], deletedKeys: [], hiddenCount: 0)
        }
        return try await HouseSyncEngine.shared.preview(context: context)
    }

    func pushDelete(_ house: House) async throws {
        try await HouseSyncEngine.shared.pushDelete(house)
    }

    func purgeLocal(_ roomKeys: [String]) -> Int {
        guard let context = requireContext() else { return 0 }
        return HouseSyncEngine.shared.purgeLocalHouses(roomKeys, context: context)
    }

    func hiddenCloudCount() -> Int { HouseSyncEngine.shared.hiddenCloudCount }

    func flushPending() async -> Int {
        guard let context = requireContext() else { return 0 }
        return await HousePendingUploader.shared.flush(context: context)
    }

    // MARK: - 服务器基础操作

    func testConnection() async -> HouseConnectionCheck {
        await HouseRemoteClient.shared.testConnection()
    }

    func fetchStorageStats() async throws -> RemoteStorageStats {
        try await HouseRemoteClient.shared.fetchStorageStats()
    }

    func getHouse(_ roomKey: String) async throws -> RemoteHouse? {
        try await HouseRemoteClient.shared.getHouse(roomKey)
    }

    /// b42：AI/脚本改完房源后的上行也统一挂任务中心。
    func pushTask(_ house: House) async throws -> RemoteHouse {
        let roomKey = house.mediaRoomKey
        let subject = "\(roomKey) · \(house.layout) · \(house.price)元 · \(house.landlord)"
        let taskID = SyncTaskCenter.shared.begin(kind: .pushUp, title: "保存房源到服务器",
                                                 roomKeys: [roomKey], total: 1,
                                                 note: "准备上传",
                                                 subject: subject, detail: "AI/脚本改完房源后提交",
                                                 source: "AI 或脚本")
        do {
            let remote = try await push(house)
            SyncTaskCenter.shared.finish(id: taskID, success: true,
                                         note: "已保存到服务器",
                                         result: "服务器修订号 \(remote.revision)")
            return remote
        } catch {
            SyncTaskCenter.shared.finish(id: taskID, success: false,
                                         failure: "\(roomKey) 没传上：\(error.localizedDescription)")
            throw error
        }
    }

    /// b42：自动增量对账。先查变化，只有真变化才拉取；
    /// b56：60 秒自动检查不再写任务中心「最近完成」，只有手动点同步才建任务记录。
    /// b55：传入 resumeTaskID 表示用户点了「继续」，只用于兼容旧版暂停的自动任务。
    func autoPull(resumeTaskID: UUID? = nil) async throws -> HousePullResult {
        var taskID: UUID?
        var previewData: HouseChangePreview?
        var resumeKeys: Set<String> = []
        // 预览发现“服务器有、本机没有”的房号时，只单套取这几套，不再全量重拉。
        // 旧逻辑为防 since 越过新房 revision 走了 forceFull，导致每新增一套都把所有房源和媒体重跑一遍。
        var seedKeys: Set<String> = []
        if let resumeTaskID {
            guard let task = SyncTaskCenter.shared.task(id: resumeTaskID) else {
                return HousePullResult(changed: 0, mediaTotal: 0, mediaDownloaded: 0,
                                       mediaFailed: 0, mediaTaskID: nil)
            }
            taskID = resumeTaskID
            previewData = nil
            resumeKeys = Set(task.checkpoint?.completedKeys ?? [])
            SyncTaskCenter.shared.advance(id: resumeTaskID, done: resumeKeys.count,
                                          total: max(task.total, resumeKeys.count),
                                          note: "继续同步，跳过已完成的 \(resumeKeys.count) 套")
        } else {
            // 有暂停中的同步任务时，60 秒轮询不得绕开用户直接开跑。
            if SyncTaskCenter.shared.hasPausedAutoSync() {
                return HousePullResult(changed: 0, mediaTotal: 0, mediaDownloaded: 0,
                                       mediaFailed: 0, mediaTaskID: nil)
            }
            let p = try await preview()
            guard !p.isEmpty else {
                return HousePullResult(changed: 0, mediaTotal: 0, mediaDownloaded: 0,
                                       mediaFailed: 0, mediaTaskID: nil)
            }
            previewData = p
            // 自动对账走增量：新增房号只按 key 单套补拉（pull 内部 getHouse + 只补这套的媒体），
            // 普通字段/媒体修改交给 since 拉取。只有首次安装/本机无房/未建立游标时才全量。
            seedKeys = Set(p.newKeys)
            // 关键：这里不 begin 任务，自动检查只做静默拉取 + 横幅 + 本机日志。
        }
        do {
            let result = try await pull(forceFull: false, seedKeys: seedKeys,
                                        taskID: taskID, resumeKeys: resumeKeys) { done, total, roomKey in
                guard let taskID else { return }
                SyncTaskCenter.shared.advance(id: taskID, done: done, total: total,
                                              note: self.resultPausedLabel(done: done, total: total, roomKey: roomKey),
                                              detail: "已同步 \(done)/\(total) 套（账本+媒体）")
            }
            if result.paused, let taskID {
                SyncTaskCenter.shared.markPaused(id: taskID,
                                                  completedKeys: result.completedKeys,
                                                  done: result.done, total: result.total)
                return result
            }
            let detailText = autoSyncDetailText(result)
            let summary = previewData?.resultText
                ?? (result.changed > 0 ? "已同步 \(result.changed) 套房源" : "已核对服务器")
            // 只有旧版暂停任务续跑才结算任务；普通自动同步不碰任务中心。
            if let taskID {
                if result.conflictCount > 0 {
                    SyncTaskCenter.shared.finish(
                        id: taskID, success: false,
                        failure: "有 \(result.conflictCount) 套房源字段冲突，自动同步已暂停；请到房源编辑页选择“覆盖服务器”或“放弃本机”",
                        note: "冲突未处理，本机内容没有被覆盖",
                        detail: detailText)
                } else if result.mediaFailed > 0 {
                    SyncTaskCenter.shared.finish(
                        id: taskID, success: false,
                        failure: "有 \(result.mediaFailed) 个媒体没下载成功，任务未完成，点重试",
                        note: "房源元数据已同步，媒体还差 \(result.mediaFailed) 个",
                        detail: detailText)
                } else {
                    SyncTaskCenter.shared.finish(id: taskID, success: true,
                                                 note: summary,
                                                 result: result.changed > 0
                                                    ? "已拉取 \(result.changed) 套；媒体 \(result.mediaDownloaded)/\(result.mediaTotal)"
                                                    : "服务器无变化",
                                                 detail: detailText)
                }
            }
            // b55/b56：自动同步只有确实拉到变化且整套成功才写本机日志；
            // b68：无变化的自动核对不再产生日志。
            if result.mediaFailed == 0 && result.conflictCount == 0
                && (result.changed > 0 || result.mediaDownloaded > 0) {
                BackupLogStore.log(category: "房源", action: "自动同步服务器房源",
                                   result: "成功",
                                   detail: summary + (detailText.isEmpty ? "" : "；\(detailText)"),
                                   cloud: false)
                if result.changed > 0 || !result.details.isEmpty {
                    UserDefaults.standard.set(taskID?.uuidString ?? "",
                                              forKey: HouseAutoSyncNotice.bannerTaskKey)
                    UserDefaults.standard.set(detailText, forKey: HouseAutoSyncNotice.bannerDetailKey)
                    var info: [String: Any] = ["detail": detailText]
                    if let taskID { info["taskID"] = taskID }
                    NotificationCenter.default.post(name: .houseAutoSyncSucceeded,
                                                    object: nil,
                                                    userInfo: info)
                }
            }
            return result
        } catch {
            if let taskID {
                SyncTaskCenter.shared.finish(id: taskID, success: false,
                                             failure: "自动同步失败：\(error.localizedDescription)")
            }
            throw error
        }
    }

    /// 进度文案里带一点人话；不要把“已完成 235 套”写成干巴巴的百分比。
    private func resultPausedLabel(done: Int, total: Int, roomKey: String) -> String {
        "正在同步 \(roomKey)（\(done)/\(total)）"
    }

    /// 任务中心和本机日志共用：把逐套字段差异压成可读的多行文本，最多列 40 条，避免任务卡无限长。
    private func autoSyncDetailText(_ result: HousePullResult) -> String {
        guard !result.details.isEmpty else { return "" }
        let head = result.details.prefix(40).joined(separator: "\n")
        let more = result.details.count > 40 ? "\n…另有 \(result.details.count - 40) 条变化" : ""
        return head + more
    }

    /// b42：删云端也统一走任务中心；失败留在任务中心可重试。
    func deleteRemoteTask(_ roomKey: String, title: String = "删云端房源") async throws {
        let taskID = SyncTaskCenter.shared.begin(kind: .cloudDelete, title: title,
                                                 roomKeys: [roomKey], total: 1,
                                                 note: "准备删除服务器房源",
                                                 subject: roomKey, detail: "硬删除服务器房源及其媒体",
                                                 source: "用户删除")
        do {
            try await HouseRemoteClient.shared.delete(roomKey)
            SyncTaskCenter.shared.finish(id: taskID, success: true, note: "服务器已删除",
                                         result: "房源和媒体已从服务器移除")
        } catch {
            SyncTaskCenter.shared.finish(id: taskID, success: false,
                                         failure: "\(roomKey) 没从服务器删掉：\(error.localizedDescription)")
            throw error
        }
    }

    /// b42：账本读取也统一走任务中心；失败留在任务中心可重试。
    func ledgerTask(roomKey: String) async throws -> [RemoteLedgerEvent] {
        let taskID = SyncTaskCenter.shared.begin(kind: .ledgerPull, title: "读取服务器账本",
                                                 roomKeys: [roomKey], total: 1,
                                                 note: "准备读取账本",
                                                 subject: roomKey, detail: "拉取这套房的收租/续租/退租流水",
                                                 source: "账本详情")
        do {
            let events = try await HouseRemoteClient.shared.ledger(roomKey)
            SyncTaskCenter.shared.finish(id: taskID, success: true,
                                         note: "已读取 \(events.count) 条账本",
                                         result: "读到 \(events.count) 条流水")
            return events
        } catch {
            SyncTaskCenter.shared.finish(id: taskID, success: false,
                                         failure: "账本读取失败：\(error.localizedDescription)")
            throw error
        }
    }

    /// b42：详情页媒体回补统一挂任务中心；失败留在任务中心可重试。
    func downloadMissingMediaTask(roomKey: String,
                                  records: [(fileName: String, kind: String)]) async -> MediaDownloadResult {
        let taskID = SyncTaskCenter.shared.begin(kind: .mediaDownload, title: "下载服务器房源媒体",
                                                 roomKeys: [roomKey], total: max(1, records.count),
                                                 note: "准备下载",
                                                 subject: roomKey,
                                                 detail: "补回 \(records.count) 个服务器媒体文件",
                                                 source: "房源详情回补")
        let result = await HouseRemoteClient.shared.downloadMissingMedia(
            roomKey: roomKey, records: records,
            shouldPause: { SyncTaskCenter.shared.isPauseRequested(taskID) },
            onProgress: { done, total, name in
                SyncTaskCenter.shared.advance(id: taskID, done: done, total: total,
                                              note: "下载 \(name)")
            })
        if result.paused {
            SyncTaskCenter.shared.markPaused(id: taskID, completedKeys: [],
                                              done: result.files.count,
                                              total: max(1, records.count))
            return result
        }
        if result.failedFiles.isEmpty {
            SyncTaskCenter.shared.finish(id: taskID, success: true,
                                         note: result.files.isEmpty ? "本地已齐全" : "已下载 \(result.files.count) 个媒体",
                                         result: result.files.isEmpty
                                            ? "本地媒体已齐全" : "已下载 \(result.files.count)/\(records.count) 个")
        } else {
            SyncTaskCenter.shared.finish(id: taskID, success: false,
                                         failure: "还有 \(result.failedFiles.count) 个媒体没下载，点重试")
        }
        return result
    }

    func deleteRemote(_ roomKey: String) async throws {
        try await HouseRemoteClient.shared.delete(roomKey)
    }

    func restoreRemote(_ roomKey: String) async throws -> RemoteHouse {
        try await HouseRemoteClient.shared.restore(roomKey)
    }

    func downloadMissingMedia(roomKey: String, records: [(fileName: String, kind: String)],
                              shouldPause: (() -> Bool)? = nil,
                              onProgress: ((Int, Int, String) -> Void)? = nil) async -> MediaDownloadResult {
        await HouseRemoteClient.shared.downloadMissingMedia(roomKey: roomKey, records: records,
                                                            shouldPause: shouldPause,
                                                            onProgress: onProgress)
    }

    func uploadMedia(roomKey: String, fileName: String, kind: String,
                     data: Data, houseUid: String? = nil,
                     onTranscodeProgress: ((Double) -> Void)? = nil,
                     onUploadProgress: ((Int64, Int64, Double) -> Void)? = nil) async throws -> (objectKey: String, fileName: String) {
        try await HouseRemoteClient.shared.uploadMedia(roomKey: roomKey, fileName: fileName,
                                                       kind: kind, data: data, houseUid: houseUid,
                                                       onTranscodeProgress: onTranscodeProgress,
                                                       onUploadProgress: onUploadProgress)
    }

    func uploadMedia(roomKey: String, fileName: String, kind: String,
                     fileURL: URL, houseUid: String? = nil,
                     onTranscodeProgress: ((Double) -> Void)? = nil,
                     onUploadProgress: ((Int64, Int64, Double) -> Void)? = nil) async throws -> (objectKey: String, fileName: String) {
        try await HouseRemoteClient.shared.uploadMedia(fileURL: fileURL, roomKey: roomKey,
                                                       fileName: fileName, kind: kind,
                                                       houseUid: houseUid,
                                                       onTranscodeProgress: onTranscodeProgress,
                                                       onUploadProgress: onUploadProgress)
    }

    @discardableResult
    func deleteMedia(roomKey: String, fileName: String,
                     houseUid: String? = nil, expectedRevision: Int? = nil) async throws -> Int? {
        try await HouseRemoteClient.shared.deleteMedia(roomKey: roomKey, fileName: fileName,
                                                       houseUid: houseUid,
                                                       expectedRevision: expectedRevision)
    }

    /// 一次动作批量删除媒体；服务端只产生一条账本/推送/操作日志。
    func deleteMediaBatch(roomKey: String, fileNames: [String],
                          houseUid: String? = nil,
                          expectedRevision: Int? = nil) async throws -> RemoteMediaDeleteResult {
        try await HouseRemoteClient.shared.deleteMediaBatch(
            roomKey: roomKey, fileNames: fileNames,
            houseUid: houseUid, expectedRevision: expectedRevision)
    }

    func addShareRecord(roomKey: String, channel: String, summary: String) async throws {
        try await HouseRemoteClient.shared.addShareRecord(roomKey: roomKey, channel: channel, summary: summary)
    }

    func ledger(roomKey: String) async throws -> [RemoteLedgerEvent] {
        try await HouseRemoteClient.shared.ledger(roomKey)
    }

    func appendLedger(roomKey: String, event: HouseLedgerEvent,
                      houseUid: String? = nil) async throws {
        let uid = houseUid ?? fetch(roomKey: roomKey)?.houseUid
        try await HouseRemoteClient.shared.appendLedger(roomKey: roomKey, event: event,
                                                        houseUid: uid)
    }

    func listOrphanMedia(minAge: Int = 3600) async throws -> RemoteOrphanList {
        try await HouseRemoteClient.shared.listOrphanMedia(minAge: minAge)
    }

    func deleteOrphanMedia(objectKeys: [String], minAge: Int = 3600) async throws -> RemoteOrphanDeleteResult {
        try await HouseRemoteClient.shared.deleteOrphanMedia(objectKeys: objectKeys, minAge: minAge)
    }
}
