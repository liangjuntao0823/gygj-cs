# 公寓管家 · 整机迁移执行手册

> 目标：把旧腾讯云 CVM `114.132.93.85` 上的整套生产服务迁到新腾讯云轻量应用服务器 `114.132.200.210`。**整机替换**：公寓管家 8082、Bark 8081、企微中继 8090、Nginx 80、麻将 8878 全部随迁。用户端只换服务器地址，房源、账本、媒体、账号令牌、推送关系不重录；停机可接受。

## 1. 迁移边界

### 1.1 必带

| 类别 | 内容 | 说明 |
|---|---|---|
| 公寓管家代码 | `/opt/meter-watch/*.py` 白名单 + `admin_static/` | 只带当前运行代码，不带 `*.bak-*`、`*.pre-*`、`__pycache__` |
| 公寓管家配置 | `.env`、`service.json`、`tenants.json`、`state.json`、`notify.json`、`admin.json` | 均 600 |
| 数据库 | `house_v2.db` 一致性快照 | 235 套、1 座 183、2 座 52；停服冷备最稳 |
| 分享密钥 | `share_secret` | **绝对不能丢**；丢了历史分享链接全部失效 |
| 媒体 | `media_v2/` | 约 3.0GB、235 个房号目录、1474 个文件；`houses/` 真实房源图/视频，`profile/` 名片码，`share/` 分享产物，`releases/` 只留最新 IPA |
| 当前备份 | `backups_v2/` | 每日 DB 备份和 owners 快照，约 5.6MB |
| Bark | `/opt/bark-server/bark-server` + `data/bark.db` | 8081；`bark.db` 32KB，600 |
| 企微中继 | `/opt/wecom-push/app.py`、`wecom.env`、`state.json` | 8090；`wecom.env`/`state.json` 600 |
| Nginx | `/etc/nginx/sites-available/meter-public` | 80；`/api/public/`、`/s/`、`/admin/` → 8082，`/wecom/` → 8090 |
| 麻将 | `/opt/jianli-majiang/` 运行文件 | 8878；`server.js`、`index.html`、`js/`、`assets/`、`ledger/`、`admin.password`、`deploy.token`；无 npm 外部依赖 |
| systemd | `meter-watch`、`bark-server`、`wecom-push`、`jianli-majiang` | 四个 unit |

### 1.2 不带

| 内容 | 说明 |
|---|---|
| `/opt/meter-watch/backups/` | 约 130MB；b54–b64 旧 IPA、旧 DB 快照、旧代码快照 |
| `__pycache__/`、`.pytest_cache/`、`.deploy-staging/` | 字节码/测试/部署缓存 |
| 根目录 `*.bak-*` / `*.pre-*` | 旧补丁备份 |
| `house.db`、`media/`、根目录旧 `index.html` | 空库/空目录/旧页面 |
| `/opt/wecom-push` 的 `__pycache__`、`app.py.bak-*`、`backups/`、`patch_nginx.py` | 旧文件 |
| `/tmp/jm/` | 1.6MB 旧麻将副本，不是 systemd 服务目录 |
| 麻将 `.prev.*`、`*.bak`、`index-v1.2.8-40ms.html`、`server.js.v133.bak` | 旧版本副本；`export_extras.sh` 已排除 |
| `/opt/certbot`、`/etc/letsencrypt` | 旧证书绑定 `114.132.93.85`，换 IP 不可用；`certbot-renew.service` 本来就是 failed |
| `/opt/meter-watch-backups/`、`/home/ubuntu` 旧 SSH/历史/明文备份 | 非运行必需 |

## 2. 两台机器

| | 旧机 | 新机 |
|---|---|---|
| 产品 | CVM `ins-kmxup4lo` | Lighthouse `lhins-ootimva9` |
| 公网 | `114.132.93.85` | `114.132.200.210` |
| 内网 | `172.16.0.6` | `10.1.0.2` |
| 系统 | Ubuntu 24.04 | Ubuntu 24.04.4 LTS |
| 规格 | 2 核 2G，3Mbps | 2 核 2G，50GB SSD，4Mbps / 300GB 月 |
| 到期 | 2026-12-22 | 2028-02-29 |

**公网 IP 已实测**：旧 IP 是普通公网 IP，不是弹性公网 IP；新 Lighthouse「更换公网 IP」只能随机换，不能指定旧 IP，且每实例生命周期只能换 1 次、换后不可找回。**不能把 `114.132.93.85` 直接绑到新机**。App 必须走 b69 的「保存新地址（保留授权）」。

## 3. 两段式迁移

### 3.1 第一段：热预拷贝（不停服）

```bash
# 旧机
bash ~/gygj-migration-scripts/export_runtime.sh /home/ubuntu/gygj-migration-20261201
sudo bash ~/gygj-migration-scripts/export_extras.sh /home/ubuntu/gygj-migration-20261201
```

`export_runtime.sh` 生成 `code/`、`data/`、`media/`、`backups/`、`systemd/meter-watch.service`、`manifest.json`、`media_sha256.txt`、`SHA256SUMS`。
`export_extras.sh` 追加 `apps/jianli-majiang/`、`apps/bark-server/`、`apps/wecom-push/`、`systemd/` 四个 unit、`nginx/meter-public`、`extras.json`。

传到新机：

```bash
rsync -a --partial --info=progress2 -e 'ssh -i ~/.ssh/gongyu_migrate' \
  /home/ubuntu/gygj-migration-20261201/ \
  ubuntu@114.132.200.210:/home/ubuntu/gygj-migration-20261201/
```

3.1GB、旧机 3Mbps 出口，约 2.5 小时；断点续传重跑同一条命令即可。

### 3.2 第二段：停服冷备 + 增量

旧机执行（会停 meter-watch、Bark、企微、麻将、Nginx，导出后保持停止）：

```bash
sudo systemctl stop nginx bark-server wecom-push jianli-majiang meter-watch
bash ~/gygj-migration-scripts/export_runtime.sh /home/ubuntu/gygj-migration-final --stop-service --keep-stopped
sudo bash ~/gygj-migration-scripts/export_extras.sh /home/ubuntu/gygj-migration-final
```

再增量同步：

```bash
rsync -a --info=progress2 /home/ubuntu/gygj-migration-final/ \
  ubuntu@114.132.200.210:/home/ubuntu/gygj-migration-final/
```

### 3.3 新机安装

```bash
# 把安装/验收脚本放进迁移包根目录（install_runtime 会找 verify_migration.py）
scp ~/gygj-migration-scripts/install_runtime.sh \
    ~/gygj-migration-scripts/verify_migration.py \
    ~/gygj-migration-scripts/install_extras.sh \
    ~/gygj-migration-scripts/verify_extras.py \
    ubuntu@114.132.200.210:/home/ubuntu/gygj-migration-20261201/

# 新机
sudo bash /home/ubuntu/gygj-migration-20261201/install_runtime.sh \
  /home/ubuntu/gygj-migration-20261201 http://114.132.200.210:8082

sudo bash /home/ubuntu/gygj-migration-20261201/install_extras.sh \
  /home/ubuntu/gygj-migration-20261201 \
  http://114.132.200.210:8082 http://114.132.200.210

python3 /home/ubuntu/gygj-migration-20261201/verify_extras.py \
  --pkg /home/ubuntu/gygj-migration-20261201 \
  --app-origin http://114.132.200.210:8082 \
  --web-base http://114.132.200.210
```

安装顺序：`bark-server` → `wecom-push` → `jianli-majiang` → `nginx` → `meter-watch`。`install_runtime.sh` 会先校验 `manifest.json`， `install_extras.sh` 会校验 `extras.json` 的关键文件 SHA256。

## 4. 旁路服务

### 4.1 Bark

- 目录：`/opt/bark-server`；二进制 + `data/bark.db`，约 18MB。
- unit：`bark-server.service`，`User=ubuntu`，`--addr 0.0.0.0:8081 --data /opt/bark-server/data`。
- 健康：`curl http://127.0.0.1:8081/ping` → 200；`/health` 返回 400 是正常的。
- `service.json` 的 `bark_base` 是 `http://127.0.0.1:8081`，Bark 随迁后不用改。

### 4.2 企微中继

- 只带 `app.py`、`wecom.env`、`state.json`、`README.md`，不带 `__pycache__`/`backups/`/`patch_nginx.py`。
- unit 的 `WECOM_PUBLIC_URL` 必须改成 `http://114.132.200.210/wecom/`；安装脚本会自动改。
- 健康：`curl http://127.0.0.1:8090/health` → 200。

### 4.3 Nginx

- 站点 `meter-public` 是 `default_server`，`client_max_body_size 600m`。
- `/api/public/`、`/s/`、`/admin/` → `127.0.0.1:8082`；`/wecom/` → `127.0.0.1:8090`；`/` 返回 404。
- 安装时删掉 `/etc/nginx/sites-enabled/default`，避免 `default_server` 冲突。
- 健康：`curl http://127.0.0.1/api/public/app-update` → 200。

### 4.4 麻将

- 目录 `/opt/jianli-majiang`；unit `jianli-majiang.service`：`WorkingDirectory=/opt/jianli-majiang`、`ExecStart=/usr/bin/node server.js`、`Environment=PORT=8878`、`User=root`、`Restart=always`。
- Node ESM，`package.json` 无外部依赖，无 `node_modules`；新机 Node 18.19.1 与旧机一致。
- 只带运行文件和 `ledger/`，排除 `.prev`/`.bak`/旧版本 HTML；`admin.password`、`deploy.token` 保持 600。
- 健康：`curl http://127.0.0.1:8878/` → 302（跳首页）；`/index.html` → 200。
- 旧地址 `http://114.132.93.85:8878` 在旧机下线后失效；书签要改 `http://114.132.200.210:8878`。

## 5. 历史分享链接

旧库有 5 条 `share_records.url` 含旧 IP：3 条 `/s/` 签名短链 + 2 条 `/api/public/h5`。签名 token 只签 `sid/exp/n`，不绑 Host，换 Host 后签名仍有效。

两个方案：

- **旧机保留 80 反代/301**（过渡最稳）：旧链接继续打到新机，旧机下线前一直可用。
- **批量重写**：把库里的 Host 改成新地址，旧消息里的旧链接仍需旧机 80 反代兜底。

```bash
python3 rewrite_share_origin.py --db /opt/meter-watch/house_v2.db \
  --old http://114.132.93.85 --new http://114.132.200.210
# 确认 5 条预览后
python3 rewrite_share_origin.py --db /opt/meter-watch/house_v2.db \
  --old http://114.132.93.85 --new http://114.132.200.210 --apply
```

`--apply` 前自动生成 `house_v2.db.pre-origin-<时间>` 快照。重写后用旧 token 实测 3 条。

## 6. App 端切换

### 6.1 旧 IP 不能绑新机

已实测：旧 IP 是普通公网 IP，新 Lighthouse 只能随机换 IP，不能指定旧 IP。**不要把「换 IP」当主方案**。

### 6.2 b69「保存新地址（保留授权）」

设置页已支持：已连接状态下地址栏可编辑；保存时先请求新地址 `/api/house/health` 和 `/api/house/stats`；通过才保留，失败自动回滚；授权令牌、App Group 镜像、BARK 专用地址一起处理，不重新 enroll。

b69 IPA：`公寓管家1.0-b69.ipa`，10,906,807B，SHA256 `cfd10d72fce107ff83088dac6820d73f10f7bd40aba0b8234b7205de7c010015`。切换时填 `http://114.132.200.210:8082`。

### 6.3 在线更新

旧 `/api/public/app-update` 仍返回 b67。迁移完成后把 b69 放进新机 `media_v2/releases/`，确认 `latestBuild=69`、`downloadURL` 指向新地址，再通知用户更新。不要在新机还指向 b67 时让用户切地址。

## 7. 割接顺序

1. 旧机热预拷贝 + 首轮 rsync（不停机）。
2. 新机装依赖：`nginx nodejs sqlite3`；先不启动业务。
3. 首轮同步完成后，新机试装 `install_runtime.sh` + `install_extras.sh`，跑验收；此时旧机仍在服务。
4. 通知使用窗口；旧机停五个服务，做冷快照 + 增量。
5. 新机重装/重启，跑 `verify_migration.py` + `verify_extras.py`。
6. 本机 `curl` 五个入口：8082 house/meter、8081 ping、8090 health、8878、80 app-update。
7. 外网 `curl http://114.132.200.210:8082/api/house/health` 等；确认 Lighthouse 防火墙 8081/8082/8090/8878 已放通。
8. 发 b69，先切一台测试机，观察房源列表、账本、图片、分享、Bark、企微、麻将。
9. 观察 10–30 分钟；旧机保持停止但不要删，留回滚。
10. 旧机保留 80 反代/301 一段时间，处理历史分享链接；确认后再决定是否释放旧 CVM。

## 8. 回滚

- 新机失败：旧机 `systemctl start meter-watch bark-server wecom-push jianli-majiang nginx`，App 地址改回旧地址；新机保留现场。
- 新机数据不对：不要在新机写业务；旧机 DB 未被修改，直接回旧机。
- 旧机已停但未删：`/opt` 原样保留，`systemctl start` 即可。
- 迁移过程中不要执行 `backups/` 清理、不要删旧 IPA，直到验收完成。

## 9. 验收口径

`verify_migration.py` 必过：

- SQLite `integrity_check=ok`；
- `houses=235`、`tower1=183`、`tower2=52`；
- `media_refs` 全部能找到文件，无零字节；
- `media_hashes` 大小/SHA256 一致；
- 媒体文件数/总字节与 `manifest.json` 一致；
- `share_secret` 存在且 600；
- 配置 JSON 可解析；
- `HOUSE_PUBLIC_ORIGIN` 等于新地址；
- `releases/` 只有 1 个 IPA；
- `/api/house/health` 的 total/tower1/tower2 与 DB 一致；
- `/api/meter/health` 正常；
- `/api/public/app-update` 正常。

`verify_extras.py` 必过：

- `extras.json` 中麻将/Bark/企微关键文件 SHA256；
- 四个 unit + nginx active/enabled；
- 80/8081/8082/8090/8878 都在监听；
- Bark `/ping` 200、企微 `/health` 200、麻将 `/` 200/302；
- `WECOM_PUBLIC_URL` 指向新地址；
- 配置无 `114.132.93.85`；
- 房源计数 235/183/52。

## 10. 已知限制

- 新机 4Mbps / 300GB 月；3.1GB 首迁约 2.5 小时。日常图片/视频访问注意月流量。
- 新机 Lighthouse 防火墙已放通 `8081,8082,8090,8878`，80/22 原有；443 未放通，当前没有 HTTPS。
- 旧机 `certbot-renew` 是 failed，证书绑定旧 IP，不迁；如要 HTTPS 需单独给新 IP 申请证书。
- 麻将文件旧机有 UID 1234/root 混合；安装脚本统一改 `ubuntu:ubuntu`，服务仍以 root 运行。
- `/tmp/jm` 是旧副本，不迁；只迁 `/opt/jianli-majiang`。
- 旧机 22 外网仍拒绝；迁移通过反向隧道 `127.0.0.1:2222`。隧道断则 `ssh gongyu-old` 不可用，重跑旧机上的 `ssh -R 127.0.0.1:2222:127.0.0.1:22 -N ubuntu@114.132.200.210`。
