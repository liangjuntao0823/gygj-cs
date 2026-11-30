import Foundation
import UserNotifications
import SwiftData

private struct NotificationLedgerEntry: Codable {
    let id: String
    let title: String
    let body: String
    let fireDate: Date
    let tab: Int
}

@MainActor
final class LocalNotificationManager: NSObject, UNUserNotificationCenterDelegate {
    static let shared = LocalNotificationManager()
    static let navigationNotification = Notification.Name("localNotificationNavigation")
    private let center = UNUserNotificationCenter.current()
    private let ledgerKey = "localNotificationLedger"
    private var rebuildGeneration = 0

    /// v2.18：移除「自定义音」选项——四个场景原本共用一个 custom-notification.caf，
    /// 工程内从未打包该音频文件，选它永远回落系统音（形同虚设）。现统一使用系统默认提示音。
    private func sound(for category: String) -> UNNotificationSound {
        _ = category
        return .default
    }

    func configure() {
        center.delegate = self
        center.requestAuthorization(options: [.alert, .sound, .badge]) { granted, error in
            if let error { print("通知授权失败: \(error)") }
            print("本地通知授权: \(granted)")
        }
    }

    func rebuildAll(modelContext: ModelContext, syncTodoRemote: Bool = true,
                    syncBusinessRemote: Bool = true,
                    forceBusinessRemoteSync: Bool = false) {
        rebuildGeneration += 1; let generation = rebuildGeneration
        let properties = (try? modelContext.fetch(FetchDescriptor<Property>(predicate: #Predicate { !$0.isDeleted }))) ?? []
        let payouts = (try? modelContext.fetch(FetchDescriptor<PayoutRecord>(predicate: #Predicate { !$0.isDeleted }))) ?? []
        let todos = (try? modelContext.fetch(FetchDescriptor<TodoItem>(predicate: #Predicate { !$0.isDeleted }))) ?? []
        // 待办采用「远程优先、本地兜底」：远程通道任一主通道可用且上报成功时，本机不再排任何待办通知；
        // 未绑定/开关关闭/上报失败时才由本机按 3 小时节奏（2:00-7:59 免打扰）兜底。
        if syncTodoRemote {
            TodoReminderSync.shared.sync(todos: todos, modelContext: modelContext)
        }
        if syncBusinessRemote {
            BusinessReminderSync.shared.sync(properties: properties, payouts: payouts,
                                             modelContext: modelContext,
                                             force: forceBusinessRemoteSync)
        }
        center.getPendingNotificationRequests { [weak self] existing in
            guard let self else { return }
            self.center.removePendingNotificationRequests(withIdentifiers: existing.map(\.identifier).filter { $0.hasPrefix("zfgj-") })
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.15) {
                guard generation == self.rebuildGeneration else { return }
                self.schedule(properties: properties, payouts: payouts, todos: todos)
            }
        }
    }

    func deliverMissedNotifications() {
        let defaults = UserDefaults.standard
        guard let data = defaults.data(forKey: ledgerKey), let ledger = try? JSONDecoder().decode([NotificationLedgerEntry].self, from: data) else { return }
        let now = Date(), cutoff = now.addingTimeInterval(-6 * 3600)
        let delivered = Set(defaults.stringArray(forKey: "deliveredLedgerIDs") ?? [])
        // 远程待办已接管时，本地账本里残留的待办补发也不再弹。
        let skipTodoCatchup = TodoReminderSync.shared.remoteReady
        let missed = ledger.filter {
            $0.fireDate >= cutoff && $0.fireDate <= now && !delivered.contains($0.id)
                && !(skipTodoCatchup && $0.title == "待办提醒")
        }
        guard !missed.isEmpty else { return }
        var updated = delivered
        for (index, entry) in missed.prefix(10).enumerated() {
            let content = UNMutableNotificationContent(); content.title = "补发：\(entry.title)"; content.body = entry.body; content.sound = sound(for: category(for: entry.title)); content.badge = 1; content.userInfo = ["tab": entry.tab]
            center.add(UNNotificationRequest(identifier: "zfgj-catchup-\(entry.id)", content: content, trigger: UNTimeIntervalNotificationTrigger(timeInterval: Double(index + 1), repeats: false)))
            updated.insert(entry.id)
        }
        defaults.set(Array(updated.suffix(200)), forKey: "deliveredLedgerIDs")
    }

    private func schedule(properties: [Property], payouts: [PayoutRecord], todos: [TodoItem]) {
        let todo = todoRequests(todos, skipFuture: TodoReminderSync.shared.remoteReady)
        let business = businessRequests(properties: properties, payouts: payouts)
        let selected = Array((todo + business).sorted(by: requestDate).prefix(60))
        var ledger: [NotificationLedgerEntry] = []
        for (index, request) in selected.enumerated() {
            let mutable = request.content.mutableCopy() as? UNMutableNotificationContent
            mutable?.badge = NSNumber(value: index + 1)
            let content = mutable ?? request.content
            let updatedRequest = UNNotificationRequest(identifier: request.identifier, content: content, trigger: request.trigger)
            center.add(updatedRequest) { error in if let error { print("添加通知失败: \(error)") } }
            if let item = ledgerEntry(updatedRequest) { ledger.append(item) }
        }
        if let data = try? JSONEncoder().encode(ledger) { UserDefaults.standard.set(data, forKey: ledgerKey) }
    }

    private func businessRequests(properties: [Property], payouts: [PayoutRecord]) -> [UNNotificationRequest] {
        // 经营数据继续只在本机；服务器 Bark 已接管时不再排本机未来提醒，避免双弹。
        // 未绑定/上报失败时，本机仍按同一套规则兜底（最多 60 条系统上限）。
        guard !BusinessReminderSync.shared.remoteReady else { return [] }
        let reminders = BusinessReminderPlanner.reminders(
            properties: properties, payouts: payouts,
            now: Date(), horizonDays: 35, maxCount: 60)
        return reminders.map { item in
            request(id: "zfgj-\(item.id)", title: item.title,
                    body: item.body, date: item.fireDate, tab: item.tab)
        }.sorted(by: requestDate)
    }

    private func todoRequests(_ todos: [TodoItem], skipFuture: Bool = false) -> [UNNotificationRequest] {
        // 远程待办上报成功后，本机不再排任何待办通知（包括已到点的每小时兜底），
        // 避免 Bark/企微 与本机同时弹；只有远程上报失败、remoteReady=false 时才走这里。
        guard !skipFuture else { return [] }
        let occurrences = TodoReminderPlanner.occurrences(todos: todos, now: Date(), maxCount: 5000)
        return occurrences.map { occurrence in
            let item = occurrence.todo
            let content = UNMutableNotificationContent()
            content.title = "待办提醒"
            content.body = item.content
            content.sound = sound(for: "todo")
            content.badge = 1
            content.userInfo = [
                "tab": 0,
                "itemID": item.id.uuidString,
                "plannedAt": occurrence.fireDate.timeIntervalSince1970
            ]
            let components = Calendar.current.dateComponents(
                [.year, .month, .day, .hour, .minute], from: occurrence.fireDate)
            return UNNotificationRequest(
                identifier: "zfgj-todo-\(item.id.uuidString)-\(Int(occurrence.fireDate.timeIntervalSince1970))",
                content: content,
                trigger: UNCalendarNotificationTrigger(dateMatching: components, repeats: false))
        }
    }

    private func nextUnpaidPayoutDate(_ p: PayoutRecord, relativeTo day: Date) -> Date? {
        let cal = Calendar.current; let interval: Int
        switch p.paymentMethod { case "季付": interval=3; case "半年付": interval=6; case "年付": interval=12; default: interval=1 }
        var due = p.leaseStartDate, index = 0
        while due <= p.leaseEndDate {
            let recordMonth: Int = p.paymentMethod == "季付" ? (index+1)*3 : p.paymentMethod == "半年付" ? (index+1)*6 : p.paymentMethod == "年付" ? 12 : index+1
            let paid = p.monthlyPayouts.first(where: { $0.month == recordMonth })?.isPaid ?? false
            if !paid && due >= Calendar.current.date(byAdding: .day, value: -30, to: day)! { return due }
            index += 1; due = cal.date(byAdding: .month, value: interval, to: due) ?? p.leaseEndDate.addingTimeInterval(1)
        }
        return nil
    }

    private func parseLeaseEnd(_ text:String)->Date? { let f=DateFormatter();f.dateFormat="yyyy.M.d";return f.date(from:text) }
    private func dateKey(_ date:Date)->String { let f=DateFormatter();f.dateFormat="yyyyMMdd";return f.string(from:date) }
    private func request(id:String,title:String,body:String,date:Date,tab:Int)->UNNotificationRequest { let c=UNMutableNotificationContent();c.title=title;c.body=body;c.sound = sound(for: category(for: title));c.badge=1;c.userInfo=["tab":tab,"plannedAt":date.timeIntervalSince1970];let d=Calendar.current.dateComponents([.year,.month,.day,.hour,.minute],from:date);return UNNotificationRequest(identifier:id,content:c,trigger:UNCalendarNotificationTrigger(dateMatching:d,repeats:false)) }
    private func requestDate(_ a:UNNotificationRequest,_ b:UNNotificationRequest)->Bool { guard let x=a.trigger as? UNCalendarNotificationTrigger,let y=b.trigger as? UNCalendarNotificationTrigger,let dx=Calendar.current.date(from:x.dateComponents),let dy=Calendar.current.date(from:y.dateComponents) else{return false};return dx<dy }
    private func category(for title: String) -> String { if title.contains("收租") { return "rent" }; if title.contains("包租") { return "payout" }; if title.contains("到期") { return "expiry" }; return "todo" }
    private func ledgerEntry(_ r:UNNotificationRequest)->NotificationLedgerEntry? { guard let planned=r.content.userInfo["plannedAt"] as? Double else{return nil};let tab=r.content.userInfo["tab"] as? Int ?? 0;return NotificationLedgerEntry(id:r.identifier,title:r.content.title,body:r.content.body,fireDate:Date(timeIntervalSince1970:planned),tab:tab) }

    nonisolated func userNotificationCenter(_ center:UNUserNotificationCenter,willPresent notification:UNNotification,withCompletionHandler completionHandler:@escaping(UNNotificationPresentationOptions)->Void){completionHandler([.banner,.list,.sound])}
    nonisolated func userNotificationCenter(_ center:UNUserNotificationCenter,didReceive response:UNNotificationResponse,withCompletionHandler completionHandler:@escaping()->Void){let info=response.notification.request.content.userInfo;DispatchQueue.main.async{NotificationCenter.default.post(name:Self.navigationNotification,object:nil,userInfo:info)};completionHandler()}
}


// MARK: - 经营提醒计划（本地数据 → 服务器 Bark / 本机兜底共用）

struct BusinessReminderItem: Equatable {
    let id: String
    let title: String
    let body: String
    let fireDate: Date
    let tab: Int
}

enum BusinessReminderPlanner {
    /// 只从本机 SwiftData 计算“未来要推什么”，不把经营台账上传服务器。
    /// 服务器只收到提醒清单（房号/文案/到点时间），用于 Bark 投递。
    static func reminders(properties: [Property], payouts: [PayoutRecord],
                          now: Date = Date(), horizonDays: Int = 35,
                          maxCount: Int = 5000) -> [BusinessReminderItem] {
        let cal = Calendar.current
        let today = cal.startOfDay(for: now)
        let horizonEnd = cal.date(byAdding: .day, value: max(1, horizonDays), to: today) ?? today
        // b65：经营提醒统一只排未来 35 天，远端和本机共用同一个窗口。
        // 每次 App 打开/回前台都会把窗口整体往后滚，不再一次上报 365 天。
        let leaseHorizonEnd = horizonEnd
        var items: [BusinessReminderItem] = []

        func fireDate(_ day: Date) -> Date? {
            let d = cal.date(bySettingHour: 11, minute: 0, second: 0, of: day) ?? day
            return d > now ? d : nil
        }

        for p in properties where !p.isTerminated {
            // 收租：沿用既有口径，最早一条未交记录，提前 3 天起每日（含逾期）
            if let target = p.earliestUnpaidRentRecord() {
                let due = cal.startOfDay(for: p.rentDueDate(of: target))
                for offset in 0..<8 {
                    guard let day = cal.date(byAdding: .day, value: offset, to: today),
                          let fire = fireDate(day) else { continue }
                    let days = cal.dateComponents([.day], from: day, to: due).day ?? 99
                    guard days <= 3 else { continue }
                    let body = days >= 0
                        ? "🟢\(p.roomNumber)房\(p.rentDueDay)号交租，还剩\(days)天，请关注！"
                        : "🔴\(p.roomNumber)房\(p.rentDueDay)号交租，已逾期\(-days)天，请关注！"
                    items.append(BusinessReminderItem(
                        id: "biz-rent-\(dateKey(day))-\(p.id.uuidString)",
                        title: "收租提醒", body: body, fireDate: fire, tab: 3))
                }
            }

            // 租期到期：到期前 35 天起每 5 天（T-35/T-30/.../T-0）；
            // 到期后每天一条，直到续租改掉 leaseEnd、改成退租(isTerminated)
            // 或删除这条收租/房源记录。b65 起只排未来 35 天，窗口外的等进入窗口再排。
            if let end = parseLeaseEnd(p.leaseEnd) {
                let endDay = cal.startOfDay(for: end)
                for offset in stride(from: -35, through: 0, by: 5) {
                    guard let day = cal.date(byAdding: .day, value: offset, to: endDay),
                          day >= today, day < horizonEnd,
                          let fire = fireDate(day) else { continue }
                    let body = "🟢\(p.roomNumber)房\(cal.component(.day, from: end))号到期，房东\(p.landlord)，还剩\(-offset)天，请关注！"
                    items.append(BusinessReminderItem(
                        id: "biz-expiry-\(dateKey(day))-\(p.id.uuidString)",
                        title: "租期到期提醒", body: body, fireDate: fire, tab: 3))
                }
                var day = max(today, cal.date(byAdding: .day, value: 1, to: endDay) ?? today)
                while day < leaseHorizonEnd {
                    if let fire = fireDate(day) {
                        let overdue = cal.dateComponents([.day], from: endDay, to: day).day ?? 1
                        let body = "🔴\(p.roomNumber)房\(cal.component(.day, from: end))号到期，房东\(p.landlord)，已超期\(overdue)天，请关注！"
                        items.append(BusinessReminderItem(
                            id: "biz-expiry-\(dateKey(day))-\(p.id.uuidString)",
                            title: "租期到期提醒", body: body, fireDate: fire, tab: 3))
                    }
                    day = cal.date(byAdding: .day, value: 1, to: day) ?? horizonEnd
                }
            }
        }

        for payout in payouts {
            guard let due = nextUnpaidPayoutDate(payout, relativeTo: today) else { continue }
            let dueDay = cal.startOfDay(for: due)
            for offset in 0..<8 {
                guard let day = cal.date(byAdding: .day, value: offset, to: today),
                      let fire = fireDate(day) else { continue }
                let days = cal.dateComponents([.day], from: day, to: dueDay).day ?? 99
                guard days <= 3 else { continue }
                let body = days >= 0
                    ? "🟢\(payout.roomNumber)包租房\(cal.component(.day, from: due))号付租，还剩\(days)天，请关注！"
                    : "🔴\(payout.roomNumber)包租房\(cal.component(.day, from: due))号付租，已逾期\(-days)天，请关注！"
                items.append(BusinessReminderItem(
                    id: "biz-payout-\(dateKey(day))-\(payout.id.uuidString)",
                    title: "包租付租提醒", body: body, fireDate: fire, tab: 4))
            }
        }
        return Array(items.sorted { $0.fireDate < $1.fireDate }.prefix(maxCount))
    }

    static func parseLeaseEnd(_ text: String) -> Date? {
        let f = DateFormatter()
        f.dateFormat = "yyyy.M.d"
        return f.date(from: text)
    }

    static func dateKey(_ date: Date) -> String {
        let f = DateFormatter()
        f.dateFormat = "yyyyMMdd"
        return f.string(from: date)
    }

    /// 与工作台包租付租同一口径：按付款周期找下一期未付，已过 30 天的不再补旧账。
    static func nextUnpaidPayoutDate(_ p: PayoutRecord, relativeTo day: Date) -> Date? {
        let cal = Calendar.current
        let interval: Int
        switch p.paymentMethod {
        case "季付": interval = 3
        case "半年付": interval = 6
        case "年付": interval = 12
        default: interval = 1
        }
        var due = p.leaseStartDate
        var index = 0
        while due <= p.leaseEndDate {
            let recordMonth: Int
            switch p.paymentMethod {
            case "季付": recordMonth = (index + 1) * 3
            case "半年付": recordMonth = (index + 1) * 6
            case "年付": recordMonth = 12
            default: recordMonth = index + 1
            }
            let paid = p.monthlyPayouts.first(where: { $0.month == recordMonth })?.isPaid ?? false
            if !paid && due >= cal.date(byAdding: .day, value: -30, to: day)! { return due }
            index += 1
            due = cal.date(byAdding: .month, value: interval, to: due) ?? p.leaseEndDate.addingTimeInterval(1)
        }
        return nil
    }
}

// MARK: - 待办提醒计划（本机兜底与远程清单共用）

struct TodoReminderOccurrence {
    let todo: TodoItem
    let fireDate: Date
}

enum TodoReminderPlanner {
    /// 首次按用户设定时间；之后每 3 小时复推一次，2:00-7:59 不推。
    /// 只展开未来 7 天，App 每次打开/保存会整体往后滚；待办完成后下一次重建自然清掉。
    static let repeatInterval: TimeInterval = 3 * 3600
    static let quietStartHour = 2
    static let quietEndHour = 8
    static let horizonDays = 7

    static func occurrences(todos: [TodoItem], now: Date = Date(),
                            maxCount: Int = 5000) -> [TodoReminderOccurrence] {
        let active = todos.filter {
            !$0.isDeleted && !$0.isCompleted && $0.reminderDate != nil
        }
        var all: [TodoReminderOccurrence] = []
        for todo in active {
            for date in dates(for: todo, now: now) {
                all.append(TodoReminderOccurrence(todo: todo, fireDate: date))
            }
        }
        all.sort { lhs, rhs in
            if lhs.fireDate == rhs.fireDate {
                return lhs.todo.id.uuidString < rhs.todo.id.uuidString
            }
            return lhs.fireDate < rhs.fireDate
        }
        return Array(all.prefix(max(1, maxCount)))
    }

    static func dates(for todo: TodoItem, now: Date = Date(),
                      horizonDays: Int = TodoReminderPlanner.horizonDays) -> [Date] {
        guard !todo.isDeleted, !todo.isCompleted, let base = todo.reminderDate else { return [] }
        let cal = Calendar.current
        let horizon = cal.date(byAdding: .day, value: max(1, horizonDays), to: now) ?? now
        var first: Date

        if base > now {
            // 远期待办先只排第一次；等进入 7 天窗口后，每次打开再补后续 3 小时复推。
            if base > horizon {
                return [allowedFirst(base, calendar: cal)]
            }
            first = base
        } else {
            // 已到点：从“原提醒时间 + N×3小时”里找下一个未来点，保持 3 小时节奏。
            let delta = now.timeIntervalSince(base)
            let steps = ceil(max(0, delta) / repeatInterval)
            first = base.addingTimeInterval(steps * repeatInterval)
            while first <= now {
                first = first.addingTimeInterval(repeatInterval)
            }
        }

        var result: [Date] = []
        var cursor = first
        var guardCount = 0
        while cursor <= horizon, guardCount < 2000 {
            let hour = cal.component(.hour, from: cursor)
            if !(hour >= quietStartHour && hour < quietEndHour) {
                result.append(cursor)
            }
            cursor = cursor.addingTimeInterval(repeatInterval)
            guardCount += 1
        }
        return result
    }

    private static func allowedFirst(_ date: Date, calendar: Calendar) -> Date {
        let hour = calendar.component(.hour, from: date)
        guard hour >= quietStartHour && hour < quietEndHour else { return date }
        return calendar.date(bySettingHour: quietEndHour, minute: 0, second: 0, of: date) ?? date
    }
}

// MARK: - 经营提醒远程同步（数据不上云，只上报提醒清单）

@MainActor
final class BusinessReminderSync {
    static let shared = BusinessReminderSync()
    private var syncTask: Task<Void, Never>?
    private var lastFingerprint: String?
    private(set) var remoteReady = false

    private init() {}

    func refresh(modelContext: ModelContext) {
        let properties = (try? modelContext.fetch(FetchDescriptor<Property>(predicate: #Predicate { !$0.isDeleted }))) ?? []
        let payouts = (try? modelContext.fetch(FetchDescriptor<PayoutRecord>(predicate: #Predicate { !$0.isDeleted }))) ?? []
        sync(properties: properties, payouts: payouts, modelContext: modelContext, force: true)
    }

    func sync(properties: [Property], payouts: [PayoutRecord],
              modelContext: ModelContext? = nil, force: Bool = false) {
        let hub = NotifyHub.shared
        // b65：BARK 与企业微信都是主通道，任一可用即可；不再要求必须有 Bark 设备。
        let barkReady = hub.hasEnabledBarkDevice && hub.businessModuleEnabled
        let wecomReady = hub.wecomReady && hub.wecomModuleEnabled("business")
        let available = hub.isBound && (barkReady || wecomReady)
        guard available else {
            let wasReady = remoteReady
            remoteReady = false
            lastFingerprint = nil
            if wasReady, let modelContext {
                LocalNotificationManager.shared.rebuildAll(
                    modelContext: modelContext, syncTodoRemote: false,
                    syncBusinessRemote: false)
            }
            return
        }

        let items = BusinessReminderPlanner.reminders(
            properties: properties, payouts: payouts,
            now: Date(), horizonDays: 35, maxCount: 5000)
        let payload: [[String: Any]] = items.map { item in
            ["id": item.id, "dueAt": item.fireDate.timeIntervalSince1970,
             "title": item.title, "body": item.body]
        }
        let fingerprint = items.map {
            "\($0.id):\(Int($0.fireDate.timeIntervalSince1970))"
        }.joined(separator: "|")
        if !force && fingerprint == lastFingerprint { return }

        syncTask?.cancel()
        syncTask = Task { [weak self] in
            // 合并短时间连续保存，避免每改一笔租金就打一次服务器
            try? await Task.sleep(nanoseconds: 800_000_000)
            guard !Task.isCancelled, let self else { return }
            let error = await hub.replaceBusinessReminders(payload)
            guard !Task.isCancelled else { return }
            let wasReady = self.remoteReady
            self.remoteReady = (error == nil)
            self.lastFingerprint = error == nil ? fingerprint : nil
            if wasReady != self.remoteReady, let modelContext {
                LocalNotificationManager.shared.rebuildAll(
                    modelContext: modelContext, syncTodoRemote: false,
                    syncBusinessRemote: false)
            }
        }
    }
}

// MARK: - 待办远程提醒同步（Bark 远程优先 / 本机本地兜底）

@MainActor
final class TodoReminderSync {
    static let shared = TodoReminderSync()
    private static let remoteReadyKey = "todoRemoteReady"
    private var syncTask: Task<Void, Never>?
    private var lastFingerprint: String?
    /// 最近一次上报是否成功；只有成功且通道/模块开关打开时才让本机放弃全部待办本地通知。
    /// 持久化到 UserDefaults：App 冷启动时先按上次结果判断，避免旧账本里的待办补发先弹一遍。
    private(set) var remoteReady: Bool

    private init() {
        remoteReady = UserDefaults.standard.bool(forKey: Self.remoteReadyKey)
    }

    private func setRemoteReady(_ ready: Bool) {
        remoteReady = ready
        UserDefaults.standard.set(ready, forKey: Self.remoteReadyKey)
    }

    /// 设置页切换总开关/待办开关、绑定/解绑后调用：强制重算一次本地与远程归属。
    func refresh(modelContext: ModelContext) {
        let todos = (try? modelContext.fetch(FetchDescriptor<TodoItem>(predicate: #Predicate { !$0.isDeleted }))) ?? []
        sync(todos: todos, modelContext: modelContext, force: true)
    }

    func sync(todos: [TodoItem], modelContext: ModelContext? = nil, force: Bool = false) {
        let hub = NotifyHub.shared
        // b65：BARK 与企业微信都是主通道，任一可用即可；
        // BARK 不再是一票否决项，避免只开企微、没有 Bark 设备时待办完全不上报。
        let barkReady = hub.hasEnabledBarkDevice && hub.todoModuleEnabled
        let wecomReady = hub.wecomReady && hub.wecomModuleEnabled("todo")
        let available = hub.isBound && (barkReady || wecomReady)
        guard available else {
            let wasReady = remoteReady
            setRemoteReady(false)
            lastFingerprint = nil
            if wasReady, let modelContext {
                LocalNotificationManager.shared.rebuildAll(modelContext: modelContext, syncTodoRemote: false)
            }
            return
        }

        // 待办远端与本地共用一套 3 小时/夜间免打扰计划：
        // 首次按设置时间，之后每 3 小时复推，2:00-7:59 不推；只展开未来 7 天，App 每天打开会续。
        let occurrences = TodoReminderPlanner.occurrences(
            todos: todos, now: Date(), maxCount: 5000)
        let payload: [[String: Any]] = occurrences.map { occurrence in
            [
                "id": "todo-\(occurrence.todo.id.uuidString)-\(Int(occurrence.fireDate.timeIntervalSince1970))",
                "dueAt": occurrence.fireDate.timeIntervalSince1970,
                "title": "待办提醒",
                "body": occurrence.todo.content
            ]
        }
        let fingerprint = payload.map { item -> String in
            let id = item["id"] as? String ?? ""
            let due = item["dueAt"] as? Double ?? 0
            return "\(id):\(due)"
        }.joined(separator: "|")
        if !force && fingerprint == lastFingerprint { return }

        syncTask?.cancel()
        syncTask = Task { [weak self] in
            // 合并短时间内的连续增删改，避免每次保存都打服务器
            try? await Task.sleep(nanoseconds: 700_000_000)
            guard !Task.isCancelled, let self else { return }
            let error = await NotifyHub.shared.replaceTodoReminders(payload)
            guard !Task.isCancelled else { return }
            let wasReady = self.remoteReady
            self.setRemoteReady(error == nil)
            if error == nil {
                self.lastFingerprint = fingerprint
            } else {
                self.lastFingerprint = nil
            }
            if wasReady != self.remoteReady, let modelContext {
                LocalNotificationManager.shared.rebuildAll(modelContext: modelContext, syncTodoRemote: false)
            }
        }
    }
}
