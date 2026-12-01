//
//  HouseSyncBaseStore.swift
//  公寓管家 · 房源服务器化改造（2026-11-27）
//
//  解决两个跨端问题：
//  1) 字段级合并需要「编辑前的服务器快照」。拉取/推送成功时把 RemoteHouse 存成本地
//     base；编辑提交时带 base，服务器才能分辨「客户端没改」与「两边都改」。
//  2) 媒体本地原名与服务器落盘名可能不同（视频 .mov → .mp4、同名唯一化追加随机后缀）。
//     这里维护 objectKey ↔ 本地文件名映射，账本/播放用本地名，media_refs 用服务器名。
//

import Foundation

// MARK: - 房源 base 快照

struct HouseBaseSnapshot: Codable {
    var roomNo: String
    var tower: Int
    var landlord: String
    var layout: String
    var price: Int
    var password: String
    var remark: String
    var status: String
    var mediaKeys: [String]
    var revision: Int
    /// 这份 base 对应的服务器房源代际；旧快照没有此字段 → nil。
    var houseUid: String?

    #if !APP_EXTENSION
    init(remote: RemoteHouse) {
        roomNo = remote.roomNo
        tower = remote.tower
        landlord = remote.landlord
        layout = remote.layout
        price = remote.price
        password = remote.password
        remark = remote.remark
        status = remote.status
        mediaKeys = (remote.media ?? []).map { $0.objectKey }
        revision = remote.revision
        houseUid = remote.houseUid
    }
    #endif

    var fields: [String: Any] {
        ["roomNo": roomNo, "tower": tower, "landlord": landlord,
         "layout": layout, "price": price, "password": password,
         "remark": remark, "status": status]
    }
}

enum HouseBaseSnapshotStore {
    private static var userKey: String { CloudUser.safeName }

    private static func key(_ roomKey: String) -> String {
        "house.baseSnapshot.v1.\(userKey).\(roomKey)"
    }

    #if !APP_EXTENSION
    static func save(_ remote: RemoteHouse) {
        guard !remote.roomKey.isEmpty,
              let data = try? JSONEncoder().encode(HouseBaseSnapshot(remote: remote))
        else { return }
        SharedBridge.defaults.set(data, forKey: key(remote.roomKey))
    }
    #endif

    static func load(_ roomKey: String) -> HouseBaseSnapshot? {
        guard let data = SharedBridge.defaults.data(forKey: key(roomKey)),
              let snap = try? JSONDecoder().decode(HouseBaseSnapshot.self, from: data)
        else { return nil }
        return snap
    }

    static func remove(_ roomKey: String) {
        SharedBridge.defaults.removeObject(forKey: key(roomKey))
    }
}

// MARK: - 字段冲突持久状态（v2.66 双账号同步修复）

#if !APP_EXTENSION
/// 字段冲突不能只弹一次窗、然后 clearPending：下一次自动拉取会用服务器值
/// 把本机内容静默盖掉，用户以为“已保留”，实际已经丢了。这里把冲突落盘，
/// 在用户明确选择“仍然覆盖”或“放弃本机”之前，自动同步必须跳过这套房。
struct HouseConflictRecord: Codable {
    let roomKey: String
    let houseUid: String?
    let conflicts: [HouseFieldConflict]
    let changedFields: [String]
    let createdAt: TimeInterval
}

enum HouseConflictStore {
    static let didChange = Notification.Name("house.conflictStore.didChange")

    private static var defaults: UserDefaults { SharedBridge.defaults }
    private static var userKey: String { CloudUser.safeName }
    private static func key(_ roomKey: String) -> String {
        "house.fieldConflict.v1.\(userKey).\(roomKey)"
    }

    static func save(roomKey: String, houseUid: String?,
                     conflicts: [HouseFieldConflict],
                     changedFields: [String]) {
        guard !roomKey.isEmpty, !conflicts.isEmpty else { return }
        let record = HouseConflictRecord(roomKey: roomKey, houseUid: houseUid,
                                         conflicts: conflicts,
                                         changedFields: changedFields,
                                         createdAt: Date().timeIntervalSince1970)
        if let data = try? JSONEncoder().encode(record) {
            defaults.set(data, forKey: key(roomKey))
            NotificationCenter.default.post(name: didChange, object: roomKey)
        }
    }

    static func load(_ roomKey: String) -> HouseConflictRecord? {
        guard let data = defaults.data(forKey: key(roomKey)) else { return nil }
        return try? JSONDecoder().decode(HouseConflictRecord.self, from: data)
    }

    static func has(_ roomKey: String) -> Bool { load(roomKey) != nil }

    static func keys() -> Set<String> {
        var out = Set<String>()
        let prefix = "house.fieldConflict.v1.\(userKey)."
        for k in defaults.dictionaryRepresentation().keys where k.hasPrefix(prefix) {
            out.insert(String(k.dropFirst(prefix.count)))
        }
        return out
    }

    static func remove(_ roomKey: String) {
        defaults.removeObject(forKey: key(roomKey))
        NotificationCenter.default.post(name: didChange, object: roomKey)
    }

    static func moveRoom(from oldKey: String, to newKey: String) {
        guard oldKey != newKey, let rec = load(oldKey) else { return }
        let moved = HouseConflictRecord(roomKey: newKey, houseUid: rec.houseUid,
                                        conflicts: rec.conflicts,
                                        changedFields: rec.changedFields,
                                        createdAt: rec.createdAt)
        if let data = try? JSONEncoder().encode(moved) {
            defaults.set(data, forKey: key(newKey))
        }
        defaults.removeObject(forKey: key(oldKey))
        NotificationCenter.default.post(name: didChange, object: newKey)
    }
}
#endif

// MARK: - 服务器媒体名 ↔ 本地文件名映射

/// key: `<roomKey>|<objectKey>` → localFileName。放 App Group，主 App 与分享扩展共用，
/// 扩展上传拿到服务器唯一化文件名后立即写，主 App 收养本地文件时可直接对上。
enum HouseMediaNameMap {
    private static var defaults: UserDefaults { SharedBridge.defaults }
    private static func key(roomKey: String, objectKey: String) -> String {
        "house.mediaMap.v1.\(roomKey)|\(objectKey)"
    }
    private static func roomPrefix(roomKey: String) -> String {
        "house.mediaMap.v1.\(roomKey)|"
    }

    static func set(roomKey: String, objectKey: String, localFileName: String) {
        guard !roomKey.isEmpty, !objectKey.isEmpty, !localFileName.isEmpty else { return }
        defaults.set(localFileName, forKey: key(roomKey: roomKey, objectKey: objectKey))
    }

    static func localName(roomKey: String, objectKey: String) -> String? {
        defaults.string(forKey: key(roomKey: roomKey, objectKey: objectKey))
    }

    /// 由本地文件名反查服务器 objectKey；没有映射时返回 nil，调用方按命名规则计算。
    static func objectKey(roomKey: String, localFileName: String) -> String? {
        let prefix = roomPrefix(roomKey: roomKey)
        for (k, v) in defaults.dictionaryRepresentation()
        where k.hasPrefix(prefix) && (v as? String) == localFileName {
            return String(k.dropFirst(prefix.count))
        }
        return nil
    }

    static func remove(roomKey: String, objectKey: String) {
        defaults.removeObject(forKey: key(roomKey: roomKey, objectKey: objectKey))
    }

    static func removeRoom(_ roomKey: String) {
        let prefix = roomPrefix(roomKey: roomKey)
        for k in defaults.dictionaryRepresentation().keys where k.hasPrefix(prefix) {
            defaults.removeObject(forKey: k)
        }
    }

    /// b37：改房号后把 objectKey 前缀从旧房号迁到新房号，保留本地文件名映射，
    /// 视频 .mov→.mp4 / 同名唯一化后的真实文件名还能继续对上。
    static func moveRoom(from oldKey: String, to newKey: String) {
        guard !oldKey.isEmpty, !newKey.isEmpty, oldKey != newKey else { return }
        let oldPrefix = roomPrefix(roomKey: oldKey)
        let oldObjPrefix = "houses/\(oldKey)/"
        let newObjPrefix = "houses/\(newKey)/"
        for (k, v) in defaults.dictionaryRepresentation() {
            guard k.hasPrefix(oldPrefix), let local = v as? String else { continue }
            let oldObj = String(k.dropFirst(oldPrefix.count))
            let newObj = oldObj.hasPrefix(oldObjPrefix)
                ? newObjPrefix + String(oldObj.dropFirst(oldObjPrefix.count))
                : oldObj
            defaults.set(local, forKey: key(roomKey: newKey, objectKey: String(newObj)))
            defaults.removeObject(forKey: k)
        }
    }
}
