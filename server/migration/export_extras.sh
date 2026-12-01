#!/usr/bin/env bash
# 整机迁移扩展导出：Bark、企微中继、麻将服务、Nginx 站点、systemd 单元。
#
# 只导出运行必需文件，不带旧 IPA、旧代码快照、缓存、测试文件和临时副本。
# 用法（旧机，root）：
#   sudo bash export_extras.sh /home/ubuntu/gygj-migration-20261201
#
# 前置：先跑 export_runtime.sh 生成 meter-watch 的 code/data/media/backups/systemd。
set -euo pipefail

OUT="${1:-}"
[[ $EUID -eq 0 ]] || { echo "请用 sudo/root 执行" >&2; exit 2; }
[[ -n "$OUT" ]] || { echo "用法：sudo bash export_extras.sh <迁移目录>" >&2; exit 2; }
[[ -d "$OUT" ]] || { echo "迁移目录不存在：$OUT" >&2; exit 2; }

log() { printf '[export-extras] %s\n' "$*"; }
die() { printf '[export-extras] 错误：%s\n' "$*" >&2; exit 1; }

for d in /opt/jianli-majiang /opt/bark-server /opt/wecom-push; do
  [[ -d "$d" ]] || die "缺少目录：$d"
done
[[ -f /etc/systemd/system/jianli-majiang.service ]] || die "缺少麻将 systemd 单元"
[[ -f /etc/systemd/system/bark-server.service ]] || die "缺少 Bark systemd 单元"
[[ -f /etc/systemd/system/wecom-push.service ]] || die "缺少企微 systemd 单元"
[[ -f /etc/nginx/sites-available/meter-public ]] || die "缺少 nginx 站点配置"

install -d -m 755 "$OUT/apps" "$OUT/systemd" "$OUT/nginx" "$OUT/meta"

log "导出麻将服务（排除 .prev/.bak/旧版本副本）"
rsync -a --delete \
  --exclude='*.prev.*' \
  --exclude='*.bak' \
  --exclude='*.bak-*' \
  --exclude='index-v1.2.8-40ms.html' \
  --exclude='.github/' \
  --exclude='node_modules/' \
  --exclude='__pycache__/' \
  /opt/jianli-majiang/ "$OUT/apps/jianli-majiang/"

log "导出 Bark（二进制 + data/bark.db）"
rsync -a --delete /opt/bark-server/ "$OUT/apps/bark-server/"

log "导出企微中继（只带运行文件）"
install -d -m 700 "$OUT/apps/wecom-push"
for f in app.py wecom.env state.json README.md; do
  [[ -f "/opt/wecom-push/$f" ]] || die "缺少企微文件：/opt/wecom-push/$f"
  cp -a "/opt/wecom-push/$f" "$OUT/apps/wecom-push/$f"
done

log "导出 systemd 单元"
for s in meter-watch bark-server wecom-push jianli-majiang; do
  cp -a "/etc/systemd/system/$s.service" "$OUT/systemd/$s.service"
done

log "导出 nginx 站点"
cp -a /etc/nginx/sites-available/meter-public "$OUT/nginx/meter-public"

log "生成 extras manifest"
python3 - "$OUT" <<'PY'
import hashlib
import json
import pathlib
import sys
from datetime import datetime, timezone

out = pathlib.Path(sys.argv[1])

def sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

def tree_info(root: pathlib.Path):
    files = [p for p in root.rglob("*") if p.is_file()]
    return {
        "path": str(root.relative_to(out)),
        "files": len(files),
        "bytes": sum(p.stat().st_size for p in files),
    }

def one_hash(root: pathlib.Path, rel: str):
    p = root / rel
    return {"size": p.stat().st_size, "sha256": sha256(p)} if p.is_file() else None

jianli = out / "apps" / "jianli-majiang"
ledger = jianli / "ledger"
ledger_files = sorted([p for p in ledger.rglob("*") if p.is_file()]) if ledger.is_dir() else []
bark = out / "apps" / "bark-server"
wecom = out / "apps" / "wecom-push"

manifest = {
    "format": "gygj-whole-migration/extras-v1",
    "created_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
    "apps": {
        "jianli": {
            **tree_info(jianli),
            "ledger_files": len(ledger_files),
            "ledger_bytes": sum(p.stat().st_size for p in ledger_files),
            "ledger_last": ledger_files[-1].name if ledger_files else "",
            "sha256": {
                "server.js": one_hash(jianli, "server.js"),
                "index.html": one_hash(jianli, "index.html"),
                "admin.html": one_hash(jianli, "admin.html"),
                "admin.password": one_hash(jianli, "admin.password"),
            },
        },
        "bark": {
            **tree_info(bark),
            "sha256": {
                "bark-server": one_hash(bark, "bark-server"),
                "data/bark.db": one_hash(bark, "data/bark.db"),
            },
        },
        "wecom": {
            **tree_info(wecom),
            "sha256": {
                "app.py": one_hash(wecom, "app.py"),
                "state.json": one_hash(wecom, "state.json"),
                "wecom.env": one_hash(wecom, "wecom.env"),
            },
        },
    },
    "systemd": sorted(p.name for p in (out / "systemd").glob("*.service")),
    "nginx": {"meter-public": {"sha256": sha256(out / "nginx" / "meter-public")}},
    "notes": [
        "麻将服务只带运行文件，排除 .prev/.bak/旧版本副本/测试缓存",
        "Bark 带二进制和 data/bark.db；不带日志",
        "企微只带 app.py/wecom.env/state.json/README.md",
        "certbot 与旧 IP 证书不迁：旧证书绑定 114.132.93.85，换机后不可用",
    ],
}
(out / "extras.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", "utf-8")
print(json.dumps(manifest["apps"], ensure_ascii=False, indent=2))
PY

chown -R ubuntu:ubuntu "$OUT/apps" "$OUT/meta" "$OUT/nginx" "$OUT/systemd" 2>/dev/null || true
log "完成：$OUT/extras.json"
