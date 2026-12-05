#!/usr/bin/env python3
"""隐私红线扫描 —— 检查 diff 新增行是否混入真实个人标识。

仓库红线（AGENTS.md / CLAUDE.md）要求：真实微信号 / wxid、群 id、手机号、
64 位密钥、带用户名的本机路径、个人邮箱，永远不得进入 git。CI 在 PR 与
push 时对**新增行**执行本扫描，命中即失败。

用法：
    python scripts/privacy_scan.py --range origin/main...HEAD
    python scripts/privacy_scan.py --rev HEAD
    python scripts/privacy_scan.py --staged
    python scripts/privacy_scan.py --all

命中时只输出规则名与打码片段（前 4 字符 + 长度），避免 CI 日志二次泄漏。
"""
from __future__ import annotations

import argparse
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

# 脚本自身定位在 scripts/ 下，仓库根即上一级（与 check_version_consistency.py 同构）
REPO_ROOT = Path(__file__).resolve().parents[1]

# 审计 A4：手机号/邮箱正则改从 siwx.redaction 取（敏感项模式单一数据源，
# 与 logger 的改写共用定义、行为各自实现）。sys.path 注入与下方 fixtures.py
# 的加载先例同构；siwx/__init__.py 仅版本字面量，import 无副作用。
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from siwx.redaction import EMAIL_RE, PHONE_RE  # noqa: E402

# ── 规则 ────────────────────────────────────────────────────────────
RULES = [
    ("wxid", re.compile(r"\bwxid_[a-z0-9_]{6,}\b", re.I)),
    ("群 id", re.compile(r"\b\d{6,}@chatroom\b")),
    ("手机号", PHONE_RE),
    ("64 位十六进制密钥", re.compile(r"\b[0-9a-fA-F]{64}\b")),
    ("本机用户路径", re.compile(r"(?:Users[\\/]+|/home/)([A-Za-z][\w.-]*)")),
    ("个人邮箱", EMAIL_RE),
]

# ── 白名单：仓库里已有的合成占位符（新增占位符请同步补到这里）────────
# wxid 从逐值枚举收敛为「形状匹配 + 词表」：前缀必须是明显虚构的词，
# 后缀（_\w+）任意。词表覆盖历史 51 个枚举值与树内全部存量合成 wxid
# （新增合成占位符请优先复用已有前缀词，确需新词再扩词表）。
ALLOW_WXID_RE = re.compile(
    r"wxid_(test|demo|example|friend|friends|peer|other|kw|missing|target"
    r"|redacted|api|range|mcp|clean|contact|empty|nobody|nonexistent|nope"
    r"|only|owner|me|full|manual|with|without|xxx|cards|secret999"
    r"|never_backed_up|from_cache_path"
    r"|key|variants|paths|page|dir|no|6abc|6xyz|abc|a|b|c|d)(_\w+)?\Z",
    re.I)


def _load_fixture_wxids() -> set:
    """从 tests/fixtures.py（合成人设单一词表，文件头自述）取人设 wxid 进白名单。

    fixtures.py 不是包成员（tests/ 无 __init__.py），按路径用 importlib 加载；
    文件缺失/损坏时降级为纯形状匹配并告警，绝不能让扫描器崩。
    """
    path = REPO_ROOT / "tests" / "fixtures.py"
    try:
        spec = importlib.util.spec_from_file_location("siwx_test_fixtures", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    except Exception as e:  # noqa: BLE001 — 任何加载失败都只降级不崩
        print(f"⚠ 无法加载 tests/fixtures.py（{e}），人设白名单降级为纯形状匹配",
              file=sys.stderr)
        return set()
    vals = [mod.DEMO_SELF, *mod.DEMO_IDS]
    return {v.lower() for v in vals if isinstance(v, str) and v}


FIXTURE_WXID = _load_fixture_wxids()

ALLOW_CHATROOM = {"123456789@chatroom", "111111@chatroom", "123456@chatroom"}
ALLOW_PHONE = {"13800138000", "13900000000"}
ALLOW_HEX64 = {
    "00112233445566778899aabbccddeeff1032547698badcfe0123456789abcdef",
    "abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890",
    "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210",
}
# 公开文档的内容哈希清单（非密钥材料，且每次改条款都会变，无法逐值白名单）：
# 只对这几个文件豁免 "64 位十六进制密钥" 规则，其余规则照常。
HEX64_SKIP_FILES = {"legal.json"}
ALLOW_PATH_USER = {
    "carol", "bob", "xxx", "user", "username", "example", "test", "you",
    "me", "shared", "public", "default", "all users",
    # 存量补齐（tests/ 里的合成人设/打码示例；"john doe" 因路径正则不收空格
    # 实际以 "john" 命中，列在这里防以后正则放宽）
    "alice", "user_a", "john doe", "john", "doe",
}


def _mask(s: str) -> str:
    """只露前 4 个字符 + 长度，避免 CI 日志把命中值再公开一次。"""
    return f"{s[:4]}…({len(s)} 字符)"


def _is_all_same(s: str) -> bool:
    return len(set(s.lower())) == 1


def _iter_added_lines(diff_text: str):
    """产出 (文件, 新文件行号, 行内容)；只取新增行。"""
    path = ""
    new_line = 0
    for raw in diff_text.splitlines():
        if raw.startswith("+++ b/"):
            path = raw[6:]
            continue
        if raw.startswith("+++ "):
            path = raw[4:].strip()
            continue
        m = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", raw)
        if m:
            new_line = int(m.group(1))
            continue
        if raw.startswith("+") and not raw.startswith("+++"):
            yield path, new_line, raw[1:]
            new_line += 1
        elif raw.startswith("-") and not raw.startswith("---"):
            continue
        else:
            new_line += 1


# 二进制扩展名：无法按行扫，直接跳过（diff 侧与 --all 全树侧共用）
BINARY_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".dll", ".exe", ".dmg",
               ".db", ".zip")


def scan(diff_text: str) -> list[tuple[str, int, str, str]]:
    findings = []
    for path, lineno, line in _iter_added_lines(diff_text):
        if not path or path.endswith(BINARY_EXTS):
            continue
        base = path.rsplit("/", 1)[-1]
        for name, rx in RULES:
            for m in rx.finditer(line):
                val = m.group(0)
                if name == "wxid" and (ALLOW_WXID_RE.fullmatch(val)
                                       or val.lower() in FIXTURE_WXID):
                    continue
                if name == "群 id" and val in ALLOW_CHATROOM:
                    continue
                if name == "手机号" and (val in ALLOW_PHONE or _is_all_same(val)):
                    continue
                if name == "64 位十六进制密钥":
                    if val in ALLOW_HEX64 or _is_all_same(val):
                        continue
                    if base in HEX64_SKIP_FILES:
                        continue
                if name == "本机用户路径":
                    user = m.group(1).lower()
                    if user in ALLOW_PATH_USER or user.startswith("<"):
                        continue
                findings.append((path, lineno, name, _mask(val)))
    return findings


def _git(*args: str) -> str:
    # git 输出按 UTF-8 解码：Windows 下 text=True 默认用 cp936，
    # diff 内容含非 GBK 字节时会在解码处崩掉（与 print 的编码问题同源）。
    return subprocess.run(["git", *args], text=True, encoding="utf-8",
                          errors="replace", stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, check=True).stdout


def _wrap_lines(path: str, lines) -> str:
    """把纯文本行包成 scan() 能吃的「新增行」diff（--stdin 与 --all 共用）。"""
    body = "".join("+" + line + "\n" for line in lines)
    return f"+++ b/{path}\n@@ -0,0 +1 @@\n" + body


def _tracked_files() -> list[str]:
    """git ls-files 列出全部跟踪文件（NUL 分隔，避免路径含空格时截断）。"""
    return [f for f in _git("ls-files", "-z").split("\0") if f]


def main() -> int:
    # Windows cp936 控制台/管道下 print("✓") 会抛 UnicodeEncodeError，
    # 导致扫描通过也以非 0 退出，且失败路径的 ✗ 同样打不出、吞掉关键诊断。
    # 统一切到 UTF-8；errors="replace" 兜底任何残余不可编码字符。
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    ap = argparse.ArgumentParser(description="扫描 diff 新增行中的真实个人标识")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--range", help="git diff 范围，如 origin/main...HEAD")
    g.add_argument("--rev", help="单次提交（对比其父提交）")
    g.add_argument("--stdin", action="store_true",
                   help="扫描标准输入文本（如 tag 注释），不读 git")
    g.add_argument("--staged", action="store_true", help="扫描暂存区")
    g.add_argument("--all", action="store_true",
                   help="全树扫描：把 git ls-files 全部跟踪文件的每一行当新增行扫。"
                        "供发版前人工复核用——时间戳形数字会误中手机号正则，命中"
                        "需逐条人工核对，本模式不作为 CI 门禁")
    args = ap.parse_args()

    if args.all:
        # 全树扫描（发版前人工复核用）：逐文件读行喂给同一套检测循环；
        # 二进制扩展名与 diff 侧同样跳过，解码失败按 replace 兜底不崩。
        findings = []
        for path in _tracked_files():
            if path.endswith(BINARY_EXTS):
                continue
            try:
                text = (REPO_ROOT / path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            findings.extend(scan(_wrap_lines(path, text.splitlines())))
        if not findings:
            print("✓ 隐私红线全树扫描通过：未发现真实个人标识")
            return 0
        print(f"⚠ 全树扫描命中 {len(findings)} 处（人工复核清单，非 CI 门禁）：\n")
        for path, lineno, name, masked in findings:
            print(f"  {path}:{lineno}  [{name}]  {masked}")
        print("\n注意：时间戳形数字（如 20261024）会误中手机号正则，逐条人工核对；"
              "确属合成数据的核对后可忽略，新增占位符请同步补进本脚本白名单。")
        return 0

    if args.staged:
        diff = _git("diff", "--cached", "--unified=0", "--no-color")
    elif args.stdin:
        # 注意：浅克隆下 --rev 不可用（父提交缺失时 git show 会把整棵树当新增行），
        # tag push 等无 diff 范围的事件改用本模式扫描新增的文本面（如标签注释）。
        # scan() 只认 diff 新增行，这里把每行包成 "+" 行，逐行全扫。
        diff = _wrap_lines("<stdin>", sys.stdin.read().splitlines())
    elif args.rev:
        diff = _git("show", "--unified=0", "--no-color", "--format=", args.rev)
    else:
        diff = _git("diff", "--unified=0", "--no-color", args.range)

    findings = scan(diff)
    if not findings:
        print("✓ 隐私红线扫描通过：新增行未发现真实个人标识")
        return 0

    print(f"✗ 隐私红线扫描命中 {len(findings)} 处：\n")
    for path, lineno, name, masked in findings:
        print(f"  {path}:{lineno}  [{name}]  {masked}")
    print("\n处理方式：改用明显虚假的占位符（如 wxid_example_01 / alias_abc12345 /"
          " user_a）；确属合成数据的，把该值加入 scripts/privacy_scan.py 的白名单。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
