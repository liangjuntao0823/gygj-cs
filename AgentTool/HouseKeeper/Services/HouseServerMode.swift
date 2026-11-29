//
//  HouseServerMode.swift
//  公寓管家 · 房源服务器模式
//
//  房源读写统一走 8082 house-keeper 权威接口；未绑定账号令牌时只写本机并挂待补传，
//  绑定后在任务中心手动补传。旧对象存储直连链路已下线，不再提供本地/旧桶回退开关。
//

import Foundation

// 仅读令牌状态，无 UI 状态隔离需求；nonisolated 以便账本存储等非 MainActor 路径同步读取
enum HouseServerMode {
    /// 用户是否显式填写并保存过服务器地址。
    /// 不能用 MeterSettings.cloudEndpoint（空值会回退 defaultEndpoint），否则新装 App
    /// 地址栏是空的，却仍会被当成“已配置”。
    static var hasConfiguredEndpoint: Bool {
        SharedBridge.defaults.bool(forKey: MeterCloudConfig.endpointConfiguredKey)
    }

    /// 是否已具备走服务器的条件：地址已配置 + 已接入账号令牌。
    /// 两个条件缺一不可：新装 App 可能因 Keychain 跨卸载保留旧令牌，地址却为空；
    /// 此时必须按未接入处理，避免显示“已接入服务器/已绑定令牌”并发出 401 请求。
    static var ready: Bool {
        hasConfiguredEndpoint && MeterCloudSync.hasPersistedToken()
    }

    /// 未接入时给用户的引导文案
    static var notReadyReason: String {
        if !hasConfiguredEndpoint { return "请先配置服务器" }
        return "尚未绑定账号令牌"
    }
}
