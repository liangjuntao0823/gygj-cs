#!/usr/bin/env bash
# 公寓管家 · 旧服务器运行数据导出（白名单）
#
# 在旧服务器上执行，产出可直接 rsync 到新服务器的迁移目录。
# 默认不停止生产服务；正式割接时加 --stop-service 做 SQLite 冷快照。
#
# 用法：
#   bash export_runtime.sh /home/ubuntu/gygj-migration-20261201
#   bash export_runtime.sh /home/ubuntu/gygj-migration-20261201 --stop-service
#
# 环境变量：
#   GYGJ_SRC=/opt/meter-watch        生产目录
#   INCLUDE_BACKUPS=1                是否带 backups_v2（当前每日备份，建议带）
#   HASH_MEDIA=1                     是否生成 media_sha256.txt（3GB，约 1–2 分钟）
set -euo pipefail

SRC="${GYGJ_SRC:-/opt/meter-watch}"
OUT="${1:-/home/ubuntu/gygj-migration-$(date +%Y%m%d-%H%M%S)}"
STOP_SERVICE=0
KEEP_STOPPED=0
INCLUDE_BACKUPS="${INCLUDE_BACKUPS:-1}"
HASH_MEDIA="${HASH_MEDIA:-1}"

for arg in "${@:2}"; do
  case "$arg" in
    --stop-service) STOP_SERVICE=1 ;;
    --keep-stopped) STOP_SERVICE=1; KEEP_STOPPED=1 ;;
    --no-hash-media) HASH_MEDIA=0 ;;
    --no-backups) INCLUDE_BACKUPS=0 ;;
    -h|--help)
      sed -n '2,18p' "$0"
      exit 0
      ;;
    *)
      echo "未知参数：$arg" >&2
      exit 2
      ;;
  esac
done

if [[ "${NO_SUDO:-0}" == "1" ]]; then
  SUDO=""
  OWNER="$(id -un)"
elif [[ $EUID -eq 0 ]]; then
  SUDO=""
  OWNER="${SUDO_USER:-root}"
else
  SUDO="sudo"
  OWNER="$(id -un)"
fi
GROUP="$(id -gn "$OWNER" 2>/dev/null || echo "$OWNER")"

log() { printf '[export] %s\n' "$*"; }
die() { printf '[export] 错误：%s\n' "$*" >&2; exit 1; }

command -v python3 >/dev/null || die "缺少 python3"
command -v rsync >/dev/null || die "缺少 rsync"

$SUDO test -d "$SRC" || die "生产目录不存在：$SRC"
$SUDO test -f "$SRC/house_v2.db" || die "生产库不存在：$SRC/house_v2.db"
$SUDO test -f "$SRC/share_secret" || die "缺少 share_secret，迁移会导致旧分享链接全部失效"

# 3GB 媒体 + 备份，至少留 1.5 倍空间；目录可能和源盘同盘，导出前先估。
NEED_KB=$($SUDO du -sk "$SRC/media_v2" 2>/dev/null | awk '{print $1}')
FREE_KB=$(df -Pk "$(dirname "$OUT")" | awk 'NR==2{print $4}')
if [[ -n "${NEED_KB:-}" && -n "${FREE_KB:-}" ]] && (( FREE_KB < NEED_KB + 512000 )); then
  die "目标磁盘空间不足：需要约 $((NEED_KB/1024)) MB，当前可用 $((FREE_KB/1024)) MB"
fi

$SUDO mkdir -p "$OUT"/{code,data,media,backups,systemd}
$SUDO chown -R "$OWNER:$GROUP" "$OUT"

cleanup_on_error() {
  local code=$?
  if (( code != 0 )) && [[ "$STOP_SERVICE" == "1" ]]; then
    log "导出失败，尝试重新启动 meter-watch.service"
    $SUDO systemctl start meter-watch.service || true
  fi
}
trap cleanup_on_error EXIT

if [[ "$STOP_SERVICE" == "1" ]]; then
  log "停止 meter-watch.service，确保 SQLite 冷快照一致"
  $SUDO systemctl stop meter-watch.service
fi

log "导出代码白名单"
CODE_FILES=(
  admin_auth.py admin_backup.py admin_house.py admin_meter.py admin_push.py
  admin_sys.py admin_web.py backup_store.py h5_page.py h5_templates.py
  house_api.py house_store.py media_store.py share_auth.py
  meter_api.py meter_room.py meter_watch.py notify_hub.py
)
for f in "${CODE_FILES[@]}"; do
  if $SUDO test -f "$SRC/$f"; then
    $SUDO cp -a "$SRC/$f" "$OUT/code/$f"
  else
    log "跳过不存在的代码文件：$f"
  fi
done
$SUDO cp -a "$SRC/admin_static" "$OUT/code/admin_static"
if $SUDO test -f "$SRC/service.example.json"; then
  $SUDO cp -a "$SRC/service.example.json" "$OUT/code/service.example.json"
fi

log "导出运行配置与密钥"
for f in .env service.json tenants.json state.json notify.json admin.json share_secret; do
  $SUDO test -f "$SRC/$f" || die "缺少运行文件：$SRC/$f"
  $SUDO cp -a "$SRC/$f" "$OUT/data/$f"
done

log "生成 SQLite 一致性快照"
$SUDO python3 - "$SRC/house_v2.db" "$OUT/data/house_v2.db" <<'PY'
import sqlite3
import sys

src_path, dst_path = sys.argv[1], sys.argv[2]
src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
dst = sqlite3.connect(dst_path)
try:
    src.backup(dst)
    dst.execute("PRAGMA journal_mode=DELETE")
    dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    dst.commit()
finally:
    dst.close()
    src.close()
PY
$SUDO chmod 600 "$OUT/data/house_v2.db"

log "复制媒体目录 media_v2（排除缓存/临时文件）"
$SUDO rsync -a --delete \
  --exclude='*.part' --exclude='*.tmp' --exclude='*.download' \
  --exclude='__pycache__/' --exclude='.DS_Store' \
  "$SRC/media_v2/" "$OUT/media/media_v2/"

# releases 只保留最新一个 IPA，旧包按用户要求不带。
$SUDO python3 - "$OUT/media/media_v2/releases" <<'PY'
import pathlib
import sys

root = pathlib.Path(sys.argv[1])
if not root.is_dir():
    raise SystemExit(0)
files = [p for p in root.rglob("*") if p.is_file() and p.suffix.lower() == ".ipa"]
files.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
for old in files[1:]:
    old.unlink()
    print(f"[export] 排除旧安装包：{old.name}")
if files:
    print(f"[export] 保留最新安装包：{files[0].name}")
PY

if [[ "$INCLUDE_BACKUPS" == "1" ]]; then
  log "复制当前自动备份 backups_v2"
  $SUDO rsync -a --delete \
    --exclude='*.tmp' --exclude='*.part' --exclude='__pycache__/' \
    "$SRC/backups_v2/" "$OUT/backups/backups_v2/"
else
  log "按参数跳过 backups_v2"
fi

log "复制 systemd unit"
if $SUDO test -f /etc/systemd/system/meter-watch.service; then
  $SUDO cp -a /etc/systemd/system/meter-watch.service "$OUT/systemd/meter-watch.service"
elif $SUDO test -f "$SRC/meter-watch.service"; then
  $SUDO cp -a "$SRC/meter-watch.service" "$OUT/systemd/meter-watch.service"
else
  die "找不到 meter-watch.service"
fi

log "收紧敏感文件权限"
$SUDO chmod 600 "$OUT"/data/.env "$OUT"/data/service.json "$OUT"/data/tenants.json \
  "$OUT"/data/state.json "$OUT"/data/notify.json "$OUT"/data/admin.json \
  "$OUT"/data/share_secret "$OUT"/data/house_v2.db
$SUDO chmod 700 "$OUT" "$OUT/data"
$SUDO chmod 755 "$OUT/code" "$OUT/media" "$OUT/backups" "$OUT/systemd"

log "生成 manifest.json"
$SUDO python3 - "$OUT" "$SRC" <<'PY'
import hashlib
import json
import os
import pathlib
import sqlite3
import sys
from datetime import datetime, timezone

out = pathlib.Path(sys.argv[1])
src = sys.argv[2]
db_path = out / "data" / "house_v2.db"
media_root = out / "media" / "media_v2"

def sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

counts = {}
with sqlite3.connect(db_path) as db:
    def one(sql, default=0):
        try:
            row = db.execute(sql).fetchone()
            return row[0] if row and row[0] is not None else default
        except sqlite3.Error:
            return default
    counts["houses"] = one("SELECT COUNT(*) FROM houses WHERE is_deleted=0")
    counts["tower1"] = one("SELECT COUNT(*) FROM houses WHERE is_deleted=0 AND tower=1")
    counts["tower2"] = one("SELECT COUNT(*) FROM houses WHERE is_deleted=0 AND tower=2")
    counts["media_refs"] = one("SELECT COUNT(*) FROM media_refs")
    counts["media_hashes"] = one("SELECT COUNT(*) FROM media_hashes")
    counts["ledger_events"] = one("SELECT COUNT(*) FROM ledger_events")
    counts["share_records"] = one("SELECT COUNT(*) FROM share_records")
    counts["outbox_pending"] = one("SELECT COUNT(*) FROM outbox WHERE status='pending'")
    counts["outbox_total"] = one("SELECT COUNT(*) FROM outbox")

media_files = 0
media_bytes = 0
zero_files = 0
part_files = 0
for p in media_root.rglob("*"):
    if not p.is_file():
        continue
    media_files += 1
    media_bytes += p.stat().st_size
    if p.stat().st_size == 0:
        zero_files += 1
    if p.name.endswith((".part", ".tmp", ".download")):
        part_files += 1

releases = []
rel_dir = media_root / "releases"
if rel_dir.is_dir():
    releases = sorted(
        [p for p in rel_dir.rglob("*") if p.is_file() and p.suffix.lower() == ".ipa"],
        key=lambda p: (p.stat().st_mtime, p.name),
        reverse=True,
    )

files = {}
for rel in [
    "data/house_v2.db", "data/share_secret", "data/service.json", "data/tenants.json",
    "data/state.json", "data/notify.json", "data/admin.json", "data/.env",
]:
    p = out / rel
    if p.is_file():
        files[rel] = {"size": p.stat().st_size, "sha256": sha256(p)}

manifest = {
    "format": "gygj-server-migration/v1",
    "created_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
    "source": src,
    "counts": {
        **counts,
        "media_files": media_files,
        "media_bytes": media_bytes,
        "media_zero_files": zero_files,
        "media_part_files": part_files,
        "release_count": len(releases),
        "release_name": releases[0].name if releases else "",
        "release_size": releases[0].stat().st_size if releases else 0,
    },
    "files": files,
    "notes": [
        "share_secret 必须保留，否则历史分享链接全部失效",
        "backups/ 旧 IPA、旧 DB 快照、代码快照未导出",
        "__pycache__、.deploy-staging、house.db 空库、根目录旧 index.html 未导出",
        "media_v2/releases 只保留最新一个 IPA",
    ],
}
(out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", "utf-8")
print(json.dumps(manifest["counts"], ensure_ascii=False, indent=2))
PY

if [[ "$HASH_MEDIA" == "1" ]]; then
  log "生成 media_sha256.txt（用于新机逐文件校验）"
  ( cd "$OUT/media" && find media_v2 -type f -print0 | sort -z | xargs -0 sha256sum ) \
    > "$OUT/media_sha256.txt"
  wc -l "$OUT/media_sha256.txt" || true
fi

log "生成 SHA256SUMS"
$SUDO bash -c '
  cd "$1"
  find code data systemd -type f -print0 | sort -z | xargs -0 sha256sum
  [[ -f media_sha256.txt ]] && sha256sum media_sha256.txt
' _ "$OUT" > "$OUT/SHA256SUMS"
$SUDO chown -R "$OWNER:$GROUP" "$OUT"

if [[ "$STOP_SERVICE" == "1" ]]; then
  if [[ "$KEEP_STOPPED" == "1" ]]; then
    log "导出完成，按参数保持旧机 meter-watch.service 停止（割接窗口）"
  else
    log "导出完成，重新启动旧机 meter-watch.service"
    $SUDO systemctl start meter-watch.service
  fi
  trap - EXIT
fi

log "完成：$OUT"
log "传输示例：rsync -a --info=progress2 $OUT/ ubuntu@NEW_HOST:/home/ubuntu/gygj-migration/"
log "新机安装：sudo bash install_runtime.sh /home/ubuntu/gygj-migration http://NEW_HOST:8082"
