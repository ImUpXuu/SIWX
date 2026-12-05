#!/usr/bin/env python3
"""版本号与前端缓存戳一致性检查（发版与 PR/push 门禁）。

1. 发版包版本号四处完全一致：
   - siwx/__init__.py     __version__
   - README.md            徽章 badge/version-X.Y.Z-
   - docs/README.md       "> **版本**: vX.Y.Z"
   - version.json         version

2. 前端静态资源缓存戳一致性：
   - siwx/ui/common.js    UI_VERSION 常量
   - siwx/ui/**           所有写死的 ?v=<6+ 位纯数字> 必须等于 UI_VERSION
   - siwx/ui/index.html   不得存在未带 ?v= 的 /app.js 或 /common.js 引用

用法：
    python scripts/check_version_consistency.py
    python scripts/check_version_consistency.py --expect v5.4.0
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def collect() -> dict[str, str | None]:
    """返回 {位置: 版本字符串}；解析失败的值为 None。"""
    out: dict[str, str | None] = {}

    m = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']',
                  _read("siwx/__init__.py"))
    out["siwx/__init__.py"] = m.group(1) if m else None

    m = re.search(r"badge/version-([0-9]+\.[0-9]+\.[0-9]+)-", _read("README.md"))
    out["README.md 徽章"] = m.group(1) if m else None

    m = re.search(r">\s*\*\*版本\*\*:\s*v?([0-9]+\.[0-9]+\.[0-9]+)",
                  _read("docs/README.md"))
    out["docs/README.md"] = m.group(1) if m else None

    try:
        out["version.json"] = json.loads(_read("version.json")).get("version")
    except (ValueError, OSError):
        out["version.json"] = None

    return out


def check_ui_version() -> tuple[str | None, list[str]]:
    """校验 common.js 的 UI_VERSION 与 siwx/ui 下静态资源 ?v= 一致。"""
    errors: list[str] = []
    common_js = _read("siwx/ui/common.js")
    m = re.search(r"UI_VERSION\s*=\s*['\"]([^'\"]+)['\"]", common_js)
    ui_version = m.group(1) if m else None
    if not ui_version:
        errors.append("siwx/ui/common.js 未找到 UI_VERSION 字面量")
        return None, errors

    stamps: set[str] = set()
    for p in (ROOT / "siwx" / "ui").rglob("*"):
        if not p.is_file() or p.suffix not in (".js", ".html", ".css"):
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        stamps.update(re.findall(r"\?v=([0-9]{6,})", text))

    if stamps != {ui_version}:
        errors.append(
            f"siwx/ui 下纯数字缓存戳与 UI_VERSION={ui_version} 不一致: "
            f"actual={sorted(stamps)}, mismatch={sorted(stamps - {ui_version})}"
        )

    html = _read("siwx/ui/index.html")
    bare = [
        s for s in re.findall(r'src="(/[^"]*\.js)"', html)
        if s.endswith("/app.js") or s.endswith("/common.js")
    ]
    if bare:
        errors.append(f"siwx/ui/index.html 存在未带 ?v= 的脚本引用: {bare}")

    return ui_version, errors


def main() -> int:
    # Windows cp936 控制台/管道下 print("✓") 会抛 UnicodeEncodeError，
    # 导致检查通过也以非 0 退出（CI/hook 以退出码消费时绿色被误判为红色）。
    # 统一切到 UTF-8；errors="replace" 兜底任何残余不可编码字符。
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    ap = argparse.ArgumentParser(description="检查四处版本号与 UI_VERSION 缓存戳一致性")
    ap.add_argument("--expect", help="期望版本（可带 v 前缀，如 v5.4.0）")
    args = ap.parse_args()

    versions = collect()
    missing = [k for k, v in versions.items() if not v]
    distinct = sorted({v for v in versions.values() if v})

    for k, v in versions.items():
        print(f"  {k:24s} {v or '（未解析到）'}")

    ok = True
    if missing:
        print(f"\n✗ 以下位置未解析到版本号：{', '.join(missing)}")
        ok = False
    if len(distinct) > 1:
        print(f"\n✗ 版本号不一致：{distinct}")
        ok = False

    if args.expect:
        expect = args.expect.lstrip("v")
        if distinct != [expect]:
            print(f"\n✗ 期望版本 v{expect}，实际四处为 {distinct or '（空）'}")
            ok = False
        elif ok:
            print(f"\n✓ 期望版本 v{expect} 与四处版本号一致")
    elif ok and len(distinct) == 1:
        print(f"\n✓ 四处版本号一致：{distinct[0]}")

    ui_version, ui_errors = check_ui_version()
    if ui_errors:
        ok = False
        for err in ui_errors:
            print(f"✗ {err}")
    else:
        print(f"✓ UI_VERSION 缓存戳一致：{ui_version}")

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
