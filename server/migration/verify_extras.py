#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""整机迁移扩展验收：麻将、Bark、企微、Nginx、端口、配置地址。

默认检查本机 127.0.0.1；在目标服务器上执行：
  python3 verify_extras.py --pkg /home/ubuntu/gygj-migration-20261201 \
    --app-origin http://114.132.200.210:8082 --web-base http://114.132.200.210
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request

OK = 0
FAIL = 0


def check(name: str, fn):
    global OK, FAIL
    try:
        detail = fn()
        OK += 1
        print(f"PASS  {name}" + (f"：{detail}" if detail else ""))
    except Exception as exc:  # noqa: BLE001
        FAIL += 1
        print(f"FAIL  {name}：{exc}")


def sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def http_code(url: str, timeout: float = 3.0) -> int:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


def http_json(url: str, timeout: float = 3.0):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pkg", required=True)
    parser.add_argument("--app-origin", default="http://114.132.200.210:8082")
    parser.add_argument("--web-base", default="http://114.132.200.210")
    args = parser.parse_args()

    pkg = pathlib.Path(args.pkg)
    extras = json.loads((pkg / "extras.json").read_text("utf-8"))
    manifest = json.loads((pkg / "manifest.json").read_text("utf-8"))
    app_origin = args.app_origin.rstrip("/")
    web_base = args.web_base.rstrip("/")

    print("== 迁移包完整性 ==")
    for app, meta in extras.get("apps", {}).items():
        root = pkg / "apps" / {"jianli": "jianli-majiang", "bark": "bark-server", "wecom": "wecom-push"}.get(app, app)

        def _files(root=root, meta=meta):
            files = [p for p in root.rglob("*") if p.is_file()]
            if len(files) != meta.get("files"):
                raise AssertionError(f"文件数 {len(files)} != {meta.get('files')}")
            total = sum(p.stat().st_size for p in files)
            if total != meta.get("bytes"):
                raise AssertionError(f"字节数 {total} != {meta.get('bytes')}")
            return f"{len(files)} 个文件 / {total} B"

        check(f"{app} 文件数与字节数", _files)
        for rel, info in (meta.get("sha256") or {}).items():
            if not info:
                continue

            def _hash(root=root, rel=rel, info=info):
                p = root / rel
                if not p.is_file():
                    raise AssertionError(f"缺少 {p}")
                if p.stat().st_size != info.get("size"):
                    raise AssertionError(f"{rel} 大小不一致")
                if sha256(p) != info.get("sha256"):
                    raise AssertionError(f"{rel} SHA256 不一致")
                return rel

            check(f"{app}/{rel} SHA256", _hash)

    print("== 部署后文件 ==")
    for path in [
        "/opt/jianli-majiang/server.js",
        "/opt/jianli-majiang/index.html",
        "/opt/jianli-majiang/admin.html",
        "/opt/bark-server/bark-server",
        "/opt/bark-server/data/bark.db",
        "/opt/wecom-push/app.py",
        "/opt/wecom-push/state.json",
        "/opt/wecom-push/wecom.env",
        "/etc/nginx/sites-available/meter-public",
    ]:
        check(f"存在 {path}", lambda p=path: "ok" if pathlib.Path(p).is_file() else (_ for _ in ()).throw(AssertionError("不存在")))

    print("== systemd ==")
    for unit in ["bark-server", "wecom-push", "jianli-majiang", "meter-watch", "nginx"]:
        def _active(unit=unit):
            out = subprocess.run(
                ["systemctl", "is-active", f"{unit}.service"],
                capture_output=True, text=True, timeout=5,
            ).stdout.strip()
            if out != "active":
                raise AssertionError(f"状态 {out!r}")
            return out

        check(f"{unit}.service active", _active)
        def _enabled(unit=unit):
            out = subprocess.run(
                ["systemctl", "is-enabled", f"{unit}.service"],
                capture_output=True, text=True, timeout=5,
            ).stdout.strip()
            if out not in ("enabled", "static", "alias"):
                raise AssertionError(f"状态 {out!r}")
            return out

        check(f"{unit}.service enabled", _enabled)

    print("== 本机 HTTP ==")
    check("Bark /ping", lambda: f"HTTP {http_code('http://127.0.0.1:8081/ping')}" if http_code("http://127.0.0.1:8081/ping") == 200 else (_ for _ in ()).throw(AssertionError("非 200")))
    check("企微 /health", lambda: f"HTTP {http_code('http://127.0.0.1:8090/health')}" if http_code("http://127.0.0.1:8090/health") == 200 else (_ for _ in ()).throw(AssertionError("非 200")))
    check("麻将 /", lambda: f"HTTP {http_code('http://127.0.0.1:8878/')}" if http_code("http://127.0.0.1:8878/") in (200, 302) else (_ for _ in ()).throw(AssertionError("非 200/302")))
    check("公寓管家 house health", lambda: json.dumps(http_json("http://127.0.0.1:8082/api/house/health"), ensure_ascii=False))
    check("公寓管家 meter health", lambda: json.dumps(http_json("http://127.0.0.1:8082/api/meter/health"), ensure_ascii=False))
    check("Nginx 公开 app-update", lambda: f"HTTP {http_code('http://127.0.0.1/api/public/app-update')}" if http_code("http://127.0.0.1/api/public/app-update") == 200 else (_ for _ in ()).throw(AssertionError("非 200")))

    print("== 端口 ==")

    def _ports():
        out = subprocess.run(["ss", "-ltn"], capture_output=True, text=True, timeout=5).stdout
        missing = [p for p in ("80", "8081", "8082", "8090", "8878") if f":{p} " not in out]
        if missing:
            raise AssertionError(f"缺少监听：{missing}")
        return "80/8081/8082/8090/8878"

    check("端口监听", _ports)

    print("== 配置地址 ==")

    def _env_origin():
        text = pathlib.Path("/opt/meter-watch/.env").read_text("utf-8")
        line = next((x for x in text.splitlines() if x.startswith("HOUSE_PUBLIC_ORIGIN=")), "")
        if line.strip() != f"HOUSE_PUBLIC_ORIGIN={app_origin}":
            raise AssertionError(line or "缺少 HOUSE_PUBLIC_ORIGIN")
        return line

    check("HOUSE_PUBLIC_ORIGIN", _env_origin)

    def _wecom_origin():
        text = pathlib.Path("/etc/systemd/system/wecom-push.service").read_text("utf-8")
        line = next((x for x in text.splitlines() if x.startswith("Environment=WECOM_PUBLIC_URL=")), "")
        want = f"Environment=WECOM_PUBLIC_URL={web_base}/wecom/"
        if line.strip() != want:
            raise AssertionError(line or "缺少 WECOM_PUBLIC_URL")
        return line

    check("WECOM_PUBLIC_URL", _wecom_origin)

    def _old_ip_free():
        hits = []
        for path in [
            pathlib.Path("/opt/meter-watch/.env"),
            pathlib.Path("/opt/meter-watch/service.json"),
            pathlib.Path("/opt/meter-watch/notify.json"),
            pathlib.Path("/etc/nginx/sites-available/meter-public"),
        ]:
            if path.is_file() and "114.132.93.85" in path.read_text("utf-8", errors="ignore"):
                hits.append(str(path))
        if hits:
            raise AssertionError("仍含旧地址：" + ", ".join(hits))
        return "配置无旧地址"

    check("配置文件无旧 IP", _old_ip_free)

    print("== 数据库 ==")

    def _db():
        db = sqlite3.connect("file:/opt/meter-watch/house_v2.db?mode=ro", uri=True)
        try:
            houses = db.execute("SELECT COUNT(*) FROM houses WHERE is_deleted=0").fetchone()[0]
            t1 = db.execute("SELECT COUNT(*) FROM houses WHERE is_deleted=0 AND tower=1").fetchone()[0]
            t2 = db.execute("SELECT COUNT(*) FROM houses WHERE is_deleted=0 AND tower=2").fetchone()[0]
            if (houses, t1, t2) != (235, 183, 52):
                raise AssertionError(f"houses={houses}, tower1={t1}, tower2={t2}")
            return f"houses={houses}, tower1={t1}, tower2={t2}"
        finally:
            db.close()

    check("房源计数", _db)

    print(f"\n结果：PASS={OK} FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
