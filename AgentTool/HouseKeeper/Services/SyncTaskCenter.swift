import Foundation
import Combine
import SwiftUI
import SwiftData

// MARK: - 任务模型

/// 任务类型：名字全部用日常话，界面不出现技术词
enum SyncTaskKind: String, Codable, CaseIterable {
    case cloudPull   // 从云端拉下来
    case pushUp      // 把本机改动传上去
    case media       // 搬媒体（上传/补传）
    case mediaDownload // 把服务器媒体下载到本机
    case cloudDelete // 删云端
    case retry       // 补漏与失败重试
    case mediaDelete // 删云端媒体（本地已删，云端对象没删掉）
    case ledgerPull  // 只读取某套房的服务器账本
    case ledgerUpload // 只上传某套房的待确认账本（不推房源）

    var displayName: String {
        switch self {
        case .cloudPull: return "从服务器同步房源"
        case .pushUp: return "保存房源到服务器"
        case .media: return "上传房源实拍媒体"
        case .mediaDownload: return "下载服务器房源媒体"
        case .cloudDelete: return "从服务器删除房源"
        case .retry: return "重试失败任务"
        case .mediaDelete: return "清理服务器多余媒体"
        case .ledgerPull: return "读取服务器房源账本"
        case .ledgerUpload: return "上传收租账本"
        }
    }

    var iconName: String {
        switch self {
        case .cloudPull: return "arrow.triangle.2.circlepath"
        case .pushUp: return "arrow.up.circle"
        case .media: return "photo.on.rectangle.angled"
        case .mediaDownload: return "arrow.down.circle"
        case .cloudDelete: return "trash"
        case .retry: return "wrench.and.screwdriver"
        case .mediaDelete: return "trash.slash"
        case .ledgerPull: return "list.bullet.rectangle"
        case .ledgerUpload: return "arrow.up.doc"
        }
    }

    /// 全部支持手动重试
    var isRetryable: Bool { true }
}

/// v2.59：上传速度的统一文案（0 或异常值返回空串，界面不显示“0 MB/s”误导）
enum UploadSpeedText {
    static func format(_ bytesPerSecond: Double) -> String {
        guard bytesPerSecond > 1 else { return "" }
        if bytesPerSecond >= 1_048_576 {
            return String(format: "%.1f MB/s", bytesPerSecond / 1_048_576)
        }
        if bytesPerSecond >= 1_024 {
            return String(format: "%.0f KB/s", bytesPerSecond / 1_024)
        }
        return String(format: "%.0f B/s", bytesPerSecond)
    }
}

/// b55：可恢复断点。只记已经完整处理完的房号/文件，继续时跳过，避免重复写服务器或重下媒体。
struct SyncTaskCheckpoint: Codable, Equatable {
    var completedKeys: [String] = []
}

/// 一条任务（值类型 + Codable，直接持久化到 UserDefaults）
struct TaskRecord: Identifiable, Codable, Equatable {
    enum State: String, Codable {
        case running, paused, failed, finished, cancelled
    }

    var id: UUID = UUID()
    var kind: SyncTaskKind
    var title: String
    var roomKeys: [String] = []
    var note: String = ""
    var failure: String = ""
    /// 需要按文件重试的任务（删云端媒体）：存具体文件名；旧数据没有该键时为 nil
    var files: [String]? = nil
    /// v2.52：保存房源时的媒体上传任务（区别于旧的分享补传，重试走逐文件上传）
    var isHouseUpload: Bool? = nil
    var total: Int = 1
    var done: Int = 0
    /// v2.59：当前文件内的字节进度（0...1）；旧数据没有该键时为 nil
    var currentFileFraction: Double? = nil
    /// v2.59：实时上传速度（字节/秒）；只在 running 时显示，旧数据没有该键时为 nil
    var bytesPerSecond: Double? = nil
    var state: State = .running
    var createdAt: Date = Date()
    var finishedAt: Date? = nil
    /// b44：任务对象摘要，例如「1-2334 · 单间 · 1100元」
    var subject: String? = nil
    /// b44：具体改了什么/传了什么，例如「租金 1000→900；新增 3 张图片」
    var detail: String? = nil
    /// b44：结果摘要，例如「服务器修订号 128；媒体 3/3 成功」
    var result: String? = nil
    /// b44：来源，例如「本机编辑」「批量导入」「自动对账」
    var source: String? = nil
    /// b55：暂停断点；旧数据没有该键时为 nil，按从头处理。
    var checkpoint: SyncTaskCheckpoint? = nil
    /// b55：已点暂停、等当前这套收尾；真正的 .paused 由执行器确认后落盘。
    var pauseRequested: Bool? = nil

    /// b55：只有上下行同步类任务提供暂停/继续；普通保存/删除任务执行很快，不给假按钮。
    var isPausable: Bool {
        switch kind {
        case .cloudPull, .pushUp, .media, .mediaDownload, .retry: return true
        default: return false
        }
    }

    var fraction: Double {
        guard total > 0 else { return 0 }
        let completed = min(Double(done) / Double(total), 1.0)
        guard let currentFileFraction, done < total else { return completed }
        let inFile = max(0, min(1, currentFileFraction))
        return min((Double(done) + inFile) / Double(total), 1.0)
    }

    var percentText: String { "\(Int(fraction * 100))%" }

    /// 任务行百分比旁的速度文案；没有速度时保持原百分比
    var percentWithSpeedText: String {
        guard let bytesPerSecond, !UploadSpeedText.format(bytesPerSecond).isEmpty else {
            return percentText
        }
        return "\(percentText) · \(UploadSpeedText.format(bytesPerSecond))"
    }

    /// v2.53：房源上传任务的全量撤回载荷（旧数据没有该键，解码为 nil，退化为仅删条目）
    var rollback: HouseUploadRollback? = nil
}

// MARK: - v2.53 全量撤回载荷（彻底取消=撤回本次任务全部改动）

/// 一条媒体引用（文件名 + 类型 image/video）
struct HouseUploadMediaRef: Codable, Hashable {
    let fileName: String
    let kind: String
}

/// 编辑前的字段快照（8 个字段，撤回时恢复原样）
struct HouseUploadBeforeSnapshot: Codable, Hashable {
    var roomNo: String
    var tower: Int
    var landlord: String
    var layout: String
    var price: Int
    var password: String
    var remark: String
    var statusRaw: String
}

/// 房源上传任务的回滚载荷：记录本次任务改了什么、改之前是什么，供「彻底取消」全量撤回
struct HouseUploadRollback: Codable, Equatable {
    /// 场景：新增整套 / 改名（含跨座）/ 普通编辑
    enum Scene: String, Codable { case newHouse, rename, plainEdit }

    var scene: Scene
    /// 当前（保存后）媒体目录 key
    var roomKey: String
    /// 改名场景的旧目录 key（非改名时为空串）
    var oldRoomKey: String
    /// 编辑前字段快照（newHouse 场景为 nil，整套删除无需恢复字段）
    var before: HouseUploadBeforeSnapshot?
    /// 本次新增的媒体（撤回时本地+云端全删）
    var added: [HouseUploadMediaRef]
    /// 本次删除的旧媒体（撤回时尽量从云端下载恢复）
    var removed: [HouseUploadMediaRef]
    /// 本次账本事件 id（撤回时从 pending 与正式账本移除）
    var ledgerEventIds: [String]
    /// 本次删除媒体的本机暂存区 id（撤回时还原；成功后清掉）
    var stashID: String? = nil
}

// MARK: - v2.52 上传任务句柄登记（取消按钮靠它真正中断 Task）

@MainActor
final class UploadTaskRegistry {
    static let shared = UploadTaskRegistry()
    private var tasks: [UUID: Task<Void, Never>] = [:]

    func register(_ id: UUID, task: Task<Void, Never>) {
        tasks[id] = task
    }

    func unregister(_ id: UUID) {
        tasks.removeValue(forKey: id)
    }

    /// 取消：Task.cancel 会中断 URLSession 上传与转码等待
    func cancel(_ id: UUID) {
        tasks[id]?.cancel()
    }
}

// MARK: - 任务中心存储

/// 统一任务中心：进行中 / 待处理（只能手动重试，不做任何自动重试）/ 最近完成。
/// 失败与完成记录持久化在 UserDefaults，杀掉 App 再进来依旧在；
/// 启动时若发现上次有「进行中」残留（进程被杀），一律转成待处理，不丢任务。
@MainActor
final class SyncTaskCenter: ObservableObject {
    static let shared = SyncTaskCenter()

    @Published private(set) var running: [TaskRecord] = []
    @Published private(set) var failed: [TaskRecord] = []
    @Published private(set) var done: [TaskRecord] = []

    /// 临时进度（总刷新 / 整次同步用）：只在房源页顶部显示进度条，
    /// 结束就消失，不进「待处理」也不进「最近完成」，不落盘——避免点一次同步就留一条记录。
    @Published private(set) var transient: TaskRecord? = nil

    private let failedKey = "taskCenter.failed.v1"
    private let doneKey = "taskCenter.done.v1"
    private let runningKey = "taskCenter.running.v1"
    private let maxFailed = 100
    // b44：最近完成保留更多条，方便回溯“传了什么、改了什么”；上限仍防无限膨胀。
    private let maxDone = 100
    private var bootstrapped = false
    private var sinks: [AnyCancellable] = []

    private init() {
        loadPersisted()
    }

    // MARK: 入队 / 进度 / 结束

    @discardableResult
    func begin(kind: SyncTaskKind,
               title: String,
               roomKeys: [String] = [],
               total: Int = 1,
               note: String = "",
               subject: String = "",
               detail: String = "",
               source: String = "") -> UUID {
        var item = TaskRecord(kind: kind, title: title, roomKeys: roomKeys,
                              note: note, total: max(1, total), state: .running)
        item.subject = subject.isEmpty ? nil : subject
        item.detail = detail.isEmpty ? nil : detail
        item.source = source.isEmpty ? nil : source
        running.append(item)
        persist()
        return item.id
    }

    /// v2.52：用外部预先固定的 id 建任务（工作 Task 句柄要在创建前拿到 id 注册）
    @discardableResult
func begin(id: UUID,
               kind: SyncTaskKind,
               title: String,
               roomKeys: [String] = [],
               total: Int = 1,
               note: String = "",
               files: [String]? = nil,
               isHouseUpload: Bool = false,
               rollback: HouseUploadRollback? = nil,
               subject: String = "",
               detail: String = "",
               source: String = "") -> UUID {
        // 同一个 id 重复 begin（快速连点、冲突重试）只保留一条，避免 finish 只移除第一条、
        // 第二条永远卡在“进行中”。
        if running.contains(where: { $0.id == id }) { return id }
        var item = TaskRecord(id: id, kind: kind, title: title, roomKeys: roomKeys,
                              note: note, files: files, total: max(1, total), state: .running)
        item.isHouseUpload = isHouseUpload
        item.rollback = rollback
        item.subject = subject.isEmpty ? nil : subject
        item.detail = detail.isEmpty ? nil : detail
        item.source = source.isEmpty ? nil : source
        running.append(item)
        persist()
        return id
    }

    func advance(id: UUID, done: Int, total: Int? = nil, note: String? = nil,
                 detail: String? = nil, currentFileFraction: Double? = nil) {
        guard let idx = running.firstIndex(where: { $0.id == id }) else { return }
        running[idx].done = max(0, done)
        if let total { running[idx].total = max(1, total) }
        if let note { running[idx].note = note }
        if let detail { running[idx].detail = detail }
        running[idx].currentFileFraction = currentFileFraction
    }

    /// v2.59：当前文件内的进度；只在 done 仍等于该文件序号时更新，防止上传完成后的迟到回调把进度拉回去
    func advanceWithinFile(id: UUID, fileIndex: Int, fraction: Double, note: String? = nil) {
        guard let idx = running.firstIndex(where: { $0.id == id }), running[idx].done == fileIndex else { return }
        running[idx].currentFileFraction = max(0, min(1, fraction))
        if let note { running[idx].note = note }
    }

    /// v2.59：实时网速；单独更新，不打断当前文件进度
    func updateSpeed(id: UUID, bytesPerSecond: Double?) {
        guard let idx = running.firstIndex(where: { $0.id == id }) else { return }
        running[idx].bytesPerSecond = bytesPerSecond
    }

    func finish(id: UUID, success: Bool, failure: String = "", note: String = "",
                result: String = "", detail: String? = nil) {
        guard let idx = running.firstIndex(where: { $0.id == id }) else {
            // 兜底：进程切换后 running 已被转成 failed，也允许按结果归位
            if let fidx = failed.firstIndex(where: { $0.id == id }) {
                if success {
                    var item = failed.remove(at: fidx)
                    item.state = .finished
                    item.failure = ""
                    item.finishedAt = Date()
                    item.currentFileFraction = nil
                    item.bytesPerSecond = nil
                    if !note.isEmpty { item.note = note }
                    if !result.isEmpty { item.result = result }
                    if let detail { item.detail = detail.isEmpty ? nil : detail }
                    pushDone(item)
                } else {
                    if !failure.isEmpty { failed[fidx].failure = failure }
                    failed[fidx].state = .failed
                    failed[fidx].currentFileFraction = nil
                    failed[fidx].bytesPerSecond = nil
                }
                persist()
            }
            return
        }
        var item = running.remove(at: idx)
        running.removeAll { $0.id == id }
        item.finishedAt = Date()
        item.currentFileFraction = nil
        item.bytesPerSecond = nil
        if success {
            item.state = .finished
            item.failure = ""
            if !note.isEmpty { item.note = note }
            if !result.isEmpty { item.result = result }
            if let detail { item.detail = detail.isEmpty ? nil : detail }
            item.done = item.total
            pushDone(item)
        } else {
            item.state = .failed
            item.failure = failure.isEmpty ? "失败了，请重试" : failure
            if !note.isEmpty { item.note = note }
            // 同类型同房号的旧失败合并，避免反复进页面挂一屏重复项
            if let dup = failed.firstIndex(where: { $0.kind == item.kind && $0.roomKeys == item.roomKeys }) {
                failed[dup] = item
            } else {
                failed.insert(item, at: 0)
                if failed.count > maxFailed { failed = Array(failed.prefix(maxFailed)) }
            }
        }
        persist()
    }

    /// 无声收掉一条任务（如「检查云端更新」发现没变化）：不进最近完成，不留痕
    func discard(id: UUID) {
        if let idx = running.firstIndex(where: { $0.id == id }) {
            running.remove(at: idx)
            persist()
        }
    }

    // MARK: - b55 暂停 / 继续

    func task(id: UUID) -> TaskRecord? {
        running.first { $0.id == id } ?? failed.first { $0.id == id } ?? done.first { $0.id == id }
    }

    func isPauseRequested(_ id: UUID) -> Bool {
        running.first(where: { $0.id == id })?.pauseRequested == true
    }

    func hasPausedAutoSync() -> Bool {
        // b55：不只挡自动对账——任何暂停中的同步任务都先等用户点「继续」，
        // 否则定时轮询可能在暂停期间另开一条任务，造成重复拉取/重复上传。
        running.contains { $0.state == .paused && $0.isPausable }
    }

    /// 点暂停：先只打请求标记，不立刻伪装成已暂停；执行器在下一套房/下一个文件边界收尾后落 .paused。
    func requestPause(id: UUID) {
        guard let idx = running.firstIndex(where: { $0.id == id }), running[idx].state == .running else { return }
        guard running[idx].isPausable else { return }
        running[idx].pauseRequested = true
        running[idx].note = "正在暂停，当前这套处理完就停"
        persist()
    }

    /// 执行器确认已停在安全边界：保存断点，任务留在「进行中」区，显示为已暂停。
    func markPaused(id: UUID, completedKeys: [String], done: Int, total: Int,
                    note: String = "已暂停，点继续接着上次进度") {
        guard let idx = running.firstIndex(where: { $0.id == id }) else { return }
        running[idx].state = .paused
        running[idx].pauseRequested = false
        running[idx].checkpoint = SyncTaskCheckpoint(completedKeys: Array(Set(completedKeys)).sorted())
        running[idx].done = max(0, min(done, max(1, total)))
        running[idx].total = max(1, total)
        running[idx].note = note
        running[idx].currentFileFraction = nil
        running[idx].bytesPerSecond = nil
        persist()
    }

    /// 点继续：任务状态先回到 running，再按任务类型从 checkpoint 续跑。
    func resume(id: UUID) {
        guard let idx = running.firstIndex(where: { $0.id == id }),
              running[idx].state == .paused else { return }
        running[idx].state = .running
        running[idx].pauseRequested = false
        running[idx].note = "继续同步，接着上次进度…"
        let item = running[idx]
        persist()
        Task { @MainActor in
            if item.kind == .cloudPull,
               item.source == "自动对账" || item.title.contains("自动同步") {
                do {
                    _ = try await HouseRepository.shared.autoPull(resumeTaskID: item.id)
                } catch {
                    self.finish(id: item.id, success: false,
                                failure: "继续同步失败：\(error.localizedDescription)")
                }
            } else {
                await TaskRetryPerformer.shared.perform(item) { [weak self] result in
                    guard let self else { return }
                    UploadTaskRegistry.shared.unregister(item.id)
                    switch result {
                    case .success(let note):
                        self.finish(id: item.id, success: true, note: note)
                    case .failure(let message):
                        self.finish(id: item.id, success: false, failure: message)
                    }
                }
            }
        }
    }

    /// 一次性失败（没有进行中过程的场景，如检测失败、单套推送失败）直接挂待处理
    @discardableResult
    func reportFailure(kind: SyncTaskKind,
                       title: String,
                       roomKeys: [String] = [],
                       failure: String,
                       note: String = "",
                       files: [String]? = nil,
                       subject: String = "",
                       detail: String = "",
                       source: String = "") -> UUID {
        // 同类型同房号的旧失败先合并，避免同一件事挂一屏
        if let existing = failed.first(where: { $0.kind == kind && $0.roomKeys == roomKeys }) {
            var merged = existing
            merged.failure = failure
            merged.note = note
            if !subject.isEmpty { merged.subject = subject }
            if !detail.isEmpty { merged.detail = detail }
            if !source.isEmpty { merged.source = source }
            if let files { merged.files = Array(Set((existing.files ?? []) + files)) }
            if let i = failed.firstIndex(where: { $0.id == existing.id }) { failed[i] = merged }
            persist()
            return existing.id
        }
        var item = TaskRecord(kind: kind, title: title, roomKeys: roomKeys,
                              note: note, total: max(1, roomKeys.count), state: .failed)
        item.failure = failure
        item.files = files
        item.subject = subject.isEmpty ? nil : subject
        item.detail = detail.isEmpty ? nil : detail
        item.source = source.isEmpty ? nil : source
        item.finishedAt = Date()
        failed.insert(item, at: 0)
        if failed.count > maxFailed { failed = Array(failed.prefix(maxFailed)) }
        persist()
        return item.id
    }

    /// 取消本次：停止、不删任何文件，进最近完成并写明「已取消」
    func cancel(id: UUID, note: String) {
        if let idx = running.firstIndex(where: { $0.id == id }) {
            var item = running.remove(at: idx)
            item.state = .cancelled
            item.finishedAt = Date()
            item.note = note
            pushDone(item)
            persist()
        }
    }

    // MARK: v2.52 上传任务手动取消

    /// 点「取消」：先真正中断 Task；兜底 1.5 秒后仍在进行中（取消信号没被接住）就强制转「已取消」，不让界面一直卡着。
    func requestCancel(id: UUID) {
        UploadTaskRegistry.shared.cancel(id)
        Task { @MainActor in
            try? await Task.sleep(nanoseconds: 1_500_000_000)
            guard let idx = running.firstIndex(where: { $0.id == id }) else { return }
            var item = running.remove(at: idx)
            persist()
            guard let rollback = item.rollback else {
                // 历史任务没有改动前快照：只能停掉并删除任务记录，不碰房源。
                item.state = .cancelled
                item.finishedAt = Date()
                item.failure = "已取消；该历史任务没有快照，未改动房源"
                failed.insert(item, at: 0)
                persist()
                BackupLogStore.log(category: "任务", action: "取消上传任务", result: "成功",
                                   detail: "任务已停止；没有改动前快照，本机与服务器房源未改动",
                                   room: item.roomKeys.first ?? "", cloud: false)
                return
            }
            // b31：取消上传 = 彻底撤回本次任务，不留失败任务。
            // 新增房源会连同本机/服务器的账本与媒体一起删；编辑/改名会恢复到上传前。
            let ok = await Self.performRollback(rollback)
            let sceneText: String
            switch rollback.scene {
            case .newHouse: sceneText = "新增房源及其账本、媒体"
            case .rename: sceneText = "本次改名及新目录媒体"
            case .plainEdit: sceneText = "本次字段与媒体改动"
            }
            BackupLogStore.log(
                category: "任务", action: "取消上传任务", result: ok ? "成功" : "部分失败",
                detail: ok ? "已彻底删除\(sceneText)（本机与服务器）" : "已尽量撤回\(sceneText)；服务器不可达或部分媒体未清，请刷新核对",
                room: rollback.roomKey, cloud: true)
            HouseActionNotifier.shared.send(
                key: "cancel.\(rollback.roomKey)",
                title: "已取消上传",
                body: ok ? "\(rollback.roomKey)：本次\(sceneText)已从本机和服务器删除"
                         : "\(rollback.roomKey)：本次改动已尽量撤回，服务器部分内容可能还在，请刷新核对",
                silent: true)
            NotificationCenter.default.post(name: NSNotification.Name("HouseStoreChanged"), object: nil)
            if !ok {
                // 没能完全撤回时保留一条可重试的失败任务，避免用户以为已经清干净。
                item.state = .failed
                item.failure = "取消未完全完成：服务器不可达或部分媒体未清，点重试继续撤回"
                item.finishedAt = Date()
                failed.insert(item, at: 0)
            } else {
                // 撤回成功也要在任务中心留一条「已取消」，不能只在操作日志里看得到。
                item.state = .cancelled
                item.finishedAt = Date()
                item.note = "已取消，本次改动已完整撤回"
                item.currentFileFraction = nil
                item.bytesPerSecond = nil
                pushDone(item)
            }
            persist()
        }
    }

    /// 彻底删除任务条目（不删本地媒体文件、不碰云端）——仅用于没有回滚载荷的历史任务兜底
    func purge(id: UUID) {
        guard let item = failed.first(where: { $0.id == id }) else { return }
        failed.removeAll { $0.id == id }
        persist()
        // 留痕：让用户在操作日志里能看到「删了哪条任务、没碰房源」，消除「莫名其妙少东西」的疑虑
        BackupLogStore.log(category: "任务", action: "删除任务记录", result: "成功",
                          detail: "仅删除「\(item.title)」任务记录，未改动任何本地文件或云端数据",
                          room: item.roomKeys.first ?? "", cloud: false)
    }

    /// 「彻底取消」：有回滚载荷的新任务按场景真撤回；旧任务没有快照，只删条目并留痕说明。
    func revoke(id: UUID, houseContext: ModelContext?) {
        guard let idx = failed.firstIndex(where: { $0.id == id }) else { return }
        let item = failed[idx]
        guard let rollback = item.rollback else {
            purge(id: id)
            BackupLogStore.log(category: "任务", action: "删除旧任务记录", result: "成功",
                               detail: "「\(item.title)」是历史任务，没有改动前快照，只能删除任务记录；房源未被改动",
                               room: item.roomKeys.first ?? "", cloud: false)
            return
        }
        failed.remove(at: idx)
        persist()
        Task { @MainActor in
            let ok = await Self.performRollback(rollback)
            BackupLogStore.log(category: "任务", action: "撤回本次改动", result: ok ? "成功" : "部分失败",
                               detail: ok
                                 ? "已把「\(item.title)」的本次改动撤回：本机与服务器都恢复到保存前"
                                 : "「\(item.title)」已尽量撤回；服务器不可达或部分媒体已被替换，请刷新房源核对",
                               room: rollback.roomKey, cloud: true)
            var settled = item
            settled.finishedAt = Date()
            settled.currentFileFraction = nil
            settled.bytesPerSecond = nil
            if ok {
                settled.state = .cancelled
                settled.note = "已撤回本次改动"
                pushDone(settled)
            } else {
                settled.state = .failed
                settled.failure = "撤回未完成：服务器不可达或部分媒体未清，点「重试」继续"
                failed.insert(settled, at: 0)
            }
            persist()
            NotificationCenter.default.post(name: NSNotification.Name("HouseStoreChanged"), object: nil)
        }
    }

    /// 按场景撤回：newHouse 整套删除；rename 恢复旧房号并重建服务器旧记录；plainEdit 恢复字段并删新增媒体。
    private static func performRollback(_ rb: HouseUploadRollback) async -> Bool {
        var ok = true
        let repo = HouseRepository.shared
        switch rb.scene {
        case .newHouse:
            if let house = repo.fetch(roomKey: rb.roomKey) {
                repo.delete(house)
                try? repo.save()
            }
            MediaStore.deleteHouseDirectory(roomKey: rb.roomKey)
            do { try await repo.deleteRemote(rb.roomKey) } catch { ok = false }
            HouseSyncEngine.shared.clearGenerationState(roomKey: rb.roomKey)
            HouseLedgerStore.purgeEventsLocal(roomKey: rb.roomKey, eventIds: Set(rb.ledgerEventIds))
        case .rename:
            MediaStore.migrateHouseDirectory(from: rb.roomKey, to: rb.oldRoomKey)
            HousePendingRenameStore.clear(newKey: rb.roomKey)
            if let house = repo.fetch(roomKey: rb.roomKey), let before = rb.before {
                apply(before, to: house)
                try? repo.save()
                do {
                    _ = try await repo.push(house)
                    try await repo.deleteRemote(rb.roomKey)
                } catch { ok = false }
            }
            HouseLedgerStore.purgeEventsLocal(roomKey: rb.oldRoomKey, eventIds: Set(rb.ledgerEventIds))
        case .plainEdit:
            if let house = repo.fetch(roomKey: rb.roomKey) {
                if let before = rb.before { apply(before, to: house) }
                let addedNames = rb.added.map { $0.fileName }
                for ref in rb.added {
                    if let item = house.mediaItems.first(where: { $0.fileName == ref.fileName }) {
                        repo.delete(item)
                    }
                    MediaStore.delete(fileName: ref.fileName, roomKey: rb.roomKey)
                }
                if !addedNames.isEmpty {
                    // 撤回本次新增媒体也走一次批量删除，避免一次撤回推 N 条通知。
                    _ = try? await HouseRepository.shared.deleteMediaBatch(
                        roomKey: rb.roomKey, fileNames: addedNames,
                        houseUid: house.houseUid)
                }
                if let stashID = rb.stashID {
                    for ref in rb.removed {
                        if MediaStore.restoreFromRollback(fileName: ref.fileName, roomKey: rb.roomKey, stashID: stashID) {
                            let item = MediaItem(fileName: ref.fileName, kind: ref.kind)
                            item.house = house
                            repo.insert(item)
                        }
                    }
                    MediaStore.clearRollbackStash(stashID)
                }
                try? repo.save()
                do { _ = try await repo.push(house) } catch { ok = false }
            }
            HouseLedgerStore.purgeEventsLocal(roomKey: rb.roomKey, eventIds: Set(rb.ledgerEventIds))
        }
        HouseLedgerStore.removePendingEvents(roomKey: rb.roomKey, eventIds: Set(rb.ledgerEventIds))
        return ok
    }

    private static func apply(_ before: HouseUploadBeforeSnapshot, to house: House) {
        house.roomNo = before.roomNo
        house.tower = before.tower
        house.landlord = before.landlord
        house.layout = before.layout
        house.price = before.price
        house.password = before.password
        house.remark = before.remark
        house.statusRaw = before.statusRaw
        house.updatedAt = Date()
    }

    // MARK: 临时进度（总刷新 / 整次同步，不进任务中心）

    @discardableResult
    func beginTransient(kind: SyncTaskKind, title: String, total: Int = 1) -> UUID {
        var item = TaskRecord(kind: kind, title: title, total: max(1, total), state: .running)
        item.done = 0
        transient = item
        return item.id
    }

    /// 结束临时进度：无论成败都只关闭，不写任何历史
    func endTransient(id: UUID) {
        guard let item = transient, item.id == id else { return }
        transient = nil
    }

    /// 用户在冲突弹窗选择“放弃修改”：把本次保存整套撤回（改名包含目录/主键回退）。
    func abandon(rollback: HouseUploadRollback) async -> Bool {
        await Self.performRollback(rollback)
    }

    // MARK: 手动重试（唯一的重试入口，绝不自动触发）

    func retry(id: UUID) {
        guard let item = failed.first(where: { $0.id == id }) else { return }
        // 整次云端同步：页面流程回报真实结果（成功 / 失败 / 等确认），不再删掉旧任务后无条件记成功
        if item.kind == .cloudPull {
            removeFailed(id: id)
            var live = item
            live.state = .running
            live.failure = ""
            live.note = "正在重试整次同步…"
            live.finishedAt = nil
            live.done = 0
            running.append(live)
            let work = Task {
                let outcome = await TaskRetryPerformer.shared.cloudPull?(live.id)
                    ?? .failed("请先到房源页，再点重试")
                UploadTaskRegistry.shared.unregister(live.id)
                switch outcome {
                case .finished:
                    self.finish(id: live.id, success: true, note: "同步完成")
                    self.notifyRetrySuccess(live, note: "同步完成")
                case .needsConfirmation:
                    // 确认框已弹出（云端变化 / 云端媒体补齐）：任务保持进行中，
                    // 用户点「确认/开始补齐」或「取消」后由页面结算
                    self.advance(id: live.id, done: 0, note: "等你在房源页确认后继续")
                case .paused:
                    // runServerSync 已 markPaused，这里不能再 finish 或覆盖 note。
                    break
                case .failed(let message):
                    self.finish(id: live.id, success: false, failure: message)
                }
            }
            UploadTaskRegistry.shared.register(live.id, task: work)
            return
        }
        removeFailed(id: id)
        var live = item
        live.state = .running
        live.failure = ""
        live.note = "正在重试…"
        live.finishedAt = nil
        running.append(live)
        let work = Task {
            await TaskRetryPerformer.shared.perform(live) { [weak self] result in
                guard let self else { return }
                UploadTaskRegistry.shared.unregister(live.id)
                switch result {
                case .success(let note):
                    self.finish(id: live.id, success: true, note: note)
                    // v2.60：新增房源/媒体上传重试成功时，最终日志由 retryHouseUpload 写一条
                    // 「新增房源 / 房号迁移 / 修改房源」，这里不再叠一条「上传媒体 成功」。
                    // b29：上传房源改动的成功日志由 retryPushUp → completePending 按“原待同步记录”收口，
                    // 这里不再叠一条通用“上传房源改动 成功”，避免同一动作两条日志。
                    if live.isHouseUpload != true && live.kind != .pushUp {
                        // 其他重试也是真实操作：写一条操作日志，账本里能看到「什么时候补传成功的」
                        BackupLogStore.log(category: "同步", action: live.title, result: "成功",
                                          detail: "手动重试成功" + (note.isEmpty ? "" : "：\(note)"),
                                          room: live.roomKeys.prefix(3).joined(separator: "、"),
                                          cloud: true)
                    }
                    self.notifyRetrySuccess(live, note: note)
                case .failure(let message):
                    self.finish(id: live.id, success: false, failure: message)
                }
            }
        }
        UploadTaskRegistry.shared.register(live.id, task: work)
    }

    func removeFailed(id: UUID) {
        failed.removeAll { $0.id == id }
        persist()
    }

    /// v2.60：手动重试成功后补系统通知；前台横幅、通知中心保留，权限被拒时由
    /// HouseActionNotifier 自动降级为顶部页内光条。
    private func notifyRetrySuccess(_ item: TaskRecord, note: String) {
        let room = item.roomKeys.prefix(3).joined(separator: "、")
        let detail = note.trimmingCharacters(in: .whitespacesAndNewlines)
        let body: String
        if room.isEmpty {
            body = detail.isEmpty ? "任务已完成" : detail
        } else {
            body = "\(room)：\(detail.isEmpty ? "任务已完成" : detail)"
        }
        HouseActionNotifier.shared.send(
            key: "taskretry.\(item.id.uuidString)",
            title: "\(item.title)重试成功",
            body: body
        )
    }

    func clearDone() {
        done = []
        persist()
    }

    // MARK: 启动：残留进行中转待处理 + 旧存储迁移

    func bootstrap() {
        guard !bootstrapped else { return }
        bootstrapped = true
        // 1) 上次进程被杀时，进行中的任务全部转待处理（不丢、不假装成功）
        var keptPaused: [TaskRecord] = []
        for item in running {
            if item.state == .paused {
                keptPaused.append(item)
                continue
            }
            var failedItem = item
            failedItem.state = .failed
            failedItem.failure = "上次没跑完（App 被关掉或中断），请手动重试"
            failed.append(failedItem)
        }
        running = keptPaused
        // 2) 旧的「账本未同步」标记迁移进来（旧键只读，由中心接管）
        for key in SyncFailStore.all() {
            guard !failed.contains(where: { $0.kind == .pushUp && $0.roomKeys == [key] }) else { continue }
            var item = TaskRecord(kind: .pushUp, title: "上传房源改动",
                                  roomKeys: [key], total: 1, state: .failed)
            let change = HousePendingRegistry.change(for: key)
            item.failure = change.map { "\(key)：\($0.detail)" }
                ?? "\(key) 的改动还在本机，云端没同步上；点重试"
            item.note = change?.action ?? ""
            item.finishedAt = Date()
            failed.append(item)
        }
        // 3) 旧的待补传媒体队列整体迁移进来（队列本身保留，只做「待上传豁免」登记，不再自动补传）
        migrateMediaQueue()
        if failed.count > maxFailed { failed = Array(failed.prefix(maxFailed)) }
        persist()

        // 4) 运行期旧存储一旦新增标记，实时并进中心（不用逐个改调用点）
        // 注意：enqueue / mark 常在后台线程调用，并入必须切回主线程改 @Published，否则界面不刷新
        NotificationCenter.default.publisher(for: SyncFailStore.didChange)
            .sink { [weak self] _ in
                Task { @MainActor in self?.absorbNewSyncFailures() }
            }
            .store(in: &sinks)
        NotificationCenter.default.publisher(for: HouseMediaUploadQueue.didEnqueue)
            .sink { [weak self] _ in
                Task { @MainActor in self?.migrateMediaQueue() }
            }
            .store(in: &sinks)
    }

    private func absorbNewSyncFailures() {
        var changed = false
        for key in SyncFailStore.all() {
            guard !failed.contains(where: { $0.kind == .pushUp && $0.roomKeys == [key] }) else { continue }
            var item = TaskRecord(kind: .pushUp, title: "上传房源改动",
                                  roomKeys: [key], total: 1, state: .failed)
            let change = HousePendingRegistry.change(for: key)
            item.failure = change.map { "\(key)：\($0.detail)" }
                ?? "\(key) 的改动还在本机，云端没同步上；点重试"
            item.note = change?.action ?? ""
            item.finishedAt = Date()
            failed.insert(item, at: 0)
            changed = true
        }
        if changed { persist() }
    }

    /// 旧待补传队列并入中心。
    /// 注意：队列本身**不清空**——它不再是「自动补传器」，但仍是「这些文件还没传上」的登记簿，
    /// 同步对账靠它做「待上传豁免」，清空会让本机新拍的文件被误判成多余而删掉。
    private func migrateMediaQueue() {
        let pending = HouseMediaUploadQueue.pendingItems()
        guard !pending.isEmpty else { return }
        let grouped = Dictionary(grouping: pending, by: { $0.roomKey })
        for (roomKey, items) in grouped {
            let fileNames = items.map { $0.fileName }
            // 同房已有任务：把新入队的文件并进去（此前直接 continue，新文件永远进不来）
            if let i = failed.firstIndex(where: { $0.kind == .media && $0.roomKeys == [roomKey] }) {
                let known = Set(failed[i].files ?? [])
                let newFiles = fileNames.filter { !known.contains($0) }
                guard !newFiles.isEmpty else { continue }
                var merged = failed[i]
                let all = Array(known.union(newFiles))
                merged.files = all
                merged.total = max(1, all.count)
                merged.failure = "\(roomKey) 有 \(all.count) 个媒体没传上：\(all.prefix(3).joined(separator: "、"))；点重试"
                failed[i] = merged
                continue
            }
            var task = TaskRecord(kind: .media, title: "搬媒体",
                                  roomKeys: [roomKey], total: max(1, fileNames.count), state: .failed)
            task.files = fileNames
            task.failure = "\(roomKey) 有 \(fileNames.count) 个媒体没传上：\(fileNames.prefix(3).joined(separator: "、"))；点重试"
            task.finishedAt = Date()
            failed.insert(task, at: 0)
        }
        persist()
    }

    // MARK: 持久化

    private func pushDone(_ item: TaskRecord) {
        // b68：最近完成只保留用户动作「新增房源 / 修改房源」。
        // 同步刷新、删除、媒体补传、账本补传、取消都不进这里；一次动作只由主任务记一条。
        guard item.title == "新增房源" || item.title == "修改房源" else { return }
        done.insert(item, at: 0)
        if done.count > maxDone { done = Array(done.prefix(maxDone)) }
    }

    private func loadPersisted() {
        if let data = UserDefaults.standard.data(forKey: failedKey),
           let list = try? JSONDecoder().decode([TaskRecord].self, from: data) {
            failed = list
        }
        if let data = UserDefaults.standard.data(forKey: doneKey),
           let list = try? JSONDecoder().decode([TaskRecord].self, from: data) {
            done = list.filter { $0.title == "新增房源" || $0.title == "修改房源" }
        }
        // running 也要落盘：进程在上传/同步/删除中途被杀，重进 App 时 bootstrap
        // 才能把它们转成“已中断”，而不是任务凭空消失。
        if let data = UserDefaults.standard.data(forKey: runningKey),
           let list = try? JSONDecoder().decode([TaskRecord].self, from: data) {
            running = list
        }
    }

    private func persist() {
        if let data = try? JSONEncoder().encode(failed) {
            UserDefaults.standard.set(data, forKey: failedKey)
        }
        if let data = try? JSONEncoder().encode(done) {
            UserDefaults.standard.set(data, forKey: doneKey)
        }
        if let data = try? JSONEncoder().encode(running) {
            UserDefaults.standard.set(data, forKey: runningKey)
        }
    }

    // MARK: 界面汇总

    var hasAnything: Bool { !running.isEmpty || !failed.isEmpty }
    var badgeCount: Int { running.count + failed.count }
}

// MARK: - 重试执行器（只在用户点重试时被调用）

enum TaskRetryOutcome {
    case success(note: String)
    case failure(message: String)
}

/// v2.58（#3）：整次云端同步重试的真实结果。
/// 页面流程必须回报，任务中心不再在闭包返回后无条件记成功。
enum CloudPullRunOutcome {
    /// 已执行完（成功或无变化）
    case finished
    /// 已拉取云端变化并弹了确认框，等用户在房源页点「确认同步」
    case needsConfirmation
    /// b55：用户中途暂停，任务已保存断点，等点「继续」
    case paused
    /// 拉取/预览阶段失败（消息直接进任务中心）
    case failed(String)
}

@MainActor
final class TaskRetryPerformer {
    static let shared = TaskRetryPerformer()

    /// 由房源页注册：整次云端同步（cloudPull）的重试复用房源页同步流程；
    /// 入参是任务中心里的任务 id（页面确认/执行完成后用它结算真实结果）
    var cloudPull: ((UUID?) async -> CloudPullRunOutcome)?

    private weak var houseContext: ModelContext?

    func bind(houseContext: ModelContext) {
        self.houseContext = houseContext
    }

    /// b55：执行器在每套房/每个文件边界检查暂停；确认后保存断点并直接返回，不调用 completion。
    private func pauseIfNeeded(_ item: TaskRecord, completedKeys: Set<String>,
                               done: Int, total: Int) -> Bool {
        guard SyncTaskCenter.shared.isPauseRequested(item.id) else { return false }
        SyncTaskCenter.shared.markPaused(id: item.id,
                                        completedKeys: Array(completedKeys),
                                        done: done, total: total)
        return true
    }

    func perform(_ item: TaskRecord, completion: @escaping (TaskRetryOutcome) -> Void) async {
        switch item.kind {
        case .cloudPull:
            guard let cloudPull else {
                completion(.failure(message: "请先到房源页，再点重试")); return
            }
            switch await cloudPull(item.id) {
            case .finished:
                completion(.success(note: "同步完成"))
            case .needsConfirmation:
                completion(.failure(message: "已拉取云端变化，等你在房源页确认后再执行"))
            case .paused:
                return
            case .failed(let message):
                completion(.failure(message: message))
            }
        case .cloudDelete:
            await retryCloudDelete(item, completion: completion)
        case .pushUp:
            // b47 兼容：旧版本把「上传收租账本」错记成 .pushUp，升级后这些历史任务
            // 仍在任务中心；按标题识别并改走账本上行，否则点重试还是只推房源。
            if item.title.contains("上传收租账本") {
                await retryLedgerUpload(item, completion: completion)
            } else {
                await retryPushUp(item, completion: completion)
            }
        case .mediaDelete:
            await retryMediaDelete(item, completion: completion)
        case .mediaDownload:
            await retryMediaDownload(item, completion: completion)
        case .ledgerPull:
            await retryLedgerPull(item, completion: completion)
        case .ledgerUpload:
            await retryLedgerUpload(item, completion: completion)
        case .media, .retry:
            if item.isHouseUpload == true {
                await retryHouseUpload(item, completion: completion)
            } else {
                await retryMedia(item, completion: completion)
            }
        }
    }

    /// 账本读取失败：只重读这一套的服务器账本，不再触发整次云端同步。
    private func retryLedgerPull(_ item: TaskRecord,
                                 completion: @escaping (TaskRetryOutcome) -> Void) async {
        let keys = item.roomKeys
        guard !keys.isEmpty else {
            completion(.failure(message: "任务里没有房号，请回房源页重新打开账本"))
            return
        }
        var total = 0
        var failed: [String] = []
        for key in keys {
            do {
                let events = try await HouseRepository.shared.ledger(roomKey: key)
                total += events.count
            } catch {
                failed.append("\(key)：\(error.localizedDescription)")
            }
        }
        if failed.isEmpty {
            completion(.success(note: "已重新读取 \(total) 条账本，请返回房源页查看"))
        } else {
            completion(.failure(message: failed.joined(separator: "；")))
        }
    }

    /// 账本上传失败后重试：直接重跑账本上行，不能再走 retryPushUp（那只推房源，账本永远上不去）。
    private func retryLedgerUpload(_ item: TaskRecord,
                                   completion: @escaping (TaskRetryOutcome) -> Void) async {
        let keys = item.roomKeys
        guard !keys.isEmpty else {
            completion(.failure(message: "任务里没有房号，请回房源页重新保存账本"))
            return
        }
        var failures: [String] = []
        var uploaded = 0
        for key in keys {
            let result = await HouseLedgerStore.syncPending(roomKey: key, existingTaskID: item.id)
            if result.success {
                uploaded += 1
            } else {
                failures.append("\(key)：\(result.message)")
            }
        }
        if failures.isEmpty {
            completion(.success(note: "已重新上传 \(uploaded) 套房的账本"))
        } else {
            completion(.failure(message: failures.joined(separator: "；")))
        }
    }

    /// 下载服务器媒体失败后重试：按任务里的房号，把本地缺的文件重新拉回落盘。
    private func retryMediaDownload(_ item: TaskRecord,
                                    completion: @escaping (TaskRetryOutcome) -> Void) async {
        guard let ctx = houseContext else {
            completion(.failure(message: "数据容器不可用，请重进 App 再试")); return
        }
        let local = (try? ctx.fetch(FetchDescriptor<House>())) ?? []
        var byKey: [String: House] = [:]
        for h in local where !h.isTrashed { byKey[h.mediaRoomKey] = h }
        let houses = item.roomKeys.compactMap { byKey[$0] }
        let total = max(1, houses.reduce(0) { $0 + $1.mediaItems.count })
        var processed = 0
        var downloaded = 0
        var failed = 0
        var completed = Set(item.checkpoint?.completedKeys ?? [])
        SyncTaskCenter.shared.advance(id: item.id, done: 0, total: total, note: "重新下载媒体…")
        for house in houses {
            let key = house.mediaRoomKey
            let records = house.mediaItems.map { ($0.fileName, $0.kind) }
            guard !records.isEmpty else { continue }
            if completed.contains(key) { processed += records.count; continue }
            if pauseIfNeeded(item, completedKeys: completed, done: processed, total: total) { return }
            let base = processed
            let result = await HouseRepository.shared.downloadMissingMedia(
                roomKey: key,
                records: records,
                shouldPause: { SyncTaskCenter.shared.isPauseRequested(item.id) },
                onProgress: { fileDone, _, name in
                    Task { @MainActor in
                        // 第二套开始不能再从 1 涨：processed 是前几套已处理的总数。
                        SyncTaskCenter.shared.advance(id: item.id,
                                                     done: min(total, base + fileDone),
                                                     total: total,
                                                     note: "下载 \(name)")
                    }
                })
            for f in result.files where !house.mediaItems.contains(where: { $0.fileName == f.fileName }) {
                let media = MediaItem(fileName: f.fileName, kind: f.kind)
                media.house = house
                ctx.insert(media)
            }
            processed += result.paused ? downloaded : records.count
            downloaded += result.files.count
            failed += result.failedFiles.count
            if result.paused {
                SyncTaskCenter.shared.markPaused(id: item.id,
                                                  completedKeys: Array(completed),
                                                  done: processed, total: total)
                return
            }
            completed.insert(key)
            try? ctx.save()
            NotificationCenter.default.post(name: HouseListView.houseStoreChanged, object: nil)
        }
        if pauseIfNeeded(item, completedKeys: completed, done: processed, total: total) { return }
        if failed == 0 {
            completion(.success(note: downloaded > 0 ? "已下载 \(downloaded) 个媒体" : "本地已齐全，无需下载"))
        } else {
            completion(.failure(message: "还有 \(failed) 个媒体没下载，点重试"))
        }
    }

    /// v2.52：保存房源的媒体上传任务（含手动取消后重试）：逐文件直传服务器磁盘
    private func retryHouseUpload(_ item: TaskRecord, completion: @escaping (TaskRetryOutcome) -> Void) async {
        guard let roomKey = item.roomKeys.first else {
            completion(.failure(message: "缺少房号信息，请到这套房编辑页重新操作")); return
        }
        let files = item.files ?? []
        let removedRefs = item.rollback?.removed ?? []
        let totalFiles = max(1, files.count + removedRefs.count)
        let targetHouse: House? = houseContext.flatMap { ctx in
            let all = (try? ctx.fetch(FetchDescriptor<House>())) ?? []
            return all.first(where: { $0.mediaRoomKey == roomKey && !$0.isTrashed })
        }
        var failures: [String] = []
        var missing: [String] = []
        let progress = HouseSyncProgress.shared
        progress.begin(roomKey: roomKey, direction: .upload, progress: 0, label: "准备重试")
        defer { progress.end() }
        SyncTaskCenter.shared.advance(id: item.id, done: 0, total: totalFiles, note: "准备重试")
        var completedFiles = Set(item.checkpoint?.completedKeys ?? [])
        for (index, fileName) in files.enumerated() {
            let fileCheckpoint = "\(roomKey)|\(fileName)"
            if completedFiles.contains(fileCheckpoint) { continue }
            if pauseIfNeeded(item, completedKeys: completedFiles, done: index, total: totalFiles) { return }
            let ext = (fileName as NSString).pathExtension.lowercased()
            let kind = ["mov", "mp4", "m4v", "avi"].contains(ext) ? "video" : "image"
            let localURL = MediaStore.url(for: fileName, roomKey: roomKey)
            SyncTaskCenter.shared.advance(id: item.id, done: index, total: totalFiles, note: "上传中…", currentFileFraction: 0)
            do {
                guard FileManager.default.fileExists(atPath: localURL.path) else {
                    // 本地文件已失：清队列条目，但必须让任务失败，不能最后报“已补传 N 个”。
                    HouseMediaUploadQueue.remove(roomKey: roomKey, fileName: fileName)
                    missing.append(fileName)
                    SyncTaskCenter.shared.advance(id: item.id, done: index + 1, total: totalFiles, note: "本地缺失：\(fileName)")
                    continue
                }
                _ = try await HouseRepository.shared.uploadMedia(
                    roomKey: roomKey, fileName: fileName, kind: kind, fileURL: localURL,
                    onTranscodeProgress: { fraction in
                        Task { @MainActor in
                            let finalizing = fraction < 0
                            let safeFraction = finalizing ? 1.0 : max(0, min(1, fraction))
                            let overall = (Double(index) + safeFraction) / Double(totalFiles)
                            progress.updateTranscodeProgress(roomKey: roomKey, direction: .upload,
                                                             progress: overall,
                                                             fraction: finalizing ? -1 : safeFraction)
                            SyncTaskCenter.shared.advance(id: item.id, done: index,
                                                          total: totalFiles,
                                                          note: finalizing
                                                            ? "视频转码收尾中…"
                                                            : "视频转码中 \(Int(safeFraction * 100))%",
                                                          currentFileFraction: finalizing ? 0.99 : safeFraction)
                        }
                    },
                    onUploadProgress: { sent, totalBytes, speed in
                        guard totalBytes > 0 else { return }
                        let fraction = min(1, Double(sent) / Double(totalBytes))
                        Task { @MainActor in
                            let overall = (Double(index) + fraction) / Double(totalFiles)
                            progress.update(roomKey: roomKey, direction: .upload,
                                            progress: overall, label: "上传中…")
                            if speed > 0 { progress.updateSpeed(bytesPerSecond: speed) }
                            SyncTaskCenter.shared.advance(id: item.id, done: index,
                                                          total: totalFiles,
                                                          note: "上传中 \(Int(fraction * 100))%",
                                                          currentFileFraction: fraction)
                            if speed > 0 { SyncTaskCenter.shared.updateSpeed(id: item.id, bytesPerSecond: speed) }
                        }
                    })
                HouseMediaUploadQueue.remove(roomKey: roomKey, fileName: fileName)
                completedFiles.insert(fileCheckpoint)
                SyncTaskCenter.shared.advance(id: item.id, done: index + 1, total: totalFiles, note: "已上传 \(index + 1)/\(totalFiles)", currentFileFraction: 1)
                progress.update(roomKey: roomKey, direction: .upload,
                                progress: Double(index + 1) / Double(totalFiles), label: "已上传 \(index + 1)/\(totalFiles)")
            } catch {
                failures.append(fileName)
            }
        }
        if pauseIfNeeded(item, completedKeys: completedFiles, done: completedFiles.count,
                         total: totalFiles) { return }
        if !missing.isEmpty {
            completion(.failure(message: "有 \(missing.count) 个文件本地已经找不到（\(missing.prefix(3).joined(separator: "、"))），已从待传队列移除；请到房源里重新拍/重新选"))
            return
        }
        if failures.isEmpty {
            var deleteFailures = 0
            var deleted = 0
            let deleteRoomKey = (item.rollback?.scene == .rename
                                 && !(item.rollback?.oldRoomKey ?? "").isEmpty)
                ? (item.rollback?.oldRoomKey ?? roomKey) : roomKey
            if !removedRefs.isEmpty {
                if pauseIfNeeded(item, completedKeys: completedFiles,
                                 done: files.count, total: totalFiles) { return }
                do {
                    // 重试也走批量删除，避免重试一次又产生多条账本/通知。
                    let result = try await HouseRepository.shared.deleteMediaBatch(
                        roomKey: deleteRoomKey,
                        fileNames: removedRefs.map { $0.fileName },
                        houseUid: targetHouse?.houseUid,
                        expectedRevision: HouseSyncEngine.shared.serverRevision(forKey: deleteRoomKey))
                    if let revision = result.revision {
                        HouseSyncEngine.shared.noteServerRevision(revision, forKey: deleteRoomKey)
                    }
                    deleted = removedRefs.count
                } catch {
                    deleteFailures = removedRefs.count
                }
                SyncTaskCenter.shared.advance(
                    id: item.id, done: files.count + removedRefs.count,
                    total: totalFiles,
                    note: deleteFailures == 0
                        ? "已清理旧媒体 \(removedRefs.count) 个"
                        : "旧媒体清理失败")
            }
            if deleteFailures > 0 {
                completion(.failure(message: "有 \(deleteFailures) 个旧媒体没从服务器删掉，点重试继续"))
                return
            }
            // 文件全传上后，按本地记录重推服务器房源（带上媒体引用数组），清单与旧账本镜像不再补写
            var note = (files.isEmpty && removedRefs.isEmpty)
                ? "已保存到服务器"
                : "已补传 \(files.count) 个媒体"
            if deleted > 0 { note += "，清理旧媒体 \(deleted) 个" }
            var ledgerWritten = false
            if let ctx = houseContext {
                let all = (try? ctx.fetch(FetchDescriptor<House>())) ?? []
                if let house = all.first(where: { $0.mediaRoomKey == roomKey && !$0.isTrashed }) {
                    do {
                        _ = try await HouseRepository.shared.push(house)
                        let ledger = await HouseLedgerStore.syncPending(
                            roomKey: roomKey, existingTaskID: item.id,
                            reportProgress: false)
                        if !ledger.success {
                            completion(.failure(message: "房源和媒体已传上，但账本没写完，点重试继续"))
                            return
                        }
                        SyncFailStore.clear(roomKey)
                        ledgerWritten = true
                        note += files.isEmpty ? "，服务器账本已补上" : "，服务器账本已补上这 \(files.count) 个"
                    } catch {
                        completion(.failure(message: "媒体已传上，但账本没写上（\(error.localizedDescription)）；再点一次重试即可"))
                        return
                    }
                }
            }
            // v2.60：重试成功只写一条最终日志；纯字段/状态任务没有媒体，沿用原任务内容，
            // 不写“补传 0 个媒体”这种内部话术。
            let action = retryLogAction(for: item)
            let logDetail = (files.isEmpty && removedRefs.isEmpty)
                ? (item.detail ?? note)
                : HouseMediaLogFormat.retryDetail(fileCount: files.count, ledgerWritten: ledgerWritten)
            BackupLogStore.log(category: "房源", action: action, result: "成功",
                              detail: logDetail,
                              room: roomKey, cloud: true)
            completion(.success(note: note))
        } else {
            completion(.failure(message: "还有 \(failures.count) 个媒体没传上，可再点重试"))
        }
    }

    /// v2.60：重试成功后按任务回滚场景取动作名；新增房源固定为「新增房源」。
    private func retryLogAction(for item: TaskRecord) -> String {
        if let scene = item.rollback?.scene {
            switch scene {
            case .newHouse: return "新增房源"
            case .rename: return "房号迁移"
            case .plainEdit: return "修改房源"
            }
        }
        return item.title
    }

    /// 删云端媒体：本地已经删了，只补删云端对象（删不存在的对象是幂等，安全）
    private func retryMediaDelete(_ item: TaskRecord, completion: @escaping (TaskRetryOutcome) -> Void) async {
        let files = item.files ?? []
        guard !files.isEmpty, let roomKey = item.roomKeys.first else {
            completion(.failure(message: "没有记录到具体文件名，请到这套房的编辑页再删一次")); return
        }
        do {
            // 一次任务里的所有待删媒体合并成一次请求，服务端只记一条账本/一条通知。
            _ = try await HouseRepository.shared.deleteMediaBatch(
                roomKey: roomKey, fileNames: files)
            completion(.success(note: "服务器已删掉 \(files.count) 个媒体"))
        } catch {
            completion(.failure(message: "还有 \(files.count) 个媒体没删掉，可再点重试"))
        }
    }

    private func retryCloudDelete(_ item: TaskRecord, completion: @escaping (TaskRetryOutcome) -> Void) async {
        var failures: [String] = []
        var localCleaned = 0
        for key in item.roomKeys {
            let ctx = houseContext
            let localHouse: House? = ctx.flatMap { c in
                ((try? c.fetch(FetchDescriptor<House>())) ?? []).first(where: { $0.mediaRoomKey == key })
            }
            do {
                if let h = localHouse, let ctx {
                    // 服务器硬删成功后才清本地：数据库记录、媒体目录、状态标记、待传队列一并清掉
                    try await HouseRepository.shared.pushDelete(h)
                    MediaStore.deleteHouseDirectory(roomKey: key)
                    SyncFailStore.clear(key)
                    UnreadCloudHouseStore.clear(key)
                    ctx.delete(h)
                    try? ctx.save()
                    HouseSyncEngine.shared.clearGenerationState(roomKey: key)
                    localCleaned += 1
                } else {
                    // 本地已无记录：服务器记录直接硬删，清残留目录与标记，同样安全幂等
                    try await HouseRepository.shared.deleteRemote(key)
                    MediaStore.deleteHouseDirectory(roomKey: key)
                    SyncFailStore.clear(key)
                    UnreadCloudHouseStore.clear(key)
                    HouseSyncEngine.shared.clearGenerationState(roomKey: key)
                }
                HouseMediaUploadQueue.removeRoom(key)
                NotificationCenter.default.post(name: HouseListView.houseStoreChanged, object: nil)
            } catch {
                // 失败带完整原因，标明删到哪一步失败
                failures.append("\(key)：\(String(describing: error))")
            }
        }
        if failures.isEmpty {
            completion(.success(note: "服务器已删除 \(item.roomKeys.count) 套" + (localCleaned > 0 ? "，本地残留已清 \(localCleaned) 套" : "")))
        } else {
            completion(.failure(message: "这几套服务器上还没删掉（本地保留）：\(failures.joined(separator: "；"))"))
        }
    }

    private func retryPushUp(_ item: TaskRecord, completion: @escaping (TaskRetryOutcome) -> Void) async {
        guard let ctx = houseContext else {
            completion(.failure(message: "数据容器不可用，请重进 App 再试")); return
        }
        let local = (try? ctx.fetch(FetchDescriptor<House>())) ?? []
        var byKey: [String: House] = [:]
        for h in local where !h.isTrashed { byKey[h.mediaRoomKey] = h }
        var failures: [String] = []
        var missing: [String] = []
        var completed = Set(item.checkpoint?.completedKeys ?? [])
        let total = max(1, item.roomKeys.count)
        for (index, key) in item.roomKeys.enumerated() {
            if completed.contains(key) { continue }
            if pauseIfNeeded(item, completedKeys: completed, done: index, total: total) { return }
            guard let house = byKey[key] else {
                // 本地已经没这套房：清标记，但必须报失败，不能报“已传到服务器 N 套”。
                SyncFailStore.clear(key)
                missing.append(key)
                continue
            }
            do {
                let remote = try await HouseRepository.shared.push(house)
                house.cloudStatus = .both
                // b68：纯字段/状态任务也可能带账本（syncNow:false 并入本任务），
                // 重试上行后必须把同一任务里的待传账本一起补上，不能只推房源就报成功。
                let ledger = await HouseLedgerStore.syncPending(
                    roomKey: remote.roomKey, existingTaskID: item.id, reportProgress: false)
                if !ledger.success {
                    failures.append("\(key)（账本未传完）")
                    continue
                }
                // b29：把原“待同步”日志就地收口成成功，并带上具体改动；
                // 任务中心不再另写一条通用成功日志。
                let hadPending = HousePendingRegistry.change(for: key) != nil
                HouseRepository.shared.completePending(key, remoteKey: remote.roomKey)
                // b68：状态修改任务没有走 markPending，重试成功后要补一条「修改房源 成功」，
                // 否则操作日志里这次动作只剩任务中心、没有最终结果。
                if !hadPending && item.title == "修改房源" {
                    BackupLogStore.log(category: "房源", action: "修改房源", result: "成功",
                                       detail: item.detail ?? "已保存到服务器",
                                       room: key, cloud: true)
                }
                completed.insert(key)
            } catch {
                failures.append(key)
            }
        }
        try? ctx.save()
        if pauseIfNeeded(item, completedKeys: completed, done: completed.count, total: total) { return }
        if !missing.isEmpty {
            completion(.failure(message: "这几套本地已经不存在（\(missing.joined(separator: "、"))），已清掉待传标记；请确认是否已被删"))
        } else if failures.isEmpty {
            completion(.success(note: "已传到服务器 \(completed.count) 套"))
        } else {
            completion(.failure(message: "这几套没传上：\(failures.joined(separator: "、"))"))
        }
    }

    private func retryMedia(_ item: TaskRecord, completion: @escaping (TaskRetryOutcome) -> Void) async {
        guard let ctx = houseContext else {
            completion(.failure(message: "数据容器不可用，请重进 App 再试")); return
        }
        let local = (try? ctx.fetch(FetchDescriptor<House>())) ?? []
        var byKey: [String: House] = [:]
        for h in local where !h.isTrashed { byKey[h.mediaRoomKey] = h }
        var failures: [String] = []
        var missingFiles: [String] = []
        var completed = Set(item.checkpoint?.completedKeys ?? [])
        let total = max(1, item.roomKeys.count)
        for (index, key) in item.roomKeys.enumerated() {
            if completed.contains(key) { continue }
            if pauseIfNeeded(item, completedKeys: completed, done: index, total: total) { return }
            guard let house = byKey[key] else {
                missingFiles.append("\(key)（本地房源不存在）")
                continue
            }
            let files = house.mediaItems.map { ShareMediaFile(name: $0.fileName, kind: $0.kind) }
            guard !files.isEmpty else { continue }
            do {
                for media in files {
                    let fileCheckpoint = "\(key)|\(media.name)"
                    if completed.contains(fileCheckpoint) { continue }
                    if pauseIfNeeded(item, completedKeys: completed, done: index, total: total) { return }
                    let localURL = MediaStore.url(for: media.name, roomKey: key)
                    guard FileManager.default.fileExists(atPath: localURL.path) else {
                        // 本地文件已失：清队列条目，但最后必须如实报失败。
                        HouseMediaUploadQueue.remove(roomKey: key, fileName: media.name)
                        missingFiles.append("\(key)/\(media.name)")
                        continue
                    }
                    _ = try await HouseRepository.shared.uploadMedia(
                        roomKey: key, fileName: media.name, kind: media.kind, fileURL: localURL)
                    // 只把这条任务里的文件从待上传登记簿摘掉，别一把清空（同房其他文件可能还没传）
                    HouseMediaUploadQueue.remove(roomKey: key, fileName: media.name)
                    completed.insert(fileCheckpoint)
                }
                // 媒体传完后补推房源引用；账本补写失败不判整房失败，提示再点一次
                do {
                    _ = try await HouseRepository.shared.push(house)
                    SyncFailStore.clear(key)
                    completed.insert(key)
                } catch {
                    failures.append("\(key)（媒体已传上，账本没写上）")
                }
            } catch {
                failures.append("\(key)：\(String(describing: error))")
            }
        }
        if pauseIfNeeded(item, completedKeys: completed, done: completed.count, total: total) { return }
        if !missingFiles.isEmpty {
            completion(.failure(message: "有 \(missingFiles.count) 个文件本地已找不到（\(missingFiles.prefix(3).joined(separator: "、"))），已从待传队列移除"))
        } else if failures.isEmpty {
            completion(.success(note: "媒体已全部传完"))
        } else {
            completion(.failure(message: "这几套媒体没传上：\(failures.joined(separator: "；"))"))
        }
    }
}

// MARK: - 房源页顶部任务条（没有任务时一个元素都不占；点条进中心）

struct TaskStrip: View {
    @ObservedObject var center = SyncTaskCenter.shared
    @State private var openCenter = false

    var body: some View {
        // v2.50：总刷新/整次同步不再在顶栏另起一条进度条（会和刷新按钮、悬浮胶囊一起出现三处转圈），
        // 只保留任务中心的真实任务条。
        Group {
            if center.hasAnything {
            Button {
                openCenter = true
            } label: {
                HStack(spacing: 8) {
                    if let first = center.running.first {
                        if first.state == .paused {
                            Image(systemName: "pause.circle.fill")
                                .font(.footnote).foregroundColor(.orange)
                        } else {
                            ProgressView().controlSize(.small)
                        }
                        Text(first.title).font(.footnote.weight(.semibold))
                        if first.state == .paused {
                            Text("已暂停").font(.caption2).foregroundColor(.orange)
                        } else if first.total > 1 {
                            Text(first.percentText).font(.caption2).foregroundColor(.secondary)
                        }
                    } else {
                        Image(systemName: "exclamationmark.circle.fill")
                            .font(.footnote).foregroundColor(.orange)
                        Text("\(center.failed.count) 项待处理，点这里查看")
                            .font(.footnote.weight(.semibold))
                    }
                    Spacer()
                    Image(systemName: "chevron.right").font(.caption2).foregroundColor(.secondary)
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 8)
                .background(Color(.secondarySystemBackground))
            }
            .buttonStyle(.plain)
            .sheet(isPresented: $openCenter) {
                TaskCenterView()
            }
            }
        }
    }
}

// MARK: - 任务中心全页

/// b31：任务中心的“本地房源”候选。
/// - localOnly：本机有、服务器没有（首次新增/从未上传）
/// - mediaGap：服务器有这套房的账本，但媒体比本机少（可把本机媒体补上去）
struct LocalHouseSyncCandidate: Identifiable {
    enum Kind { case localOnly, mediaGap }
    let roomKey: String
    let kind: Kind
    let detail: String
    let missingFileNames: [String]
    var id: String { roomKey + "-" + String(describing: kind) }
}

struct TaskCenterView: View {
    @ObservedObject private var center = SyncTaskCenter.shared
    @Environment(\.houseModelContext) private var houseModelContext
    // b68：失败任务只留「重试」「删除」；删除前统一二次确认。
    @State private var revokeTarget: TaskRecord?
    // b31：本地房源候选（只在任务中心展示，用户点同步才会上传）
    @State private var localCandidates: [LocalHouseSyncCandidate] = []
    @State private var candidateLoading = false
    @State private var candidateError: String?
    @State private var syncingCandidateKeys = Set<String>()
    // b44：操作日志、批量导入从房源页右上角收进任务中心，任务中心成为统一入口。
    @State private var showLogs = false
    @State private var showBatchImport = false

    var body: some View {
        NavigationStack {
            List {
                Section {
                    Button {
                        showLogs = true
                    } label: {
                        Label("操作日志", systemImage: "list.bullet.rectangle")
                    }
                    Button {
                        showBatchImport = true
                    } label: {
                        Label("批量导入房源", systemImage: "square.and.arrow.down.on.square")
                    }
                } header: {
                    Text("工具入口")
                } footer: {
                    Text("操作日志看本机与服务器的每一步改动；批量导入支持清单、媒体包和扫描补录。")
                }

                Section {
                    HStack(spacing: 10) {
                        taskStat("进行中", center.running.count, .themeAccent)
                        taskStat("待处理", center.failed.count, .orange)
                        taskStat("最近完成", completedActions.count, .green)
                    }
                    .padding(.vertical, 3)
                } footer: {
                    Text("进行中显示转码/上传进度和网速。最近完成只留新增房源、修改房源，每条只显示动作、内容、房号。")
                }

                if !center.running.isEmpty {
                    Section("进行中 / 已暂停") {
                        ForEach(center.running) { record in
                            VStack(alignment: .leading, spacing: 6) {
                                TaskRowView(record: record)
                                HStack(spacing: 10) {
                                    if record.state == .paused {
                                        Button {
                                            center.resume(id: record.id)
                                        } label: {
                                            Label("继续", systemImage: "play.circle.fill")
                                                .font(.footnote.weight(.semibold))
                                                .frame(maxWidth: .infinity)
                                                .padding(.vertical, 7)
                                                .background(Color.themeAccent.opacity(0.12))
                                                .foregroundColor(.themeAccent)
                                                .clipShape(RoundedRectangle(cornerRadius: 8))
                                        }
                                        .buttonStyle(.plain)
                                    } else if record.state == .running && record.isPausable {
                                        Button {
                                            center.requestPause(id: record.id)
                                        } label: {
                                            Label(record.pauseRequested == true ? "正在暂停…" : "暂停",
                                                  systemImage: record.pauseRequested == true
                                                    ? "hourglass" : "pause.circle")
                                                .font(.footnote.weight(.semibold))
                                                .frame(maxWidth: .infinity)
                                                .padding(.vertical, 7)
                                                .background(Color.orange.opacity(0.12))
                                                .foregroundColor(.orange)
                                                .clipShape(RoundedRectangle(cornerRadius: 8))
                                        }
                                        .buttonStyle(.plain)
                                        .disabled(record.pauseRequested == true)
                                    }
                                    // 撤回流程中的任务不再显示「取消上传」，避免重复操作
                                    if record.isHouseUpload == true
                                        && record.note != "正在撤回…" {
                                        Button(role: .destructive) {
                                            center.requestCancel(id: record.id)
                                        } label: {
                                            Label("取消上传", systemImage: "xmark.circle")
                                                .font(.footnote.weight(.medium))
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
                Section {
                    if !HouseServerMode.ready {
                        Text("未接入服务器；接入后这里会列出仅本机和可补媒体的房源。")
                            .font(.footnote).foregroundColor(.secondary)
                    } else if candidateLoading {
                        HStack(spacing: 8) {
                            ProgressView().controlSize(.small)
                            Text("正在核对本机与服务器房源…").font(.footnote).foregroundColor(.secondary)
                        }
                    } else if let candidateError {
                        Text(candidateError).font(.footnote).foregroundColor(.red)
                    } else if localCandidates.isEmpty {
                        Text("本机房源都已同步到服务器，没有待上传项。")
                            .font(.footnote).foregroundColor(.secondary)
                    } else {
                        ForEach(localCandidates) { item in
                            VStack(alignment: .leading, spacing: 8) {
                                HStack(spacing: 8) {
                                    Image(systemName: item.kind == .localOnly ? "internaldrive" : "photo.badge.plus")
                                        .foregroundColor(.themeAccent)
                                    Text(item.roomKey).font(.subheadline.weight(.semibold))
                                    Spacer()
                                    Text(item.kind == .localOnly ? "仅本机" : "可补媒体")
                                        .font(.caption2.weight(.medium))
                                        .padding(.horizontal, 7).padding(.vertical, 3)
                                        .background((item.kind == .localOnly ? Color.orange : Color.blue).opacity(0.14))
                                        .foregroundColor(item.kind == .localOnly ? .orange : .blue)
                                        .clipShape(Capsule())
                                }
                                Text(item.detail).font(.caption2).foregroundColor(.secondary)
                                Button {
                                    syncLocalCandidate(item)
                                } label: {
                                    HStack(spacing: 6) {
                                        if syncingCandidateKeys.contains(item.roomKey) {
                                            ProgressView().controlSize(.small)
                                                    Text("正在上传…")
                                        } else {
                                            Image(systemName: "arrow.up.circle")
                                            Text(item.kind == .localOnly ? "同步到服务器" : "补传媒体到服务器")
                                        }
                                    }
                                    .font(.footnote.weight(.medium))
                                    .frame(maxWidth: .infinity)
                                    .padding(.vertical, 7)
                                    .background(Color.themeAccent.opacity(0.12))
                                    .foregroundColor(.themeAccent)
                                    .clipShape(RoundedRectangle(cornerRadius: 8))
                                }
                                .buttonStyle(.plain)
                                .disabled(syncingCandidateKeys.contains(item.roomKey))
                            }
                        }
                    }
                } header: {
                    HStack {
                        Text("本地房源（未上传）")
                        Spacer()
                        if HouseServerMode.ready {
                            Button {
                                Task { await loadLocalCandidates() }
                            } label: {
                                Image(systemName: "arrow.clockwise")
                            }
                            .font(.caption)
                            .disabled(candidateLoading)
                        }
                    }
                } footer: {
                    Text("服务器没有的本地房源、或服务器有账本但缺媒体的房源会列在这里；点同步后才会上传，不会自动传。")
                }

                if !center.failed.isEmpty {
                    Section {
                        ForEach(center.failed) { record in
                            VStack(alignment: .leading, spacing: 6) {
                                TaskRowView(record: record)
                                // b68：失败任务只给两个按钮。撤回没完成的，点「重试」继续撤回；
                                // 「删除」按任务自带的 rollback 撤回本次动作，不再有“更多”菜单。
                                let continueRevoke = record.rollback != nil
                                    && (record.failure.contains("撤回") || record.failure.contains("取消未完全"))
                                HStack(spacing: 10) {
                                    Button {
                                        if continueRevoke {
                                            center.revoke(id: record.id, houseContext: houseModelContext)
                                        } else {
                                            center.retry(id: record.id)
                                        }
                                    } label: {
                                        Label("重试", systemImage: "arrow.clockwise")
                                            .font(.subheadline.weight(.semibold))
                                            .frame(maxWidth: .infinity)
                                            .padding(.vertical, 8)
                                            .background(Color.themeAccent.opacity(0.12))
                                            .foregroundColor(.themeAccent)
                                            .clipShape(RoundedRectangle(cornerRadius: 8))
                                    }
                                    .buttonStyle(.plain)
                                    Button(role: .destructive) {
                                        revokeTarget = record
                                    } label: {
                                        Label("删除", systemImage: "trash")
                                            .font(.subheadline.weight(.semibold))
                                            .frame(maxWidth: .infinity)
                                            .padding(.vertical, 8)
                                            .background(Color.red.opacity(0.10))
                                            .foregroundColor(.red)
                                            .clipShape(RoundedRectangle(cornerRadius: 8))
                                    }
                                    .buttonStyle(.plain)
                                }
                            }
                        }
                    } header: {
                        Text("待处理（不会自动重试，点重试才继续）")
                    }
                }
                if !completedActions.isEmpty {
                    Section {
                        ForEach(completedActions) { record in
                            CompletedActionRow(record: record)
                        }
                    } header: {
                        HStack {
                            Text("最近完成")
                            Spacer()
                            Button("清空") { center.clearDone() }
                                .font(.caption)
                        }
                    }
                }
                if !center.hasAnything && completedActions.isEmpty {
                    Section {
                        VStack(spacing: 8) {
                            Image(systemName: "checkmark.circle.fill")
                                .font(.system(size: 38)).foregroundColor(.green)
                            Text("没有任务").font(.headline)
                            Text("这里会记录同步、上传、下载、删除和重试任务；失败或中断的任务会留在「待处理」，不会悄悄丢掉。")
                                .font(.footnote).foregroundColor(.secondary)
                        }
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 30)
                    }
                }
            }
            .onAppear {
                Task { await loadLocalCandidates() }
            }
            .sheet(isPresented: $showLogs) { BackupLogsView() }
            .sheet(isPresented: $showBatchImport) { HouseBatchImportView() }
            .navigationTitle("任务中心")
            .navigationBarTitleDisplayMode(.inline)
            .confirmationDialog("删除这条任务？",
                                isPresented: Binding(
                                    get: { revokeTarget != nil },
                                    set: { if !$0 { revokeTarget = nil } }
                                ),
                                presenting: revokeTarget) { target in
                Button("删除", role: .destructive) {
                    if target.kind == .cloudDelete {
                        // 删除房源失败的任务：按删除方向把服务器/本机残留清干净后再移除任务，
                        // 绝不走撤回把房源复活。
                        center.retry(id: target.id)
                    } else if target.rollback != nil {
                        center.revoke(id: target.id, houseContext: houseModelContext)
                    } else {
                        center.purge(id: target.id)
                    }
                    revokeTarget = nil
                }
                Button("取消", role: .cancel) { revokeTarget = nil }
            } message: { target in
                Text(target.kind == .cloudDelete
                     ? "会按删除方向把服务器和本机残留清干净，再把任务移除；不会恢复房源。"
                     : (target.rollback != nil
                        ? "会删除这条任务，并把本次动作在本地和服务器上的改动一起撤回。"
                        : "这条旧任务没有回滚快照，只删除任务记录，不会改房源数据。"))
            }
        }
    }

    private var completedActions: [TaskRecord] {
        center.done.filter { $0.title == "新增房源" || $0.title == "修改房源" }
    }

    private func taskStat(_ title: String, _ count: Int, _ color: Color) -> some View {
        VStack(spacing: 2) {
            Text("\(count)").font(.system(size: 18, weight: .bold)).foregroundColor(color)
            Text(title).font(.caption2).foregroundColor(.secondary)
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, 6)
        .background(color.opacity(0.08))
        .clipShape(RoundedRectangle(cornerRadius: 9))
    }

    // MARK: - b31 本地房源 / 补媒体

    @MainActor
    private func loadLocalCandidates() async {
        guard HouseServerMode.ready else {
            localCandidates = []
            return
        }
        candidateLoading = true
        candidateError = nil
        defer { candidateLoading = false }
        do {
            let remote = try await HouseRemoteClient.shared.listHouses(since: nil)
            let remoteByKey = Dictionary(remote.houses.map { ($0.roomKey, $0) },
                                         uniquingKeysWith: { a, _ in a })
            let pending = Set(HouseRepository.shared.pendingKeys())
            var result: [LocalHouseSyncCandidate] = []
            for h in HouseRepository.shared.fetchAllSorted() {
                let key = h.mediaRoomKey
                guard !h.isTrashed, !pending.contains(key) else { continue }
                if let r = remoteByKey[key], !r.trashed {
                    // b32：按本地映射后的文件名比对，避免服务器把 .mov 统一成 .mp4 后
                    // 同一份视频被误判成“本地多出、缺媒体”。
                    let remoteNames = Set((r.media ?? []).map {
                        MediaNaming.canonicalKey(
                            HouseSyncEngine.localFileName(objectKey: $0.objectKey,
                                                          kind: $0.kind,
                                                          roomKey: r.roomKey))
                    })
                    let missing = h.mediaItems.filter {
                        !remoteNames.contains(MediaNaming.canonicalKey($0.fileName))
                    }
                    if !missing.isEmpty {
                        result.append(LocalHouseSyncCandidate(
                            roomKey: key, kind: .mediaGap,
                            detail: "服务器账本已有，缺失 \(missing.count) 个媒体，可补传到服务器",
                            missingFileNames: missing.map { $0.fileName }))
                    }
                } else if h.cloudStatus == .local, !HouseServerMissingStore.contains(key) {
                    result.append(LocalHouseSyncCandidate(
                        roomKey: key, kind: .localOnly,
                        detail: "仅本机有，服务器没有；含 \(h.mediaItems.count) 个媒体",
                        missingFileNames: h.mediaItems.map { $0.fileName }))
                }
            }
            localCandidates = result.sorted { $0.roomKey < $1.roomKey }
        } catch {
            candidateError = "核对本地房源失败：\(error.localizedDescription)"
            localCandidates = []
        }
    }

    @MainActor
    private func syncLocalCandidate(_ item: LocalHouseSyncCandidate) {
        guard let ctx = houseModelContext else {
            candidateError = "房源数据容器不可用"
            return
        }
        guard !syncingCandidateKeys.contains(item.roomKey) else { return }
        guard let house = HouseRepository.shared.fetch(roomKey: item.roomKey) else {
            candidateError = "本机已找不到 \(item.roomKey)"
            Task { await loadLocalCandidates() }
            return
        }
        syncingCandidateKeys.insert(item.roomKey)
        let action = item.kind == .localOnly ? "新增房源" : "补传媒体"
        // 先把要补的媒体放进上传队列；flush 会先传媒体、再提交账本引用。
        for name in item.missingFileNames {
            if let media = house.mediaItems.first(where: { $0.fileName == name }) {
                HouseMediaUploadQueue.enqueue(roomKey: item.roomKey,
                                              fileName: media.fileName, kind: media.kind)
            }
        }
        HouseRepository.shared.markPending(
            item.roomKey, action: action, detail: item.detail,
            changedFields: item.kind == .mediaGap ? [] : nil)
        Task {
            defer { Task { @MainActor in syncingCandidateKeys.remove(item.roomKey) } }
            _ = await HousePendingUploader.shared.flush(context: ctx, onlyKeys: [item.roomKey])
            let pendingLeft = HouseRepository.shared.pendingKeys().contains(item.roomKey)
            let mediaLeft = HouseMediaUploadQueue.pendingItems().contains { $0.roomKey == item.roomKey }
            let conflictLeft = HouseConflictStore.has(item.roomKey)
            if conflictLeft {
                center.reportFailure(
                    kind: .pushUp, title: "房源字段冲突待处理",
                    roomKeys: [item.roomKey],
                    failure: "\(item.roomKey) 有字段被其他账号改过；自动同步已暂停，请在房源编辑页选择“覆盖服务器”或“放弃本机”",
                    files: item.missingFileNames)
                BackupLogStore.log(category: "房源", action: action, result: "冲突",
                                   detail: "\(item.detail)；字段冲突待用户选择，未自动覆盖",
                                   room: item.roomKey, cloud: false)
            } else if pendingLeft || mediaLeft {
                HouseRepository.shared.markPending(
                    item.roomKey, action: action, detail: item.detail,
                    changedFields: item.kind == .mediaGap ? [] : nil)
                center.reportFailure(
                    kind: .pushUp, title: item.kind == .localOnly ? "同步本地房源" : "补传服务器媒体",
                    roomKeys: [item.roomKey],
                    failure: "\(item.roomKey) 上传中断（网络不通或服务器未连接），本机内容已保留，点重试",
                    files: item.missingFileNames)
                BackupLogStore.log(category: "房源", action: action, result: "待同步",
                                   detail: "\(item.detail)；上传中断，已挂任务中心",
                                   room: item.roomKey, cloud: false)
            } else {
                if let h = HouseRepository.shared.fetch(roomKey: item.roomKey) {
                    h.cloudStatus = .both
                    try? HouseRepository.shared.save()
                }
                BackupLogStore.log(category: "房源", action: action, result: "成功",
                                   detail: item.detail, room: item.roomKey, cloud: true)
                NotificationCenter.default.post(name: HouseListView.houseStoreChanged, object: nil)
            }
            await loadLocalCandidates()
        }
    }
}

/// b68：最近完成只显示三项——动作、内容、房号。
struct CompletedActionRow: View {
    let record: TaskRecord

    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack(spacing: 7) {
                Image(systemName: record.title == "新增房源" ? "plus.circle.fill" : "pencil.circle.fill")
                    .font(.subheadline)
                    .foregroundColor(.green)
                Text(record.title).font(.subheadline.weight(.semibold))
            }
            Text("内容：" + ((record.detail?.isEmpty == false) ? record.detail! : "已同步"))
                .font(.caption2).foregroundColor(.secondary)
            Text("房号：" + record.roomKeys.joined(separator: "、"))
                .font(.caption2).foregroundColor(.secondary)
        }
        .padding(.vertical, 3)
    }
}

/// 统一行组件（顶部条 / 中心 / 其他页面复用同一个）
struct TaskRowView: View {
    let record: TaskRecord

    /// b29：待同步卡直接读登记簿里的最新改动，旧任务也能显示“改了什么”
    private var failureText: String {
        if record.kind == .pushUp, let key = record.roomKeys.first,
           let change = HousePendingRegistry.change(for: key), !change.detail.isEmpty {
            return change.detail
        }
        if record.rollback?.scene == .newHouse {
            if record.failure.contains("账本") { return "新房已建，账本待重试" }
            if record.failure.contains("媒体") || record.failure.contains("没传完") {
                return "新房已建，媒体待重试"
            }
            return "新房未建成，点重试继续"
        }
        return record.failure
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                Image(systemName: record.kind.iconName)
                    .font(.subheadline)
                    .foregroundColor(record.state == .failed ? .orange : .themeAccent)
                Text(record.title).font(.subheadline.weight(.semibold))
                Spacer()
                switch record.state {
                case .running: Text(record.percentWithSpeedText).font(.caption2).foregroundColor(.secondary)
                case .paused: Text("已暂停").font(.caption2).foregroundColor(.orange)
                case .failed: Text("待处理").font(.caption2).foregroundColor(.orange)
                case .finished: Text("已完成").font(.caption2).foregroundColor(.green)
                case .cancelled: Text("已取消").font(.caption2).foregroundColor(.secondary)
                }
            }
            if record.state == .running {
                ProgressView(value: record.fraction)
                if !record.note.isEmpty {
                    Text(record.note).font(.caption2).foregroundColor(.secondary)
                }
                Text("请勿退出 App").font(.caption2.weight(.medium)).foregroundColor(.orange)
                if let detail = record.detail, !detail.isEmpty {
                    Text("进度：\(detail)").font(.caption2).foregroundColor(.secondary)
                }
            } else if record.state == .paused {
                ProgressView(value: record.fraction)
                    .tint(.orange)
                Text("已完成 \(record.done)/\(record.total) · 点「继续」从断点接着跑")
                    .font(.caption2).foregroundColor(.orange)
                Text("请勿退出 App").font(.caption2.weight(.medium)).foregroundColor(.orange)
                if !record.note.isEmpty {
                    Text(record.note).font(.caption2).foregroundColor(.secondary)
                }
                if let detail = record.detail, !detail.isEmpty {
                    Text("已保存进度：\(detail)").font(.caption2).foregroundColor(.secondary)
                }
            } else if record.state == .failed {
                if let detail = record.detail, !detail.isEmpty {
                    Text("内容：\(detail)").font(.caption2).foregroundColor(.secondary)
                }
                Text(failureText).font(.caption2).foregroundColor(.secondary)
            } else if record.state == .cancelled {
                Text(failureText).font(.caption2).foregroundColor(.secondary)
            } else {
                if let detail = record.detail, !detail.isEmpty {
                    Text("内容：\(detail)").font(.caption2).foregroundColor(.secondary)
                }
                if let result = record.result, !result.isEmpty {
                    Text("结果：\(result)").font(.caption2).foregroundColor(.themeAccentDark)
                } else if !record.note.isEmpty {
                    Text("结果：\(record.note)").font(.caption2).foregroundColor(.secondary)
                }
            }
            if !record.roomKeys.isEmpty {
                Text("房源：\(record.roomKeys.prefix(8).joined(separator: "、"))")
                    .font(.caption2).foregroundColor(.secondary)
            }
            if record.state == .running || record.state == .paused {
                HStack(spacing: 6) {
                    if let source = record.source, !source.isEmpty {
                        Text(source)
                    }
                    Text(record.kind.displayName)
                    Text(record.createdAt.formatted(date: .abbreviated, time: .shortened))
                }
                .font(.system(size: 9))
                .foregroundColor(.themeText3)
            }
        }
        .padding(.vertical, 2)
    }
}
