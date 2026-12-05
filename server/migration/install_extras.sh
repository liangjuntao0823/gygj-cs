#!/usr/bin/env bash
# 整机迁移扩展安装：Bark、企微中继、麻将服务、Nginx 站点、systemd 单元。
#
# 前置：
#   1. 已跑 install_runtime.sh 装好 /opt/meter-watch；
#   2. 迁移包已含 apps/、systemd/、nginx/、extras.json；
#   3. 本机 Ubuntu 24.04，已能 sudo。
#
# 用法：
#   sudo bash install_extras.sh /home/ubuntu/gygj-migration-20261201 \
#     http://114.132.200.210:8082 http://114.132.200.210
set -euo pipefail

PKG="${1:-}"
APP_ORIGIN="${2:-}"
WEB_BASE="${3:-}"
RUN_USER="${RUN_USER:-ubuntu}"
STAMP="$(date +%Y%m%d-%H%M%S)"

log() { printf '[install-extras] %s\n' "$*"; }
die() { printf '[install-extras] 错误：%s\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "请用 sudo 执行"
[[ -n "$PKG" ]] || die "用法：sudo bash install_extras.sh <迁移目录> <App地址> [Web地址]"
[[ -d "$PKG" ]] || die "迁移目录不存在：$PKG"
[[ -f "$PKG/extras.json" ]] || die "迁移目录缺少 extras.json"
[[ -f "$PKG/apps/jianli-majiang/server.js" ]] || die "迁移目录缺少麻将 server.js"
[[ -f "$PKG/apps/bark-server/bark-server" ]] || die "迁移目录缺少 Bark 二进制"
[[ -f "$PKG/apps/wecom-push/app.py" ]] || die "迁移目录缺少企微 app.py"

APP_ORIGIN="${APP_ORIGIN%/}"
[[ "$APP_ORIGIN" =~ ^https?:// ]] || die "App 地址必须以 http:// 或 https:// 开头：$APP_ORIGIN"
if [[ -z "$WEB_BASE" ]]; then
  WEB_BASE="$(printf '%s' "$APP_ORIGIN" | sed -E 's#:[0-9]+$##')"
fi
WEB_BASE="${WEB_BASE%/}"
[[ "$WEB_BASE" =~ ^https?:// ]] || die "Web 地址不合法：$WEB_BASE"

log "校验 extras.json 关键文件 SHA256"
python3 - "$PKG" <<'PY'
import hashlib
import json
import pathlib
import sys

pkg = pathlib.Path(sys.argv[1])
manifest = json.loads((pkg / "extras.json").read_text("utf-8"))

def sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

checked = 0
dir_map = {"jianli": "jianli-majiang", "bark": "bark-server", "wecom": "wecom-push"}
for app, meta in manifest.get("apps", {}).items():
    root = pkg / "apps" / dir_map.get(app, app)
    for rel, info in (meta.get("sha256") or {}).items():
        if not info:
            continue
        p = root / rel
        if not p.is_file():
            raise SystemExit(f"缺少文件：{p}")
        if p.stat().st_size != info.get("size"):
            raise SystemExit(f"大小不一致：{p}")
        if sha256(p) != info.get("sha256"):
            raise SystemExit(f"SHA256 不一致：{p}")
        checked += 1
print(f"[install-extras] 关键文件校验通过：{checked} 个")
PY

log "安装系统依赖（nginx / nodejs / sqlite3 / rsync）"
need_apt=0
for c in nginx node sqlite3 rsync curl; do
  command -v "$c" >/dev/null 2>&1 || need_apt=1
done
if [[ "$need_apt" == "1" ]]; then
  apt-get update
  DEBIAN_FRONTEND=noninteractive apt-get install -y nginx nodejs sqlite3 rsync curl
fi
command -v node >/dev/null || die "node 安装失败"
NODE_MAJOR="$(node -p 'process.versions.node.split(".")[0]')"
[[ "$NODE_MAJOR" -ge 18 ]] || die "Node 版本过低：$(node -v)，麻将服务需要 18+"

log "停止本机同名服务（如果存在）"
for s in meter-watch bark-server wecom-push jianli-majiang nginx; do
  systemctl stop "$s.service" 2>/dev/null || true
done

backup_dir() {
  local d="$1"
  if [[ -d "$d" ]] && [[ -n "$(ls -A "$d" 2>/dev/null || true)" ]]; then
    local b="${d}.pre-migration-$STAMP"
    log "备份已有 $d -> $b"
    mv "$d" "$b"
  fi
}
backup_dir /opt/jianli-majiang
backup_dir /opt/bark-server
backup_dir /opt/wecom-push

log "复制麻将服务"
install -d -m 755 /opt/jianli-majiang
cp -a "$PKG/apps/jianli-majiang/." /opt/jianli-majiang/
log "复制 Bark"
install -d -m 755 /opt/bark-server
cp -a "$PKG/apps/bark-server/." /opt/bark-server/
log "复制企微中继"
install -d -m 700 /opt/wecom-push
cp -a "$PKG/apps/wecom-push/." /opt/wecom-push/

chown -R "$RUN_USER:$RUN_USER" /opt/jianli-majiang /opt/bark-server /opt/wecom-push
chmod 600 /opt/bark-server/data/bark.db /opt/wecom-push/wecom.env /opt/wecom-push/state.json 2>/dev/null || true
chmod 755 /opt/bark-server/bark-server
# 麻将服务由 root 运行，但文件归 ubuntu，便于后续维护；root 仍可读写。
chmod 600 /opt/jianli-majiang/admin.password /opt/jianli-majiang/deploy.token 2>/dev/null || true

log "安装 systemd 单元"
for s in meter-watch bark-server wecom-push jianli-majiang; do
  [[ -f "$PKG/systemd/$s.service" ]] || die "迁移包缺少 systemd/$s.service"
  install -m 644 "$PKG/systemd/$s.service" "/etc/systemd/system/$s.service"
done

log "把企微公网地址改成新地址"
if grep -q '^Environment=WECOM_PUBLIC_URL=' /etc/systemd/system/wecom-push.service; then
  sed -i "s|^Environment=WECOM_PUBLIC_URL=.*|Environment=WECOM_PUBLIC_URL=${WEB_BASE}/wecom/|" /etc/systemd/system/wecom-push.service
else
  sed -i "/^\[Service\]/a Environment=WECOM_PUBLIC_URL=${WEB_BASE}/wecom/" /etc/systemd/system/wecom-push.service
fi
if [[ -f /opt/wecom-push/wecom.env ]] && grep -q '^WECOM_PUBLIC_URL=' /opt/wecom-push/wecom.env; then
  sed -i "s|^WECOM_PUBLIC_URL=.*|WECOM_PUBLIC_URL=${WEB_BASE}/wecom/|" /opt/wecom-push/wecom.env
fi

log "安装 nginx 站点"
install -m 644 "$PKG/nginx/meter-public" /etc/nginx/sites-available/meter-public
ln -sfn /etc/nginx/sites-available/meter-public /etc/nginx/sites-enabled/meter-public
rm -f /etc/nginx/sites-enabled/default
if ! nginx -t; then
  die "nginx 配置检查失败，请先修复再启动"
fi

log "重载 systemd 并按顺序启动"
systemctl daemon-reload
systemctl enable bark-server.service wecom-push.service jianli-majiang.service meter-watch.service nginx.service >/dev/null

if [[ "${NO_START:-0}" == "1" ]]; then
  log "NO_START=1：已复制扩展服务并安装 unit/nginx；不启动服务、不跑健康检查"
  log "完成（仅暂存）：/opt/jianli-majiang /opt/bark-server /opt/wecom-push"
  exit 0
fi

systemctl start bark-server.service
systemctl start wecom-push.service
systemctl start jianli-majiang.service
systemctl start nginx.service
systemctl restart meter-watch.service

wait_http() {
  local name="$1" url="$2" expect="${3:-200}" tries="${4:-40}"
  local code=""
  for _ in $(seq 1 "$tries"); do
    code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 2 "$url" 2>/dev/null || true)"
    [[ "$code" == "$expect" ]] && { log "$name OK ($url -> $code)"; return 0; }
    sleep 1
  done
  log "$name 失败：$url -> ${code:-无响应}"
  return 1
}

log "健康检查"
fail=0
wait_http "Bark" "http://127.0.0.1:8081/ping" 200 30 || fail=1
wait_http "企微中继" "http://127.0.0.1:8090/health" 200 30 || fail=1
wait_http "麻将首页" "http://127.0.0.1:8878/" 200 40 || fail=1
wait_http "公寓管家 house health" "http://127.0.0.1:8082/api/house/health" 200 40 || fail=1
wait_http "公寓管家 meter health" "http://127.0.0.1:8082/api/meter/health" 200 40 || fail=1
wait_http "在线更新" "http://127.0.0.1:8082/api/public/app-update" 200 30 || fail=1
wait_http "Nginx 公开更新" "http://127.0.0.1/api/public/app-update" 200 30 || fail=1

if [[ "$fail" != "0" ]]; then
  log "以下服务状态供排查："
  systemctl --no-pager --full status bark-server wecom-push jianli-majiang meter-watch nginx 2>&1 | sed -n '1,160p' || true
  die "至少一个健康检查失败"
fi

log "端口监听"
ss -ltnp | grep -E ':(80|8081|8082|8090|8878)\b' || true

log "完成。App 地址：$APP_ORIGIN；Web 地址：$WEB_BASE"
