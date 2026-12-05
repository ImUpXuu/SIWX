"""生成仓库根的 `legal.json`（条款版本 manifest）。

用法：
    python scripts/gen_legal_json.py

`version` 取自 `siwx/legal.py::LOCAL_VERSION`（与 app.js 的
DISCLAIMER_VERSION 由测试守护一致），`sha256` 按**换行归一化后**的文件内容
计算——这样无论检出的是 CRLF 还是 LF，校验都能对上。
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from siwx import legal  # noqa: E402

TEXT = ROOT / "siwx" / "ui" / "pages" / "disclaimer.html"
TEXT_URL = ("https://raw.githubusercontent.com/ImUpXuu/SIWX/main/"
            "siwx/ui/pages/disclaimer.html")


def main() -> int:
    raw = TEXT.read_bytes()
    norm = legal._normalize(raw)
    data = {
        "version": legal.LOCAL_VERSION,
        "text_url": TEXT_URL,
        "sha256": hashlib.sha256(norm).hexdigest(),
    }
    (ROOT / "legal.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"legal.json: version={data['version']} sha256={data['sha256'][:16]}…")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
