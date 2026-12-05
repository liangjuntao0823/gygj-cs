import Foundation

/// 房源媒体待上传队列（过渡用）：分享上传失败时入队并广播，任务中心实时并入；
/// 启动时任务中心会把残留队列一次性迁移走并清空。任务持久化在 UserDefaults（按用户名分 key）。
enum HouseMediaUploadQueue {
    struct Item: Codable, Equatable, Hashable {
        /// 服务器目标房号目录；改名补传时可能是旧 key（服务器 move 尚未完成）
        let roomKey: String
        let fileName: String
        let kind: String
        /// 本机文件所在目录；改名时本地已迁到新 key，服务器仍是旧 key
        let localRoomKey: String?

        init(roomKey: String, fileName: String, kind: String, localRoomKey: String? = nil) {
            self.roomKey = roomKey
            self.fileName = fileName
            self.kind = kind
            self.localRoomKey = localRoomKey
        }
    }

    /// 新条目入队时广播：任务中心收到后立即并入中心（中心为准，旧队列只做过渡）
    static let didEnqueue = Notification.Name("houseMediaQueue.didEnqueue")

    private static var pendingKey: String { "houseMediaPending.\(CloudUser.safeName)" }

    /// v2.68：队列改存 App Group 共享区——分享扩展预登记/失败的媒体，
    /// 主 App 启动时任务中心 bootstrap 同一份迁移走；升级时 standard 旧队列一次性迁入。
    static func pendingItems() -> [Item] {
        SharedBridge.migrateKey(pendingKey)
        guard let data = SharedBridge.defaults.data(forKey: pendingKey),
              let list = try? JSONDecoder().decode([Item].self, from: data) else { return [] }
        return list
    }

    private static func save(_ list: [Item]) {
        if let data = try? JSONEncoder().encode(list) {
            SharedBridge.defaults.set(data, forKey: pendingKey)
        }
    }

    /// 媒体上传失败时入队（同房同文件只保留一条）
    static func enqueue(roomKey: String, fileName: String, kind: String,
                        localRoomKey: String? = nil) {
        var list = pendingItems()
        let item = Item(roomKey: roomKey, fileName: fileName, kind: kind,
                        localRoomKey: localRoomKey)
        guard !list.contains(item) else { return }
        list.append(item)
        if list.count > 200 { list = Array(list.suffix(200)) }
        save(list)
        NotificationCenter.default.post(name: didEnqueue, object: nil)
    }

    static func remove(roomKey: String, fileName: String) {
        var list = pendingItems()
        list.removeAll { $0.roomKey == roomKey && $0.fileName == fileName }
        save(list)
    }

    /// 清空整个队列：任务中心 bootstrap 迁移完旧队列后调用
    static func clearAll() {
        save([])
    }

    /// b37：改房号后把待上传媒体从旧 key 迁到新 key，避免重试传到已删除的旧目录。
    static func moveRoom(from oldKey: String, to newKey: String) {
        guard !oldKey.isEmpty, !newKey.isEmpty, oldKey != newKey else { return }
        var list = pendingItems()
        var changed = false
        for i in list.indices where list[i].roomKey == oldKey {
            list[i] = Item(roomKey: newKey, fileName: list[i].fileName,
                           kind: list[i].kind, localRoomKey: newKey)
            changed = true
        }
        if changed { save(list) }
    }

    /// v2.53：全量撤回——移除某套房在待上传队列里的全部登记
    static func removeRoom(_ roomKey: String) {
        let list = pendingItems()
        save(list.filter { $0.roomKey != roomKey })
    }
}
