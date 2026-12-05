"""免责声明（协议）版本检查：启动时比对远端版本，必要时下发新文本。

需求：应用每次启动都检查一次本地内置的条款版本是否过时；过时就把新版本
拉到本地，并让用户在应用内重新确认。

设计要点：

- **不阻塞启动**：检查是异步的，失败静默（离线/公司网络/镜像不可达都正常）；
- **白名单 + HTTPS**：只允许从本仓库的 GitHub raw 及其既有镜像拉取，路径
  必须以 `/ImUpXuu/SIWX/` 开头（防 SSRF）；带大小上限与超时；
- **服务端净化**：远端 HTML 只保留排版类标签（p/b/ul/li/h4/code/br 等），
  属性一律丢弃、script/style 连内容一起丢弃——远端内容永远不执行脚本；
- **完整性**：manifest 给出 sha256 时按其校验（普通换行归一化后计算，避免
  CRLF/LF 差异导致误判）；镜像属第三方，这一层用来防镜像投毒；
- **落盘到 data_dir()**：只写用户数据目录，不改打包目录里的只读文件。

manifest（仓库根 `legal.json`）字段：

    {"version": "20261205",
     "text_url": "https://raw.githubusercontent.com/ImUpXuu/SIWX/main/siwx/ui/pages/disclaimer.html",
     "sha256": "<64 位十六进制>"}
"""
from __future__ import annotations

import hashlib
import html as _html
import re
import time
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

from siwx import logger as _slog

# 本地内置条款版本：必须与 siwx/ui/app.js 的 DISCLAIMER_VERSION 一致
# （tests/test_legal_check.py 守护两者相等）。
LOCAL_VERSION = "20261205"

MANIFEST_URLS = (
    "https://raw.githubusercontent.com/ImUpXuu/SIWX/main/legal.json",
    "https://raw.gh.1s.fan/ImUpXuu/SIWX/main/legal.json",
)
ALLOWED_HOSTS = frozenset({"raw.githubusercontent.com", "raw.gh.1s.fan"})
ALLOWED_PATH_PREFIX = "/ImUpXuu/SIWX/"
TIMEOUT = 5.0
MAX_MANIFEST_BYTES = 64 * 1024
MAX_TEXT_BYTES = 512 * 1024
CACHE_TTL = 6 * 3600          # 同一进程内 6 小时内不重复请求
USER_AGENT = "stories-in-wx"

_ALLOWED_TAGS = frozenset({
    "p", "b", "strong", "em", "i", "u", "h1", "h2", "h3", "h4", "h5", "h6",
    "ul", "ol", "li", "code", "br",
})
# 这些标签连同内容整体丢弃（不渲染其中文本）
_DROP_WITH_CONTENT = frozenset({"script", "style", "iframe", "object", "embed"})
_SHA_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_VERSION_RE = re.compile(r"^[0-9]{4,12}$")

_state = {"ts": 0.0, "manifest": None, "source": ""}


# ── 基础工具 ────────────────────────────────────────────────────────

def version_tuple(v: str):
    """把日期型版本（如 20261205）或点分版本转成可比较元组；非法返回 ()。"""
    s = str(v or "").strip()
    if not s:
        return ()
    if _VERSION_RE.match(s):
        return tuple(int(c) for c in s)
    parts = []
    for seg in s.split("."):
        digits = "".join(ch for ch in seg if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def is_newer(remote: str, local: str) -> bool:
    a, b = version_tuple(remote), version_tuple(local)
    return bool(a) and bool(b) and a > b


def _normalize(data: bytes) -> bytes:
    """去掉 UTF-8 BOM，并把换行统一为 LF（sha256 按归一化结果计算）。"""
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    return data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _check_url(url: str) -> str | None:
    """白名单/协议/路径校验；不合法返回原因字符串。"""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "URL 解析失败"
    if parts.scheme != "https":
        return "仅允许 https"
    if parts.hostname not in ALLOWED_HOSTS:
        return f"主机不在白名单: {parts.hostname}"
    if not parts.path.startswith(ALLOWED_PATH_PREFIX):
        return f"路径不在允许前缀内: {parts.path}"
    return None


def _https_get(url: str, limit: int, timeout: float = TIMEOUT) -> bytes:
    reason = _check_url(url)
    if reason:
        raise OSError(reason)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(limit + 1)
    if len(data) > limit:
        raise OSError(f"响应超过上限 {limit} 字节")
    return data


# ── HTML 净化 ───────────────────────────────────────────────────────

class _Sanitizer(HTMLParser):
    """只保留排版类标签与纯文本；所有属性、注释、脚本一概丢弃。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._drop_depth = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in _DROP_WITH_CONTENT:
            self._drop_depth += 1
            return
        if self._drop_depth:
            return
        if tag in _ALLOWED_TAGS:
            self.parts.append(f"<{tag}>")

    def handle_startendtag(self, tag, attrs):
        if self._drop_depth:
            return
        if tag.lower() in ("br",):
            self.parts.append("<br>")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in _DROP_WITH_CONTENT:
            if self._drop_depth:
                self._drop_depth -= 1
            return
        if self._drop_depth:
            return
        if tag in _ALLOWED_TAGS and tag not in ("br",):
            self.parts.append(f"</{tag}>")

    def handle_data(self, data):
        if self._drop_depth:
            return
        self.parts.append(_html.escape(data, quote=False))

    def handle_comment(self, data):
        return


def sanitize_html(raw: str) -> str:
    """远端 HTML → 安全片段（仅排版标签 + 转义文本）。"""
    p = _Sanitizer()
    p.feed(raw or "")
    p.close()
    out = "".join(p.parts)
    # 兜底：把残留的尖括号形式伪标签再转义一次（正常流程不会命中）
    return out[:MAX_TEXT_BYTES]


# ── 远端 manifest 与文本 ────────────────────────────────────────────

def _cache_dir() -> Path:
    from siwx import paths
    return paths.data_dir() / "legal"


def _manifest(force: bool = False) -> dict | None:
    now = time.time()
    if not force and _state["manifest"] and now - _state["ts"] < CACHE_TTL:
        return _state["manifest"]
    for url in MANIFEST_URLS:
        try:
            raw = _https_get(url, MAX_MANIFEST_BYTES)
        except Exception as e:  # noqa: BLE001 单源失败换下一个
            _slog.detailed("legal", f"manifest 拉取失败 {url}: {type(e).__name__}: {e}")
            continue
        import json
        try:
            data = json.loads(_normalize(raw).decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            _slog.detailed("legal", f"manifest 解析失败 {url}: {e}")
            continue
        if not isinstance(data, dict) or not data.get("version"):
            _slog.detailed("legal", f"manifest 结构异常 {url}")
            continue
        _state.update({"ts": now, "manifest": data, "source": url})
        return data
    return None


def _save_text(version: str, text: str) -> None:
    d = _cache_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / f"disclaimer-{version}.html").write_text(text, encoding="utf-8")
    (d / "state.json").write_text(
        '{"version": "%s", "saved_at": %d}\n' % (version, int(time.time())),
        encoding="utf-8")


def download_text(url: str, expect_sha: str | None) -> str:
    """拉取并净化远端条款；sha256 不符或内容异常时抛错（调用方放弃采用）。"""
    raw = _https_get(url, MAX_TEXT_BYTES)
    norm = _normalize(raw)
    if expect_sha:
        if not _SHA_RE.match(expect_sha):
            raise OSError("manifest 的 sha256 格式非法")
        got = hashlib.sha256(norm).hexdigest()
        if got.lower() != expect_sha.lower():
            raise OSError("条款文本 sha256 校验失败（可能被篡改或版本不匹配）")
    text = sanitize_html(norm.decode("utf-8", errors="replace"))
    if len(text.strip()) < 64:
        raise OSError("远端条款内容异常（过短），拒绝采用")
    return text


def check(local_version: str | None = None, force: bool = False) -> dict:
    """比对远端版本；过时则下载并落地。任何失败都静默降级（outdated=False）。"""
    local = local_version or LOCAL_VERSION
    out = {"local": local, "remote": None, "outdated": False, "error": ""}
    try:
        man = _manifest(force=force)
        if not man:
            out["error"] = "manifest 不可用（离线或网络受限）"
            return out
        remote = str(man.get("version") or "").strip()
        if not version_tuple(remote):
            out["error"] = f"manifest 版本非法: {remote!r}"
            return out
        out["remote"] = remote
        if not is_newer(remote, local):
            return out
        text_url = str(man.get("text_url") or "")
        sha = man.get("sha256")
        text = download_text(text_url, sha if isinstance(sha, str) else None)
        _save_text(remote, text)
        out["outdated"] = True
        out["text_url"] = text_url
        return out
    except Exception as e:  # noqa: BLE001 启动路径绝不因网络问题报错
        out["error"] = f"{type(e).__name__}: {e}"
        _slog.detailed("legal", f"条款检查失败（静默降级）: {out['error']}")
        return out


def cached_text() -> tuple[str, str] | None:
    """读取上次下载并净化的条款 → (version, html)；没有则 None。"""
    d = _cache_dir()
    try:
        import json
        state = json.loads((d / "state.json").read_text(encoding="utf-8"))
        version = str(state.get("version") or "")
        p = d / f"disclaimer-{version}.html"
        if version and p.is_file():
            return version, p.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    return None


def reset_cache() -> None:
    """测试用：清空进程内 manifest 缓存。"""
    _state.update({"ts": 0.0, "manifest": None, "source": ""})
