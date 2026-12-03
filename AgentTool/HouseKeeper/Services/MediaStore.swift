import Foundation

// MARK: - v1.30 数据根目录（全部数据集中在 Documents/备份/ 子文件夹）
/// 微信式备份 v1.30：所有需要备份的数据文件**默认直接存放在「备份」子文件夹**里：
///   housekeeper.store（数据库三件套）、Media/（图片视频按房号分文件夹）、
///   qrcode.png（名片二维码）、ShareCache/（分享缓存）、备份说明.txt
/// 「文件」App 里「公寓管家」根目录保持整洁，只看到一个「备份」文件夹；
/// 复制「备份」子文件夹（或整个「公寓管家」文件夹）= 备份，放回 = 恢复。
/// v1.40 第9点（本地根目录重建）：软件根目录下平级两个子文件夹——「备份」与「media」。
/// 「备份」= 数据库/备份包/配置/说明/缓存；「media」= 房源媒体（原 备份/Media 整体移出）。
enum DataRoot {
    static let name = "备份"

    static func url() -> URL {
        let docs = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
        let dir = docs.appendingPathComponent(name, isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir
    }
}

/// 房源照片 / 视频文件管理：按房号子目录存到 App 的 Documents/media/<房号>/ 目录
/// （v1.40 前为 Documents/备份/Media/<房号>/，升级启动时自动整体迁移，读取兼容旧位置）
/// 数据库里只保存文件名，文件本体在磁盘，避免 SwiftData 存储膨胀
/// Documents 已开启文件共享（UIFileSharingEnabled），可在 iOS「文件」App 中查看
/// 文件命名规则：照片「房号-JPG-唯一ID-N.jpg / 房号-JPG-唯一ID-N.jpg …」，视频「房号-MOV-唯一ID-N.mov …」
///   v1.41：文件名带 8 位唯一 ID（UUID 前缀），删除后重加照片不会复用旧序号文件名——
///   云端账本 mediaNames 对比能精确感知「新增/删除」；旧版「房号-TAG-N.ext」命名的文件仍正常读取
enum MediaStore {
    static let mediaDirectoryName = "media"

    /// v2.68：分享扩展进程置 true——媒体落 App Group 共享容器，主 App 经 url(for:) 回退读取。
    /// 主 App 恒 false，存量媒体仍在 Documents/media/，不迁移。
    static var useSharedContainer = false

    /// v2.68：App Group 共享媒体目录（扩展写入处；主 App 只读回退）
    static var sharedMediaDirectory: URL? {
        guard let container = SharedBridge.containerURL else { return nil }
        let dir = container.appendingPathComponent(mediaDirectoryName, isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir
    }

    static func mediaDirectory() -> URL {
        // v2.68：扩展进程写共享容器；主 App 仍写 Documents/media/
        if useSharedContainer, let shared = sharedMediaDirectory { return shared }
        // v1.40 第9点：媒体独立到 Documents/media/，与「备份」平级，不再挂在备份文件夹下
        let docs = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
        let dir = docs.appendingPathComponent(mediaDirectoryName, isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir
    }

    /// v1.40 旧版媒体目录（Documents/备份/Media/，升级前的位置，迁移后仅用于兼容读取/清理）
    static var legacyMediaDirectory: URL {
        DataRoot.url().appendingPathComponent("Media", isDirectory: true)
    }

    /// v1.40 第9点：启动时幂等迁移——把 备份/Media 整体搬到 Documents/media/
    /// 目标已存在（迁移过/新装）则跳过；只搬不移删，不丢数据
    static func migrateLegacyMediaIfNeeded() {
        let fm = FileManager.default
        let legacy = legacyMediaDirectory
        let target = mediaDirectory()
        guard fm.fileExists(atPath: legacy.path) else { return }   // 无旧目录 = 全新安装
        guard !fm.fileExists(atPath: target.path) else { return }  // 新目录已有内容 = 已完成，跳过
        try? fm.moveItem(at: legacy, to: target)
    }

    /// 某套房源对应的媒体目录（Documents/media/<房号>/）
    /// - Parameter createIfNeeded: 读路径传 false，避免删除房源后界面再读一次缩略图又把空目录建回来。
    static func houseDirectory(roomKey: String, createIfNeeded: Bool = true) -> URL {
        let dir = mediaDirectory().appendingPathComponent(roomKey, isDirectory: true)
        if createIfNeeded {
            try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        }
        return dir
    }

    /// b80：一次目录枚举拿到「房号 → 文件数」。
    /// 手动刷新/深度核对有几百套房，逐套 existingFileNames() 会列三次目录；
    /// 这里只做一次 IO，数量一致的房直接跳过细查。
    static func fileCountsByRoom() -> [String: Int] {
        let fm = FileManager.default
        var counts: [String: Int] = [:]
        var roots = [mediaDirectory(), legacyMediaDirectory]
        if let shared = sharedMediaDirectory { roots.append(shared) }
        var seen = Set<String>()
        for root in roots {
            let rootPath = root.standardizedFileURL.path
            guard seen.insert(rootPath).inserted else { continue }
            guard let e = fm.enumerator(at: root,
                                        includingPropertiesForKeys: [.isRegularFileKey],
                                        options: [.skipsHiddenFiles, .skipsPackageDescendants]) else { continue }
            for case let url as URL in e {
                guard let values = try? url.resourceValues(forKeys: [.isRegularFileKey]),
                      values.isRegularFile == true else { continue }
                // 只认「<媒体根>/<房号>/<文件>」这一层，避免把子目录里的东西算进来。
                let parent = url.deletingLastPathComponent().standardizedFileURL
                guard parent.deletingLastPathComponent().path == rootPath else { continue }
                let room = parent.lastPathComponent
                guard !room.isEmpty else { continue }
                counts[room, default: 0] += 1
            }
        }
        return counts
    }

    /// v1.41：8 位短唯一 ID（UUID 前缀），保证每次新增文件的云端对象名不同，同步时可区分新旧
    private static func uniqueID() -> String {
        String(UUID().uuidString.prefix(8)).lowercased()
    }

    /// 生成「房号-类型-唯一ID-N.扩展名」文件名（v1.41 起带唯一 ID；
    /// N 从 1 开始防同批内重复；旧版「房号-类型-N.扩展名」不再生成，但可正常读取）
    private static func nextFileName(roomKey: String, tag: String, ext: String) -> String {
        let dir = houseDirectory(roomKey: roomKey)
        let existing = (try? FileManager.default.contentsOfDirectory(atPath: dir.path)) ?? []
        var n = 1
        let uid = uniqueID()
        while existing.contains("\(roomKey)-\(tag)-\(uid)-\(n).\(ext)") {
            n += 1
        }
        return "\(roomKey)-\(tag)-\(uid)-\(n).\(ext)"
    }

    /// 保存二进制数据（照片转 JPEG 后调用），返回文件名（房号-JPG-唯一ID-N.jpg）
    static func save(data: Data, ext: String, roomKey: String) -> String {
        let cleanExt = ext.lowercased()
        let fileName = nextFileName(roomKey: roomKey, tag: cleanExt.uppercased(), ext: cleanExt)
        let url = houseDirectory(roomKey: roomKey).appendingPathComponent(fileName)
        try? data.write(to: url)
        return fileName
    }

    /// 保存临时文件（相册选中的视频等），拷贝到 App 目录，返回文件名（房号-MOV-唯一ID-N.扩展名）
    static func saveFile(from source: URL, roomKey: String) -> String {
        let ext = source.pathExtension.isEmpty ? "mov" : source.pathExtension
        let cleanExt = ext.lowercased()
        let fileName = nextFileName(roomKey: roomKey, tag: cleanExt.uppercased(), ext: cleanExt)
        let target = houseDirectory(roomKey: roomKey).appendingPathComponent(fileName)
        try? FileManager.default.copyItem(at: source, to: target)
        return fileName
    }

    /// 获取文件完整路径；优先按新目录读取，兼容旧版目录结构（备份/Media/<房号>/）与旧版平铺目录（备份/Media/<文件名>）
    static func url(for fileName: String, roomKey: String) -> URL {
        let newURL = houseDirectory(roomKey: roomKey, createIfNeeded: false).appendingPathComponent(fileName)
        if FileManager.default.fileExists(atPath: newURL.path) {
            return newURL
        }
        // v1.40 兼容：升级前旧目录 备份/Media/<房号>/<文件>（迁移未完成或读取旧备份时）
        let legacyHouseURL = legacyMediaDirectory.appendingPathComponent(roomKey, isDirectory: true).appendingPathComponent(fileName)
        if FileManager.default.fileExists(atPath: legacyHouseURL.path) {
            return legacyHouseURL
        }
        // v2.68：分享扩展落的文件在 App Group 共享容器（主进程 Documents 没有时回退读取）
        if let sharedHouse = sharedMediaDirectory?.appendingPathComponent(roomKey, isDirectory: true).appendingPathComponent(fileName),
           FileManager.default.fileExists(atPath: sharedHouse.path) {
            return sharedHouse
        }
        // v1.41：视频 .mov/.mp4 互换兜底——历史版本云端下载曾以 .mp4 落盘而账本记录 .mov（或相反），
        // 直接按原名找不到时用互换扩展名再试，保证「恢复备份后视频打不开」的旧数据仍能打开
        let ext = (fileName as NSString).pathExtension.lowercased()
        if ext == "mov" || ext == "mp4" {
            let swapped = ((fileName as NSString).deletingPathExtension) + (ext == "mov" ? ".mp4" : ".mov")
            let swappedNew = houseDirectory(roomKey: roomKey, createIfNeeded: false).appendingPathComponent(swapped)
            if FileManager.default.fileExists(atPath: swappedNew.path) {
                return swappedNew
            }
            let swappedLegacy = legacyMediaDirectory.appendingPathComponent(roomKey, isDirectory: true).appendingPathComponent(swapped)
            if FileManager.default.fileExists(atPath: swappedLegacy.path) {
                return swappedLegacy
            }
            // v2.68：共享容器里的互换后缀同样兜底
            if let swappedShared = sharedMediaDirectory?.appendingPathComponent(roomKey, isDirectory: true).appendingPathComponent(swapped),
               FileManager.default.fileExists(atPath: swappedShared.path) {
                return swappedShared
            }
        }
        // 旧版平铺目录（备份/Media/<文件名>；迁移后平铺文件已随目录一起进入 media/）
        return mediaDirectory().appendingPathComponent(fileName)
    }

    /// 删除文件（删除房源 / 删除单条媒体时调用），新旧两处路径都清理
    /// 防御：fileName 为空时绝不执行——否则 appendingPathComponent("") 会指向目录本身，removeItem 会误删整个房号目录
    static func delete(fileName: String, roomKey: String) {
        guard !fileName.isEmpty else { return }
        let newURL = houseDirectory(roomKey: roomKey, createIfNeeded: false).appendingPathComponent(fileName)
        try? FileManager.default.removeItem(at: newURL)
        // v1.40：旧目录结构与平铺路径一并清理
        let legacyHouseURL = legacyMediaDirectory.appendingPathComponent(roomKey, isDirectory: true).appendingPathComponent(fileName)
        try? FileManager.default.removeItem(at: legacyHouseURL)
        let legacyURL = legacyMediaDirectory.appendingPathComponent(fileName)
        try? FileManager.default.removeItem(at: legacyURL)
        // v2.68：分享扩展落在共享容器的同名文件一并清理（删媒体/删房不留残留）
        if let sharedHouseURL = sharedMediaDirectory?.appendingPathComponent(roomKey, isDirectory: true).appendingPathComponent(fileName) {
            try? FileManager.default.removeItem(at: sharedHouseURL)
        }
    }

    /// 清理房号目录中「磁盘有、但当前记录已不再引用」的媒体文件。
    /// 只用于服务器已确认的房源（cloudStatus == .both 且无待上传队列），
    /// 避免把刚拍、还没上传的本地素材误删；账本/系统文件永远保留。
    static func pruneMediaFiles(roomKey: String, keeping: Set<String>) {
        guard !roomKey.isEmpty else { return }
        let keep = Set(keeping.map { MediaNaming.canonicalKey($0) })
        var dirs: [URL] = [houseDirectory(roomKey: roomKey, createIfNeeded: false)]
        dirs.append(legacyMediaDirectory.appendingPathComponent(roomKey, isDirectory: true))
        if let shared = sharedMediaDirectory {
            dirs.append(shared.appendingPathComponent(roomKey, isDirectory: true))
        }
        let skip: (String) -> Bool = {
            $0 == "info.json" || $0 == "ledger.json" || $0 == "ledger.pending.json"
                || $0 == ".DS_Store" || $0.hasSuffix(".part")
        }
        for dir in dirs {
            let names = (try? FileManager.default.contentsOfDirectory(atPath: dir.path)) ?? []
            for name in names where !skip(name) {
                if !keep.contains(MediaNaming.canonicalKey(name)) {
                    delete(fileName: name, roomKey: roomKey)
                }
            }
        }
    }

    /// 删除房源关联的全部媒体文件
    static func deleteAll(files: [String], roomKey: String) {
        for fileName in files {
            delete(fileName: fileName, roomKey: roomKey)
        }
    }

    /// v1.35：删除整套房源的全部本地文件——整个房号目录 + 旧版目录 + 分享缓存一并清除
    /// （删除房源时调用，保证磁盘不留任何残留）
    static func deleteHouseDirectory(roomKey: String) {
        guard !roomKey.isEmpty else { return }
        // 1) 删除 Documents/media/<房号>/ 整个目录
        let dir = mediaDirectory().appendingPathComponent(roomKey, isDirectory: true)
        try? FileManager.default.removeItem(at: dir)
        // v1.40 兼容：旧版 Documents/备份/Media/<房号>/ 也一起删；此前只删了新目录，
        // 升级前的旧空目录会一直留在「文件」里。
        let legacyDir = legacyMediaDirectory.appendingPathComponent(roomKey, isDirectory: true)
        try? FileManager.default.removeItem(at: legacyDir)
        // v2.68：共享容器里该房号目录一并删除
        if let sharedDir = sharedMediaDirectory?.appendingPathComponent(roomKey, isDirectory: true) {
            try? FileManager.default.removeItem(at: sharedDir)
        }
        // 2) 删除该房号分享缓存（<房号>_masked.json / <房号>_full.json / 旧版 <房号>.json）
        let cacheDir = DataRoot.url().appendingPathComponent("ShareCache", isDirectory: true)
        for suffix in ["_masked.json", "_full.json", ".json"] {
            let cache = cacheDir.appendingPathComponent(roomKey + suffix)
            try? FileManager.default.removeItem(at: cache)
        }
        // v2.70：删除动作完成后界面可能还会重绘缩略图；读路径已经改成不建目录，
        // 这里再延迟兜底扫一次，确保旧版本留下的空房号目录也能被清掉。
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) {
            removeEmptyHouseDirectory(roomKey: roomKey)
        }
    }

    /// 删除某房号目录，但只在它确实为空时删除；不碰有内容的目录。
    static func removeEmptyHouseDirectory(roomKey: String) {
        guard !roomKey.isEmpty else { return }
        let fm = FileManager.default
        var roots = [mediaDirectory(), legacyMediaDirectory]
        if let shared = sharedMediaDirectory { roots.append(shared) }
        for root in roots {
            let dir = root.appendingPathComponent(roomKey, isDirectory: true)
            var isDir: ObjCBool = false
            guard fm.fileExists(atPath: dir.path, isDirectory: &isDir), isDir.boolValue else { continue }
            let contents = (try? fm.contentsOfDirectory(atPath: dir.path)) ?? []
            let meaningful = contents.filter { $0 != ".DS_Store" }
            if meaningful.isEmpty {
                try? fm.removeItem(at: dir)
            }
        }
    }

    /// 启动时清理历史版本遗留的空房号目录（只删空目录，不动任何媒体文件）
    static func cleanupEmptyHouseDirectories() {
        let fm = FileManager.default
        var roots = [mediaDirectory(), legacyMediaDirectory]
        if let shared = sharedMediaDirectory { roots.append(shared) }
        for root in roots {
            guard let names = try? fm.contentsOfDirectory(atPath: root.path) else { continue }
            for name in names where !name.hasPrefix(".") && name != "__MACOSX" {
                let dir = root.appendingPathComponent(name, isDirectory: true)
                var isDir: ObjCBool = false
                guard fm.fileExists(atPath: dir.path, isDirectory: &isDir), isDir.boolValue else { continue }
                let contents = (try? fm.contentsOfDirectory(atPath: dir.path)) ?? []
                let meaningful = contents.filter { $0 != ".DS_Store" }
                if meaningful.isEmpty {
                    try? fm.removeItem(at: dir)
                }
            }
        }
    }

    /// v1.37：列出某房号目录下实际存在的媒体文件名（用于检测本地媒体是否缺失、是否需要从云端回补）
    /// v1.63：带前缀目录（media/1-<房号>/）为空时回退 v1.62 时期遗留的无前缀目录
    static func existingFileNames(roomKey: String) -> Set<String> {
        let dir = houseDirectory(roomKey: roomKey, createIfNeeded: false)
        // v1.69：目录名强制带前缀，不再回退 v1.62 无前缀目录
        let names = (try? FileManager.default.contentsOfDirectory(atPath: dir.path)) ?? []
        // v1.75：排除本地账本镜像 info.json（v1.72 起每套一份）与系统杂项——
        // 它们不是媒体文件，若不排除，同步对账会把它们误判为「本地多余媒体」删除（实测删了7套账本）
        // v2.38（#38）：断点临时文件 .part 也不是成品媒体，一并排除，避免被当成媒体对账或误删。
        // v2.45：ledger.json 单套房账本同样排除，不能被当成多余媒体对账
        // v2.52：ledger.pending.json 待确认账本也排除，防止被误当媒体对账或误删
        let filter: (String) -> Bool = { $0 != "info.json" && $0 != "ledger.json" && $0 != "ledger.pending.json" && $0 != ".DS_Store" && !$0.hasSuffix(".part") }
        var result = Set(names.filter(filter))
        // v2.68：主 App 对账时把共享容器（分享扩展落的媒体）也算作「本地已有」，
        // 避免把扩展刚传成功的媒体误判缺失而重复回补下载
        if !useSharedContainer, let shared = sharedMediaDirectory {
            let sharedNames = (try? FileManager.default.contentsOfDirectory(atPath: shared.appendingPathComponent(roomKey, isDirectory: true).path)) ?? []
            result.formUnion(sharedNames.filter(filter))
        }
        return result
    }

    /// 把已下载到临时路径的文件搬进房源媒体目录（下载不再整段 Data 进内存）
    static func importFile(from source: URL, as fileName: String, roomKey: String) -> Bool {
        guard !fileName.isEmpty else { return false }
        let dest = houseDirectory(roomKey: roomKey).appendingPathComponent(fileName)
        do {
            if FileManager.default.fileExists(atPath: dest.path) {
                try FileManager.default.removeItem(at: dest)
            }
            try FileManager.default.moveItem(at: source, to: dest)
            return true
        } catch { return false }
    }

    /// v1.37：按指定文件名写入媒体数据（云端同步回补用；已存在则覆盖），返回是否写入成功
    static func write(data: Data, fileName: String, roomKey: String) -> Bool {
        guard !fileName.isEmpty else { return false }
        let url = houseDirectory(roomKey: roomKey).appendingPathComponent(fileName)
        do {
            try data.write(to: url)
            return true
        } catch {
            return false
        }
    }

    // MARK: - v2.38（#38）Range 断点续传：断点临时文件 .part
    // 下载过程中边收边写 <账本名>.part，中断后 .part 保留已收字节；下次用 Range: bytes=<已收>- 续传，
    // 全部收齐并校验大小后再改名为最终文件名，避免「半成品」被当成正常媒体。

    /// 断点临时文件路径：Documents/media/<房号>/<账本名>.part
    static func partialURL(for partName: String, roomKey: String) -> URL {
        houseDirectory(roomKey: roomKey).appendingPathComponent(partName + ".part")
    }

    /// 已下载的断点字节数（无 .part 返回 0）
    static func partialSize(for partName: String, roomKey: String) -> Int64 {
        let url = partialURL(for: partName, roomKey: roomKey)
        guard let attrs = try? FileManager.default.attributesOfItem(atPath: url.path) else { return 0 }
        return Int64((attrs[.size] as? Int) ?? 0)
    }

    /// 删除断点临时文件
    static func removePartial(for partName: String, roomKey: String) {
        try? FileManager.default.removeItem(at: partialURL(for: partName, roomKey: roomKey))
    }

    /// 断点文件已收齐后，改名为最终文件名（目标已存在则先移除），返回是否成功
    static func finalizePartial(partName: String, to fileName: String, roomKey: String) -> Bool {
        guard !partName.isEmpty, !fileName.isEmpty else { return false }
        let part = partialURL(for: partName, roomKey: roomKey)
        let dest = houseDirectory(roomKey: roomKey).appendingPathComponent(fileName)
        do {
            if FileManager.default.fileExists(atPath: dest.path) {
                try FileManager.default.removeItem(at: dest)
            }
            try FileManager.default.moveItem(at: part, to: dest)
            return true
        } catch {
            return false
        }
    }

    /// 任务撤回：删除媒体前先复制一份到本机暂存区（成功后清掉，失败撤回时还原）
    @discardableResult
    static func stashForRollback(fileName: String, roomKey: String, stashID: String) -> Bool {
        guard !fileName.isEmpty, !roomKey.isEmpty, !stashID.isEmpty else { return false }
        let src = houseDirectory(roomKey: roomKey).appendingPathComponent(fileName)
        guard FileManager.default.fileExists(atPath: src.path) else { return false }
        let dir = DataRoot.url().appendingPathComponent("rollback", isDirectory: true)
            .appendingPathComponent(stashID, isDirectory: true)
            .appendingPathComponent(roomKey, isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let dst = dir.appendingPathComponent(fileName)
        try? FileManager.default.removeItem(at: dst)
        do { try FileManager.default.copyItem(at: src, to: dst); return true } catch { return false }
    }

    /// 撤回时把暂存文件还原回房号目录
    @discardableResult
    static func restoreFromRollback(fileName: String, roomKey: String, stashID: String) -> Bool {
        let src = DataRoot.url().appendingPathComponent("rollback", isDirectory: true)
            .appendingPathComponent(stashID, isDirectory: true)
            .appendingPathComponent(roomKey, isDirectory: true)
            .appendingPathComponent(fileName)
        guard FileManager.default.fileExists(atPath: src.path) else { return false }
        let dst = houseDirectory(roomKey: roomKey).appendingPathComponent(fileName)
        try? FileManager.default.removeItem(at: dst)
        do { try FileManager.default.copyItem(at: src, to: dst); return true } catch { return false }
    }

    static func clearRollbackStash(_ stashID: String) {
        guard !stashID.isEmpty else { return }
        let dir = DataRoot.url().appendingPathComponent("rollback", isDirectory: true)
            .appendingPathComponent(stashID, isDirectory: true)
        try? FileManager.default.removeItem(at: dir)
    }

    /// 房号变更时，把旧房号目录整体迁移到新房号目录（编辑房号后媒体不丢失）
    static func migrateHouseDirectory(from oldKey: String, to newKey: String) {
        guard oldKey != newKey, !oldKey.isEmpty, !newKey.isEmpty else { return }
        let oldDir = mediaDirectory().appendingPathComponent(oldKey, isDirectory: true)
        let newDir = mediaDirectory().appendingPathComponent(newKey, isDirectory: true)
        guard FileManager.default.fileExists(atPath: oldDir.path) else { return }
        try? FileManager.default.createDirectory(at: newDir, withIntermediateDirectories: true)
        let contents = (try? FileManager.default.contentsOfDirectory(atPath: oldDir.path)) ?? []
        for name in contents {
            try? FileManager.default.moveItem(
                at: oldDir.appendingPathComponent(name),
                to: newDir.appendingPathComponent(name)
            )
        }
        try? FileManager.default.removeItem(at: oldDir)
        // v2.68：共享容器里的旧房号目录同步迁移（扩展落的媒体跟着房号走）
        if let shared = sharedMediaDirectory {
            let oldShared = shared.appendingPathComponent(oldKey, isDirectory: true)
            let newShared = shared.appendingPathComponent(newKey, isDirectory: true)
            if FileManager.default.fileExists(atPath: oldShared.path) {
                try? FileManager.default.createDirectory(at: newShared, withIntermediateDirectories: true)
                let sharedContents = (try? FileManager.default.contentsOfDirectory(atPath: oldShared.path)) ?? []
                for name in sharedContents {
                    try? FileManager.default.moveItem(at: oldShared.appendingPathComponent(name),
                                                      to: newShared.appendingPathComponent(name))
                }
                try? FileManager.default.removeItem(at: oldShared)
            }
        }
    }

    /// v1.71：存量无前缀目录归一迁移——把 media/<无前缀房号>/ 迁移到 media/<带前缀房号>/。
    /// 背景：v1.69 前 HouseEditView.currentRoomKey 对 1 座不加「1-」前缀，编辑页新图曾落盘
    /// media/2059/ 这类无前缀目录，上传按带前缀 1-2059 找文件失败 → 云端断媒体 → 刷新死循环。
    /// 现在目录已修复带前缀，本函数把历史上写进无前缀目录的文件搬回正确目录（幂等，可反复执行）。
    /// 只迁移「与现有房源对应」的无前缀目录；目标已存在则逐文件并入（不覆盖同名）。
    static func migrateUnprefixedHouseDirectories(houses: [House]) {
        let fm = FileManager.default
        let base = mediaDirectory()
        guard let topNames = try? fm.contentsOfDirectory(atPath: base.path) else { return }
        for house in houses {
            let wanted = house.mediaRoomKey           // 带前缀，如 1-2059
            guard !wanted.isEmpty else { continue }
            // 只迁移 1 座：历史上无前缀目录仅由 1 座 bug 产生（2 座一直是带前缀）；
            // 跳过 2 座可避免「1-1006 与 2-1006」房号本体相同时的误迁移。
            guard wanted.hasPrefix("1-") else { continue }
            let body = String(wanted.dropFirst(2))
            // 无前缀目录名可能形如 2059、1418下、1543A下
            if topNames.contains(body) {
                migrateHouseDirectory(from: body, to: wanted)
            }
        }
    }

    // MARK: - v1.58 批量录入支持

    /// 列出某目录的直接子目录名（跳过隐藏项与 __MACOSX 元数据目录）
    static func subdirNames(at dir: URL) -> [String] {
        guard let names = try? FileManager.default.contentsOfDirectory(atPath: dir.path) else { return [] }
        return names.filter { n in
            guard !n.hasPrefix(".") && !n.hasPrefix("__MACOSX") else { return false }
            var isDir: ObjCBool = false
            FileManager.default.fileExists(atPath: dir.appendingPathComponent(n).path, isDirectory: &isDir)
            return isDir.boolValue
        }
    }

    /// 扫描 Documents/media/ 下所有房号子目录名（即 mediaRoomKey；跳过隐藏/非目录项）
    static func scanMediaDirectoryKeys() -> [String] {
        subdirNames(at: mediaDirectory())
    }

    /// 把「媒体包 zip」解压到系统临时目录，识别出房号目录 key 列表。
    /// 兼容两种结构：zip 根 = 多个房号目录；zip 根 = 单个包裹目录（里面才是房号目录），自动下钻一层。
    /// v2.68：依赖 ZipStore（仅主 App 编入），分享扩展不编译此函数。
    #if !APP_EXTENSION
    static func extractMediaZipToTemp(url: URL) -> (tempRoot: URL, roomKeys: [String])? {
        let tempRoot = FileManager.default.temporaryDirectory
            .appendingPathComponent("BatchMedia_\(UUID().uuidString)", isDirectory: true)
        try? FileManager.default.createDirectory(at: tempRoot, withIntermediateDirectories: true)
        guard (try? ZipStore.extractAll(at: url, to: tempRoot)) != nil else { return nil }
        var keys = subdirNames(at: tempRoot)
        // 单层包裹：根下只有 1 个目录且没有散落文件 → 下钻
        if keys.count == 1 {
            let single = tempRoot.appendingPathComponent(keys[0], isDirectory: true)
            let inner = subdirNames(at: single)
            let looseFiles = ((try? FileManager.default.contentsOfDirectory(atPath: tempRoot.path)) ?? [])
                .filter { !$0.hasPrefix(".") }
            let innerAll = inner.filter { $0 != "__MACOSX" }
            if !innerAll.isEmpty && looseFiles.count == 1 {
                keys = innerAll
            }
        }
        return (tempRoot, keys)
    }
    #endif


    /// 把 zip 内某个房号目录的全部媒体文件复制到 Documents/media/<roomKey>/（zip 临时目录 → 正式目录），返回复制的文件名
    static func importMediaFiles(fromTempDir: URL, toRoomKey: String) -> [String] {
        let target = houseDirectory(roomKey: toRoomKey)
        try? FileManager.default.createDirectory(at: target, withIntermediateDirectories: true)
        let names = (try? FileManager.default.contentsOfDirectory(atPath: fromTempDir.path)) ?? []
        var copied: [String] = []
        for name in names {
            let lower = name.lowercased()
            let isMedia = lower.hasSuffix(".jpg") || lower.hasSuffix(".jpeg") || lower.hasSuffix(".png")
                || lower.hasSuffix(".heic") || lower.hasSuffix(".mov") || lower.hasSuffix(".mp4")
            guard isMedia, !name.hasPrefix(".") else { continue }
            let dest = target.appendingPathComponent(name)
            if !FileManager.default.fileExists(atPath: dest.path),
               let _ = try? FileManager.default.copyItem(at: fromTempDir.appendingPathComponent(name), to: dest) {
                copied.append(name)
            }
        }
        return copied
    }

    /// 列出某目录下全部媒体文件名（jpg/jpeg/png/heic/mov/mp4），批量录入预览/补记录用
    static func mediaFileNames(in dir: URL) -> [String] {
        let names = (try? FileManager.default.contentsOfDirectory(atPath: dir.path)) ?? []
        return names.filter { n in
            guard !n.hasPrefix(".") else { return false }
            let lower = n.lowercased()
            return lower.hasSuffix(".jpg") || lower.hasSuffix(".jpeg") || lower.hasSuffix(".png")
                || lower.hasSuffix(".heic") || lower.hasSuffix(".mov") || lower.hasSuffix(".mp4")
        }
    }
}

// MARK: - v1.30 数据备份说明（微信式文件夹备份）

/// 在「备份」子文件夹生成「备份说明.txt」（只写一次），引导用户：备份 = 复制「备份」子文件夹，恢复 = 放回原位。
/// v1.40 第9点：根目录重建后更新说明——media 独立在「公寓管家」根目录，与「备份」平级
enum BackupGuide {
    static func ensureExists() {
        let url = DataRoot.url().appendingPathComponent("备份说明.txt")
        // v1.40：文件不存在，或还是旧结构说明（不含「media/」标记）→ 重写为新版说明
        if let existing = try? String(contentsOf: url, encoding: .utf8), existing.contains("media/") {
            return
        }
        let text = """
        「公寓管家」数据目录说明
        ========================

        App 数据放在「文件」App → 我的 iPhone → 公寓管家 下，分两个子文件夹：

        · 备份/ —— 房源信息数据库（housekeeper.store）、备份包（Backups/）、
          恢复前快照（PreRestore/）、分享缓存（ShareCache/）、
          名片二维码（qrcode.png）、操作日志（Logs/）、本说明文件
        · media/ —— 所有房源图片和视频，按房号分文件夹

        【备份】把「备份」和「media」两个文件夹一起拷贝/共享到电脑、网盘或微信（建议存两处），
        一个都不能少。

        【恢复】重装 App 后，把之前备份的「备份」「media」两个文件夹放回
        「文件」App → 我的 iPhone → 公寓管家 目录内，再打开 App，房源信息和图片视频全部还原。

        【注意】图片视频在 media/ 里，不在 备份/ 里——备份必须两个文件夹一起复制。
        更省心的是用 App 内的「一键备份」（快速备份：数据+日志；全量备份：数据+日志+全部媒体）。
        """
        try? text.write(to: url, atomically: true, encoding: .utf8)
    }
}

// MARK: - 分享链接缓存（v1.18：同一房源的媒体与信息都没变化时，点分享直接复用上次链接，不再重复上传）
// v1.21：缓存按「分享模式」双轨分开（脱敏 masked / 完整 full），两种分享互不影响、各自增量。

/// 缓存的分享卡片记录：媒体清单 + 房源信息快照 + 上次生成的分享链接与生成条件。
struct ShareCacheRecord: Codable {
    let mediaFiles: [ShareMediaFile]
    let info: ShareHouseInfo
    let shareURL: String
    var compressOnShare: Bool? = nil          // v1.23：生成链接时的「分享时压缩」开关状态；开关变化 → 缓存失效重新上传（Optional 兼容旧版）
    var collectionRooms: [ShareCollectionItem]? = nil   // v1.22：合集分享缓存——记录合集包含的每套房源快照；任一套变动 → 缓存失效重新生成（Optional 兼容旧版）
    var templateVersion: Int? = nil           // v1.25：生成链接时的 HTML 模板版本；模板改动（改页面设计）→ 旧缓存自动失效重新生成（Optional 兼容旧版）
    var qrcodeSet: Bool? = nil                // v1.27：生成链接时是否已设置微信二维码；设置/清除二维码 → 旧缓存失效重新生成（Optional 兼容旧版）
    var watermarkHash: String? = nil           // v1.36：生成链接时的水印设置哈希；水印开关/文本/样式变化 → 旧缓存失效重新生成（Optional 兼容旧版）
}

enum ShareCacheStore {
    /// b44：分享缓存按服务器账号隔离，目录 `ShareCache/<账号哈希>/`。
    /// 换账号后不会读到上一个账号生成的链接，更不会把别人的分享记录缓存到自己这里。
    private static var directory: URL {
        let root = DataRoot.url().appendingPathComponent("ShareCache", isDirectory: true)
        let dir = root.appendingPathComponent(CloudUser.storeFileComponent, isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir
    }

    /// 按模式分文件：<房号>_masked.json / <房号>_full.json
    private static func fileURL(roomKey: String, mode: String) -> URL {
        directory.appendingPathComponent("\(roomKey)_\(mode).json")
    }

    /// 旧版单文件缓存（v1.18~1.20：<房号>.json，等价于现在的脱敏版缓存）
    private static func legacyFileURL(roomKey: String) -> URL {
        directory.appendingPathComponent("\(roomKey).json")
    }

    private static func decode(_ url: URL) -> ShareCacheRecord? {
        guard let data = try? Data(contentsOf: url) else { return nil }
        return try? JSONDecoder().decode(ShareCacheRecord.self, from: data)
    }

    /// 按分享模式读取缓存；脱敏版优先读新模式文件，其次兼容旧版单文件（升级后第一次分享不重复上传）
    static func load(roomKey: String, mode: String) -> ShareCacheRecord? {
        let primary = fileURL(roomKey: roomKey, mode: mode)
        if let record = decode(primary) { return record }
        if mode == "masked", let record = decode(legacyFileURL(roomKey: roomKey)) {
            // v1.41（B7 收敛）：旧版单文件缓存命中后立即删除旧文件（迁移为新文件名），
            // 避免 ShareCache 目录长期残留 <房号>.json 旧缓存；旧数据只迁不删会越积越多
            try? FileManager.default.removeItem(at: legacyFileURL(roomKey: roomKey))
            return record
        }
        return nil
    }

    static func save(roomKey: String, mode: String, record: ShareCacheRecord) {
        if let data = try? JSONEncoder().encode(record) {
            try? data.write(to: fileURL(roomKey: roomKey, mode: mode))
        }
    }

    /// v1.54：删除单个房源的分享缓存（强制重新生成新链接用）
    static func remove(roomKey: String, mode: String) {
        try? FileManager.default.removeItem(at: fileURL(roomKey: roomKey, mode: mode))
    }

    /// v1.25：清空全部分享缓存（设置页「刷新分享缓存」按钮调用）——
    /// 改了页面样式、名片或想强制重新上传时手动触发；正常情况不需要，模板版本变化会自动失效
    static func clearAll() {
        guard let files = try? FileManager.default.contentsOfDirectory(atPath: directory.path) else { return }
        for name in files where name.hasSuffix(".json") {
            try? FileManager.default.removeItem(at: directory.appendingPathComponent(name))
        }
    }
}
