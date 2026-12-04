#!/usr/bin/env python3
"""把 src/ 下的 CSS/HTML/JS 合成单文件 admin_static/index.html。"""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "admin_static" / "src"
OUT = ROOT / "admin_static" / "index.html"
JS_ORDER = ["core.js", "house.js", "meter.js", "push.js", "ops.js"]

def main() -> int:
    css = (SRC / "admin.css").read_text(encoding="utf-8")
    body = (SRC / "body.html").read_text(encoding="utf-8")
    js = "\n\n".join((SRC / name).read_text(encoding="utf-8") for name in JS_ORDER)
    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0B1220">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Crect width='64' height='64' rx='16' fill='%232563EB'/%3E%3Ctext x='32' y='44' font-size='36' text-anchor='middle' fill='white' font-family='sans-serif'%3E%E5%85%AC%3C/text%3E%3C/svg%3E">
<title>公寓管家 · 管理后台</title>
<style>
{css}
</style>
</head>
{body}
<script>
{js}
</script>
</body>
</html>
"""
    OUT.write_text(html, encoding="utf-8")
    print(f"built {OUT} ({len(html)} bytes)")
    return 0

if __name__ == "__main__":
    sys.exit(main())
