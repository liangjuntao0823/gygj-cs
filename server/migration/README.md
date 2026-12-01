# 公寓管家 · 服务器迁移执行手册

> 目标：把旧服务器 `114.132.93.85` 上的生产服务迁到新服务器。只带运行必需的代码、数据、媒体和当前备份；旧 IPA、旧代码快照、测试文件、缓存、空库、部署暂存全部不带。迁完后 App 只改服务器地址，房源、账本、媒体、账号令牌、推送关系不重新录入。

## 1. 迁移边界

### 1.1 必带

| 类别 | 内容 | 说明 |
|---|---|---|
| 代码 | `/opt/meter-watch/*.py` 白名单 + `admin_static/` | 只带当前运行代码，不带 `*.bak-*`、`*.pre-*`、`__pycache__` |
| 配置 | `.env`、`service.json`、`tenants.json`、`state.json`、`notify.json`、`admin.json` | 均 600 |
| 数据库 | `house_v2.db` 一致性快照 | 235 套、1 座 183、2 座 52；停服冷备最稳 |
| 密钥 | `share_secret` | **绝对不能丢**；丢了历史分享链接全部失效 |
| 媒体 | `media_v2/` | 约 3.0GB、235 个房号目录、1470 个文件；`houses/` 是真实房源图/视频，`profile/` 名片码，`share/` 分享产物，`releases/` 只留最新 IPA |
| 备份 | `backups_v2/` | 当前每日 DB 备份和 owners 快照，约 5.7MB |
| 服务 | `meter-watch.service` | 8082 一体化 API：house-keeper / notify-hub / admin-console |

### 1.2 不带

| 内容 | 体积/说明 |
|---|---|
| `/opt/meter-watch/backups/` | 约 118MB；b54–b64 旧 IPA 107MB、旧 DB 快照、b60–b65 代码快照 |
| `__pycache__/`、`.pytest_cache/` | 字节码/测试缓存 |
| 根目录 27 个 `*.bak-*` / `*.pre-*` | 约 1.9MB 旧补丁备份 |
| `.deploy-staging/` | 旧部署暂存 |
| `house.db` | 0 字节旧占位库 |
| `media/` | 空旧媒体目录 |
| 根目录 `index.html` | 旧页面，nginx 根路径本来就 404 |
| 目录内 `meter-watch.service` 副本 | 以 `/etc/systemd/system/` 的为准 |
| `service.example.json` | 非运行必需，脚本可选带 |
| `/opt/meter-watch-backups/pre-b45-*` | 旧备份 |
| `/opt/wecom-push/__pycache__`、`app.py.bak-*`、`backups/`、`patch_nginx.py` | 企微中继旧文件 |
| `/tmp` 旧部署/测试目录 | 约 2.5MB |
| `/home/ubuntu/meter-watch-service-backup-20261124-174754.json` | 旧明文备份 |
| `/tmp/jm/`、`/opt/jianli-majiang` | **另一个麻将项目，严禁碰** |

## 2. 迁移前必须确认

1. **新服务器地址和 SSH**：`NEW_HOST`、SSH 用户、密钥/密码、安全组放行 22/80/8081/8082/8090。
2. **整机替换还是只迁 API**：
   - 整机替换：Bark 8081、企微中继 8090、nginx 80 一起迁。
   - 只迁 8082：旧机必须保留，且 `service.json` 的 `bark_base`、企微 relay 地址要改成旧机可达地址；旧分享短链也要旧机继续扛。
3. **旧机是否保留做历史分享链接跳转**：如果旧链接还要能打开，旧机保留最小 80/8082 反代或 301；否则迁移时批量重写 `share_records.url`。
4. **在线更新包**：当前 `/api/public/app-update` 返回 b67，不是 b68。迁移默认只带 `media_v2/releases` 里最新那个 IPA；要不要顺手挂 b68 单独决定。
5. **停机窗口**：3GB 媒体首轮预拷贝可在不停机时做；最后停服只做 DB 冷快照和增量媒体，通常几分钟。

## 3. 两段式迁移（推荐，停机最短）

### 3.1 第一段：热预拷贝

旧机执行（不停服）：

```bash
# 先把脚本传上去
scp server/migration/export_runtime.sh ubuntu@114.132.93.85:/tmp/

# 热导出到固定目录；这轮不算媒体 SHA，节省时间
ssh ubuntu@114.132.93.85
HASH_MEDIA=0 bash /tmp/export_runtime.sh /home/ubuntu/gygj-migration
```

把预拷贝目录同步到新机：

```bash
rsync -a --info=progress2 /home/ubuntu/gygj-migration/ \
  ubuntu@NEW_HOST:/home/ubuntu/gygj-migration/
```

### 3.2 第二段：停服冷备 + 增量

旧机执行（会停 `meter-watch`，导出完保持停止）：

```bash
bash /tmp/export_runtime.sh /home/ubuntu/gygj-migration --stop-service --keep-stopped
```

再同步一次（只传差异）：

```bash
rsync -a --info=progress2 --delete /home/ubuntu/gygj-migration/ \
  ubuntu@NEW_HOST:/home/ubuntu/gygj-migration/
```

### 3.3 新机安装

```bash
scp server/migration/install_runtime.sh server/migration/verify_migration.py \
  ubuntu@NEW_HOST:/home/ubuntu/gygj-migration/

ssh ubuntu@NEW_HOST
sudo bash /home/ubuntu/gygj-migration/install_runtime.sh \
  /home/ubuntu/gygj-migration \
  http://NEW_HOST:8082
```

安装脚本会：

- 校验 `manifest.json` 里关键文件 SHA256；
- 把旧 `/opt/meter-watch` 整体移到 `/opt/meter-watch.pre-migration-<时间>`；
- 复制代码/配置/DB/媒体/备份；
- 把 `.env` 的 `HOUSE_PUBLIC_ORIGIN` 改成新地址；
- 安装并启动 `meter-watch.service`；
- 跑 `/api/house/health`、`/api/meter/health`、`/api/public/app-update` 和逐文件验收；
- 检查 8081/8090/80 旁路端口，只告警不阻断。

## 4. 旁路服务

只迁 `/opt/meter-watch` 时，以下会断：

| 服务 | 端口 | 数据/配置 | 影响 |
|---|---|---|---|
| `bark-server.service` | 8081 | `/opt/bark-server/data/bark.db`（600） | 所有 Bark 推送 |
| `wecom-push.service` | 8090 | `/opt/wecom-push/app.py`、`state.json`/`wecom.env`（600） | 企业微信推送 |
| `nginx.service` | 80 | `/etc/nginx/sites-enabled/*`、证书 | 微信分享短链 `/s/`、公开 H5 `/api/public/h5` |

### 4.1 迁 Bark

```bash
systemctl cat bark-server.service
ls -la /opt/bark-server /opt/bark-server/data
# 如果 Bark 是 Docker：
docker ps --format '{{.Names}}\t{{.Image}}\t{{.Ports}}'
```

整目录带 `bark.db` 和 service unit；不要带日志/旧二进制备份。新机启动后：

```bash
systemctl status bark-server --no-pager
curl -fsS --noproxy '*' http://127.0.0.1:8081/health || true
```

### 4.2 迁企微中继

只带：

```text
/opt/wecom-push/app.py
/opt/wecom-push/wecom.env
/opt/wecom-push/state.json
/etc/systemd/system/wecom-push.service
```

不带 `__pycache__`、`app.py.bak-*`、`backups/`、`patch_nginx.py`、目录内旧 unit 副本。

### 4.3 迁 nginx

```bash
nginx -T > /tmp/nginx-full.conf
ls -la /etc/nginx/sites-enabled /etc/nginx/conf.d
```

把站点配置和证书带到新机；先 `nginx -t` 再 reload。重点确认：

- `http://NEW_HOST/api/public/h5` 返回 200；
- `http://NEW_HOST/s/<token>` 能打开旧分享；
- 80 端口不会和默认站点冲突。

### 4.4 如果不迁旁路

至少要改：

- `/opt/meter-watch/service.json` 的 `bark_base`：`http://127.0.0.1:8081` → 旧机可达地址；
- 企微 relay 地址（`notify.json` 或 `wecom.env` 里的 `WECOM_RELAY_URL`）→ 旧机可达地址；
- 旧机保留 80 端口分享入口，直到旧分享全部过期。

## 5. 历史分享链接

先看有多少条还指向旧地址：

```bash
sqlite3 /opt/meter-watch/house_v2.db \
  "SELECT COUNT(*) FROM share_records WHERE url LIKE '%114.132.93.85%';"
sqlite3 /opt/meter-watch/house_v2.db \
  "SELECT url FROM share_records WHERE url LIKE '%114.132.93.85%' LIMIT 5;"
```

两个方案：

- **保留旧机反代/301**（推荐，最稳）：旧机 80/8082 保留最小服务，把 `/s/`、`/api/public/h5` 转到新机；旧分享继续可用，App 也可以继续用旧地址过渡。
- **批量重写**：确认 `share_records.url` 只是 Host 变化、签名不绑 Host 后，优先用脚本预览再执行：

```bash
python3 server/migration/rewrite_share_origin.py \
  --db /opt/meter-watch/house_v2.db \
  --old http://114.132.93.85 \
  --new http://NEW_HOST
# 确认条数和样例后
python3 server/migration/rewrite_share_origin.py \
  --db /opt/meter-watch/house_v2.db \
  --old http://114.132.93.85 \
  --new http://NEW_HOST --apply
```

脚本默认只预览，`--apply` 前会自动做一份 `house_v2.db.pre-origin-<时间>` 快照。重写后用旧 token 实测 3 条。

## 6. App 端切换

### 6.1 最无感：旧公网 IP 绑到新机

如果云厂商支持弹性公网 IP 解绑/绑定，直接把 `114.132.93.85` 绑到新机，App 完全不用改地址。这是首选。

### 6.2 换 IP：b69 的“保存新地址（保留授权）”

本仓库已加设置页入口：

- 已连接状态下地址栏可编辑；
- 出现「保存新地址（保留授权）」；
- 先验证新地址 `/api/house/health` 和 `/api/house/stats`；
- 验证通过才保留，失败自动恢复原地址；
- 授权令牌、App Group 镜像、BARK 专用地址同步处理，不重新 enroll、不生成新租户。

当前改动已编译 b69：`公寓管家1.0-b69.ipa`，10,906,807B，SHA256 `cfd10d72fce107ff83088dac6820d73f10f7bd40aba0b8234b7205de7c010015`。若暂时不装 b69，b68 只能「断开连接并清除令牌」后重填地址和授权码，会重新 enroll，不满足“只换地址”。

## 7. 割接顺序

1. 旧机热预拷贝 + 首次 rsync（不停机）。
2. 新机先不启动 8082，确认磁盘/权限/媒体数量。
3. 通知使用窗口；旧机 `systemctl stop meter-watch`。
4. 旧机冷快照 + 增量 rsync。
5. 新机 `install_runtime.sh` 启动，跑 `verify_migration.py`。
6. 新机本机 curl 三个健康接口；再从外网 curl 8082。
7. 绑旧 IP 或发 b69 改地址；先切一台测试机，观察房源列表、账本、图片、分享、Bark。
8. 观察 10–30 分钟；旧机保持停止但不要删，留回滚。
9. 确认无误后再处理旧机 80 端口/历史分享跳转。

## 8. 回滚

- 新机失败：旧机 `systemctl start meter-watch`，App 地址改回旧地址；新机保留现场。
- 新机数据不对：不要在新机写业务；旧机 DB 未被修改，直接回旧机。
- 旧机已停但未删：`/opt/meter-watch` 原样保留，`systemctl start` 即可。
- 迁移过程中不要执行 `backups/` 清理、不要删旧 IPA，直到验收完成。

## 9. 验收口径

`verify_migration.py` 必过项：

- SQLite `integrity_check=ok`；
- `houses=235`、`tower1=183`、`tower2=52`；
- `media_refs` 全部能找到文件，无零字节；
- `media_hashes` 大小/SHA256 一致；
- 媒体文件数/总字节与 `manifest.json` 一致；
- `share_secret` 存在且 600；
- 5 个 JSON 配置可解析；
- `HOUSE_PUBLIC_ORIGIN` 等于新地址；
- `releases/` 只有 1 个 IPA；
- `/api/house/health` 的 total/tower1/tower2 与 DB 一致；
- `/api/meter/health` 正常；
- `/api/public/app-update` 正常。

## 10. 当前待确认

- 新服务器 `NEW_HOST` / SSH 账号密钥；
- 是否整机替换（Bark/企微/nginx 是否随迁）；
- 旧公网 IP 能否直接绑新机；
- 旧分享链接是否继续可用；
- 迁移窗口和可接受停机时长；
- 迁移时在线更新继续带 b67，还是挂 b68。
