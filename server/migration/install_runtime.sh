#!/usr/bin/env bash
# 公寓管家 · 新服务器安装（白名单迁移目录）
#
# 在目标服务器执行：
#   sudo bash install_runtime.sh /home/ubuntu/gygj-migration-20261201 http://NEW_HOST:8082
#
# 前置：
#   1. 已用 export_runtime.sh 在旧机导出；
#   2. 已 rsync 到本机同路径；
#   3. 本机是 Ubuntu/Debian，已有 python3、systemd；
#   4. 如果要保留 Bark / 企微推送 / 80 端口分享入口，先按 README 把旁路服务迁好。
set -euo pipefail

PKG="${1:-}"
NEW_ORIGIN="${2:-}"
RUN_USER="${RUN_USER:-ubuntu}"
SRC_DIR="/opt/meter-watch"
STAMP="$(date +%Y%m%d-%H%M%S)"

log() { printf '[install] %s\n' "$*"; }
die() { printf '[install] 错误：%s\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "请用 sudo 执行"
[[ -n "$PKG" ]] || die "用法：sudo bash install_runtime.sh <迁移目录> <新公网地址，如 http://1.2.3.4:8082>"
[[ -d "$PKG" ]] || die "迁移目录不存在：$PKG"
[[ -f "$PKG/manifest.json" ]] || die "迁移目录缺少 manifest.json"
[[ -f "$PKG/data/house_v2.db" ]] || die "迁移目录缺少 house_v2.db"
[[ -f "$PKG/data/share_secret" ]] || die "迁移目录缺少 share_secret"

NEW_ORIGIN="${NEW_ORIGIN%/}"
if [[ -z "$NEW_ORIGIN" ]]; then
  die "必须传新公网地址，例如 http://1.2.3.4:8082；否则新生成的分享链接仍会写旧地址"
fi
if [[ ! "$NEW_ORIGIN" =~ ^https?:// ]]; then
  die "新公网地址必须以 http:// 或 https:// 开头：$NEW_ORIGIN"
fi

command -v python3 >/dev/null || die "缺少 python3"
command -v systemctl >/dev/null || die "缺少 systemd"
command -v curl >/dev/null || die "缺少 curl"

id "$RUN_USER" >/dev/null 2>&1 || die "系统用户不存在：$RUN_USER；请先创建或传 RUN_USER=..."
RUN_GROUP="$(id -gn "$RUN_USER")"

log "检查迁移包完整性（manifest 中的关键文件 SHA256）"
python3 - "$PKG" <<'PY'
import hashlib
import json
import pathlib
import sys

pkg = pathlib.Path(sys.argv[1])
manifest = json.loads((pkg / "manifest.json").read_text("utf-8"))
for rel, meta in manifest.get("files", {}).items():
    p = pkg / rel
    if not p.is_file():
        raise SystemExit(f"缺少文件：{rel}")
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    if h.hexdigest() != meta.get("sha256"):
        raise SystemExit(f"SHA256 不一致：{rel}")
print(f"[install] 关键文件校验通过：{len(manifest.get('files', {}))} 个")
PY

log "停止旧服务（如果本机已有）"
systemctl stop meter-watch.service 2>/dev/null || true

if [[ -d "$SRC_DIR" ]] && [[ -n "$(ls -A "$SRC_DIR" 2>/dev/null || true)" ]]; then
  BACKUP="/opt/meter-watch.pre-migration-$STAMP"
  log "本机已有 $SRC_DIR，整体移到 $BACKUP"
  mv "$SRC_DIR" "$BACKUP"
fi
install -d -o "$RUN_USER" -g "$RUN_GROUP" -m 755 "$SRC_DIR"

log "复制代码、配置、数据库和媒体"
cp -a "$PKG/code/." "$SRC_DIR/"
cp -a "$PKG/data/." "$SRC_DIR/"
if [[ -d "$PKG/media/media_v2" ]]; then
  cp -a "$PKG/media/media_v2" "$SRC_DIR/media_v2"
else
  die "迁移目录缺少 media/media_v2"
fi
if [[ -d "$PKG/backups/backups_v2" ]]; then
  cp -a "$PKG/backups/backups_v2" "$SRC_DIR/backups_v2"
fi

log "写入新公网地址到 .env（保留其他键）"
touch "$SRC_DIR/.env"
if grep -q '^HOUSE_PUBLIC_ORIGIN=' "$SRC_DIR/.env"; then
  sed -i "s|^HOUSE_PUBLIC_ORIGIN=.*|HOUSE_PUBLIC_ORIGIN=$NEW_ORIGIN|" "$SRC_DIR/.env"
else
  printf '\nHOUSE_PUBLIC_ORIGIN=%s\n' "$NEW_ORIGIN" >> "$SRC_DIR/.env"
fi

log "安装 systemd unit"
install -m 644 "$PKG/systemd/meter-watch.service" /etc/systemd/system/meter-watch.service
# 如果旧 unit 里的 User= 不是当前运行用户，按参数改；默认 unit 就是 ubuntu。
if ! grep -q "^User=$RUN_USER$" /etc/systemd/system/meter-watch.service; then
  sed -i "s|^User=.*|User=$RUN_USER|" /etc/systemd/system/meter-watch.service
fi
systemctl daemon-reload
systemctl enable meter-watch.service >/dev/null

log "收紧权限"
find "$SRC_DIR" -type d -exec chmod 755 {} +
find "$SRC_DIR" -type f -exec chmod 644 {} +
chmod 600 "$SRC_DIR"/.env "$SRC_DIR"/service.json "$SRC_DIR"/tenants.json \
  "$SRC_DIR"/state.json "$SRC_DIR"/notify.json "$SRC_DIR"/admin.json \
  "$SRC_DIR"/share_secret "$SRC_DIR"/house_v2.db
chown -R "$RUN_USER:$RUN_GROUP" "$SRC_DIR"

if [[ "${NO_START:-0}" == "1" ]]; then
  log "NO_START=1：已复制数据/媒体并安装 unit；不启动服务、不跑 HTTP 验收"
  log "完成（仅暂存）：$SRC_DIR"
  exit 0
fi

log "启动 meter-watch.service"
systemctl restart meter-watch.service

log "等待健康检查"
HEALTH=""
for _ in $(seq 1 40); do
  if HEALTH="$(curl -fsS --noproxy '*' --max-time 2 http://127.0.0.1:8082/api/house/health 2>/dev/null)"; then
    break
  fi
  sleep 1
done
if [[ -z "$HEALTH" ]]; then
  journalctl -u meter-watch.service -n 80 --no-pager || true
  die "meter-watch 启动后 40 秒内健康检查未通过"
fi
printf '[install] /api/house/health: %s\n' "$HEALTH"

log "检查旁路端口（只告警，不阻断）"
if [[ -f "$SRC_DIR/service.json" ]] && grep -q '127.0.0.1:8081' "$SRC_DIR/service.json"; then
  if ! ss -ltn 2>/dev/null | grep -q ':8081 '; then
    log "警告：service.json 仍指向 127.0.0.1:8081，但本机 8081 没有 Bark。BARK 推送会失败，需迁 Bark 或改地址。"
  fi
fi
if [[ -f "$SRC_DIR/notify.json" ]] && grep -q '127.0.0.1:8090' "$SRC_DIR/notify.json"; then
  if ! ss -ltn 2>/dev/null | grep -q ':8090 '; then
    log "警告：notify.json 仍指向 127.0.0.1:8090，但本机 8090 没有企微中继。企微推送会失败。"
  fi
fi
if ! ss -ltn 2>/dev/null | grep -q ':80 '; then
  log "警告：本机 80 端口没有 nginx，旧分享短链/微信 H5 入口会不可用；如仍需要旧链接，请迁 nginx 配置。"
fi

if [[ -f "$PKG/verify_migration.py" ]]; then
  log "执行逐项验收"
  python3 "$PKG/verify_migration.py" \
    --db "$SRC_DIR/house_v2.db" \
    --media "$SRC_DIR/media_v2" \
    --manifest "$PKG/manifest.json" \
    --base-url "http://127.0.0.1:8082" \
    --public-origin "$NEW_ORIGIN"
fi

log "完成。新地址：$NEW_ORIGIN"
log "下一步：旧机停服前确认新机 /api/public/app-update 与分享链接；切换 App 地址后观察 10 分钟。"
