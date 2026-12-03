//
//  HouseSyncDeltaStore.swift
//  公寓管家 · b79 按套增量同步状态
//
//  作用：把“这套房还没同步完”的原因持久化，允许全局 scanCursor 继续前进，
//  但失败/冲突/待上传的房号下次仍会被强制补拉，不会因为游标越过而永久漏更新。
//

import Foundation

enum HouseSyncTrigger {
    case automatic
    case manual
    case single
    case deep
    case keyCheck
}

enum HouseSyncDirtyReason: String, Codable, CaseIterable {
    case metadata
    case media
    case deletion
    case detail
    case conflict
    case pendingUpload
    case generation
}

struct HouseSyncDirtyRecord: Codable {
    var reasons: [String]
    var revision: Int?
    var at: TimeInterval

    var reasonSet: Set<String> { Set(reasons) }
    func contains(_ reason: HouseSyncDirtyReason) -> Bool {
        reasons.contains(reason.rawValue)
    }
}

enum HouseSyncDeltaStore {
    private static var userKey: String { CloudUser.safeName }
    private static var dirtyKey: String { "house.sync.dirty.v1.\(userKey)" }
    private static var mediaRevKey: String { "house.sync.mediaRev.v1.\(userKey)" }
    private static var keyCheckKey: String { "house.sync.lastKeyCheck.v1.\(userKey)" }
    private static let defaults = UserDefaults.standard

    // MARK: - dirty keys

    static func all() -> [String: HouseSyncDirtyRecord] {
        guard let data = defaults.data(forKey: dirtyKey),
              let map = try? JSONDecoder().decode([String: HouseSyncDirtyRecord].self, from: data)
        else { return [:] }
        return map
    }

    static func keys() -> Set<String> { Set(all().keys) }

    static func record(for roomKey: String) -> HouseSyncDirtyRecord? {
        all()[roomKey]
    }

    static func has(_ roomKey: String) -> Bool {
        all()[roomKey] != nil
    }

    static func mark(_ roomKey: String, reason: HouseSyncDirtyReason,
                     revision: Int? = nil) {
        guard !roomKey.isEmpty else { return }
        var map = all()
        var rec = map[roomKey] ?? HouseSyncDirtyRecord(reasons: [], revision: revision,
                                                       at: Date().timeIntervalSince1970)
        if !rec.reasons.contains(reason.rawValue) {
            rec.reasons.append(reason.rawValue)
        }
        if let revision { rec.revision = revision }
        rec.at = Date().timeIntervalSince1970
        map[roomKey] = rec
        persist(map)
    }

    static func clear(_ roomKey: String) {
        var map = all()
        guard map.removeValue(forKey: roomKey) != nil else { return }
        persist(map)
    }

    static func clearReason(_ roomKey: String, reason: HouseSyncDirtyReason) {
        var map = all()
        guard var rec = map[roomKey] else { return }
        rec.reasons.removeAll { $0 == reason.rawValue }
        if rec.reasons.isEmpty {
            map.removeValue(forKey: roomKey)
        } else {
            rec.at = Date().timeIntervalSince1970
            map[roomKey] = rec
        }
        persist(map)
    }

    private static func persist(_ map: [String: HouseSyncDirtyRecord]) {
        guard let data = try? JSONEncoder().encode(map) else { return }
        defaults.set(data, forKey: dirtyKey)
    }

    // MARK: - media revision（媒体完整对账到的服务器版本）

    static func mediaRev(for roomKey: String) -> Int? {
        (defaults.dictionary(forKey: mediaRevKey) as? [String: Int])?[roomKey]
    }

    static func setMediaRev(_ revision: Int, for roomKey: String) {
        guard !roomKey.isEmpty else { return }
        var map = (defaults.dictionary(forKey: mediaRevKey) as? [String: Int]) ?? [:]
        map[roomKey] = revision
        defaults.set(map, forKey: mediaRevKey)
    }

    static func removeMediaRev(_ roomKey: String) {
        var map = (defaults.dictionary(forKey: mediaRevKey) as? [String: Int]) ?? [:]
        guard map.removeValue(forKey: roomKey) != nil else { return }
        defaults.set(map, forKey: mediaRevKey)
    }

    // MARK: - 启动/24h 房号快照

    static var lastKeyCheckAt: TimeInterval {
        defaults.double(forKey: keyCheckKey)
    }

    static func markKeyCheckNow() {
        defaults.set(Date().timeIntervalSince1970, forKey: keyCheckKey)
    }

    static func needsKeyCheck(now: Date = Date()) -> Bool {
        let last = lastKeyCheckAt
        return last <= 0 || now.timeIntervalSince1970 - last >= 24 * 60 * 60
    }
}
