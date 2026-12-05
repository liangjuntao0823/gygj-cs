//
//  MeterStore.swift
//  公寓管家 · 电表板块本地存储与设置
//  清单文件：Documents/Meters/meters.json（换机/恢复时随备份包还原）
//

import Foundation
import SwiftUI
import UIKit

@MainActor
final class MeterStore: ObservableObject {

    static let shared = MeterStore()

    @Published var meters: [MeterLedger] = []
    @Published var settings: MeterSettings = .default
    @Published var wechatId: String = ""      // 官方接口会话标识（index 接口返回），仅内存使用不落日志
    @Published var cloudStatusText: String = "" // 云端值守最近同步状态（电表设置页展示）
    @Published var cloudBusy: Bool = false      // 云端同步/快照拉取进行中

    private let fileURL: URL
    private let settingsURL: URL
    private var suppressCloudPush = false       // 应用云端快照落盘期间抑制反向同步钩子

    private init() {
        let dir = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Meters", isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        fileURL = dir.appendingPathComponent("meters.json")
        settingsURL = dir.appendingPathComponent("settings.json")
        load()
    }

    // MARK: - 加载 / 保存

    private func load() {
        // 先按未配置处理；只有读到有效的 settings.json 且地址非空才置 true，
        // 避免文件缺失/损坏时沿用上一次的已配置标记。
        SharedBridge.defaults.set(false, forKey: MeterCloudConfig.endpointConfiguredKey)
        do {
            if let data = try? Data(contentsOf: fileURL) {
                meters = try JSONDecoder().decode([MeterLedger].self, from: data)
            }
            if let data = try? Data(contentsOf: settingsURL) {
                settings = try JSONDecoder().decode(MeterSettings.self, from: data)
            }
            // 非 MainActor 的 CloudOps/分享扩展需要读服务器地址：设置加载后同步到共享区。
            SharedBridge.defaults.set(settings.cloudEndpoint, forKey: MeterCloudConfig.endpointCacheKey)
            SharedBridge.defaults.set(settings.cloudEndpoint, forKey: SharedBridge.kEndpoint)
            SharedBridge.defaults.set(!(settings.cloudEndpointRaw ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                                      forKey: MeterCloudConfig.endpointConfiguredKey)
            if settings.openId.isEmpty, let link = parseOpenId(from: settings.queryLink) {
                settings.openId = link
            }
        } catch {
            // 配置文件损坏则回退默认，不清除用户文件
        }
    }

    func saveMeters() {
        do {
            let data = try JSONEncoder().encode(meters)
            try data.write(to: fileURL, options: .atomic)
        } catch {
            // 本地写失败静默，功能继续用内存
        }
        // 清单变化（新增/删除/备注/置顶；云端快照合并时 suppressCloudPush=true 跳过，避免回环 PUT）
        if !suppressCloudPush {
            MeterCloudSync.shared.scheduleAfterChange(store: self)
        }
    }

    func saveSettings() {
        do {
            let data = try JSONEncoder().encode(settings)
            try data.write(to: settingsURL, options: .atomic)
            SharedBridge.defaults.set(settings.cloudEndpoint, forKey: MeterCloudConfig.endpointCacheKey)
            SharedBridge.defaults.set(settings.cloudEndpoint, forKey: SharedBridge.kEndpoint)
            SharedBridge.defaults.set(!(settings.cloudEndpointRaw ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                                      forKey: MeterCloudConfig.endpointConfiguredKey)
        } catch {
        }
        // v1.95：设置变化后立即按新开关/间隔重建定时器
        startAutoRefreshIfNeeded()
        // 云端值守：开关/阈值/链接/提醒项变化后防抖全量同步；关闭开关时补发 enabled=false
        MeterCloudSync.shared.scheduleAfterChange(store: self)
    }

    // MARK: - v1.95 全局电表盯防定时器（v2.4：取消「启动即补刷」）
    // 说明：autoRefreshEnabled 开启时，App 前台运行期间按 autoRefreshMinutes 间隔自动刷新电表并保存；
    // iOS 系统限制 App 被杀后无法后台执行——App 下次打开不会自动补刷（v2.4 起），
    // 总刷新仅手动按钮/下拉刷新，或设置页开启定时刷新后按间隔执行。
    // 低电量告警由服务器云端轮询经 Bark 推送；App 不能常驻后台，本机本地通知只作为历史遗留开关，不再触发。

    private var refreshTimer: Timer?

    /// 按当前设置启动/重启定时器（设置页保存、App 启动时调用）
    func startAutoRefreshIfNeeded() {
        stopAutoRefresh()
        guard settings.autoRefreshEnabled else { return }
        let minutes = max(10, settings.autoRefreshMinutes)
        refreshTimer = Timer.scheduledTimer(withTimeInterval: TimeInterval(minutes * 60), repeats: true) { [weak self] _ in
            guard let self else { return }
            Task { @MainActor in
                await self.autoRefreshOnce()
            }
        }
        // v2.4：不再「启动即先补刷一次」——避免打开 App 就自动全量刷新（用户要求：总刷新仅手动或定时）
    }

    func stopAutoRefresh() {
        refreshTimer?.invalidate()
        refreshTimer = nil
    }

    /// 静默自动刷新一轮（成功保存，失败等下一轮，不打扰用户），返回成功刷新台数
    @discardableResult
    private func autoRefreshOnce() async -> Int {
        return await refreshNow()
    }

    /// v1.96：AI 工具调用入口——立即刷新全部电表，返回成功台数（0 表示无清单或接口失败）
    @MainActor
    func refreshNow() async -> Int {
        guard !meters.isEmpty else { return 0 }
        let provider: MeterQuerying
        switch settings.provider {
        case .webView: provider = MeterWebViewProvider.shared
        default: provider = MeterQueryService.shared
        }
        do {
            let outcome = try await provider.refreshAll(store: self) { _, _, _ in }
            if outcome.okCount > 0 { saveMeters() }
            return outcome.okCount
        } catch {
            return 0
        }
    }

    // MARK: - 查询链接（设置页自定义更换入口）

    /// 从官方查询链接中解析 openId（链接形如 http://wy.mlh-china.com/electricmeter/?openId=xxx）
    func parseOpenId(from link: String) -> String? {
        guard let comps = URLComponents(string: link.trimmingCharacters(in: .whitespacesAndNewlines)) else { return nil }
        return comps.queryItems?.first(where: { $0.name == "openId" })?.value
    }

    func applyQueryLink(_ link: String) {
        let trimmed = link.trimmingCharacters(in: .whitespacesAndNewlines)
        settings.queryLink = trimmed
        settings.openId = parseOpenId(from: trimmed) ?? settings.openId
        saveSettings()
    }

    /// 更换微信身份（换微信换链接）时一键清空会话与绑定，避免旧 openId 串数据
    func resetSession() {
        wechatId = ""
        // 保留电表清单（用户号本身不变），仅清会话，下次刷新自动重建会话
        saveSettings()
    }

    // MARK: - 清单操作（电表管理页使用）

    func upsert(_ ledger: MeterLedger) {
        if let idx = meters.firstIndex(where: { $0.uid == ledger.uid }) {
            meters[idx] = ledger
        } else {
            meters.append(ledger)
        }
        saveMeters()
    }

    func remove(uid: String) {
        meters.removeAll { $0.uid == uid }
        saveMeters()
    }

    /// v2.39：置顶 / 取消置顶（置顶数量不设上限，置顶项永远排在列表最前）
    func togglePin(uid: String) {
        guard let idx = meters.firstIndex(where: { $0.uid == uid }) else { return }
        meters[idx].pinned = meters[idx].isPinned ? nil : true
        saveMeters()
    }

    func updateRoom(uid: String, room: String) {
        guard let idx = meters.firstIndex(where: { $0.uid == uid }) else { return }
        meters[idx].room = room.trimmingCharacters(in: .whitespacesAndNewlines)
        saveMeters()
    }

    func applyQueryResult(uid: String, result: MeterQueryResult) {
        guard let idx = meters.firstIndex(where: { $0.uid == uid }) else { return }
        meters[idx].shengyu = Double(result.shengyu) ?? meters[idx].shengyu
        meters[idx].leiji = Double(result.leiji) ?? meters[idx].leiji
        meters[idx].zhuangtai = result.zhuangtai.isEmpty ? meters[idx].zhuangtai : result.zhuangtai
        meters[idx].shijian = result.shijian.isEmpty ? meters[idx].shijian : result.shijian
        meters[idx].lastRefresh = Date()
        appendHistory(uid: uid, s: meters[idx].shengyu, l: meters[idx].leiji)
        saveMeters()
    }

    /// 用电趋势：每次成功刷新追加一个快照，每户最多保留 200 条（v2.2：原 80；旧数据无 history 字段则初始化）
    private func appendHistory(uid: String, s: Double, l: Double) {
        guard let idx = meters.firstIndex(where: { $0.uid == uid }) else { return }
        var hist = meters[idx].history ?? []
        let now = Date().timeIntervalSince1970
        // 与最后一条间隔过短（< 30 秒）视为同一次刷新，更新该条而非新增
        if let last = hist.last, now - last.t < 30 {
            hist[hist.count - 1] = MeterHistoryPoint(t: now, s: s, l: l)
        } else {
            hist.append(MeterHistoryPoint(t: now, s: s, l: l))
            if hist.count > 200 { hist.removeFirst(hist.count - 200) }
        }
        meters[idx].history = hist
    }

    /// 一键导入：把云端绑定列表（去重、保留备注）并入清单
    func importBindings(_ uids: [String]) {
        var changed = false
        for uid in uids where !uid.isEmpty {
            if !meters.contains(where: { $0.uid == uid }) {
                meters.append(MeterLedger(uid: uid))
                changed = true
            }
        }
        if changed { saveMeters() }
    }

}

// MARK: - 云端值守：看板快照合并（#236 双模式）

extension MeterStore {
    /// 电表首页出现时调用：仅“云端值守”开启才自动拉取云端快照（3s 仅去重同次进入的重复回调）；关闭时直接返回，完全保持手动模式。
    func cloudBoardAppearRefresh() async {
        await MeterCloudSync.shared.pullSnapshotIfNeeded(store: self, force: false)
    }

    /// 合并服务器最近一轮值守快照：只更新本机清单已存在的户号；云端成功时间明显更旧时不覆盖本地刚刷新的值。
    func applyCloudSnapshot(_ rows: [MeterCloudMeter]) {
        guard !rows.isEmpty else { return }
        suppressCloudPush = true
        defer { suppressCloudPush = false }
        var changed = false
        for row in rows {
            guard let idx = meters.firstIndex(where: { $0.uid == row.uid }) else { continue }
            let cloudTs = row.lastOkTs ?? 0
            let localTs = meters[idx].lastRefresh?.timeIntervalSince1970 ?? 0
            // 刷新记录先并进来：即使云端最近读数比本机旧，服务器历史也仍然值得保留；
            // 这样 App 打开电表管理时，换机/重装后也能看到服务器那 200 条刷新记录。
            mergeCloudHistory(idx: idx, cloud: row.history ?? [])
            // 2 秒容差：云端快照比本地最新刷新还旧时，保留本地值，避免旧云数据回盖
            if cloudTs > 0, localTs > 0, cloudTs + 2 < localTs { changed = true; continue }
            if let s = row.shengyu, s > 0 { meters[idx].shengyu = s }
            if let l = row.leiji { meters[idx].leiji = l }
            if let z = row.zhuangtai, !z.isEmpty { meters[idx].zhuangtai = z }
            if let t = row.shijian, !t.isEmpty { meters[idx].shijian = t }
            if cloudTs > 0 { meters[idx].lastRefresh = Date(timeIntervalSince1970: cloudTs) }
            changed = true
        }
        if changed { saveMeters() }
    }

    /// 服务器刷新记录并进本机：按时间戳去重、统一升序、同刻以服务器值为准，最多 200 条。
    private func mergeCloudHistory(idx: Int, cloud: [MeterHistoryPoint]) {
        guard !cloud.isEmpty else { return }
        var merged = Dictionary<Int, MeterHistoryPoint>(minimumCapacity: 220)
        for p in (meters[idx].history ?? []) {
            merged[Int((p.t * 1000).rounded())] = p
        }
        for p in cloud where p.t > 0 {
            merged[Int((p.t * 1000).rounded())] = p
        }
        var ordered = merged.values.sorted { $0.t < $1.t }
        if ordered.count > 200 { ordered.removeFirst(ordered.count - 200) }
        meters[idx].history = ordered
    }
}

// MARK: - 云端值守同步（#235：设置权威在 App，服务器只负责执行轮询；长期令牌仅存钥匙串）

struct MeterCloudMeter: Codable {
    let uid: String
    let room: String?
    let shengyu: Double?
    let leiji: Double?
    let zhuangtai: String?
    let shijian: String?
    let lastOkTs: Double?
    let history: [MeterHistoryPoint]?
    enum CodingKeys: String, CodingKey {
        case uid, room, shengyu, leiji, zhuangtai, shijian, history
        case lastOkTs = "last_ok_ts"
    }
}

private struct MeterCloudStateResponse: Codable {
    let ok: Bool?
    let serverTime: Double?
    let lastRoundAt: Double?
    let lastOkAt: Double?
    let meters: [MeterCloudMeter]?
    enum CodingKeys: String, CodingKey {
        case ok
        case serverTime = "server_time"
        case lastRoundAt = "last_round_at"
        case lastOkAt = "last_ok_at"
        case meters
    }
}

private struct MeterEnrollResponse: Codable { let ok: Bool?; let token: String?; let error: String? }
private struct MeterAckResponse: Codable {
    let ok: Bool?
    let sent: Int?
    let total: Int?
    let meters: Int?
    let enabled: Bool?
    let error: String?
    let via: String?
}

enum MeterCloudError: LocalizedError {
    case badEndpoint
    case server(String)
    var errorDescription: String? {
        switch self {
        case .badEndpoint: return "服务器地址无效"
        case .server(let m): return m
        }
    }
}

@MainActor
final class MeterCloudSync {
    static let shared = MeterCloudSync()
    private let defaults = UserDefaults.standard
    private var pushTask: Task<Void, Never>?
    private var lastPayloadData: Data?
    private var lastPullAt: Date?
    // 内存缓存：保证一次会话内 hasToken 稳定，不闪断
    private var cachedToken: String?
    private init() {}

    // 本机沙盒兜底文件：ad-hoc 侧载（无 team）钥匙串访问组不可靠，文件仅存 App 私有容器、不上云
    private var tokenFileURL: URL {
        let fm = FileManager.default
        let dir = fm.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        if !fm.fileExists(atPath: dir.path) {
            try? fm.createDirectory(at: dir, withIntermediateDirectories: true)
        }
        return dir.appendingPathComponent("meter-cloud-token")
    }
    private func loadFileToken() -> String? {
        guard let s = try? String(contentsOf: tokenFileURL, encoding: .utf8) else { return nil }
        let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
        return t.isEmpty ? nil : t
    }
    private func saveFileToken(_ t: String) {
        try? t.write(to: tokenFileURL, atomically: true, encoding: .utf8)
        try? FileManager.default.setAttributes(
            [.protectionKey: FileProtectionType.completeUntilFirstUserAuthentication],
            ofItemAtPath: tokenFileURL.path)
    }
    private func deleteFileToken() {
        try? FileManager.default.removeItem(at: tokenFileURL)
    }

    /// 令牌读取：内存缓存 → 钥匙串 → 本机兜底文件，任一存在即视为已接入，
    /// 彻底避免 ad-hoc 钥匙串权限校验失败时被误判成“令牌已清除”。
    var token: String? {
        if let c = cachedToken, !c.isEmpty { return c }
        if let k = KeychainStore.load(MeterCloudConfig.tokenKey), !k.isEmpty {
            cachedToken = k
            return k
        }
        if let f = loadFileToken() {
            cachedToken = f
            _ = KeychainStore.save(f, for: MeterCloudConfig.tokenKey) // 顺手补写钥匙串
            return f
        }
        return nil
    }
    var hasToken: Bool {
        (token ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty == false
    }

    private nonisolated static func persistedTokenFileURL() -> URL {
        let fm = FileManager.default
        let dir = fm.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        return dir.appendingPathComponent("meter-cloud-token")
    }

    private nonisolated static func loadPersistedFileToken() -> String? {
        guard let s = try? String(contentsOf: persistedTokenFileURL(), encoding: .utf8) else { return nil }
        let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
        return t.isEmpty ? nil : t
    }

    /// nonisolated 只读持久令牌（钥匙串 → 本机兜底文件），供非 MainActor 的路由/账本存储同步判定；
    /// 不依赖 MainActor 内存缓存，避免跨 actor 隔离引用。
    nonisolated static func persistedToken() -> String? {
        if let k = KeychainStore.load(MeterCloudConfig.tokenKey), !k.isEmpty { return k }
        return loadPersistedFileToken()
    }

    nonisolated static func hasPersistedToken() -> Bool {
        (persistedToken() ?? "").isEmpty == false
    }

    // 测试诊断：分别读取三个来源的原始状态，不依赖 token 的缓存逻辑，用于定位真机令牌丢失环节
    struct TokenDiagnostic {
        let memory: Bool
        let keychain: Bool
        let file: Bool
        let fileExists: Bool
        let filePath: String
        let resolved: Bool
    }
    var tokenDiagnostic: TokenDiagnostic {
        TokenDiagnostic(
            memory: !(cachedToken ?? "").isEmpty,
            keychain: !(KeychainStore.load(MeterCloudConfig.tokenKey) ?? "").isEmpty,
            file: loadFileToken() != nil,
            fileExists: FileManager.default.fileExists(atPath: tokenFileURL.path),
            filePath: tokenFileURL.path,
            resolved: hasToken)
    }

    // MARK: 变更后防抖全量同步（saveSettings / saveMeters 统一出口）

    func scheduleAfterChange(store: MeterStore) {
        pushTask?.cancel()
        pushTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 1_500_000_000)
            guard !Task.isCancelled else { return }
            await self?.syncAfterChange(store: store)
        }
    }

    private func syncAfterChange(store: MeterStore) async {
        if store.settings.cloudWatchEnabled {
            defaults.set(true, forKey: MeterCloudConfig.wasEnabledKey)
            _ = await pushConfig(store: store, enabled: true)
        } else if defaults.bool(forKey: MeterCloudConfig.wasEnabledKey) {
            // 开关从开→关：尽力补发一次 enabled=false，让服务器停止该租户轮询（配置保留便于再次开启）
            let ok = await pushConfig(store: store, enabled: false)
            if ok { defaults.set(false, forKey: MeterCloudConfig.wasEnabledKey) }
        }
    }

    // MARK: 地址规范化（宽容用户漏写 http://）

    private func normalizedEndpoint(_ raw: String) -> String? {
        var s = EndpointSanitizer.clean(raw)
        if s.isEmpty { s = MeterCloudConfig.defaultEndpoint }
        if !s.hasPrefix("http://"), !s.hasPrefix("https://") { s = "http://" + s }
        while s.hasSuffix("/") { s.removeLast() }
        guard let u = URL(string: s), let host = u.host, !host.isEmpty else { return nil }
        return s
    }

    private func currentEndpoint(store: MeterStore) -> String? {
        normalizedEndpoint(store.settings.cloudEndpoint)
    }

    private func buildPayload(store: MeterStore, enabled: Bool) -> [String: Any] {
        let s = store.settings
        let settingsDict: [String: Any] = [
            "queryLink": s.queryLink,
            "openId": s.openId,
            "lowThreshold": s.lowThreshold,
            "lowAlertEnabled": s.lowAlertEnabled,
            "provider": s.provider.rawValue,
            // 云端值守服务器轮询间隔（秒）：App 设置页 1–12 小时或每天固定时间，服务端按租户独立调度
            "pollIntervalSeconds": s.cloudPollMinutes * 60,
            "pollMode": s.cloudPollMode,
            "fixedPollTime": s.cloudFixedTimeText
        ]
        let metersArray: [[String: Any]] = store.meters.map { m in
            ["uid": m.uid, "room": m.room, "pinned": m.isPinned]
        }
        var payload: [String: Any] = [
            "enabled": enabled,
            "device": "iPhone",
            "username": CloudUser.username,
            "settings": settingsDict,
            "meters": metersArray
        ]
        // 已在「云端推送通道」建档登录：电表租户绑定该通知用户，服务端据此只投其本人设备
        if let ut = KeychainStore.load(NotifyHubConfig.tokenKey), !ut.isEmpty {
            payload["userToken"] = ut
        }
        return payload
    }

    @discardableResult
    func pushConfig(store: MeterStore, enabled: Bool) async -> Bool {
        guard let endpoint = currentEndpoint(store: store) else {
            store.cloudStatusText = "云端服务器地址无效"
            return false
        }
        guard let token = token, !token.isEmpty else {
            defaults.set(true, forKey: MeterCloudConfig.dirtyKey)
            store.cloudStatusText = "未保存云端令牌，请先在云端配置填写服务器授权码"
            return false
        }
        store.cloudBusy = true
        defer { store.cloudBusy = false }

        let payload = buildPayload(store: store, enabled: enabled)
        guard let body = try? JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys]) else { return false }
        // 开启状态下同步指纹未变（如本地读数刷新触发 saveMeters，但同步字段无变化）则不发无效 PUT，也避免唤醒服务器空轮询
        if enabled, let last = lastPayloadData, last == body {
            if store.cloudStatusText.isEmpty { store.cloudStatusText = "配置已是最新" }
            return true
        }
        guard let url = URL(string: endpoint + "/api/meter/config") else { return false }
        do {
            var req = URLRequest(url: url)
            req.httpMethod = "PUT"
            req.timeoutInterval = 12
            req.setValue("application/json; charset=utf-8", forHTTPHeaderField: "Content-Type")
            req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
            req.httpBody = body
            let (data, resp) = try await URLSession.shared.data(for: req)
            let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
            let ack = try? JSONDecoder().decode(MeterAckResponse.self, from: data)
            if code == 200, ack?.ok == true {
                if enabled { lastPayloadData = body }
                defaults.set(false, forKey: MeterCloudConfig.dirtyKey)
                let t = DateFormatter.localizedString(from: Date(), dateStyle: .none, timeStyle: .short)
                store.cloudStatusText = enabled ? "已同步 · \(t)" : "云端轮询已关闭"
                return true
            }
            defaults.set(true, forKey: MeterCloudConfig.dirtyKey)
            store.cloudStatusText = "同步失败（服务器 \(code)），将在下次修改或进入电表页时重试"
            return false
        } catch {
            defaults.set(true, forKey: MeterCloudConfig.dirtyKey)
            store.cloudStatusText = "同步失败：\(error.localizedDescription)"
            return false
        }
    }

    // MARK: 首次接入：授权码换长期令牌（成功后仅存本机钥匙串）

    func enroll(store: MeterStore, code: String) async throws -> String {
        let trimmedCode = code.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedCode.isEmpty else { throw MeterCloudError.server("请填写服务器授权码") }
        guard let endpoint = currentEndpoint(store: store),
              let url = URL(string: endpoint + "/api/meter/enroll") else { throw MeterCloudError.badEndpoint }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 12
        req.setValue("application/json; charset=utf-8", forHTTPHeaderField: "Content-Type")
        var enrollPayload: [String: Any] = ["code": trimmedCode, "device": "iPhone"]
        // b56：把 App 里设置的用户名一起登记到租户，后台不再显示“未命名用户”。
        let name = CloudUser.username.trimmingCharacters(in: .whitespacesAndNewlines)
        if !name.isEmpty { enrollPayload["username"] = name }
        // 已在通知中心建档则带上 userToken，服务端据此对同用户同设备做 enroll 幂等
        if let ut = KeychainStore.load(NotifyHubConfig.tokenKey), !ut.isEmpty {
            enrollPayload["userToken"] = ut
        }
        req.httpBody = try JSONSerialization.data(withJSONObject: enrollPayload)
        let (data, resp) = try await URLSession.shared.data(for: req)
        let httpCode = (resp as? HTTPURLResponse)?.statusCode ?? 0
        let obj = try? JSONDecoder().decode(MeterEnrollResponse.self, from: data)
        guard httpCode == 200, obj?.ok == true, let t = obj?.token, !t.isEmpty else {
            if httpCode == 403 { throw MeterCloudError.server("授权码不正确") }
            if httpCode == 429 { throw MeterCloudError.server("尝试过于频繁，请稍后再试") }
            throw MeterCloudError.server(obj?.error ?? "接入失败（服务器 \(httpCode)）")
        }
        let keychainOK = KeychainStore.save(t, for: MeterCloudConfig.tokenKey)
        // ad-hoc 侧载钥匙串可能不可靠：同时写本机沙盒兜底文件（仅本机、不上云）
        saveFileToken(t)
        let fileOK = loadFileToken() == t
        guard keychainOK || fileOK else {
            throw MeterCloudError.server("本机存储写入失败，请检查 App 签名或重装后重试")
        }
        cachedToken = t
        lastPayloadData = nil
        return t
    }

    /// b56：连接后改了用户名，立即推给服务器租户档案；后台用户管理随即显示新名字。
    func pushUsername(_ raw: String) async {
        let name = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        let endpoint = MeterCloudConfig.persistedEndpoint()
        guard !name.isEmpty,
              let token, !token.isEmpty,
              let url = URL(string: endpoint + "/api/meter/config") else { return }
        var req = URLRequest(url: url)
        req.httpMethod = "PUT"
        req.timeoutInterval = 12
        req.setValue("application/json; charset=utf-8", forHTTPHeaderField: "Content-Type")
        req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["username": name])
        _ = try? await URLSession.shared.data(for: req)
    }

    /// b56：从服务器租户档案补角色/用户名。纯 App 用户没有通知中心档案，/api/notify/me 拉不到，
    /// 之前后台把自己设成管理员，App 仍按 normal 隐藏「远程配置 / 后台密码」。
    func refreshTenantProfile() async {
        let endpoint = MeterCloudConfig.persistedEndpoint()
        guard let token, !token.isEmpty,
              let url = URL(string: endpoint + "/api/meter/config") else { return }
        var req = URLRequest(url: url)
        req.httpMethod = "GET"
        req.timeoutInterval = 12
        req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        guard let (data, resp) = try? await URLSession.shared.data(for: req),
              (resp as? HTTPURLResponse)?.statusCode == 200,
              let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { return }
        let role = (obj["role"] as? String) ?? "normal"
        let name = (obj["username"] as? String) ?? ""
        NotifyHub.shared.applyTenantProfile(role: role, username: name)
        // 老租户档案里还没有 username：本机已有名字就顺手补推一次，后台不再显示“未命名用户”。
        if name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            let local = CloudUser.username.trimmingCharacters(in: .whitespacesAndNewlines)
            if !local.isEmpty { await pushUsername(local) }
        }
    }

    func clearToken() {
        // 退出登录：清钥匙串、本机兜底文件与内存缓存
        KeychainStore.delete(MeterCloudConfig.tokenKey)
        deleteFileToken()
        cachedToken = nil
        lastPayloadData = nil
    }

    // MARK: 测试推送（经服务器本机自建 Bark 下发）

    func sendTestPush(store: MeterStore) async -> String {
        guard let endpoint = currentEndpoint(store: store),
              let token = token, !token.isEmpty,
              let url = URL(string: endpoint + "/api/meter/test-push") else {
            return "尚未连接云端（地址或令牌缺失）"
        }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 12
        req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        do {
            let (data, resp) = try await URLSession.shared.data(for: req)
            let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
            let ack = try? JSONDecoder().decode(MeterAckResponse.self, from: data)
            if code == 200, ack?.ok == true {
                let total = ack?.total ?? 0
                if total == 0 {
                    let via: String
                    switch ack?.via ?? "" {
                    case "wecom": via = "企业微信"
                    case "wechat": via = "微信公众号"
                    default: via = "副本通道"
                    }
                    return "测试推送已发送（\(via)），请查看手机通知"
                }
                return "测试推送已发送（\(ack?.sent ?? 0)/\(total) 台设备），请查看手机通知"
            }
            if (ack?.total ?? 0) == 0 { return "服务器暂未绑定 Bark 设备，且企微/微信通道未发送成功，请先检查推送通道" }
            return "测试推送失败（服务器 \(code)）"
        } catch {
            return "测试推送失败：\(error.localizedDescription)"
        }
    }

    // MARK: 手动立即轮询（b206：不用等云端间隔，服务器唤醒 worker 立即查一轮；HTTP 只入队，异步执行立即返回）

    func runNow(store: MeterStore) async -> String {
        guard let endpoint = currentEndpoint(store: store),
              let token = token, !token.isEmpty,
              let url = URL(string: endpoint + "/api/meter/run-now") else {
            return "尚未接入云端轮询（服务器地址或接入令牌缺失）"
        }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 12
        req.setValue("application/json; charset=utf-8", forHTTPHeaderField: "Content-Type")
        req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        req.httpBody = Data("{}".utf8)
        struct RunNowAck: Codable {
            let ok: Bool?
            let queued: Bool?
            let error: String?
            let hint: String?
            let retry_after: Int?
        }
        do {
            let (data, resp) = try await URLSession.shared.data(for: req)
            let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
            let ack = try? JSONDecoder().decode(RunNowAck.self, from: data)
            if code == 200, ack?.ok == true {
                return "已通知服务器立即轮询，约十几秒到两分钟完成；有告警会即时推送，稍后进入电表页可看云端更新时间"
            }
            if code == 409 { return ack?.hint ?? "请先开启云端轮询并同步成功后，再点立即轮询" }
            if code == 429 { return "操作太频繁，请 \(ack?.retry_after ?? 10) 秒后再点" }
            if code == 401 { return "云端令牌已失效，请重新在云端配置填写服务器授权码" }
            let detail = ack?.error.map { "：\($0)" } ?? ""
            return "触发失败（服务器 \(code)）\(detail)"
        } catch {
            return "触发失败：\(error.localizedDescription)"
        }
    }

    // MARK: 看板进入时拉取云端快照（3s 仅去重同一次进入的重复 onAppear，等同每次进入都拉；开关关闭直接返回，保持纯手动模式）

    func pullSnapshotIfNeeded(store: MeterStore, force: Bool) async {
        guard store.settings.cloudWatchEnabled else { return }
        if !force, let last = lastPullAt, Date().timeIntervalSince(last) < MeterCloudConfig.enterPullThrottle { return }
        lastPullAt = Date()

        // 上次有未成功的同步，借进页先补推一次（best effort）
        if defaults.bool(forKey: MeterCloudConfig.dirtyKey) {
            _ = await pushConfig(store: store, enabled: true)
        }
        guard let endpoint = currentEndpoint(store: store),
              let token = token, !token.isEmpty,
              let url = URL(string: endpoint + "/api/meter/state") else {
            store.cloudStatusText = "未保存云端令牌，请先在电表设置中接入"
            return
        }
        store.cloudBusy = true
        defer { store.cloudBusy = false }
        var req = URLRequest(url: url)
        req.timeoutInterval = 12
        req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        do {
            let (data, resp) = try await URLSession.shared.data(for: req)
            let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
            guard code == 200 else {
                store.cloudStatusText = "云端快照获取失败（服务器 \(code)）"
                return
            }
            let decoded = try JSONDecoder().decode(MeterCloudStateResponse.self, from: data)
            store.applyCloudSnapshot(decoded.meters ?? [])
            let fmt = DateFormatter()
            fmt.dateFormat = "MM-dd HH:mm"
            if let round = decoded.lastRoundAt, round > 0 {
                store.cloudStatusText = "云端数据 \(fmt.string(from: Date(timeIntervalSince1970: round)))"
            } else {
                store.cloudStatusText = "云端轮询已开启，等待服务器首轮查询"
            }
        } catch {
            store.cloudStatusText = "云端快照获取失败：\(error.localizedDescription)"
        }
    }
}

// MARK: - 统一推送通道（notify-hub）
// 架构：通道后以「用户」为单位隔离，一个用户可绑多台手机 Bark Key，只收自己业务数据；
// 通道前各业务模块（电表先行，后续到期/收租）经服务器 dispatch 事件接入。长期用户令牌只存钥匙串。

enum NotifyHubConfig {
    static let tokenKey = "notify.hub.userToken"            // Keychain：通知中心用户长期令牌
    static let usernameCacheKey = "notify.hub.username"    // UserDefaults：最近一次用户名（仅展示/预填，非凭据）
    static let enrollCodeCacheKey = "notify.hub.enrollCode"// UserDefaults：测试期记住授权码方便回填
    static let lastSyncKey = "notify.hub.lastSyncAt"
    static let apiPrefix = "/api/notify"
}

struct NotifyHubDevice: Codable, Identifiable, Equatable {
    let deviceId: String
    let name: String?
    let platform: String?
    let serverBase: String?
    let keyMasked: String?
    let addedAt: String?
    let lastOkAt: Double?
    let lastError: String?
    /// 后台可单台关闭；缺省 true，兼容旧服务器档案没有该字段。
    let enabled: Bool?
    var id: String { deviceId }
    var isEnabled: Bool { enabled ?? true }
    var displayName: String {
        let n = (name ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        return n.isEmpty ? "我的设备" : n
    }
}

struct NotifyHubEventChannel: Codable, Identifiable, Equatable {
    let key: String
    let name: String?
    let ok: Bool?
    let status: String?
    let error: String?
    let sent: Int?
    let total: Int?
    var id: String { key }
    var displayName: String {
        if let name, !name.isEmpty { return name }
        switch key {
        case "bark": return "BARK"
        case "wechat": return "微信公众号"
        case "wecom": return "企业微信"
        default: return key
        }
    }
}

struct NotifyHubEvent: Codable, Identifiable, Equatable {
    let id: String
    let at: String?
    let module: String?
    let type: String?
    let title: String?
    let body: String?
    let status: String?
    let sent: Int?
    let total: Int?
    let count: Int?
    let source: String?
    /// b62：服务端按真实投递结果补的通道来源；旧记录没有该字段时为空。
    let channels: [NotifyHubEventChannel]?
}

struct NotifyHubChannelHealth: Codable, Identifiable, Equatable {
    let key: String
    let name: String?
    let state: String?
    let configured: Bool?
    let enabled: Bool?
    let healthy: Bool?
    let reason: String?
    let detail: String?
    let lastError: String?
    let providerCount: Int?
    var id: String { key }
    var displayName: String {
        if let name, !name.isEmpty { return name }
        switch key {
        case "bark": return "BARK"
        case "wechat": return "微信公众号"
        case "wecom": return "企业微信"
        default: return key
        }
    }
    var isGreen: Bool { state == "green" }
    var isRed: Bool { state == "red" }
    var isGray: Bool { state == "gray" || state == nil }
}

struct NotifyHubChannelsSnapshot: Codable, Equatable {
    let ok: Bool?
    let channels: [NotifyHubChannelHealth]?
    let active: [String]?
    let summary: String?
    let warnings: [String]?
    let serverTime: String?
}

struct NotifyHubPrefs: Codable, Equatable {
    var enabled: Bool?
    var modules: [String: Bool]?
    /// b43：分板块微信公众号开关；缺省视为开，兼容旧服务器档案。
    var wechatModules: [String: Bool]?
}

/// 企业微信通道（自建中继）。App 只保存 UserID 和板块开关，不接触 corpid/secret。
struct NotifyHubWeCom: Codable, Equatable {
    /// 配置接口回 enabled/modules；投递接口（test/dispatch）也复用同一个 wecom 字段，
    /// 额外回 ok/error。加在这里兼容两种响应，避免再拆一套模型。
    var ok: Bool? = nil
    var enabled: Bool? = nil
    var userId: String? = nil
    var modules: [String: Bool]? = nil
    var verifiedAt: String? = nil
    var lastOkAt: String? = nil
    var lastError: String? = nil
    var globalEnabled: Bool? = nil
    var channelConfigured: Bool? = nil
    var followQrAvailable: Bool? = nil
    var followQrUpdatedAt: String? = nil
}

struct NotifyHubWeComQR: Codable, Equatable {
    var data: String? = nil
    var url: String? = nil
    var updatedAt: String? = nil
    var message: String? = nil
}

struct MeterTemplate: Codable, Equatable {
    var title: String
    var subtitle: String
    var body: String
    var showTime: Bool
}

struct MeterTemplateSet: Codable, Equatable {
    var low: MeterTemplate?
    var off: MeterTemplate?
}

/// register/me/prefs/devices 返回用户档案；test 返回投递结果；字段全部可选以兼容服务器演进
private struct NotifyHubResponse: Codable {
    let ok: Bool?
    let token: String?
    let username: String?
    /// b50：后台角色（admin / normal / single）；旧服务器无此字段时为 nil，按普通用户处理。
    let role: String?
    let prefs: NotifyHubPrefs?
    let devices: [NotifyHubDevice]?
    let events: [NotifyHubEvent]?
    let templates: MeterTemplateSet?
    let error: String?
    let reason: String?
    let sent: Int?
    let total: Int?
    let wechat: NotifyHubWechatResult?
    let wecom: NotifyHubWeCom?
}

private struct NotifyHubWechatResult: Codable {
    let ok: Bool?
    let sent: Int?
    let skipped: Bool?
    let error: String?
}

struct WeChatChannelConfig: Codable, Equatable {
    var enabled: Bool = false
    var sendKey: String = ""
    var token: String = ""
    var appToken: String = ""
    var uids: String = ""
    var topicIds: String = ""
    var id: String = ""
}

struct WeChatPushSettings: Codable, Equatable {
    var enabled: Bool = false
    var serverChan = WeChatChannelConfig()
    var pushPlus = WeChatChannelConfig()
    var wxPusher = WeChatChannelConfig()
    var miao = WeChatChannelConfig()
}

@MainActor
final class NotifyHub: ObservableObject {
    static let shared = NotifyHub()

    @Published var isBound = false
    @Published var username = ""
    /// b50：后台角色，只由服务器档案刷新；失败/未绑定时按普通用户（隐藏管理员入口）。
    @Published var role = "normal"
    @Published var devices: [NotifyHubDevice] = []
    @Published var events: [NotifyHubEvent] = []
    @Published var prefs = NotifyHubPrefs(enabled: true, modules: ["meter": true, "house": true, "todo": true, "business": true])
    @Published var busy = false
    @Published var statusText: String?
    @Published var lastSyncAt: Date?
    /// 首次绑定通道账号后“自动补一次电表同步”的结果：nil=未触发（无电表令牌/仅添加设备），true/false=补同步成败
    @Published var lastBindMeterSync: Bool?
    @Published var wechatSettings = WeChatPushSettings()
    @Published var wechatLastError = ""
    @Published var wecom = NotifyHubWeCom()
    @Published var wecomLastError = ""
    /// b62：后端聚合的 BARK/微信/企微状态，给「通道总览」和状态灯共用，避免布局各请求三套配置。
    @Published var channels: [NotifyHubChannelHealth] = []
    @Published var channelSummary = ""
    @Published var channelWarnings: [String] = []
    @Published var channelsError = ""

    private let defaults = UserDefaults.standard
    private init() {
        username = defaults.string(forKey: NotifyHubConfig.usernameCacheKey) ?? ""
        isBound = !(KeychainStore.load(NotifyHubConfig.tokenKey) ?? "").isEmpty
        lastSyncAt = defaults.object(forKey: NotifyHubConfig.lastSyncKey) as? Date
    }

    var token: String? { KeychainStore.load(NotifyHubConfig.tokenKey) }
    /// 只有后台角色为管理员才展示远程配置 / 后台密码；角色未知一律按普通用户处理。
    var isAdmin: Bool { role == "admin" }
    var channelEnabled: Bool { prefs.enabled ?? true }
    /// BARK 主通道可用：总开关开，且至少一台设备没有被后台单独关闭。
    var hasEnabledBarkDevice: Bool {
        channelEnabled && devices.contains(where: { $0.isEnabled })
    }
    var meterModuleEnabled: Bool { prefs.modules?["meter"] ?? true }
    var houseModuleEnabled: Bool { prefs.modules?["house"] ?? true }
    var todoModuleEnabled: Bool { prefs.modules?["todo"] ?? true }
    var businessModuleEnabled: Bool { prefs.modules?["business"] ?? true }

    var meterWechatModuleEnabled: Bool { prefs.wechatModules?["meter"] ?? true }
    var houseWechatModuleEnabled: Bool { prefs.wechatModules?["house"] ?? true }
    var todoWechatModuleEnabled: Bool { prefs.wechatModules?["todo"] ?? true }
    var businessWechatModuleEnabled: Bool { prefs.wechatModules?["business"] ?? true }

    var wecomEnabled: Bool { wecom.enabled ?? false }
    var wecomUserId: String { (wecom.userId ?? "").trimmingCharacters(in: .whitespacesAndNewlines) }
    var wecomGlobalEnabled: Bool { wecom.globalEnabled ?? false }
    var wecomReady: Bool { wecomGlobalEnabled && wecomEnabled && !wecomUserId.isEmpty }
    func wecomModuleEnabled(_ key: String) -> Bool { wecom.modules?[key] ?? true }

    func channelHealth(_ key: String) -> NotifyHubChannelHealth? {
        channels.first(where: { $0.key == key })
    }
    var channelSummaryText: String {
        if !channelSummary.isEmpty { return channelSummary }
        var names: [String] = []
        if wechatReady { names.append("微信公众号") }
        if wecomReady { names.append("企业微信") }
        if channelEnabled && devices.contains(where: { $0.isEnabled }) { names.insert("BARK", at: 0) }
        return names.isEmpty ? "当前没有可用通道" : "当前有效通道：" + names.joined(separator: " + ")
    }

    /// 微信公众号总开关 + 至少一个启用渠道；用于判断“只开微信”的板块能否真正远程送达。
    var wechatReady: Bool {
        guard wechatSettings.enabled else { return false }
        return [wechatSettings.serverChan.enabled, wechatSettings.pushPlus.enabled,
                wechatSettings.wxPusher.enabled, wechatSettings.miao.enabled].contains(true)
    }

    /// BARK 专用地址优先；为空时跟随「账号与服务器」的云端地址。
    /// 默认留空，不再把某一台服务器写死在 BARK 页显示。
    var endpoint: String {
        let bark = EndpointSanitizer.clean(MeterStore.shared.settings.barkEndpointRaw)
        var s = bark.isEmpty
            ? EndpointSanitizer.clean(MeterStore.shared.settings.cloudEndpoint)
            : bark
        if s.isEmpty { s = MeterCloudConfig.defaultEndpoint }
        if !s.hasPrefix("http://"), !s.hasPrefix("https://") { s = "http://" + s }
        while s.hasSuffix("/") { s.removeLast() }
        return s
    }

    /// 保存 BARK 专用地址；空字符串表示恢复跟随全局地址。
    func updateBarkEndpoint(_ raw: String) {
        let v = EndpointSanitizer.clean(raw)
        var st = MeterStore.shared.settings
        st.barkEndpointRaw = v.isEmpty ? nil : v
        MeterStore.shared.settings = st
        MeterStore.shared.saveSettings()
        statusText = nil
    }

    func cachedEnrollCode() -> String {
        let v = defaults.string(forKey: NotifyHubConfig.enrollCodeCacheKey) ?? ""
        return v.isEmpty ? "123456" : v
    }

    func rememberEnrollCode(_ code: String) {
        defaults.set(code, forKey: NotifyHubConfig.enrollCodeCacheKey)
    }

    // MARK: 网络

    private func buildURL(_ sub: String) -> URL? {
        URL(string: endpoint + NotifyHubConfig.apiPrefix + "/" + sub)
    }

    private func zhError(_ raw: String, httpCode: Int) -> String {
        switch raw {
        case "invalid_code": return "授权码不正确（测试期固定 123456）"
        case "invalid_bark_key": return "识别不到 Bark Key，请粘贴 Bark App 首页的完整推送链接（形如 http://服务器/一串字符）"
        case "username_exists": return "该用户名已被占用；若是本人换机绑定，请换一个用户名（测试期暂不支持换机找回）"
        case "device_limit": return "该账号绑定设备数已达上限（10 台）"
        case "too_many_attempts": return "失败次数过多，请 10 分钟后再试"
        case "unauthorized": return "登录已失效，请重新绑定"
        case "wecom_user_id_required": return "先填写企业微信 UserID"
        case "bad_wecom_user_id": return "UserID 不能包含空格或竖线"
        case "global_disabled": return "后台还没有开启企业微信通道，请联系管理员"
        case "wecom_disabled": return "企业微信开关未打开"
        case "qr_not_uploaded": return "后台还没有上传微信关注码"
        case "unsupported_action": return "不支持的设备操作"
        default:
            let r = raw.isEmpty ? "服务器错误" : raw
            return "\(r)（HTTP \(httpCode)）"
        }
    }

    @discardableResult
    private func request(_ sub: String, method: String, body: [String: Any]?,
                         auth: Bool = true, bearer: String? = nil) async throws -> NotifyHubResponse {
        guard let url = buildURL(sub) else {
            throw NSError(domain: "NotifyHub", code: -1,
                          userInfo: [NSLocalizedDescriptionKey: "服务器地址无效，可到「设置 → 云端配置」检查服务器地址"])
        }
        var req = URLRequest(url: url)
        req.httpMethod = method
        req.timeoutInterval = 12
        req.setValue("application/json; charset=utf-8", forHTTPHeaderField: "Content-Type")
        if auth {
            // b55：首次绑定时通知中心还没有自己的 nt_ 令牌，改用 App 已绑服务器的账号持久令牌；
            // 服务端据此认出同一个租户，自动建档或续用已有通知用户，用户不再手填授权码。
            let effective = bearer ?? token
            if let t = effective, !t.isEmpty {
                req.setValue("Bearer \(t)", forHTTPHeaderField: "Authorization")
            }
        }
        if let body {
            req.httpBody = try JSONSerialization.data(withJSONObject: body)
        }
        let (data, resp) = try await URLSession.shared.data(for: req)
        let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
        let decoded = try? JSONDecoder().decode(NotifyHubResponse.self, from: data)
        if code == 401 {
            throw NSError(domain: "NotifyHub", code: code,
                          userInfo: [NSLocalizedDescriptionKey: zhError("unauthorized", httpCode: code)])
        }
        guard (200..<300).contains(code), let obj = decoded else {
            throw NSError(domain: "NotifyHub", code: code,
                          userInfo: [NSLocalizedDescriptionKey: zhError(decoded?.error ?? decoded?.reason ?? "", httpCode: code)])
        }
        return obj
    }

    private func applyProfile(_ obj: NotifyHubResponse) {
        if let t = obj.token, !t.isEmpty {
            KeychainStore.save(t, for: NotifyHubConfig.tokenKey)
            isBound = true
        }
        if let name = obj.username, !name.isEmpty {
            username = name
            defaults.set(name, forKey: NotifyHubConfig.usernameCacheKey)
        }
        if let newRole = obj.role {
            role = newRole
        }
        if let p = obj.prefs { prefs = p }
        if let w = obj.wecom { wecom = w }
        if let d = obj.devices { devices = d }
        if let e = obj.events { events = e }
        defaults.set(Date(), forKey: NotifyHubConfig.lastSyncKey)
        lastSyncAt = Date()
    }

    // MARK: 微信公众号推送（b41）
    private func requestRaw(_ sub: String, method: String, body: [String: Any]? = nil,
                            auth: Bool = true, bearer: String? = nil) async throws -> [String: Any] {
        guard let url = buildURL(sub) else {
            throw NSError(domain: "NotifyHub", code: -1,
                          userInfo: [NSLocalizedDescriptionKey: "服务器地址无效"])
        }
        var req = URLRequest(url: url)
        req.httpMethod = method
        req.timeoutInterval = 15
        req.setValue("application/json; charset=utf-8", forHTTPHeaderField: "Content-Type")
        if auth {
            // b55：首次绑定时通知中心还没有自己的 nt_ 令牌，改用 App 已绑服务器的账号持久令牌；
            // 服务端据此认出同一个租户，自动建档或续用已有通知用户，用户不再手填授权码。
            let effective = bearer ?? token
            if let t = effective, !t.isEmpty {
                req.setValue("Bearer \(t)", forHTTPHeaderField: "Authorization")
            }
        }
        if let body { req.httpBody = try JSONSerialization.data(withJSONObject: body) }
        let (data, resp) = try await URLSession.shared.data(for: req)
        let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw NSError(domain: "NotifyHub", code: code,
                          userInfo: [NSLocalizedDescriptionKey: "服务器返回异常（HTTP \(code)）"])
        }
        if code == 401 {
            throw NSError(domain: "NotifyHub", code: code,
                          userInfo: [NSLocalizedDescriptionKey: "登录已失效，请重新绑定推送通道"])
        }
        guard (200..<300).contains(code) else {
            throw NSError(domain: "NotifyHub", code: code,
                          userInfo: [NSLocalizedDescriptionKey: String(describing: obj["error"] ?? obj["reason"] ?? "保存失败")])
        }
        return obj
    }

    // MARK: 企业微信推送（自建中继）
    private func applyWeCom(_ obj: [String: Any]) {
        var w = NotifyHubWeCom()
        w.enabled = obj["enabled"] as? Bool
        w.userId = obj["userId"] as? String
        w.verifiedAt = obj["verifiedAt"] as? String
        w.lastOkAt = obj["lastOkAt"] as? String
        w.lastError = obj["lastError"] as? String
        w.globalEnabled = obj["globalEnabled"] as? Bool
        w.channelConfigured = obj["channelConfigured"] as? Bool
        w.followQrAvailable = obj["followQrAvailable"] as? Bool
        w.followQrUpdatedAt = obj["followQrUpdatedAt"] as? String
        if let raw = obj["modules"] as? [String: Any] {
            var mods: [String: Bool] = [:]
            for (k, v) in raw { mods[k] = (v as? Bool) ?? true }
            w.modules = mods
        }
        wecom = w
    }

    @MainActor
    func fetchChannels() async {
        guard isBound else { return }
        do {
            let obj = try await requestRaw("channels", method: "GET")
            let data = try JSONSerialization.data(withJSONObject: obj)
            let snap = try JSONDecoder().decode(NotifyHubChannelsSnapshot.self, from: data)
            channels = snap.channels ?? []
            channelSummary = snap.summary ?? ""
            channelWarnings = snap.warnings ?? []
            channelsError = ""
        } catch {
            channelsError = error.localizedDescription
        }
    }

    @MainActor
    func fetchWeComSettings() async {
        guard isBound else { return }
        do {
            let obj = try await requestRaw("wecom", method: "GET")
            applyWeCom(obj)
            wecomLastError = ""
        } catch {
            wecomLastError = error.localizedDescription
        }
    }

    @MainActor
    func saveWeComSettings(enabled: Bool? = nil, userId: String? = nil,
                           modules: [String: Bool]? = nil) async -> String? {
        guard isBound else { return "请先在「远程推送」绑定账号" }
        busy = true; defer { busy = false }
        var body: [String: Any] = [:]
        if let enabled { body["enabled"] = enabled }
        if let userId { body["userId"] = userId.trimmingCharacters(in: .whitespacesAndNewlines) }
        if let modules, !modules.isEmpty { body["modules"] = modules }
        guard !body.isEmpty else { return nil }
        do {
            let obj = try await requestRaw("wecom", method: "POST", body: body)
            if obj["ok"] as? Bool == false {
                let msg = (obj["message"] as? String)
                    ?? (obj["error"] as? String) ?? "保存失败"
                wecomLastError = msg
                return msg
            }
            applyWeCom(obj)
            wecomLastError = ""
            await fetchChannels()
            return nil
        } catch {
            wecomLastError = error.localizedDescription
            return error.localizedDescription
        }
    }

    @MainActor
    func testWeCom() async -> String? {
        guard isBound else { return "请先在「远程推送」绑定账号" }
        busy = true; defer { busy = false }
        do {
            let obj = try await requestRaw("wecom/test", method: "POST", body: [:])
            await fetchWeComSettings()
            await fetchChannels()
            if obj["ok"] as? Bool == true {
                return "已发送，请到微信「企业微信」会话查看"
            }
            return (obj["message"] as? String) ?? (obj["error"] as? String) ?? "发送失败"
        } catch {
            return error.localizedDescription
        }
    }

    @MainActor
    func fetchWeComQR() async -> NotifyHubWeComQR {
        guard isBound else { return NotifyHubWeComQR(message: "请先绑定推送账号") }
        do {
            let obj = try await requestRaw("wecom/qr", method: "GET")
            if obj["ok"] as? Bool == false {
                return NotifyHubWeComQR(
                    message: (obj["message"] as? String) ?? (obj["error"] as? String) ?? "关注码获取失败")
            }
            return NotifyHubWeComQR(data: obj["data"] as? String,
                                    url: obj["url"] as? String,
                                    updatedAt: obj["updatedAt"] as? String,
                                    message: nil)
        } catch {
            return NotifyHubWeComQR(message: error.localizedDescription)
        }
    }

    @MainActor
    func fetchWeChatSettings() async {
        guard isBound else { return }
        do {
            let obj = try await requestRaw("wechat", method: "GET")
            applyWeChat(obj)
            wechatLastError = ""
        } catch {
            wechatLastError = error.localizedDescription
        }
    }

    private func applyWeChat(_ obj: [String: Any]) {
        var s = WeChatPushSettings()
        s.enabled = (obj["enabled"] as? Bool) ?? false
        let providers = obj["providers"] as? [String: Any] ?? [:]
        func channel(_ key: String) -> WeChatChannelConfig {
            let p = providers[key] as? [String: Any] ?? [:]
            var c = WeChatChannelConfig()
            c.enabled = (p["enabled"] as? Bool) ?? false
            c.sendKey = p["sendKey"] as? String ?? ""
            c.token = p["token"] as? String ?? ""
            c.appToken = p["appToken"] as? String ?? ""
            c.uids = p["uids"] as? String ?? ""
            c.topicIds = p["topicIds"] as? String ?? (p["topicId"] as? String ?? "")
            c.id = p["id"] as? String ?? ""
            return c
        }
        s.serverChan = channel("serverChan")
        s.pushPlus = channel("pushPlus")
        s.wxPusher = channel("wxPusher")
        s.miao = channel("miao")
        wechatSettings = s
    }

    private func weChatBody(_ s: WeChatPushSettings) -> [String: Any] {
        func dict(_ c: WeChatChannelConfig, fields: [String: String]) -> [String: Any] {
            var d: [String: Any] = ["enabled": c.enabled]
            fields.forEach { d[$0.key] = $0.value }
            return d
        }
        return [
            "enabled": s.enabled,
            "providers": [
                "serverChan": dict(s.serverChan, fields: ["sendKey": s.serverChan.sendKey]),
                "pushPlus": dict(s.pushPlus, fields: ["token": s.pushPlus.token]),
                "wxPusher": dict(s.wxPusher, fields: ["appToken": s.wxPusher.appToken,
                                                     "uids": s.wxPusher.uids,
                                                     "topicIds": s.wxPusher.topicIds]),
                "miao": dict(s.miao, fields: ["id": s.miao.id])
            ]
        ]
    }

    @MainActor
    func saveWeChatSettings(_ s: WeChatPushSettings) async -> String? {
        guard isBound else { return "请先在「远程推送」绑定账号" }
        busy = true; defer { busy = false }
        do {
            let obj = try await requestRaw("wechat", method: "POST", body: weChatBody(s))
            applyWeChat(obj)
            wechatLastError = ""
            await fetchChannels()
            return nil
        } catch {
            wechatLastError = error.localizedDescription
            return error.localizedDescription
        }
    }

    @MainActor
    func testWeChat() async -> String? {
        guard isBound else { return "请先在「远程推送」绑定账号" }
        busy = true; defer { busy = false }
        do {
            let obj = try await requestRaw("wechat/test", method: "POST")
            var parts: [String] = []
            if let results = obj["results"] as? [String: Any] {
                for (k, v) in results {
                    let d = v as? [String: Any] ?? [:]
                    let ok = (d["ok"] as? Bool) == true
                    let err = d["error"] as? String ?? ""
                    parts.append(k + "：" + (ok ? "成功" : "失败 " + err))
                }
            }
            // b62：测试成功后服务端会写 lastOkAt，立即回读聚合状态让状态灯变绿。
            await fetchChannels()
            return parts.isEmpty ? "没有启用任何公众号渠道" : parts.joined(separator: "；")
        } catch {
            return error.localizedDescription
        }
    }

    // MARK: 动作

    /// 首次建档注册，或已登录时添加/更新本机设备（同一 register 端点，有 token 自动走更新）。
    /// b55：未绑定通知中心时，自动使用 App 绑定服务器保存的持久令牌，不再要求用户输入授权码/令牌。
    func register(code: String = "", username inputName: String, barkText: String, deviceName: String) async -> String? {
        busy = true
        statusText = nil
        lastBindMeterSync = nil
        defer { busy = false }
        let oldToken = token ?? ""
        // b58：已接入服务器的账号，优先用租户持久令牌；旧的 nt_ 通知令牌可能已被
        // 服务器删档/换绑，继续优先发它会被当成“无有效登录”，再退回授权码就报
        // invalid_code。这里先选租户令牌，老的 nt_ 仅在没有租户令牌时兜底。
        let tenantToken = (MeterCloudSync.persistedToken() ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let bearer = !tenantToken.isEmpty ? tenantToken : oldToken
        let fallbackCode = code.trimmingCharacters(in: .whitespacesAndNewlines)
        let body: [String: Any] = [
            "code": bearer.isEmpty
                ? (fallbackCode.isEmpty ? cachedEnrollCode() : fallbackCode)
                : "",
            "username": inputName.trimmingCharacters(in: .whitespacesAndNewlines),
            "barkKey": barkText.trimmingCharacters(in: .whitespacesAndNewlines),
            "deviceName": deviceName.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                ? "我的 iPhone" : deviceName.trimmingCharacters(in: .whitespacesAndNewlines),
            "platform": "ios",
            // 房源广播时服务器用这个稳定安装标识排除本机，避免本机本地通知和 Bark 各弹一次。
            "sourceDeviceId": HouseRemoteClient.shared.originDeviceId
        ]
        do {
            var obj: NotifyHubResponse
            do {
                obj = try await request("register", method: "POST", body: body,
                                        bearer: bearer)
            } catch let e as NSError where (e.code == 401 || e.code == 403)
                && !tenantToken.isEmpty && bearer != tenantToken {
                // 旧通知令牌失效时，强制回到租户持久令牌重新建档，不能把
                // “授权码不正确”甩给已经登录的用户。
                obj = try await request("register", method: "POST", body: body,
                                        bearer: tenantToken)
            }
            applyProfile(obj)
            if !fallbackCode.isEmpty { rememberEnrollCode(fallbackCode) }
            // 仅首次拿到新的通道账号令牌（注册/换机登录）才补同步；已登录添加设备时 token 不变，不重复推电表配置
            if let newToken = obj.token, !newToken.isEmpty, newToken != oldToken {
                lastBindMeterSync = await syncMeterBindingAfterRegister()
            }
            // b62：新增/更换设备后立刻刷新聚合状态，返回上级页时板块开关不会停留在旧可用性。
            await fetchChannels()
            return nil
        } catch {
            statusText = error.localizedDescription
            return error.localizedDescription
        }
    }

    /// 绑定成功后自动补一次电表全量配置，把通道 userToken 绑到电表租户；
    /// 修复“先开电表值守、后绑推送通道”时需手动再同步一次的顺序缺口。
    /// - Returns: nil=本机还没接入服务器云端（无令牌，跳过，之后开值守 buildPayload 会自动带 token）；true/false=补同步成败
    private func syncMeterBindingAfterRegister() async -> Bool? {
        let sync = MeterCloudSync.shared
        guard sync.hasToken else { return nil }
        let store = MeterStore.shared
        // 保持用户当前值守开关状态，不借绑定动作擅自开启服务器轮询
        return await sync.pushConfig(store: store, enabled: store.settings.cloudWatchEnabled)
    }

    /// 已绑定旧账号没有本机 source 映射时，启动/进设置页补一次；不新增设备、不改 Bark。
    /// 服务器只在账号只有一台设备（或设备名唯一匹配）时认领，多台同名设备不会乱猜。
    func ensureSourceMapping() async {
        guard isBound else { return }
        let body: [String: Any] = [
            "sourceDeviceId": HouseRemoteClient.shared.originDeviceId,
            "deviceName": UIDevice.current.name,
            "platform": "ios"
        ]
        // 启动时就把账号下的 Bark 设备带回来：待办/经营提醒的远程归属依赖 devices，
        // 只在设置页刷新会留下“已绑定但 devices 为空”的空窗，导致本机误以为远程可用而漏提醒。
        if let obj = try? await request("register", method: "POST", body: body) {
            applyProfile(obj)
        }
        // 公众号配置只用于「远程推送」页展示/测试；它不参与本地通知与 Bark 的判定。
        await fetchWeChatSettings()
    }

    /// b56：纯 App 用户（没绑通知中心）的角色/用户名由租户档案补。
    /// 后台「用户管理」把自己设成管理员后，App 必须能拿到 role=admin 才显示两个入口。
    func applyTenantProfile(role: String, username: String) {
        let name = username.trimmingCharacters(in: .whitespacesAndNewlines)
        if !name.isEmpty && self.username.isEmpty {
            self.username = name
            defaults.set(name, forKey: NotifyHubConfig.usernameCacheKey)
        }
        // 已绑通知中心的用户以 /api/notify/me 为准；但租户档案明确说 admin 时也要升权，
        // 否则后台只改了租户角色、通知档案还是 normal，入口仍然不出来。
        if !isBound || role == "admin" {
            self.role = (role == "admin") ? "admin" : "normal"
        }
    }

    func refreshMe() async {
        guard isBound else { return }
        busy = true
        defer { busy = false }
        do {
            let obj = try await request("me", method: "GET", body: nil)
            applyProfile(obj)
            statusText = nil
        } catch {
            statusText = error.localizedDescription
        }
    }

    func sendTest() async -> String {
        busy = true
        defer { busy = false }
        do {
            let obj = try await request("test", method: "POST", body: [:])
            let total = obj.total ?? 0
            let sent = obj.sent ?? 0
            let wechatSent = (obj.wechat?.ok == true) ? (obj.wechat?.sent ?? 0) : 0
            let wecomSent = (obj.wecom?.ok == true)
            if total == 0 {
                if wecomSent {
                    await refreshMe()
                    return "企业微信已发送，请到微信「企业微信」会话查看"
                }
                switch obj.reason {
                case "no_device": return "账号下还没有可用设备，也没有可用的企业微信通道"
                case "user_disabled": return "通道总开关已关闭，请先打开开关"
                case "module_disabled": return "电表模块通知开关已关闭"
                case "unknown_user": return "服务器未找到该账号，请重新绑定"
                default: return "未实际下发（\(obj.reason ?? "未知原因")）"
                }
            }
            if sent > 0 {
                await refreshMe()
                let wx = wechatSent > 0 ? "；微信公众号 \(wechatSent) 个渠道" : ""
                return "已投递 \(sent)/\(total) 台设备\(wx)，请查看通知（仅你本人设备接收）"
            }
            if wechatSent > 0 {
                await refreshMe()
                return "Bark 未投出（0/\(total)），但微信公众号已投递 \(wechatSent) 个渠道"
            }
            if wecomSent {
                await refreshMe()
                return "Bark 未投出（0/\(total)），但企业微信已发送"
            }
            await refreshMe()
            return "投递失败（0/\(total)），请检查手机 Bark App 的服务器配置与通知权限"
        } catch {
            return "测试请求失败：\(error.localizedDescription)"
        }
    }

    /// 总开关 / Bark 板块 / 微信板块开关；先乐观更新再以服务器档案为准回滚
    func updatePrefs(channelEnabled: Bool? = nil,
                     meterEnabled: Bool? = nil,
                     houseEnabled: Bool? = nil,
                     todoEnabled: Bool? = nil,
                     businessEnabled: Bool? = nil,
                     meterWechatEnabled: Bool? = nil,
                     houseWechatEnabled: Bool? = nil,
                     todoWechatEnabled: Bool? = nil,
                     businessWechatEnabled: Bool? = nil) async {
        var body: [String: Any] = [:]
        if let channelEnabled {
            body["enabled"] = channelEnabled
            prefs.enabled = channelEnabled
        }
        var modules: [String: Bool] = [:]
        if let meterEnabled { modules["meter"] = meterEnabled }
        if let houseEnabled { modules["house"] = houseEnabled }
        if let todoEnabled { modules["todo"] = todoEnabled }
        if let businessEnabled { modules["business"] = businessEnabled }
        if !modules.isEmpty {
            body["modules"] = modules
            var current = prefs.modules ?? [:]
            for (key, value) in modules { current[key] = value }
            prefs.modules = current
        }
        var wechatModules: [String: Bool] = [:]
        if let meterWechatEnabled { wechatModules["meter"] = meterWechatEnabled }
        if let houseWechatEnabled { wechatModules["house"] = houseWechatEnabled }
        if let todoWechatEnabled { wechatModules["todo"] = todoWechatEnabled }
        if let businessWechatEnabled { wechatModules["business"] = businessWechatEnabled }
        if !wechatModules.isEmpty {
            body["wechatModules"] = wechatModules
            var current = prefs.wechatModules ?? [:]
            for (key, value) in wechatModules { current[key] = value }
            prefs.wechatModules = current
        }
        guard !body.isEmpty else { return }
        do {
            let obj = try await request("prefs", method: "POST", body: body)
            applyProfile(obj)
        } catch {
            statusText = error.localizedDescription
            await refreshMe()
        }
    }

    /// 上报本机待办提醒清单；服务端按 dueAt 扫描并经 Bark 投递。
    /// source 用 App 稳定设备标识，保证同账号多台手机各自的待办不会互相覆盖。
    func replaceTodoReminders(_ reminders: [[String: Any]]) async -> String? {
        guard isBound else { return "推送通道未绑定" }
        do {
            _ = try await request("reminders", method: "POST", body: [
                "source": HouseRemoteClient.shared.originDeviceId,
                "reminders": reminders
            ])
            return nil
        } catch {
            return error.localizedDescription
        }
    }

    /// 经营提醒：只上传提醒清单（房号文案/到点时间），不上传经营台账。
    /// source 与待办共用设备标识；notify hub 内部按 source 分别替换，互不覆盖。
    func replaceBusinessReminders(_ reminders: [[String: Any]]) async -> String? {
        guard isBound else { return "推送通道未绑定" }
        do {
            _ = try await request("reminders", method: "POST", body: [
                "source": HouseRemoteClient.shared.originDeviceId,
                "module": "business",
                "reminders": reminders
            ])
            return nil
        } catch {
            return error.localizedDescription
        }
    }

    // MARK: 电表通知文案模板

    func loadMeterTemplates() async throws -> MeterTemplateSet {
        let obj = try await request("templates/meter", method: "GET", body: nil)
        return obj.templates ?? MeterTemplateSet()
    }

    func saveMeterTemplate(_ eventKey: String, tpl: MeterTemplate) async throws -> MeterTemplateSet {
        let obj = try await request("templates/meter", method: "POST", body: [
            eventKey: [
                "title": tpl.title, "subtitle": tpl.subtitle,
                "body": tpl.body, "showTime": tpl.showTime
            ]
        ])
        return obj.templates ?? MeterTemplateSet()
    }

    func previewMeterTemplate(_ eventKey: String) async -> String {
        do {
            let obj = try await request("templates/meter/preview", method: "POST",
                                        body: ["eventKey": eventKey])
            if obj.ok == true { return "预览已真实推送，请查看 iPhone 通知" }
            return "预览失败（\(obj.error ?? "未知原因")）"
        } catch {
            return "预览失败：\(error.localizedDescription)"
        }
    }

    func removeDevice(_ device: NotifyHubDevice) async {
        busy = true
        defer { busy = false }
        do {
            let obj = try await request("devices", method: "POST",
                                        body: ["action": "remove", "deviceId": device.deviceId])
            applyProfile(obj)
            await fetchChannels()
        } catch {
            statusText = error.localizedDescription
        }
    }

    /// 自定义设备显示名（只改服务器档案里的 name，不换 Bark Key）
    func renameDevice(_ device: NotifyHubDevice, name: String) async {
        let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        busy = true
        defer { busy = false }
        do {
            let obj = try await request("devices", method: "POST",
                                        body: ["action": "rename", "deviceId": device.deviceId,
                                               "name": trimmed])
            applyProfile(obj)
            statusText = nil
        } catch {
            statusText = error.localizedDescription
        }
    }

    /// 仅清本机登录态（Keychain 写空串，KeychainStore 无删除接口，功能等价退出）；服务器档案保留
    func logout() {
        KeychainStore.save("", for: NotifyHubConfig.tokenKey)
        isBound = false
        role = "normal"   // b50：退出即收回管理员入口，避免下一位登录用户沿用旧角色
        devices = []
        events = []
        prefs = NotifyHubPrefs(enabled: true, modules: ["meter": true])
        wecom = NotifyHubWeCom()
        wecomLastError = ""
        statusText = nil
    }
}
