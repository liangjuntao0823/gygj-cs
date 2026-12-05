//
//  HouseRemoteClient.swift
//  公寓管家 · 房源板块服务器权威 API 客户端
//
//  服务器（8082 内 house-keeper 模块）为唯一权威；本类负责 JSON 收发与媒体二进制直传/直出，
//  媒体实体全部落服务器本地磁盘。
//  复用：服务器地址 NotifyHub.shared.endpoint、租户令牌 MeterCloudSync.shared.token。
//

import CryptoKit
import Foundation

// MARK: - 服务器 DTO

struct RemoteHouse: Codable, Identifiable, Hashable {
    let roomKey: String
    /// 不可变代际 ID：同一房号被删除后重录会换新 uid；旧页面拿旧 uid 写入必须被服务器拒绝。
    let houseUid: String?
    let roomNo: String
    let tower: Int
    let landlord: String
    let layout: String
    let price: Int
    let password: String
    let remark: String
    let status: String
    let revision: Int
    let isDeleted: Bool?
    let createdAt: String?
    let updatedAt: String?
    let updatedBy: String?
    let media: [RemoteMedia]?
    /// 同房号并发新增时服务端合并了本次提交：字段未覆盖，媒体已并集。
    let mergedDuplicate: Bool?
    /// 合并时服务器保留/未覆盖了哪些字段，直接给用户看。
    let mergeSummary: String?
    var id: String { roomKey }
    var trashed: Bool { isDeleted ?? false }
}

struct RemoteMedia: Codable, Identifiable, Hashable {
    let objectKey: String
    let fileName: String
    let kind: String          // image / video
    let sortOrder: Int?
    var id: String { objectKey }
}

/// 单次媒体回补结果：成功落盘名单 + 失败名单，供任务中心结算。
struct DownloadedMedia {
    let fileName: String
    let kind: String
}

struct MediaDownloadResult {
    let files: [DownloadedMedia]
    let failedFiles: [String]
    /// b55：用户中途暂停，未列出的文件留到下次继续，不当作失败。
    var paused: Bool = false
}

/// 批量删除媒体的服务器回执：一次动作只产生一个 revision/一条账本/一条推送。
struct RemoteMediaDeleteResult: Codable {
    let ok: Bool
    let deleted: [String]?
    let removed: Int?
    let revision: Int?
    let action: String?
    let summary: String?
}

struct RemoteTombstone: Codable, Hashable {
    let roomKey: String
    let houseUid: String?
    let deletedRevision: Int
    let deletedAt: String?
    let reason: String?
    let movedTo: String?
}

struct RemoteHouseList: Codable {
    let ok: Bool
    let serverTime: String?
    let topRevision: Int
    let count: Int
    let houses: [RemoteHouse]
    let total: Int?
    let page: Int?
    let pageSize: Int?
    let hasMore: Bool?
    /// 增量拉取时服务器返回的删除/改号墓碑；全量拉取为空。
    let deleted: [RemoteTombstone]?
    let deletedTotal: Int?
    let deletedHasMore: Bool?
    /// 服务器此刻真实最高版本号；与 topRevision 不同说明翻页期间有人写入/删除，客户端不能 prune。
    let currentTopRevision: Int?
    /// keyset 分页游标；空字符串表示没有下一页。
    let nextCursor: String?
    let nextDeletedOffset: Int?
    /// 本次清单是否完整翻完（页数上限/服务端异常时为 false）。
    let complete: Bool?
    /// 304 命中：服务器内容与 If-None-Match 完全一致，本次无需应用。
    let notModified: Bool?

    init(ok: Bool, serverTime: String?, topRevision: Int, count: Int,
         houses: [RemoteHouse], total: Int?, page: Int?, pageSize: Int?,
         hasMore: Bool?, deleted: [RemoteTombstone]? = nil,
         deletedTotal: Int? = nil, deletedHasMore: Bool? = nil,
         currentTopRevision: Int? = nil, nextCursor: String? = nil,
         nextDeletedOffset: Int? = nil, complete: Bool? = nil,
         notModified: Bool? = nil) {
        self.ok = ok
        self.serverTime = serverTime
        self.topRevision = topRevision
        self.count = count
        self.houses = houses
        self.total = total
        self.page = page
        self.pageSize = pageSize
        self.hasMore = hasMore
        self.deleted = deleted
        self.deletedTotal = deletedTotal
        self.deletedHasMore = deletedHasMore
        self.currentTopRevision = currentTopRevision
        self.nextCursor = nextCursor
        self.nextDeletedOffset = nextDeletedOffset
        self.complete = complete
        self.notModified = notModified
    }
}

/// b79：轻量变化摘要。只用于判断“哪套房变了”，详情再单套 GET。
struct RemoteHouseChange: Codable, Hashable, Identifiable {
    let roomKey: String
    let houseUid: String?
    let revision: Int
    let isDeleted: Bool?
    let mediaCount: Int?
    let updatedAt: String?
    let updatedBy: String?
    var id: String { roomKey }
}

struct RemoteHouseChanges: Codable {
    let ok: Bool
    let serverTime: String?
    let topRevision: Int
    let currentTopRevision: Int?
    let complete: Bool
    let resetRequired: Bool
    let houses: [RemoteHouseChange]
    let deleted: [RemoteTombstone]
    let deletedHasMore: Bool?
    let nextCursor: String?
    let count: Int?
    let notModified: Bool?

    init(ok: Bool, serverTime: String?, topRevision: Int,
         currentTopRevision: Int?, complete: Bool, resetRequired: Bool,
         houses: [RemoteHouseChange], deleted: [RemoteTombstone],
         deletedHasMore: Bool? = false, nextCursor: String? = "",
         count: Int? = nil, notModified: Bool? = false) {
        self.ok = ok
        self.serverTime = serverTime
        self.topRevision = topRevision
        self.currentTopRevision = currentTopRevision
        self.complete = complete
        self.resetRequired = resetRequired
        self.houses = houses
        self.deleted = deleted
        self.deletedHasMore = deletedHasMore
        self.nextCursor = nextCursor
        self.count = count
        self.notModified = notModified
    }
}

/// b79：启动/24 小时兜底的全量房号快照，不含密码和媒体数组。
struct RemoteHouseKey: Codable, Hashable, Identifiable {
    let roomKey: String
    let houseUid: String?
    let revision: Int
    let isDeleted: Bool?
    let mediaCount: Int?
    let updatedAt: String?
    var id: String { roomKey }
}

struct RemoteHouseKeys: Codable {
    let ok: Bool
    let serverTime: String?
    let topRevision: Int
    let currentTopRevision: Int?
    let houses: [RemoteHouseKey]
    let count: Int?
    let complete: Bool?
    let nextCursor: String?
    let notModified: Bool?

    init(ok: Bool, serverTime: String?, topRevision: Int,
         currentTopRevision: Int?, houses: [RemoteHouseKey],
         count: Int? = nil, complete: Bool? = true,
         nextCursor: String? = "", notModified: Bool? = false) {
        self.ok = ok
        self.serverTime = serverTime
        self.topRevision = topRevision
        self.currentTopRevision = currentTopRevision
        self.houses = houses
        self.count = count
        self.complete = complete
        self.nextCursor = nextCursor
        self.notModified = notModified
    }
}


struct RemoteLedgerList: Codable {
    let ok: Bool
    let roomKey: String
    let ledger: [RemoteLedgerEvent]
}

struct RemoteLedgerEvent: Codable, Identifiable {
    let id: String
    let ts: String
    let operatorName: String?
    let action: String
    let detail: String?
    let migrated: Bool?
    let fieldChanges: [RemoteFieldChange]?
    enum CodingKeys: String, CodingKey {
        case id, ts, operatorName = "operator", action, detail, migrated, fieldChanges
    }
}

struct RemoteFieldChange: Codable, Hashable {
    let field: String
    let oldValue: String
    let newValue: String
}

struct RemoteLedgerWriteItem: Codable {
    let ok: Bool?
    let id: String?
    let deduplicated: Bool?
}

struct RemoteLedgerWriteResult: Codable {
    let ok: Bool
    let results: [RemoteLedgerWriteItem]?
}

struct RemoteHouseStats: Codable {
    let ok: Bool
    let total: Int
    let tower1: Int
    let tower2: Int
    let pendingOutbox: Int
}

/// b29：设置页服务器磁盘用量（服务端 /api/house/storage）
struct RemoteStorageStats: Codable, Equatable {
    let ok: Bool
    let diskTotal: Int64
    let diskUsed: Int64
    let diskFree: Int64
    let diskPercent: Double
    let mediaBytes: Int64?
    let mediaFiles: Int?
    let houseCount: Int?
}

/// 服务器备份 zip 清单条目
struct RemoteBackupRecord: Codable {
    let name: String
    let size: Int64?
    let date: String?
    let isAuto: Bool?
}

struct RemoteBackupList: Codable {
    let ok: Bool
    let backups: [RemoteBackupRecord]
}

/// 批量写入单套结果：成功带服务器权威房源，失败带结构化错误。
struct HouseBatchWriteOutcome {
    let roomKey: String
    let house: RemoteHouse?
    let error: HouseAPIError?
}

struct RemoteOrphanMedia: Codable, Identifiable, Hashable {
    let objectKey: String
    let size: Int
    let modifiedAt: String
    var id: String { objectKey }
}

struct RemoteOrphanList: Codable {
    let ok: Bool
    let files: [RemoteOrphanMedia]
    let count: Int
    let totalBytes: Int
    let minAgeSeconds: Int
}

struct RemoteOrphanDeleteResult: Codable {
    let ok: Bool
    let deleted: [String]
    let skipped: [RemoteOrphanSkip]
}

struct RemoteOrphanSkip: Codable, Hashable {
    let objectKey: String
    let reason: String
}

struct HouseFieldConflict: Codable, Hashable, Identifiable {
    let field: String
    let label: String?
    let base: String?
    let client: String?
    let server: String?
    let serverOperator: String?
    let serverUpdatedAt: String?
    let serverOldValue: String?
    let serverNewValue: String?
    let serverRevision: Int?

    var id: String { field }
    var displayLabel: String { (label?.isEmpty == false ? label! : field) }
    var whoText: String {
        let who = (serverOperator?.isEmpty == false ? serverOperator! : "未知修改人")
        let when = (serverUpdatedAt?.isEmpty == false ? serverUpdatedAt! : "时间未知")
        return "\(who) 于 \(when)"
    }
}

/// b54：服务器删除用户后，App 下次联网收到 `user_revoked` 时统一弹窗。
/// 提示文案固定为“服务器已断开与你的连接，请与管理员联系”；同时清掉本机令牌，
/// 避免后续请求反复撞 403。标记落 UserDefaults，进程被杀后下次打开仍会弹一次。
@MainActor
final class ServerRevocationCenter: ObservableObject {
    static let shared = ServerRevocationCenter()
    private static let pendingKey = "server.revokedNoticePending.v1"
    private static let messageText = "服务器已断开与你的连接，请与管理员联系"

    @Published private(set) var message: String?

    private init() {
        if UserDefaults.standard.bool(forKey: Self.pendingKey) {
            message = Self.messageText
        }
    }

    func trigger() {
        UserDefaults.standard.set(true, forKey: Self.pendingKey)
        message = Self.messageText
        MeterCloudSync.shared.clearToken()
        SharedBridge.writeMirrors()
    }

    func dismiss() {
        UserDefaults.standard.set(false, forKey: Self.pendingKey)
        message = nil
    }
}

struct HouseAPIError: LocalizedError {
    let message: String
    /// 服务器已识别令牌，但该用户未被授权访问房源库（403）；此类错误不应自动重试
    let forbidden: Bool
    /// 乐观锁冲突：本机基于旧 revision 提交，服务器已有他人新版本
    let revisionConflict: Bool
    /// 新增房源时服务器已有同座同房号（房号重复）
    let duplicateRoom: Bool
    /// 字段级合并冲突：服务器同一字段也被其他设备改成了不同值
    let fieldConflict: Bool
    let fieldConflicts: [HouseFieldConflict]
    /// 代际过期：本机拿的是“同房号上一代”的旧页面/旧请求，服务器当前是另一条房源。
    let staleHouse: Bool
    let serverHouseUid: String?

    init(message: String, forbidden: Bool = false, revisionConflict: Bool = false,
         duplicateRoom: Bool = false, fieldConflict: Bool = false,
         fieldConflicts: [HouseFieldConflict] = [],
         staleHouse: Bool = false, serverHouseUid: String? = nil) {
        self.message = message
        self.forbidden = forbidden
        self.revisionConflict = revisionConflict
        self.duplicateRoom = duplicateRoom
        self.fieldConflict = fieldConflict
        self.fieldConflicts = fieldConflicts
        self.staleHouse = staleHouse
        self.serverHouseUid = serverHouseUid
    }

    var errorDescription: String? { message }
}

/// 「连接」测试结果：服务器可达 + 令牌状态
enum HouseConnectionCheck: Equatable {
    /// 可达，且本机令牌有效、具备房源权限
    case connectedWithAuth
    /// 可达，但本机尚未绑定账号令牌
    case reachableNoToken
    /// 连接失败，带可读原因
    case failed(String)

    var summary: String {
        switch self {
        case .connectedWithAuth: return "连接成功：服务器可达，账号已具备房源权限"
        case .reachableNoToken: return "服务器可达，但本机尚未绑定账号令牌（在本页输入服务器授权码接入）"
        case .failed(let reason): return reason
        }
    }

    var isPositive: Bool {
        if case .failed = self { return false }
        return true
    }
}

// MARK: - 客户端

@MainActor
final class HouseRemoteClient {
    static let shared = HouseRemoteClient()

    private let originKey = "house.originDeviceId.v1"
    private let timeout: TimeInterval = 12

    /// 稳定的本设备标识：服务器广播时排除这台设备（本机走本地通知，沿用现有文案）
    var originDeviceId: String {
        if let s = UserDefaults.standard.string(forKey: originKey), !s.isEmpty { return s }
        let s = "dev_" + UUID().uuidString.replacingOccurrences(of: "-", with: "").prefix(16).description
        UserDefaults.standard.set(s, forKey: originKey)
        return s
    }

    /// 最近一次房源清单响应的 ETag（仅内存，按账号会话有效）；第一页回传做 304 协商。
    private(set) var lastListETag: String?
    /// b79：轻量变化清单 ETag；无变化时服务器直接 304。
    private(set) var lastChangesETag: String?

    private var endpoint: String { EndpointSanitizer.clean(NotifyHub.shared.endpoint) }
    private var token: String? { MeterCloudSync.shared.token }
    private var operatorName: String { CloudUser.signedUsername }

    private init() {}

    // MARK: 基础请求

    private func makeRequest(_ path: String, method: String,
                             body: [String: Any]? = nil,
                             ifNoneMatch: String? = nil) async throws -> (Data, HTTPURLResponse) {
        guard let base = URL(string: endpoint),
              let url = URL(string: path, relativeTo: base) else {
            throw HouseAPIError(message: "服务器地址无效，请在「云端配置」检查服务器地址")
        }
        var req = URLRequest(url: url)
        req.httpMethod = method
        req.timeoutInterval = timeout
        req.setValue("application/json; charset=utf-8", forHTTPHeaderField: "Content-Type")
        if let t = token, !t.isEmpty {
            req.setValue("Bearer \(t)", forHTTPHeaderField: "Authorization")
        }
        if let body {
            req.httpBody = try JSONSerialization.data(withJSONObject: body)
        }
        if let ifNoneMatch { req.setValue(ifNoneMatch, forHTTPHeaderField: "If-None-Match") }
        let (data, resp) = try await URLSession.shared.data(for: req)
        guard let http = resp as? HTTPURLResponse else {
            throw HouseAPIError(message: "服务器无响应")
        }
        if http.statusCode == 403 {
            // b54：后台删除用户后，服务器对所有旧令牌回 403 + user_revoked。
            // 这是“账号被断开”，不是普通房源未授权，必须走全局弹窗。
            if let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               (obj["error"] as? String) == "user_revoked" {
                await MainActor.run { ServerRevocationCenter.shared.trigger() }
                throw HouseAPIError(message: "服务器已断开与你的连接，请与管理员联系",
                                    forbidden: true)
            }
            throw HouseAPIError(message: "暂无房源访问权限，请联系管理员开通", forbidden: true)
        }
        return (data, http)
    }

    /// b42：SSE 长连接请求。服务端 60 秒心跳，客户端超时设 120 秒，
    /// 心跳丢了也不会因为 URLRequest 默认 60 秒被提前掐断。
    func makeEventStreamRequest(since: Int?) -> URLRequest? {
        guard let base = URL(string: endpoint) else { return nil }
        var comps = URLComponents()
        comps.path = "/api/house/events"
        if let since, since > 0 {
            comps.queryItems = [URLQueryItem(name: "since", value: String(since))]
        }
        guard let url = comps.url(relativeTo: base) else { return nil }
        var req = URLRequest(url: url)
        req.httpMethod = "GET"
        req.timeoutInterval = 120
        req.setValue("text/event-stream", forHTTPHeaderField: "Accept")
        req.setValue("no-cache", forHTTPHeaderField: "Cache-Control")
        if let t = token, !t.isEmpty {
            req.setValue("Bearer \(t)", forHTTPHeaderField: "Authorization")
        }
        return req
    }

    private func decode<T: Decodable>(_ type: T.Type, data: Data) throws -> T {
        try JSONDecoder().decode(type, from: data)
    }

    private func encodedRoomKey(_ key: String) -> String {
        key.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? key
    }

    // MARK: 读

    /// 房源清单：默认增量拉取（since=上次追平版本），服务端同时回删除墓碑。
    /// 单页上限 500，默认 200；第一页带 If-None-Match，内容没变直接 304，
    /// 不下载重复 JSON（省流量），也不会因为 304 跳过任何版本——304 只会在
    /// 返回内容（含 topRevision）与客户端已缓存内容完全一致时发生。
    func listHouses(since: Int? = nil, ifNoneMatch: String? = nil) async throws -> RemoteHouseList {
        var all: [RemoteHouse] = []
        var allDeleted: [RemoteTombstone] = []
        var snapshotTop = 0
        var currentTop = 0
        var declaredTotal = 0
        var firstServerTime: String?
        var fixedUntil: Int?
        var deletedTotal = 0
        var complete = true
        var cursor: String?
        var page = 1
        var firstPage = true
        var initialDeletedHasMore = false
        var initialDeletedCount = 0
        while true {
            var comps = URLComponents()
            if let cursor, !cursor.isEmpty {
                comps.queryItems = [URLQueryItem(name: "pageSize", value: "200"),
                                    URLQueryItem(name: "cursor", value: cursor)]
            } else {
                comps.queryItems = [URLQueryItem(name: "page", value: String(page)),
                                    URLQueryItem(name: "pageSize", value: "200")]
            }
            if let since { comps.queryItems?.append(URLQueryItem(name: "since", value: String(since))) }
            if let fixedUntil { comps.queryItems?.append(URLQueryItem(name: "until", value: String(fixedUntil))) }
            let query = comps.percentEncodedQuery.map { "?" + $0 } ?? ""
            let path = "/api/house/houses" + query
            let etag = firstPage ? ifNoneMatch : nil
            let (data, http) = try await makeRequest(path, method: "GET", ifNoneMatch: etag)
            if firstPage, let newTag = http.value(forHTTPHeaderField: "ETag"), !newTag.isEmpty {
                lastListETag = newTag
            }
            if http.statusCode == 304 && firstPage {
                return RemoteHouseList(ok: true, serverTime: nil,
                                       topRevision: since ?? 0, count: 0, houses: [],
                                       total: nil, page: 1, pageSize: 0, hasMore: false,
                                       deleted: [], deletedTotal: 0, deletedHasMore: false,
                                       currentTopRevision: since ?? 0, nextCursor: "",
                                       nextDeletedOffset: 0, complete: true,
                                       notModified: true)
            }
            guard http.statusCode == 200 else {
                throw HouseAPIError(message: "读取房源失败（服务器 \(http.statusCode)）")
            }
            let part = try decode(RemoteHouseList.self, data: data)
            if firstServerTime == nil { firstServerTime = part.serverTime }
            if fixedUntil == nil {
                fixedUntil = part.topRevision
                snapshotTop = part.topRevision
                declaredTotal = part.total ?? part.count
                initialDeletedHasMore = part.deletedHasMore == true
                initialDeletedCount = (part.deleted ?? []).count
            }
            currentTop = max(currentTop, part.currentTopRevision ?? part.topRevision)
            all.append(contentsOf: part.houses)
            allDeleted.append(contentsOf: part.deleted ?? [])
            deletedTotal = part.deletedTotal ?? allDeleted.count
            firstPage = false
            // keyset：只要服务器给了下一页游标就继续；没有游标但 hasMore=true
            // 说明服务端仍是旧的 offset 分页，不能声称完整，交给上层跳过 prune。
            if part.hasMore == true {
                if let next = part.nextCursor, !next.isEmpty {
                    cursor = next
                    page += 1
                    if page > 200 { complete = false; break }
                    continue
                }
                complete = false
            }
            break
        }
        // 墓碑独立分页：从第一页实际返回数继续，不再用 (dp-1)*200 导致固定跳过前 200 条。
        if initialDeletedHasMore {
            var offset = initialDeletedCount
            while offset < 5000 {
                var dc = URLComponents()
                dc.queryItems = [URLQueryItem(name: "page", value: "1"),
                                 URLQueryItem(name: "pageSize", value: "500"),
                                 URLQueryItem(name: "deletedOnly", value: "1"),
                                 URLQueryItem(name: "deletedOffset", value: String(offset))]
                if let since { dc.queryItems?.append(URLQueryItem(name: "since", value: String(since))) }
                if let fixedUntil { dc.queryItems?.append(URLQueryItem(name: "until", value: String(fixedUntil))) }
                let dpath = "/api/house/houses" + (dc.percentEncodedQuery.map { "?" + $0 } ?? "")
                let (ddata, dhttp) = try await makeRequest(dpath, method: "GET")
                guard dhttp.statusCode == 200 else { complete = false; break }
                let dpart = try decode(RemoteHouseList.self, data: ddata)
                allDeleted.append(contentsOf: dpart.deleted ?? [])
                deletedTotal = dpart.deletedTotal ?? deletedTotal
                if dpart.deletedHasMore != true { break }
                let got = (dpart.deleted ?? []).count
                if got == 0 { complete = false; break }
                offset += got
            }
        }
        // 同一墓碑可能因分页重复，按 roomKey 去重；保留最高修订号。
        var tombByKey: [String: RemoteTombstone] = [:]
        for t in allDeleted {
            if let old = tombByKey[t.roomKey], old.deletedRevision >= t.deletedRevision { continue }
            tombByKey[t.roomKey] = t
        }
        let tombstones = Array(tombByKey.values).sorted { $0.deletedRevision < $1.deletedRevision }
        return RemoteHouseList(ok: true, serverTime: firstServerTime,
                               topRevision: snapshotTop, count: all.count, houses: all,
                               total: declaredTotal, page: 1, pageSize: all.count,
                               hasMore: !complete, deleted: tombstones,
                               deletedTotal: deletedTotal,
                               deletedHasMore: false,
                               currentTopRevision: currentTop,
                               nextCursor: "", nextDeletedOffset: 0,
                               complete: complete, notModified: false)
    }

    func getHouse(_ roomKey: String) async throws -> RemoteHouse? {
        let path = "/api/house/houses/\(encodedRoomKey(roomKey))"
        let (data, http) = try await makeRequest(path, method: "GET")
        if http.statusCode == 404 { return nil }
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "读取房源失败（服务器 \(http.statusCode)）")
        }
        return try decode(RemoteHouse.self, data: data)
    }

    /// b79：只拉“哪几套房变了”的轻量摘要，自动翻完 keyset 分页。
    /// 不返回密码/媒体数组；调用方只对 houses 里的房号单套 getHouse。
    func changes(since: Int, ifNoneMatch: String? = nil) async throws -> RemoteHouseChanges {
        var allHouses: [RemoteHouseChange] = []
        var allDeleted: [RemoteTombstone] = []
        var fixedUntil: Int?
        var cursor: String?
        var first = true
        var top = since
        var currentTop = since
        var complete = true
        var resetRequired = false
        while true {
            var comps = URLComponents()
            var items = [URLQueryItem(name: "since", value: String(since)),
                         URLQueryItem(name: "pageSize", value: "500")]
            if let fixedUntil {
                items.append(URLQueryItem(name: "until", value: String(fixedUntil)))
            }
            if let cursor, !cursor.isEmpty {
                items.append(URLQueryItem(name: "cursor", value: cursor))
            }
            comps.queryItems = items
            let path = "/api/house/changes" + (comps.percentEncodedQuery.map { "?" + $0 } ?? "")
            let etag = first ? ifNoneMatch : nil
            let (data, http) = try await makeRequest(path, method: "GET", ifNoneMatch: etag)
            if first, let tag = http.value(forHTTPHeaderField: "ETag"), !tag.isEmpty {
                lastChangesETag = tag
            }
            if first && http.statusCode == 304 {
                return RemoteHouseChanges(ok: true, serverTime: nil, topRevision: since,
                                          currentTopRevision: since, complete: true,
                                          resetRequired: false, houses: [], deleted: [],
                                          deletedHasMore: false, nextCursor: "",
                                          notModified: true)
            }
            guard http.statusCode == 200 else {
                throw HouseAPIError(message: "读取房源变化失败（服务器 \(http.statusCode)）")
            }
            let part = try decode(RemoteHouseChanges.self, data: data)
            if let count = part.count, count != part.houses.count {
                throw HouseAPIError(message: "房源变化清单不完整（\(part.houses.count)/\(count)），已停止本轮同步")
            }
            if first {
                fixedUntil = part.topRevision
                top = part.topRevision
                resetRequired = part.resetRequired
                if part.resetRequired {
                    return part
                }
            }
            currentTop = max(currentTop, part.currentTopRevision ?? part.topRevision)
            allHouses.append(contentsOf: part.houses)
            allDeleted.append(contentsOf: part.deleted)
            first = false
            if part.deletedHasMore == true {
                // 墓碑超过一页，摘要不完整；让上层改用 keys 全量房号快照，绝不静默漏删。
                complete = false
                break
            }
            if let next = part.nextCursor, !next.isEmpty {
                cursor = next
                continue
            }
            if part.complete == false { complete = false }
            break
        }
        var tombByKey: [String: RemoteTombstone] = [:]
        for t in allDeleted {
            if let old = tombByKey[t.roomKey], old.deletedRevision >= t.deletedRevision { continue }
            tombByKey[t.roomKey] = t
        }
        return RemoteHouseChanges(ok: true, serverTime: nil, topRevision: top,
                                  currentTopRevision: currentTop, complete: complete,
                                  resetRequired: resetRequired, houses: allHouses,
                                  deleted: Array(tombByKey.values).sorted {
                                      $0.deletedRevision < $1.deletedRevision
                                  },
                                  deletedHasMore: false, nextCursor: "",
                                  notModified: false)
    }

    /// b79：启动/24 小时兜底的全量房号快照（无密码、无媒体数组）。
    /// 大房源量时服务端分页，这里自动翻到 complete=true 才返回，绝不能用半份快照做删除对账。
    func houseKeys() async throws -> RemoteHouseKeys {
        var all: [RemoteHouseKey] = []
        var cursor: String?
        var top = 0
        var currentTop = 0
        while true {
            var comps = URLComponents()
            var items = [URLQueryItem(name: "pageSize", value: "500")]
            if let cursor, !cursor.isEmpty {
                items.append(URLQueryItem(name: "cursor", value: cursor))
            }
            comps.queryItems = items
            let path = "/api/house/keys" + (comps.percentEncodedQuery.map { "?" + $0 } ?? "")
            let (data, http) = try await makeRequest(path, method: "GET")
            guard http.statusCode == 200 else {
                throw HouseAPIError(message: "读取房号快照失败（服务器 \(http.statusCode)）")
            }
            let part = try decode(RemoteHouseKeys.self, data: data)
            if let count = part.count, count != part.houses.count {
                throw HouseAPIError(message: "房号快照不完整（\(part.houses.count)/\(count)），本次不改本机，请稍后重试")
            }
            all.append(contentsOf: part.houses)
            top = max(top, part.topRevision)
            currentTop = max(currentTop, part.currentTopRevision ?? part.topRevision)
            if part.complete == false {
                if let next = part.nextCursor, !next.isEmpty {
                    cursor = next
                    continue
                }
                throw HouseAPIError(message: "房号快照未翻完，本次不改本机，请稍后重试")
            }
            return RemoteHouseKeys(ok: true, serverTime: part.serverTime,
                                   topRevision: top, currentTopRevision: currentTop,
                                   houses: all, count: all.count,
                                   complete: true, nextCursor: "", notModified: false)
        }
    }

    func ledger(_ roomKey: String) async throws -> [RemoteLedgerEvent] {
        let path = "/api/house/houses/\(encodedRoomKey(roomKey))/ledger"
        let (data, http) = try await makeRequest(path, method: "GET")
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "读取账本失败（服务器 \(http.statusCode)）")
        }
        return try decode(RemoteLedgerList.self, data: data).ledger
    }

    /// 上报一条账本事件（append-only，服务器按事件 id 幂等去重）；不进实时广播
    func appendLedger(roomKey: String, event: HouseLedgerEvent,
                      houseUid: String? = nil) async throws {
        let ts = ISO8601DateFormatter().string(from: event.date)
        let changes = event.fieldChanges.map { ch -> [String: String] in
            ["field": ch.field, "oldValue": ch.oldValue, "newValue": ch.newValue]
        }
        var body: [String: Any] = [
            "id": event.id,
            "ts": ts,
            "operator": operatorName,
            "originDeviceId": originDeviceId,
            "action": event.action,
            "detail": event.detail,
            "migrated": event.migrated,
            "fieldChanges": changes,
        ]
        if let houseUid, !houseUid.isEmpty { body["houseUid"] = houseUid }
        let path = "/api/house/houses/\(encodedRoomKey(roomKey))/ledger"
        let (data, http) = try await makeRequest(path, method: "POST", body: body)
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "账本同步失败（服务器 \(http.statusCode)）")
        }
        let result = try decode(RemoteLedgerWriteResult.self, data: data)
        guard result.ok else {
            throw HouseAPIError(message: "服务器未接收账本事件")
        }
    }

    func stats() async throws -> RemoteHouseStats {
        let (data, http) = try await makeRequest("/api/house/stats", method: "GET")
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "读取统计失败（服务器 \(http.statusCode)）")
        }
        return try decode(RemoteHouseStats.self, data: data)
    }

    /// 连接测试：先打公开 health 验证地址可达；有本机令牌再用 stats 校验鉴权与房源权限。
    /// 不抛错，结果统一回 HouseConnectionCheck，便于设置页直接展示成功/失败原因。
    func testConnection() async -> HouseConnectionCheck {
        guard let base = URL(string: endpoint),
              let healthURL = URL(string: "/api/house/health", relativeTo: base) else {
            return .failed("服务器地址无效")
        }
        // 1) 公开 health：验证地址可达、服务在线
        do {
            var req = URLRequest(url: healthURL)
            req.httpMethod = "GET"
            req.timeoutInterval = 8
            let (_, resp) = try await URLSession.shared.data(for: req)
            guard let http = resp as? HTTPURLResponse else { return .failed("服务器无响应") }
            guard http.statusCode == 200 else {
                return .failed("服务器响应异常（HTTP \(http.statusCode)）")
            }
        } catch {
            return .failed("无法连接到服务器：\(error.localizedDescription)")
        }

        // 2) 可达但本机无令牌：提示未绑定账号，不算失败
        guard let t = token, !t.isEmpty else { return .reachableNoToken }

        // 3) 有令牌：stats 校验鉴权与房源权限
        guard let statsURL = URL(string: "/api/house/stats", relativeTo: base) else {
            return .failed("服务器地址无效")
        }
        do {
            var req = URLRequest(url: statsURL)
            req.httpMethod = "GET"
            req.timeoutInterval = 8
            req.setValue("Bearer \(t)", forHTTPHeaderField: "Authorization")
            let (_, resp) = try await URLSession.shared.data(for: req)
            let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
            switch code {
            case 200: return .connectedWithAuth
            case 401: return .failed("令牌无效或已过期，请重新绑定账号")
            case 403: return .failed("当前账号暂无房源访问权限")
            default: return .failed("鉴权失败（HTTP \(code)）")
            }
        } catch {
            return .failed("令牌校验失败：\(error.localizedDescription)")
        }
    }

    // MARK: 保存前轻量测速

    struct NetworkSpeedSample {
        let downBytesPerSecond: Double
        let upBytesPerSecond: Double
    }

    /// b68：保存前用 1–64KB 小包实测上下行，不写库、不碰媒体。
    /// 返回 nil 表示 5 秒内连不通或服务器没响应，按不可达处理。
    func probeNetworkSpeed(sampleBytes: Int = 24_576) async -> NetworkSpeedSample? {
        guard let base = URL(string: endpoint) else { return nil }
        let bytes = max(1024, min(65_536, sampleBytes))
        var components = URLComponents(url: base.appendingPathComponent("api/house/speedtest"),
                                       resolvingAgainstBaseURL: false)
        components?.queryItems = [URLQueryItem(name: "bytes", value: String(bytes))]
        guard let getURL = components?.url else { return nil }

        var getReq = URLRequest(url: getURL)
        getReq.httpMethod = "GET"
        getReq.timeoutInterval = 5
        getReq.cachePolicy = .reloadIgnoringLocalCacheData
        if let t = token, !t.isEmpty {
            getReq.setValue("Bearer \(t)", forHTTPHeaderField: "Authorization")
        }
        let downStart = CFAbsoluteTimeGetCurrent()
        guard let (downData, downResp) = try? await URLSession.shared.data(for: getReq),
              (downResp as? HTTPURLResponse)?.statusCode == 200,
              let obj = (try? JSONSerialization.jsonObject(with: downData)) as? [String: Any],
              let b64 = obj["data"] as? String,
              let payload = Data(base64Encoded: b64), !payload.isEmpty else {
            return nil
        }
        let downElapsed = max(0.05, CFAbsoluteTimeGetCurrent() - downStart)
        let downBps = Double(payload.count) / downElapsed

        var postReq = URLRequest(url: getURL)
        postReq.httpMethod = "POST"
        postReq.timeoutInterval = 6
        postReq.cachePolicy = .reloadIgnoringLocalCacheData
        postReq.setValue("application/octet-stream", forHTTPHeaderField: "Content-Type")
        if let t = token, !t.isEmpty {
            postReq.setValue("Bearer \(t)", forHTTPHeaderField: "Authorization")
        }
        postReq.httpBody = Data(repeating: 0x41, count: bytes)
        let upStart = CFAbsoluteTimeGetCurrent()
        guard let (upData, upResp) = try? await URLSession.shared.data(for: postReq),
              (upResp as? HTTPURLResponse)?.statusCode == 200,
              let upObj = (try? JSONSerialization.jsonObject(with: upData)) as? [String: Any],
              (upObj["ok"] as? Bool) == true else {
            return nil
        }
        let upElapsed = max(0.05, CFAbsoluteTimeGetCurrent() - upStart)
        return NetworkSpeedSample(downBytesPerSecond: downBps,
                                  upBytesPerSecond: Double(bytes) / upElapsed)
    }

    // MARK: 媒体（服务器本地磁盘，二进制直传/直出）

    /// 上传单个媒体文件到服务器；返回服务器相对引用 objectKey 与落盘文件名
    func uploadMedia(roomKey: String, fileName: String, kind: String,
                     data: Data, houseUid: String? = nil,
                     onTranscodeProgress: ((Double) -> Void)? = nil,
                     onUploadProgress: ((Int64, Int64, Double) -> Void)? = nil) async throws -> (objectKey: String, fileName: String) {
        let path = "/api/house/media/\(encodedRoomKey(roomKey))"
        guard let base = URL(string: endpoint),
              let url = URL(string: path, relativeTo: base) else {
            throw HouseAPIError(message: "服务器地址无效")
        }

        // 上传前统一走分享压缩同一套参数：图片长边 ≤1600/JPEG 0.8；视频 960/1 Mbps H.264 mp4。
        // 本地旧版本已经落盘的 .mov 也在这里补转码，避免原片直传。
        var uploadData = data
        var uploadName = MediaNaming.remoteName(fileName: fileName, kind: kind)
        let ext = (fileName as NSString).pathExtension.lowercased()
        if kind == "video" {
            let container = MediaNaming.videoExtension(for: data)
            // 只补转真正的 QuickTime 原片；已是 mp4 容器（含本地 .mov 名但内容已压成 mp4）不重复转码。
            if container == "mov" {
                if let mp4 = await MediaOptimizer.optimizedVideoDataForUpload(
                    from: data, compress: shareCompressionEnabled,
                    onProgress: onTranscodeProgress) {
                    uploadData = mp4
                    uploadName = (uploadName as NSString).deletingPathExtension + ".mp4"
                }
            }
        } else if ["jpg", "jpeg"].contains(ext), data.count > 2_500_000 {
            if let jpeg = MediaOptimizer.optimizedImageDataForUpload(data, compress: true) {
                uploadData = jpeg
            }
        }

        let sha = SHA256.hash(data: uploadData).map { String(format: "%02x", $0) }.joined()
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 300
        req.setValue("application/octet-stream", forHTTPHeaderField: "Content-Type")
        req.setValue(sha, forHTTPHeaderField: "X-Content-SHA256")
        if let houseUid, !houseUid.isEmpty {
            req.setValue(houseUid, forHTTPHeaderField: "X-House-UID")
        }
        // HTTP 头只能是 ASCII：中文房号/文件名的原始值会被 URLSession 截断成 ASCII 前缀
        //（实测 1-1234测试-... → 服务端只收到 1-1234）。这里百分号编码，服务端 unquote 还原，
        // 保证落盘名与客户端账本引用一致。
        let headerName = uploadName.addingPercentEncoding(
            withAllowedCharacters: CharacterSet(charactersIn:
                "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")) ?? uploadName
        req.setValue(headerName, forHTTPHeaderField: "X-File-Name")
        req.setValue(kind, forHTTPHeaderField: "X-Kind")
        if let t = token, !t.isEmpty {
            req.setValue("Bearer \(t)", forHTTPHeaderField: "Authorization")
        }
        req.httpBody = uploadData
        onUploadProgress?(0, Int64(uploadData.count), 0)
        let (respData, resp) = try await URLSession.shared.data(for: req)
        onUploadProgress?(Int64(uploadData.count), Int64(uploadData.count), 0)
        guard let http = resp as? HTTPURLResponse else {
            throw HouseAPIError(message: "媒体上传失败（服务器响应无效）")
        }
        if http.statusCode == 403 {
            throw HouseAPIError(message: "暂无房源访问权限，请联系管理员开通", forbidden: true)
        }
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "媒体上传失败（服务器 \(http.statusCode)）")
        }
        let envelope = try decode(RemoteMediaUpload.self, data: respData)
        guard envelope.ok, let objectKey = envelope.objectKey else {
            throw HouseAPIError(message: "服务器未返回媒体引用")
        }
        let actualName = envelope.fileName ?? uploadName
        // 本地保留原文件名/后缀，服务器可能唯一化或把视频转成 .mp4；
        // 这里把 objectKey ↔ 本地名写进共享映射，后续 media_refs / 播放 / 删除都用真实对。
        HouseMediaNameMap.set(roomKey: roomKey, objectKey: objectKey,
                              localFileName: fileName)
        return (objectKey, actualName)
    }

    /// 从本地文件流式上传：大视频不再先 Data(contentsOf:) 全读进内存。
    /// 只有确实需要转码的 QuickTime 原片、以及 >2.5MB 的 JPG 才回退到内存优化路径。
    func uploadMedia(fileURL: URL, roomKey: String, fileName: String,
                     kind: String, houseUid: String? = nil,
                     onTranscodeProgress: ((Double) -> Void)? = nil,
                     onUploadProgress: ((Int64, Int64, Double) -> Void)? = nil) async throws -> (objectKey: String, fileName: String) {
        var uploadURL = fileURL
        var uploadName = MediaNaming.remoteName(fileName: fileName, kind: kind)
        var tempURL: URL?
        defer { if let tempURL { try? FileManager.default.removeItem(at: tempURL) } }
        let ext = (fileName as NSString).pathExtension.lowercased()
        let attrs = try? FileManager.default.attributesOfItem(atPath: fileURL.path)
        let size = (attrs?[.size] as? NSNumber)?.intValue ?? 0

        if kind == "video" {
            // 只有容器确实是 QuickTime 才需要整段读入转码；已是 mp4 的本地 .mov 直接流式上传。
            let container = MediaNaming.videoExtension(forFile: fileURL)
            if container == "mov" {
                guard let data = try? Data(contentsOf: fileURL),
                      let mp4 = await MediaOptimizer.optimizedVideoDataForUpload(
                        from: data, compress: shareCompressionEnabled,
                        onProgress: onTranscodeProgress) else {
                    // 转码失败时退回旧路径，保证“能传上去”优先于内存优化。
                    return try await uploadMedia(roomKey: roomKey, fileName: fileName,
                                                 kind: kind, data: Data(contentsOf: fileURL),
                                                 houseUid: houseUid,
                                                 onTranscodeProgress: onTranscodeProgress,
                                                 onUploadProgress: onUploadProgress)
                }
                let tmp = FileManager.default.temporaryDirectory
                    .appendingPathComponent(UUID().uuidString + ".mp4")
                try mp4.write(to: tmp)
                tempURL = tmp
                uploadURL = tmp
                uploadName = (uploadName as NSString).deletingPathExtension + ".mp4"
            }
        } else if ["jpg", "jpeg"].contains(ext), size > 2_500_000 {
            // 大图需要压缩后再传，回退旧路径；普通照片全部流式。
            return try await uploadMedia(roomKey: roomKey, fileName: fileName,
                                         kind: kind, data: Data(contentsOf: fileURL),
                                         houseUid: houseUid,
                                         onTranscodeProgress: onTranscodeProgress,
                                         onUploadProgress: onUploadProgress)
        }

        // 流式算 SHA-256，避免为算哈希再整文件读一遍。
        var hasher = SHA256()
        let handle = try FileHandle(forReadingFrom: uploadURL)
        defer { try? handle.close() }
        while true {
            let chunk = try handle.read(upToCount: 1_048_576) ?? Data()
            if chunk.isEmpty { break }
            hasher.update(data: chunk)
        }
        let sha = hasher.finalize().map { String(format: "%02x", $0) }.joined()

        let path = "/api/house/media/\(encodedRoomKey(roomKey))"
        guard let base = URL(string: endpoint),
              let url = URL(string: path, relativeTo: base) else {
            throw HouseAPIError(message: "服务器地址无效")
        }
        let headerName = uploadName.addingPercentEncoding(
            withAllowedCharacters: CharacterSet(charactersIn:
                "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")) ?? uploadName
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 300
        req.setValue("application/octet-stream", forHTTPHeaderField: "Content-Type")
        req.setValue(sha, forHTTPHeaderField: "X-Content-SHA256")
        req.setValue(headerName, forHTTPHeaderField: "X-File-Name")
        req.setValue(kind, forHTTPHeaderField: "X-Kind")
        if let houseUid, !houseUid.isEmpty {
            req.setValue(houseUid, forHTTPHeaderField: "X-House-UID")
        }
        if let t = token, !t.isEmpty {
            req.setValue("Bearer \(t)", forHTTPHeaderField: "Authorization")
        }
        let progressDelegate = MediaUploadProgressDelegate(onProgress: onUploadProgress)
        let (respData, resp) = try await URLSession.shared.upload(for: req, fromFile: uploadURL,
                                                                  delegate: progressDelegate)
        guard let http = resp as? HTTPURLResponse else {
            throw HouseAPIError(message: "媒体上传失败（服务器响应无效）")
        }
        if http.statusCode == 403 {
            throw HouseAPIError(message: "暂无房源访问权限，请联系管理员开通", forbidden: true)
        }
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "媒体上传失败（服务器 \(http.statusCode)）")
        }
        let envelope = try decode(RemoteMediaUpload.self, data: respData)
        guard envelope.ok, let objectKey = envelope.objectKey else {
            throw HouseAPIError(message: "服务器未返回媒体引用")
        }
        let actualName = envelope.fileName ?? uploadName
        HouseMediaNameMap.set(roomKey: roomKey, objectKey: objectKey,
                              localFileName: fileName)
        return (objectKey, actualName)
    }

    /// 流式下载到指定临时文件：大视频不再整段 Data 进内存。
    func downloadMediaToFile(roomKey: String, fileName: String,
                             destination: URL,
                             onProgress: ((Double) -> Void)? = nil) async throws {
        let remoteName: String
        if let objectKey = HouseMediaNameMap.objectKey(roomKey: roomKey, localFileName: fileName) {
            remoteName = (objectKey as NSString).lastPathComponent
        } else {
            let kind = ["mov", "m4v", "mp4", "avi"].contains(
                (fileName as NSString).pathExtension.lowercased()) ? "video" : "image"
            remoteName = MediaNaming.remoteName(fileName: fileName, kind: kind)
        }
        let path = "/api/house/media/\(encodedRoomKey(roomKey))/\(encodedRoomKey(remoteName))"
        guard let base = URL(string: endpoint),
              let url = URL(string: path, relativeTo: base) else {
            throw HouseAPIError(message: "服务器地址无效")
        }
        var req = URLRequest(url: url)
        req.httpMethod = "GET"
        req.timeoutInterval = 300
        if let t = token, !t.isEmpty {
            req.setValue("Bearer \(t)", forHTTPHeaderField: "Authorization")
        }
        if let onProgress {
            // 视频可能几十 MB，必须按字节回报，不能等整个文件下完才跳 100%。
            let observer = MediaDownloadObserver(destination: destination,
                                                 onProgress: onProgress)
            let session = URLSession(configuration: .default, delegate: observer,
                                     delegateQueue: nil)
            defer { session.finishTasksAndInvalidate() }
            try await withCheckedThrowingContinuation {
                (continuation: CheckedContinuation<Void, Error>) in
                observer.continuation = continuation
                session.downloadTask(with: req).resume()
            }
            return
        }
        let (tmp, resp) = try await URLSession.shared.download(for: req)
        guard let http = resp as? HTTPURLResponse else {
            throw HouseAPIError(message: "媒体下载失败（服务器响应无效）")
        }
        if http.statusCode == 403 {
            throw HouseAPIError(message: "暂无房源访问权限，请联系管理员开通", forbidden: true)
        }
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "媒体下载失败（服务器 \(http.statusCode)）")
        }
        try? FileManager.default.removeItem(at: destination)
        try FileManager.default.moveItem(at: tmp, to: destination)
    }

    /// 从服务器下载媒体二进制
    func downloadMedia(roomKey: String, fileName: String) async throws -> Data {
        // 服务器可能已把本地名唯一化/转成 .mp4：优先按映射取真实落盘名
        let remoteName: String
        if let objectKey = HouseMediaNameMap.objectKey(roomKey: roomKey, localFileName: fileName) {
            remoteName = (objectKey as NSString).lastPathComponent
        } else {
            let kind = ["mov", "m4v", "mp4", "avi"].contains((fileName as NSString).pathExtension.lowercased()) ? "video" : "image"
            remoteName = MediaNaming.remoteName(fileName: fileName, kind: kind)
        }
        let path = "/api/house/media/\(encodedRoomKey(roomKey))/\(encodedRoomKey(remoteName))"
        guard let base = URL(string: endpoint),
              let url = URL(string: path, relativeTo: base) else {
            throw HouseAPIError(message: "服务器地址无效")
        }
        var req = URLRequest(url: url)
        req.httpMethod = "GET"
        req.timeoutInterval = 120
        if let t = token, !t.isEmpty {
            req.setValue("Bearer \(t)", forHTTPHeaderField: "Authorization")
        }
        let (data, resp) = try await URLSession.shared.data(for: req)
        guard let http = resp as? HTTPURLResponse else {
            throw HouseAPIError(message: "媒体下载失败（服务器响应无效）")
        }
        if http.statusCode == 403 {
            throw HouseAPIError(message: "暂无房源访问权限，请联系管理员开通", forbidden: true)
        }
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "媒体下载失败（服务器 \(http.statusCode)）")
        }
        return data
    }

    /// 本地文件名 → 服务器落盘名（优先上传映射，其次按视频 .mp4 规则换算）。
    private func remoteMediaName(roomKey: String, fileName: String) -> String {
        if let objectKey = HouseMediaNameMap.objectKey(roomKey: roomKey,
                                                       localFileName: fileName) {
            return (objectKey as NSString).lastPathComponent
        }
        let kind = ["mov", "m4v", "mp4", "avi"].contains(
            (fileName as NSString).pathExtension.lowercased()) ? "video" : "image"
        return MediaNaming.remoteName(fileName: fileName, kind: kind)
    }

    /// 批量删除服务器媒体：一次请求删完本次动作的所有文件，服务端只推一次通知。
    func deleteMediaBatch(roomKey: String, fileNames: [String],
                          houseUid: String? = nil,
                          expectedRevision: Int? = nil) async throws -> RemoteMediaDeleteResult {
        let remoteNames = Array(Set(fileNames.map { remoteMediaName(roomKey: roomKey, fileName: $0) }))
        var body: [String: Any] = ["files": remoteNames]
        if let houseUid, !houseUid.isEmpty { body["houseUid"] = houseUid }
        if let expectedRevision { body["expectedRevision"] = expectedRevision }
        body["operator"] = operatorName
        body["originDeviceId"] = originDeviceId
        let path = "/api/house/media/\(encodedRoomKey(roomKey))"
        let (data, http) = try await makeRequest(path, method: "DELETE", body: body)
        guard http.statusCode == 200 else {
            if http.statusCode == 409 {
                let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
                if obj?["error"] as? String == "stale_house" {
                    throw HouseAPIError(message: "这套房已被其他账号删除并重新收录，旧页面不能再删图",
                                        staleHouse: true)
                }
            }
            throw HouseAPIError(message: "媒体删除失败（服务器 \(http.statusCode)）")
        }
        return try JSONDecoder().decode(RemoteMediaDeleteResult.self, from: data)
    }

    /// 删除服务器上的单个媒体文件（兼容旧调用；新代码优先 deleteMediaBatch）
    @discardableResult
    func deleteMedia(roomKey: String, fileName: String,
                     houseUid: String? = nil, expectedRevision: Int? = nil) async throws -> Int? {
        let remoteName = remoteMediaName(roomKey: roomKey, fileName: fileName)
        let path = "/api/house/media/\(encodedRoomKey(roomKey))/\(encodedRoomKey(remoteName))"
        var body: [String: Any] = [:]
        if let houseUid, !houseUid.isEmpty { body["houseUid"] = houseUid }
        if let expectedRevision { body["expectedRevision"] = expectedRevision }
        if !body.isEmpty {
            body["operator"] = operatorName
            body["originDeviceId"] = originDeviceId
        }
        let (data, http) = try await makeRequest(path, method: "DELETE",
                                                 body: body.isEmpty ? nil : body)
        guard http.statusCode == 200 else {
            if http.statusCode == 409 {
                let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
                if obj?["error"] as? String == "stale_house" {
                    throw HouseAPIError(message: "这套房已被其他账号删除并重新收录，旧页面不能再删图",
                                        staleHouse: true)
                }
            }
            throw HouseAPIError(message: "媒体删除失败（服务器 \(http.statusCode)）")
        }
        let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        return obj?["revision"] as? Int
    }

    // MARK: 备份 zip（服务器本地磁盘）

    /// 读取服务器备份清单
    func listBackups() async throws -> [RemoteBackupRecord] {
        let (data, http) = try await makeRequest("/api/house/backups", method: "GET")
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "读取备份清单失败（服务器 \(http.statusCode)）")
        }
        return try decode(RemoteBackupList.self, data: data).backups
    }

    /// 上传备份 zip 到服务器；isAuto 标记快速自动备份（云端保留策略据此裁剪）。
    /// v2.72 对齐：zip 从文件流式上传并回报真实进度，不再整包读进内存（全量备份含照片视频，避免 OOM）。
    func uploadBackup(fileURL: URL, name: String, isAuto: Bool,
                      progress: @escaping (Double) -> Void) async throws {
        guard let base = URL(string: endpoint),
              let url = URL(string: "/api/house/backups", relativeTo: base) else {
            throw HouseAPIError(message: "服务器地址无效")
        }
        let sha = try Self.sha256HexOfFile(fileURL)
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 600
        req.setValue("application/octet-stream", forHTTPHeaderField: "Content-Type")
        req.setValue(sha, forHTTPHeaderField: "X-Content-SHA256")
        req.setValue(Self.percentEncodedHeaderValue(name), forHTTPHeaderField: "X-Backup-Name")
        req.setValue(isAuto ? "1" : "0", forHTTPHeaderField: "X-Is-Auto")
        if let t = token, !t.isEmpty {
            req.setValue("Bearer \(t)", forHTTPHeaderField: "Authorization")
        }
        let delegate = BackupUploadProgressDelegate(onProgress: progress)
        let session = URLSession(configuration: .ephemeral, delegate: delegate, delegateQueue: nil)
        defer { session.invalidateAndCancel() }
        let task = session.uploadTask(with: req, fromFile: fileURL)
        try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
            delegate.onCompletion = { result in
                switch result {
                case .success:
                    cont.resume()
                case .failure(let error):
                    cont.resume(throwing: error)
                }
            }
            task.resume()
        }
    }

    /// 从服务器下载备份 zip 到指定文件（流式落盘，不整包进内存；CRC 校验由调用方完成）。
    func downloadBackup(name: String, to destination: URL) async throws {
        let path = "/api/house/backups/\(encodedRoomKey(name))"
        guard let base = URL(string: endpoint),
              let url = URL(string: path, relativeTo: base) else {
            throw HouseAPIError(message: "服务器地址无效")
        }
        var req = URLRequest(url: url)
        req.httpMethod = "GET"
        req.timeoutInterval = 600
        if let t = token, !t.isEmpty {
            req.setValue("Bearer \(t)", forHTTPHeaderField: "Authorization")
        }
        let (tempURL, resp) = try await URLSession.shared.download(for: req)
        guard let http = resp as? HTTPURLResponse else {
            try? FileManager.default.removeItem(at: tempURL)
            throw HouseAPIError(message: "备份下载失败（服务器响应无效）")
        }
        if http.statusCode == 403 {
            try? FileManager.default.removeItem(at: tempURL)
            throw HouseAPIError(message: "暂无房源访问权限，请联系管理员开通", forbidden: true)
        }
        guard http.statusCode == 200 else {
            try? FileManager.default.removeItem(at: tempURL)
            throw HouseAPIError(message: "备份下载失败（服务器 \(http.statusCode)）")
        }
        try? FileManager.default.removeItem(at: destination)
        try FileManager.default.moveItem(at: tempURL, to: destination)
    }

    /// 从服务器下载备份 zip 二进制（少量调用方使用；大文件请走 downloadBackup(name:to:)）
    func downloadBackup(name: String) async throws -> Data {
        let temp = FileManager.default.temporaryDirectory
            .appendingPathComponent("backup-\(UUID().uuidString).zip")
        defer { try? FileManager.default.removeItem(at: temp) }
        try await downloadBackup(name: name, to: temp)
        return try Data(contentsOf: temp)
    }

    /// HTTP 头只能安全放 ASCII；备份名含「快速_/全量_/自动」中文，统一百分号编码，
    /// 服务端 _header_text 会先还原 UTF-8 再 unquote，落盘仍是中文原名。
    private static func percentEncodedHeaderValue(_ value: String) -> String {
        let allowed = CharacterSet(charactersIn: "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
        return value.addingPercentEncoding(withAllowedCharacters: allowed) ?? value
    }

    /// 流式计算备份文件 SHA256（不整包读入内存）。
    private static func sha256HexOfFile(_ url: URL) throws -> String {
        var hasher = SHA256()
        let handle = try FileHandle(forReadingFrom: url)
        defer { try? handle.close() }
        while let chunk = try handle.read(upToCount: 1_048_576), !chunk.isEmpty {
            hasher.update(data: chunk)
        }
        return hasher.finalize().map { String(format: "%02x", $0) }.joined()
    }

    /// 删除服务器上的备份 zip
    func deleteBackup(name: String) async throws {
        let path = "/api/house/backups/\(encodedRoomKey(name))"
        let (_, http) = try await makeRequest(path, method: "DELETE")
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "备份删除失败（服务器 \(http.statusCode)）")
        }
    }

    /// 服务器模式回补本地缺失媒体：按本地记录名单逐个从服务器下载落盘，已存在的跳过；
    /// 单个缺失跳过不中断整批。返回本次新落盘的文件及失败名单，供任务中心结算。
    func downloadMissingMedia(roomKey: String, records: [(fileName: String, kind: String)],
                              shouldPause: (() -> Bool)? = nil,
                              onProgress: ((Int, Int, String) -> Void)? = nil,
                              onFileProgress: ((Int, String, Double) -> Void)? = nil) async -> MediaDownloadResult {
        let existing = Set(MediaStore.existingFileNames(roomKey: roomKey).map { MediaNaming.canonicalKey($0) })
        var done: [DownloadedMedia] = []
        var failed: [String] = []
        let imageExts = [".jpg", ".jpeg", ".png", ".heic", ".webp", ".gif"]
        let tmpDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("house-dl-\(UUID().uuidString)", isDirectory: true)
        try? FileManager.default.createDirectory(at: tmpDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tmpDir) }
        for (idx, record) in records.enumerated() {
            if shouldPause?() == true {
                return MediaDownloadResult(files: done, failedFiles: failed, paused: true)
            }
            defer { onProgress?(idx + 1, records.count, record.fileName) }
            let name = record.fileName
            let lower = name.lowercased()
            let isVideo = record.kind == "video" || lower.hasSuffix(".mp4") || lower.hasSuffix(".mov") || lower.hasSuffix(".m4v")
            let isImage = !isVideo && imageExts.contains { lower.hasSuffix($0) }
            guard isVideo || isImage else { continue }
            if existing.contains(MediaNaming.canonicalKey(name)) { continue }

            // 服务器视频统一 .mp4：记录若是 .mov，先试记录名再回退 .mp4
            let candidates: [String]
            if isVideo {
                let base = (name as NSString).deletingPathExtension
                candidates = [name, base + ".mp4"]
            } else {
                candidates = [name]
            }
            var downloadedURL: URL?
            var remoteName = name
            for candidate in candidates {
                let tmp = tmpDir.appendingPathComponent("\(idx)-\(candidate)")
                if (try? await downloadMediaToFile(
                    roomKey: roomKey, fileName: candidate, destination: tmp,
                    onProgress: { fraction in
                        onFileProgress?(idx, name, fraction)
                    })) != nil {
                    downloadedURL = tmp
                    remoteName = candidate
                    break
                }
            }
            guard let downloadedURL else {
                failed.append(name)
                continue
            }

            let saveName: String
            if isVideo {
                let ext = MediaNaming.videoExtension(forFile: downloadedURL)
                saveName = ((remoteName as NSString).deletingPathExtension) + "." + ext
            } else {
                saveName = remoteName
            }
            guard MediaStore.importFile(from: downloadedURL, as: saveName, roomKey: roomKey) else {
                failed.append(name)
                continue
            }
            done.append(DownloadedMedia(fileName: saveName, kind: isVideo ? "video" : "image"))
        }
        return MediaDownloadResult(files: done, failedFiles: failed)
    }

    // MARK: 配置 / 名片 / 分享记录（服务器权威）

    /// 读取应用远程配置（返回 config 字典，解码为 RemoteConfig.Payload）
    func fetchConfig() async throws -> [String: Any] {
        let (data, http) = try await makeRequest("/api/house/config", method: "GET")
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "读取配置失败（服务器 \(http.statusCode)）")
        }
        let json = try JSONSerialization.jsonObject(with: data) as? [String: Any]
        return (json?["config"] as? [String: Any]) ?? [:]
    }

    /// b29：公开在线更新块（无需房屋库授权，检查更新专用）
    func fetchPublicUpdate() async throws -> [String: Any] {
        // 附带时间戳绕开代理/系统 URL 缓存；服务器按路径匹配，不看该查询参数。
        let stamp = Int(Date().timeIntervalSince1970)
        let (data, http) = try await makeRequest("/api/public/app-update?t=\(stamp)", method: "GET")
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "读取在线更新失败（服务器 \(http.statusCode)）")
        }
        return (try JSONSerialization.jsonObject(with: data) as? [String: Any]) ?? [:]
    }

    /// b29：服务器磁盘用量（设置页服务器磁盘块）
    func fetchStorageStats() async throws -> RemoteStorageStats {
        let (data, http) = try await makeRequest("/api/house/storage", method: "GET")
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "读取服务器磁盘失败（服务器 \(http.statusCode)）")
        }
        return try JSONDecoder().decode(RemoteStorageStats.self, from: data)
    }

    /// 写回应用远程配置
    func putConfig(_ dict: [String: Any]) async throws {
        let (_, http) = try await makeRequest("/api/house/config", method: "PUT", body: dict)
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "保存配置失败（服务器 \(http.statusCode)）")
        }
    }

    /// 读取名片（姓名 / 电话 / 二维码引用）
    func fetchProfile() async throws -> [String: Any] {
        let (data, http) = try await makeRequest("/api/house/profile", method: "GET")
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "读取名片失败（服务器 \(http.statusCode)）")
        }
        let json = try JSONSerialization.jsonObject(with: data) as? [String: Any]
        return (json?["profile"] as? [String: Any]) ?? [:]
    }

    /// 写回名片
    func putProfile(name: String, phone: String, qrPath: String) async throws {
        let body: [String: Any] = ["name": name, "phone": phone, "qrPath": qrPath]
        let (_, http) = try await makeRequest("/api/house/profile", method: "PUT", body: body)
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "保存名片失败（服务器 \(http.statusCode)）")
        }
    }

    /// 读取分享记录列表
    func fetchShareRecords() async throws -> [[String: Any]] {
        let (data, http) = try await makeRequest("/api/house/share-records", method: "GET")
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "读取分享记录失败（服务器 \(http.statusCode)）")
        }
        let json = try JSONSerialization.jsonObject(with: data) as? [String: Any]
        return (json?["records"] as? [[String: Any]]) ?? []
    }

    /// 获客分析（近 N 天）
    func fetchShareStats(days: Int = 30) async throws -> [String: Any] {
        let (data, http) = try await makeRequest("/api/house/share-stats?days=\(days)", method: "GET")
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "读取获客统计失败（服务器 \(http.statusCode)）")
        }
        return (try JSONSerialization.jsonObject(with: data) as? [String: Any]) ?? [:]
    }

    /// 创建分享记录并返回带 HMAC 签名的 H5 链接（服务器唯一权威）。
    /// kind: single / collection / list；mode: masked / full。
    func createShare(kind: String, roomKeys: [String], mode: String,
                     expiryDays: Int, watermark: [String: Any]?,
                     summary: String = "") async throws -> URL {
        var body: [String: Any] = [
            "kind": kind, "roomKeys": roomKeys, "mode": mode,
            "expiryDays": expiryDays, "operator": operatorName,
            "name": ShareProfileStore.load().name,
            "phone": ShareProfileStore.load().phone,
        ]
        if !summary.isEmpty { body["summary"] = summary }
        if let watermark { body["watermark"] = watermark }
        let (data, http) = try await makeRequest("/api/house/share/create", method: "POST", body: body)
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "创建分享链接失败（服务器 \(http.statusCode)）")
        }
        let json = try JSONSerialization.jsonObject(with: data) as? [String: Any]
        guard let urlText = json?["url"] as? String, let url = URL(string: urlText) else {
            throw HouseAPIError(message: "服务器未返回分享链接")
        }
        return url
    }

    /// 上传客户端生成的分享封面 / 视频首帧到服务器 share/<房号>/
    func uploadShareAsset(roomKey: String, fileName: String, data: Data) async throws -> String {
        let fn = fileName.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? fileName
        let rk = roomKey.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? roomKey
        let path = "/api/house/share-asset?roomKey=\(rk)&filename=\(fn)"
        let (resp, http) = try await uploadRaw(path: path, data: data,
                                               contentType: "image/jpeg",
                                               fileName: fileName)
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "上传分享封面失败（服务器 \(http.statusCode)）")
        }
        let json = try? JSONSerialization.jsonObject(with: resp) as? [String: Any]
        return (json?["objectKey"] as? String) ?? ""
    }

    /// 上传微信二维码（服务器 profile/qrcode.<ext>），返回相对路径
    func uploadQRCode(fileName: String, data: Data) async throws -> String {
        let (resp, http) = try await uploadRaw(path: "/api/house/profile/qrcode", data: data,
                                               contentType: "image/jpeg", fileName: fileName)
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "上传二维码失败（服务器 \(http.statusCode)）")
        }
        let json = try? JSONSerialization.jsonObject(with: resp) as? [String: Any]
        return (json?["qrPath"] as? String) ?? ""
    }

    /// 上传在线更新安装包，服务器自动算大小与 SHA256
    func uploadRelease(fileName: String, data: Data) async throws -> [String: Any] {
        let (resp, http) = try await uploadRaw(path: "/api/house/release", data: data,
                                               contentType: "application/octet-stream",
                                               fileName: fileName, timeout: 300)
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "上传安装包失败（服务器 \(http.statusCode)）")
        }
        return (try? JSONSerialization.jsonObject(with: resp) as? [String: Any]) ?? [:]
    }

    private func uploadRaw(path: String, data: Data, contentType: String,
                           fileName: String, timeout: TimeInterval = 60)
    async throws -> (Data, HTTPURLResponse) {
        guard let base = URL(string: endpoint),
              let url = URL(string: path, relativeTo: base) else {
            throw HouseAPIError(message: "服务器地址无效")
        }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = timeout
        req.setValue(contentType, forHTTPHeaderField: "Content-Type")
        if let t = token, !t.isEmpty {
            req.setValue("Bearer \(t)", forHTTPHeaderField: "Authorization")
        }
        // HTTP 头只能 ASCII：文件名百分号编码后再放头
        let asciiName = fileName.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed) ?? "file"
        req.setValue(asciiName, forHTTPHeaderField: "X-File-Name")
        req.setValue(String(data.count), forHTTPHeaderField: "Content-Length")
        req.httpBody = data
        let (resp, response) = try await URLSession.shared.data(for: req)
        guard let http = response as? HTTPURLResponse else {
            throw HouseAPIError(message: "服务器无响应")
        }
        if http.statusCode == 403 {
            throw HouseAPIError(message: "暂无房源访问权限，请联系管理员开通", forbidden: true)
        }
        return (resp, http)
    }

    /// 管理后台登录：返回 admin_session token（后续后台接口用 Cookie 携带）
    func adminLogin(username: String, password: String) async throws -> String {
        guard let base = URL(string: endpoint),
              let url = URL(string: "/admin/api/login", relativeTo: base) else {
            throw HouseAPIError(message: "服务器地址无效")
        }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = timeout
        req.setValue("application/json; charset=utf-8", forHTTPHeaderField: "Content-Type")
        req.httpBody = try JSONSerialization.data(withJSONObject: ["username": username, "password": password])
        let (data, resp) = try await URLSession.shared.data(for: req)
        guard let http = resp as? HTTPURLResponse,
              http.statusCode == 200,
              let json = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              json["ok"] as? Bool == true,
              let token = json["token"] as? String else {
            throw HouseAPIError(message: "后台账号或密码不正确")
        }
        return token
    }

    /// App 内改后台密码：先登录换 admin_session，再提交新密码
    func adminChangePassword(current: String, newPassword: String) async throws {
        let session = try await adminLogin(username: "admin", password: current)
        guard let base = URL(string: endpoint),
              let url = URL(string: "/admin/api/password", relativeTo: base) else {
            throw HouseAPIError(message: "服务器地址无效")
        }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = timeout
        req.setValue("application/json; charset=utf-8", forHTTPHeaderField: "Content-Type")
        req.setValue("admin_session=\(session)", forHTTPHeaderField: "Cookie")
        req.httpBody = try JSONSerialization.data(withJSONObject: ["newPassword": newPassword])
        let (data, resp) = try await URLSession.shared.data(for: req)
        guard let http = resp as? HTTPURLResponse else {
            throw HouseAPIError(message: "服务器无响应")
        }
        let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
        guard http.statusCode == 200, (json?["ok"] as? Bool) == true else {
            let err = (json?["error"] as? String) ?? "服务器 \(http.statusCode)"
            throw HouseAPIError(message: err == "password_required" ? "新密码不能为空" : "改密失败：\(err)")
        }
    }

    /// 远程配置「草稿」把本地 JSON 提交后由服务器统一加版本号
    func fetchAdminMeta() async throws -> [String: Any] {
        let (data, http) = try await makeRequest("/admin/api/meta", method: "GET")
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "读取后台状态失败（服务器 \(http.statusCode)）")
        }
        return (try JSONSerialization.jsonObject(with: data) as? [String: Any]) ?? [:]
    }

    /// 追加一条分享记录
    func addShareRecord(roomKey: String, channel: String, summary: String) async throws {
        let body: [String: Any] = ["roomKey": roomKey, "channel": channel,
                                   "summary": summary, "operator": operatorName]
        let (_, http) = try await makeRequest("/api/house/share-records", method: "POST", body: body)
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "记录分享失败（服务器 \(http.statusCode)）")
        }
    }

    // MARK: 写

    /// 新增或编辑；expectedRevision 为编辑前修订号（乐观锁），新增传 nil
    @discardableResult
    func upsert(_ payload: HouseSyncPayload, expectedRevision: Int?,
                createOnly: Bool = false, mergeDuplicate: Bool = false) async throws -> RemoteHouse {
        var body: [String: Any] = payload.json
        body["operator"] = operatorName
        body["originDeviceId"] = originDeviceId
        if let expectedRevision { body["expectedRevision"] = expectedRevision }
        if createOnly { body["createOnly"] = true }
        if mergeDuplicate { body["mergeDuplicate"] = true }
        let (data, http) = try await makeRequest("/api/house/houses", method: "POST", body: body)
        if http.statusCode == 401 {
            throw HouseAPIError(message: "登录已失效，请重新接入服务器")
        }
        let result = try decode(HouseWriteResult.self, data: data)
        guard let r = result.results?.first else {
            throw HouseAPIError(message: "服务器返回格式异常")
        }
        if r.ok == false {
            if r.error == "stale_house" {
                throw HouseAPIError(message: r.detail ?? "这套房已被其他账号删除并重新收录，旧页面不能再改",
                                    staleHouse: true, serverHouseUid: r.house?.houseUid)
            }
            if r.error == "revision_conflict" {
                throw HouseAPIError(message: "该房源刚被其他人修改，请刷新后再编辑",
                                   revisionConflict: true)
            }
            if r.error == "field_conflict" {
                let conflicts = r.conflicts ?? []
                let text = conflicts.map { "\($0.displayLabel): 你填 \($0.client ?? "")，服务器已改为 \($0.server ?? "")（\($0.whoText)）" }
                    .joined(separator: "；")
                throw HouseAPIError(message: text.isEmpty ? "同一字段已被其他设备修改，请刷新后重试" : text,
                                   fieldConflict: true, fieldConflicts: conflicts)
            }
            if r.error == "duplicate_room" {
                throw HouseAPIError(message: r.detail ?? "该房号已在服务器收录，不能重复添加",
                                   duplicateRoom: true)
            }
            throw HouseAPIError(message: r.detail ?? "保存失败")
        }
        guard let house = r.house else {
            throw HouseAPIError(message: "服务器未回写房源数据")
        }
        return house
    }

    /// 批量写入（一次 HTTP 提交多套）；返回每套的结果，单套失败不拖垮整批。
    func upsertBatch(_ payloads: [HouseSyncPayload],
                     expectedRevisions: [Int?],
                     createOnly: [Bool],
                     mergeDuplicate: Bool = false) async throws -> [HouseBatchWriteOutcome] {
        var houses: [[String: Any]] = []
        for (i, payload) in payloads.enumerated() {
            var body = payload.json
            body["operator"] = operatorName
            body["originDeviceId"] = originDeviceId
            if i < expectedRevisions.count, let expected = expectedRevisions[i] {
                body["expectedRevision"] = expected
            }
            if i < createOnly.count, createOnly[i] {
                body["createOnly"] = true
                if mergeDuplicate { body["mergeDuplicate"] = true }
            }
            houses.append(body)
        }
        let body: [String: Any] = ["operator": operatorName,
                                   "originDeviceId": originDeviceId,
                                   "houses": houses]
        let (data, http) = try await makeRequest("/api/house/houses:batch", method: "POST",
                                                 body: body)
        if http.statusCode == 401 {
            throw HouseAPIError(message: "登录已失效，请重新接入服务器")
        }
        let result = try decode(HouseWriteResult.self, data: data)
        guard let items = result.results else {
            throw HouseAPIError(message: "服务器批量返回格式异常")
        }
        // b82：回包必须按 roomKey 对回本批 payload，不能靠数组下标。
        // 服务端将来过滤某条或调整顺序时，下标会把 A 的 doc 写到 B 的房号上。
        var itemsByKey: [String: WriteItem] = [:]
        for item in items {
            if let key = item.roomKey, !key.isEmpty {
                itemsByKey[key] = item
            }
        }
        var outcomes: [HouseBatchWriteOutcome] = []
        for (i, payload) in payloads.enumerated() {
            let key = payload.roomKey
            guard let item = itemsByKey[key] ?? (i < items.count ? items[i] : nil) else {
                outcomes.append(HouseBatchWriteOutcome(
                    roomKey: key, house: nil,
                    error: HouseAPIError(message: "服务器未返回该房源结果，请重试")))
                continue
            }
            if item.ok == true, let house = item.house {
                outcomes.append(HouseBatchWriteOutcome(roomKey: key, house: house, error: nil))
            } else {
                let text = item.detail ?? "保存失败"
                let err: HouseAPIError
                if item.error == "field_conflict" {
                    let conflicts = item.conflicts ?? []
                    err = HouseAPIError(message: text, fieldConflict: true,
                                        fieldConflicts: conflicts)
                } else if item.error == "stale_house" {
                    err = HouseAPIError(message: text, staleHouse: true,
                                        serverHouseUid: item.house?.houseUid)
                } else if item.error == "revision_conflict" {
                    err = HouseAPIError(message: "该房源刚被其他人修改，请刷新后再编辑",
                                        revisionConflict: true)
                } else if item.error == "duplicate_room" {
                    err = HouseAPIError(message: text, duplicateRoom: true)
                } else {
                    err = HouseAPIError(message: text)
                }
                outcomes.append(HouseBatchWriteOutcome(roomKey: key, house: nil, error: err))
            }
        }
        return outcomes
    }

    /// 原子改房号：服务器同一房源行换 key，历史/媒体/哈希一起迁移。
    func moveHouse(oldRoomKey: String, payload: HouseSyncPayload,
                   expectedRevision: Int?) async throws -> RemoteHouse {
        var body = payload.json
        body["operator"] = operatorName
        body["originDeviceId"] = originDeviceId
        if let expectedRevision { body["expectedRevision"] = expectedRevision }
        let path = "/api/house/houses/\(encodedRoomKey(oldRoomKey))/move"
        let (data, http) = try await makeRequest(path, method: "POST", body: body)
        guard http.statusCode == 200 else {
            if http.statusCode == 409 {
                let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
                let err = obj?["error"] as? String
                if err == "field_conflict" {
                    let conflicts = (obj?["conflicts"] as? [[String: Any]] ?? []).compactMap { c -> HouseFieldConflict? in
                        guard let field = c["field"] as? String else { return nil }
                        return HouseFieldConflict(field: field, label: c["label"] as? String,
                                                  base: c["base"] as? String,
                                                  client: c["client"] as? String,
                                                  server: c["server"] as? String,
                                                  serverOperator: c["serverOperator"] as? String,
                                                  serverUpdatedAt: c["serverUpdatedAt"] as? String,
                                                  serverOldValue: c["serverOldValue"] as? String,
                                                  serverNewValue: c["serverNewValue"] as? String,
                                                  serverRevision: c["serverRevision"] as? Int)
                    }
                    throw HouseAPIError(message: "同一字段已被其他设备修改",
                                        fieldConflict: true, fieldConflicts: conflicts)
                }
                if err == "stale_house" {
                    throw HouseAPIError(message: obj?["detail"] as? String ?? "这套房已被其他账号删除并重新收录，旧页面不能再改",
                                        staleHouse: true)
                }
                if err == "duplicate_room" {
                    throw HouseAPIError(message: obj?["detail"] as? String ?? "该房号已存在",
                                        duplicateRoom: true)
                }
                if err == "revision_conflict" {
                    throw HouseAPIError(message: obj?["detail"] as? String ?? "房源已被其他设备改过，请刷新后重试",
                                        revisionConflict: true)
                }
            }
            throw HouseAPIError(message: "房号迁移失败（服务器 \(http.statusCode)）")
        }
        let result = try decode(HouseWriteResult.self, data: data)
        guard let r = result.results?.first, r.ok == true, let house = r.house else {
            throw HouseAPIError(message: "服务器未回写房源数据")
        }
        return house
    }

    /// 硬删房源（服务器库物理移除，不进回收站）；成功只校验状态码，不再解码房源体
    func delete(_ roomKey: String, houseUid: String? = nil,
                expectedRevision: Int? = nil,
                forceDelete: Bool = false) async throws {
        var body: [String: Any] = ["operator": operatorName,
                                   "originDeviceId": originDeviceId]
        if let houseUid, !houseUid.isEmpty { body["houseUid"] = houseUid }
        if let expectedRevision { body["expectedRevision"] = expectedRevision }
        if forceDelete { body["forceDelete"] = true }
        let path = "/api/house/houses/\(encodedRoomKey(roomKey))"
        let (data, http) = try await makeRequest(path, method: "DELETE", body: body)
        guard http.statusCode == 200 else {
            if http.statusCode == 409 {
                let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
                if obj?["error"] as? String == "stale_house" {
                    throw HouseAPIError(message: "这套房已被其他账号删除并重新收录，旧页面不能再删",
                                        staleHouse: true)
                }
                if obj?["error"] as? String == "revision_conflict" {
                    let who = obj?["updatedBy"] as? String ?? ""
                    let when = obj?["updatedAt"] as? String ?? ""
                    let detail = [who, when].filter { !$0.isEmpty }.joined(separator: " ")
                    throw HouseAPIError(
                        message: "这套房刚被\(detail.isEmpty ? "其他设备" : detail)改过；确认仍要删除，会一并删掉他的修改",
                        revisionConflict: true)
                }
            }
            throw HouseAPIError(message: "删除失败（服务器 \(http.statusCode)）")
        }
    }

    func restore(_ roomKey: String, houseUid: String? = nil,
                 expectedRevision: Int? = nil) async throws -> RemoteHouse {
        var body: [String: Any] = ["operator": operatorName,
                                   "originDeviceId": originDeviceId]
        if let houseUid, !houseUid.isEmpty { body["houseUid"] = houseUid }
        if let expectedRevision { body["expectedRevision"] = expectedRevision }
        let path = "/api/house/houses/\(encodedRoomKey(roomKey))/restore"
        let (data, http) = try await makeRequest(path, method: "POST", body: body)
        guard http.statusCode == 200 else {
            if http.statusCode == 409 {
                let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
                if obj?["error"] as? String == "stale_house" {
                    throw HouseAPIError(message: "这套房已被其他账号删除并重新收录，旧页面不能再恢复",
                                        staleHouse: true)
                }
            }
            throw HouseAPIError(message: "恢复失败（服务器 \(http.statusCode)）")
        }
        return try decode(RemoteHouse.self, data: data)
    }

    /// 扫描服务器 houses/ 下未被 media_refs 引用的孤儿媒体（设置页清理用）
    func listOrphanMedia(minAge: Int = 3600) async throws -> RemoteOrphanList {
        let (data, http) = try await makeRequest(
            "/api/house/media-orphans?minAge=\(max(0, minAge))", method: "GET")
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "扫描服务器孤儿媒体失败（服务器 \(http.statusCode)）")
        }
        return try decode(RemoteOrphanList.self, data: data)
    }

    /// 删除确认后的服务器孤儿媒体；服务器会二次核对 media_refs，已引用的跳过
    func deleteOrphanMedia(objectKeys: [String], minAge: Int = 3600) async throws -> RemoteOrphanDeleteResult {
        let body: [String: Any] = ["objectKeys": objectKeys, "minAge": max(0, minAge)]
        let (data, http) = try await makeRequest("/api/house/media-orphans", method: "DELETE", body: body)
        guard http.statusCode == 200 else {
            throw HouseAPIError(message: "清理服务器孤儿媒体失败（服务器 \(http.statusCode)）")
        }
        return try decode(RemoteOrphanDeleteResult.self, data: data)
    }

    /// 公开分享 H5 链接（服务器本地托管静态壳；roomKey 为空时为公开选房列表）。
    /// 姓名/电话只在本机，随链接参数传给页面，服务器不落库；二维码不上服务器、H5 不展示。

}

/// POST /houses 单条返回（服务器对单条也包成 results）
private struct HouseWriteResult: Codable {
    let ok: Bool?
    let results: [WriteItem]?
}
private struct WriteItem: Codable {
    let roomKey: String?
    let ok: Bool?
    let error: String?
    let detail: String?
    let house: RemoteHouse?
    let conflicts: [HouseFieldConflict]?
    let mergedDuplicate: Bool?
    let mergeSummary: String?
}

private struct RemoteMediaUpload: Codable {
    let ok: Bool
    let objectKey: String?
    let fileName: String?
}

// MARK: - 上送载荷（本地 House 转换）

struct HouseSyncPayload {
    let roomKey: String
    /// 房源代际 UID；新增时客户端生成，编辑时沿用首次拉取/创建拿到的值。
    var houseUid: String? = nil
    let roomNo: String
    let tower: Int
    let landlord: String
    let layout: String
    let price: Int
    let password: String
    let remark: String
    let status: String
    let media: [[String: Any]]
    /// 编辑前的服务器快照字段；新增/无快照时为 nil（服务器走全量 CAS）
    var base: [String: Any]? = nil
    /// 编辑前的服务器媒体 objectKey 清单；与 base 一起用于「媒体并集 − 显式删除」
    var baseMedia: [String]? = nil
    /// 本次显式删除的服务器媒体 objectKey（本地已移除的旧媒体）
    var removedMedia: [String]? = nil
    /// b31：本次真正改动过的字段名（roomNo/tower/landlord/layout/price/password/remark/status）。
    /// 服务器只覆盖清单里的字段，其余保留服务器当前值；同字段后写入者优先。
    var changedFields: [String]? = nil
    /// b37：用户已看过字段冲突明细并选择“仍然覆盖”
    var force: Bool = false
    /// 本次编辑所基于的服务器修订号；媒体墓碑用它判断“删图发生在我的 base 之后”。
    var baseRevision: Int? = nil

    var json: [String: Any] {
        var d: [String: Any] = ["roomKey": roomKey, "roomNo": roomNo, "tower": tower,
                                "landlord": landlord, "layout": layout, "price": price,
                                "password": password, "remark": remark, "status": status,
                                "media": media]
        if let houseUid, !houseUid.isEmpty { d["houseUid"] = houseUid }
        if let baseRevision { d["baseRevision"] = baseRevision }
        if let base { d["base"] = base }
        if let baseMedia { d["baseMedia"] = baseMedia }
        if let removedMedia, !removedMedia.isEmpty { d["removedMedia"] = removedMedia }
        if let changedFields { d["changed"] = changedFields }
        if force { d["force"] = true }
        return d
    }
}


// MARK: - 媒体上传进度 Delegate

private final class MediaUploadProgressDelegate: NSObject, URLSessionTaskDelegate {
    private let onProgress: ((Int64, Int64, Double) -> Void)?
    private var lastTime = CFAbsoluteTimeGetCurrent()
    private var lastBytes: Int64 = 0

    init(onProgress: ((Int64, Int64, Double) -> Void)?) {
        self.onProgress = onProgress
    }

    func urlSession(_ session: URLSession, task: URLSessionTask,
                    didSendBodyData bytesSent: Int64, totalBytesSent: Int64,
                    totalBytesExpectedToSend: Int64) {
        guard let onProgress, totalBytesExpectedToSend > 0 else { return }
        let now = CFAbsoluteTimeGetCurrent()
        let elapsed = now - lastTime
        var speed: Double = 0
        if elapsed >= 0.35 {
            speed = Double(totalBytesSent - lastBytes) / elapsed
            lastTime = now
            lastBytes = totalBytesSent
        }
        onProgress(totalBytesSent, totalBytesExpectedToSend, speed)
    }
}

// MARK: - 备份上传进度 Delegate

private final class BackupUploadProgressDelegate: NSObject, URLSessionDataDelegate {
    private let onProgress: (Double) -> Void
    var onCompletion: ((Result<Void, Error>) -> Void)?
    private var lastReported: Double = -1
    private var statusCode: Int?

    init(onProgress: @escaping (Double) -> Void) {
        self.onProgress = onProgress
    }

    func urlSession(_ session: URLSession, task: URLSessionTask,
                    didSendBodyData bytesSent: Int64, totalBytesSent: Int64,
                    totalBytesExpectedToSend: Int64) {
        guard totalBytesExpectedToSend > 0 else { return }
        let p = min(Double(totalBytesSent) / Double(totalBytesExpectedToSend), 1.0)
        if p - lastReported >= 0.01 || p >= 1.0 {
            lastReported = p
            onProgress(p)
        }
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask,
                    didReceive response: URLResponse,
                    completionHandler: @escaping (URLSession.ResponseDisposition) -> Void) {
        statusCode = (response as? HTTPURLResponse)?.statusCode
        completionHandler(.allow)
    }

    func urlSession(_ session: URLSession, task: URLSessionTask,
                    didCompleteWithError error: Error?) {
        if let error {
            onCompletion?(.failure(error))
            return
        }
        let code = statusCode ?? (task.response as? HTTPURLResponse)?.statusCode
        if let code, code == 403 {
            onCompletion?(.failure(HouseAPIError(message: "暂无房源访问权限，请联系管理员开通", forbidden: true)))
            return
        }
        if let code, code != 200 {
            onCompletion?(.failure(HouseAPIError(message: "备份上传失败（服务器 \(code)）")))
            return
        }
        onCompletion?(.success(()))
    }
}

// MARK: - 媒体下载字节进度

/// 用独立 URLSession delegate 拿 `didWriteData`，为视频下载提供真实字节进度。
/// 只有需要进度时才创建；普通小图仍走 `URLSession.shared.download`，少一层开销。
private final class MediaDownloadObserver: NSObject, URLSessionDownloadDelegate {
    let destination: URL
    let onProgress: (Double) -> Void
    var continuation: CheckedContinuation<Void, Error>?

    private var responseError: Error?
    private var didResume = false

    init(destination: URL, onProgress: @escaping (Double) -> Void) {
        self.destination = destination
        self.onProgress = onProgress
    }

    func urlSession(_ session: URLSession, downloadTask: URLSessionDownloadTask,
                    didWriteData bytesWritten: Int64,
                    totalBytesWritten: Int64,
                    totalBytesExpectedToWrite: Int64) {
        guard totalBytesExpectedToWrite > 0 else { return }
        onProgress(min(1, max(0, Double(totalBytesWritten) / Double(totalBytesExpectedToWrite))))
    }

    func urlSession(_ session: URLSession, downloadTask: URLSessionDownloadTask,
                    didFinishDownloadingTo location: URL) {
        guard let http = downloadTask.response as? HTTPURLResponse else {
            responseError = HouseAPIError(message: "媒体下载失败（服务器响应无效）")
            return
        }
        if http.statusCode == 403 {
            responseError = HouseAPIError(message: "暂无房源访问权限，请联系管理员开通", forbidden: true)
            return
        }
        guard http.statusCode == 200 else {
            responseError = HouseAPIError(message: "媒体下载失败（服务器 \(http.statusCode)）")
            return
        }
        do {
            try? FileManager.default.removeItem(at: destination)
            try FileManager.default.moveItem(at: location, to: destination)
            onProgress(1)
        } catch {
            responseError = error
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask,
                    didCompleteWithError error: Error?) {
        if responseError == nil, let http = task.response as? HTTPURLResponse,
           http.statusCode != 200 {
            responseError = HouseAPIError(message: "媒体下载失败（服务器 \(http.statusCode)）")
        }
        finish(error: error ?? responseError)
    }

    private func finish(error: Error?) {
        guard !didResume else { return }
        didResume = true
        if let error {
            continuation?.resume(throwing: error)
        } else {
            continuation?.resume()
        }
        continuation = nil
    }
}
