"""微信朋友圈 CDN 媒体获取与解密。

实现思路：**不依赖微信本地缓存，直接从 CDN 下载**。
本模块为纯 Python 实现，零第三方依赖。

## 为什么不用微信本地缓存

微信**不落盘**「动态 → 本地缓存文件名」的映射（该映射只在客户端内存里）。
实测证据（见 docs/sns-research-2026-09-29.md）：
- 缓存文件名与 XML 的 ``url@md5`` 属性**统计独立**（前 4 位重合 113 vs 随机期望 114.61）
- 32 个解密库 / 596 张表全字段零命中
- 本地缓存只覆盖 **19%** 的图片（微信只缓存浏览过的）

因此正确解法是：**用 XML 里的 URL 直接下载**。

## 关键实现要点

1. **URL 重构**（``build_media_url``）::

       http:// → https://
       图片：/150|/200|/480 → /0        （取原图）
       追加 ?token=<token属性>&idx=1    （▲️ 缺这个参数会 400）

   注意 ``url`` 元素有两个 token：**路径里的**和**``token`` 属性**，两者不同，
   必须用属性值做查询参数。

2. **请求头**：``User-Agent: MicroMessenger Client``（关键）

3. **解密**：响应头 ``x-enc: 1`` 表示加密。用 ``url@key`` 属性（纯十进制数）
   作为 ISAAC64 种子生成密钥流，逐字节 XOR。见 ``sns_isaac64``。

4. **缓存键**：``md5(normalize_cache_url(url))`` —— **去掉 token/idx**，
   因为 token 每次都变但资源是同一个。（若直接用完整 URL 的 md5，
   token 一变缓存就会全部失效。）

5. **表情评论**走另一条路：``encrypt_url`` + ``aes_key`` → **AES-GCM**
   （nonce 在尾部 12 字节的格式优先）。
"""
from __future__ import annotations

import gzip
import hashlib
import logging
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.request
import zlib
from pathlib import Path
from urllib.parse import urlsplit, parse_qsl, urlencode

from . import sns_isaac64 as isaac

# 落到 logs/siwx.log 的 logger（server 里给它挂了 RotatingFileHandler）。
# 用标准 logging 而不是 siwx.logger：前者是**持久化文件**，进程重启后
# 「运行日志」页（/api/logs 会 tail 该文件）依然能看到失败原因。
_file_log = logging.getLogger("siwx")

# 微信客户端的 UA —— 缺了会被 CDN 拒绝
WECHAT_UA = "MicroMessenger Client"

# 下载时的通用请求头
DEFAULT_HEADERS = {
    "User-Agent": WECHAT_UA,
    "Accept": "*/*",
    "Accept-Encoding": "gzip, deflate",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Connection": "keep-alive",
}

# 图片尺寸档位 → 原图
_QUALITY_RE = re.compile(r"/(150|200|480)(?=$|\?)")

_IMAGE_SIGS = (
    (b"\xff\xd8\xff", "jpg", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "png", "image/png"),
    (b"GIF87a", "gif", "image/gif"),
    (b"GIF89a", "gif", "image/gif"),
    (b"BM", "bmp", "image/bmp"),
)


def detect_mime(data: bytes):
    """按魔数判断 (ext, mime)；无法识别返回 (None, None)。"""
    for sig, ext, mime in _IMAGE_SIGS:
        if data.startswith(sig):
            return ext, mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    if len(data) > 12 and data[4:8] == b"ftyp":
        win = data[8:64].lower()
        if b"avif" in win or b"avis" in win:
            return "avif", "image/avif"
        if any(x in win for x in (b"heic", b"heix", b"hevc", b"mif1", b"msf1")):
            return "heic", "image/heic"
        return "mp4", "video/mp4"
    return None, None


def is_video_url(url: str) -> bool:
    """是否为视频 URL（排除 vweixinthumb 缩略图域名）。"""
    if not url:
        return False
    if "vweixinthumb" in url:
        return False
    return ("snsvideodownload" in url) or ("video" in url) or url.endswith(".mp4")


# 允许代理下载的域名后缀 —— 只放微信/腾讯自家 CDN。
# 朋友圈 XML 里的媒体一定是这些域名；`b23.tv` / 网易云 / B 站直播这种外链卡片
# 不是媒体，既下不下来，也不该让 `/api/sns/media` 变成任意 URL 的代理（SSRF）。
#
# ▲️ `tc.qq.com` 不能漏：视频号封面走 `wxapp.tc.qq.com`（本机实测 1606 个），
# 漏了会让所有视频号卡片变破图；`wechat.com` 用于 `snsvideo.c2c.wechat.com`。
_CDN_SUFFIXES = ("qpic.cn", "qlogo.cn", "video.qq.com", "tc.qq.com",
                 "weixin.qq.com", "weixin.com", "wechat.com", "gtimg.com")


def is_wechat_cdn(url: str) -> bool:
    """URL 是否属于微信/腾讯 CDN（媒体可下载域）。"""
    if not url:
        return False
    try:
        host = urlsplit(url).netloc.split("@")[-1].rsplit(":", 1)[0].lower()
    except ValueError:
        return False
    if not host:
        return False
    return any(host == s or host.endswith("." + s) for s in _CDN_SUFFIXES)


def safe_url(url: str) -> str:
    """日志用 URL：**去掉 query**（token 是凭据，不进日志）。"""
    if not url:
        return ""
    try:
        u = urlsplit(url)
        return f"{u.netloc}{u.path}"
    except ValueError:
        return url.split("?", 1)[0]


# ── URL 构造 ────────────────────────────────────────────────────────

def build_media_url(url: str, token: str | None = None,
                    is_video: bool | None = None) -> str:
    """按微信 CDN 的规则重构媒体 URL。

    :param url:      XML 里的 ``<url>`` 文本
    :param token:    XML 里 ``<url token="...">`` 属性值（**必须**，否则 400）
    :param is_video: None 时自动判断
    """
    if not url:
        return url
    if is_video is None:
        is_video = is_video_url(url)

    fixed = url.replace("http://", "https://", 1)

    if not is_video:
        # 图片：把缩略图档位换回原图
        path, sep, query = fixed.partition("?")
        path = _QUALITY_RE.sub("/0", path)
        fixed = path + (sep + query if sep else "")

    if not token:
        return fixed

    # 去掉已有的 token / idx，再统一追加
    path, sep, query = fixed.partition("?")
    if sep:
        kept = [kv for kv in query.split("&")
                if not kv.startswith("token=") and not kv.startswith("idx=")]
        fixed = path + ("?" + "&".join(kept) if kept else "")

    connector = "&" if "?" in fixed else "?"
    return f"{fixed}{connector}token={token}&idx=1"


def normalize_cache_url(url: str) -> str:
    """缓存键用的 URL 规范化：**去掉 token / idx 与 scheme**。

    token 每次请求都变，但指向同一份资源 —— 不规范化会导致缓存永久失效。
    """
    if not url:
        return url
    try:
        u = urlsplit(url)
        q = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True)
             if k not in ("token", "idx")]
        query = urlencode(q)
        # 规范化结果：host + path + 其余 query（不带 scheme）
        return f"{u.netloc}{u.path}{'?' + query if query else ''}"
    except ValueError:
        return re.sub(r"([?&])(?:token|idx)=[^&]*", r"\1", url).rstrip("?&")


def cache_key(url: str) -> str:
    """媒体缓存键：``md5(normalize_cache_url(url))``。"""
    return hashlib.md5(normalize_cache_url(url).encode()).hexdigest()


# ── 下载 ────────────────────────────────────────────────────────────

# 审计 D2：单次下载的字节上限。CDN 返回异常超大响应（或被篡改）时，
# 不再把整包读进内存——超限立即失败，reason=too-large。
MAX_MEDIA_BYTES = 512 * 1024 * 1024
# 审计 D1：sns_media 磁盘缓存总预算。与 media.py 的 128MB（_IMG_CACHE_MAX_BYTES）
# 是两套口径：那边保的是进程 RSS（聊天图片解码后的内存 LRU），这里保的是磁盘
# 占用；朋友圈媒体含视频，单文件就可达数百 MB，磁盘预算放 512MB。
SNS_MEDIA_CACHE_MAX_BYTES = 512 * 1024 * 1024
# 审计 D2：超过该大小的成功结果不再整包塞进 HTTP 响应体，改由
# /api/sns/media 走缓存文件 send_file(conditional=True) 流式吐出
# （大视频整包 Response 会把文件按在内存里直到客户端传完）。
MEDIA_INLINE_MAX_BYTES = 8 * 1024 * 1024
# 网络读与文件分块解密的块大小
_DOWNLOAD_CHUNK = 1024 * 1024


class MediaTooLargeError(Exception):
    """审计 D2：响应体超过 MAX_MEDIA_BYTES。``size`` 为已读到的字节数。"""

    def __init__(self, size: int):
        self.size = size
        super().__init__(f"媒体超过 {MAX_MEDIA_BYTES // 1048576}MB 下载上限")


class OffsiteRedirectError(Exception):
    """审计 D3：重定向落地到非微信 CDN 域（fetch_media 转成 reason=offsite-redirect）。"""

    def __init__(self, url: str):
        self.url = url
        super().__init__(f"重定向离开微信 CDN：{safe_url(url)}")


class _CDNRedirectGuard(urllib.request.HTTPRedirectHandler):
    """审计 D3：urlopen 默认跟随重定向且不复校落地 host。

    is_wechat_cdn() 只校验了请求 URL 本身；CDN 一旦 302 到外域，下载就会
    跟出去。这里在每次跳转前对新 URL 复跑白名单，不过则抛 OffsiteRedirectError。
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_wechat_cdn(newurl):
            raise OffsiteRedirectError(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _decompress(raw: bytes, encoding: str | None) -> bytes:
    if not encoding:
        return raw
    enc = encoding.lower()
    try:
        if "gzip" in enc:
            return gzip.decompress(raw)
        if "deflate" in enc:
            try:
                return zlib.decompress(raw)
            except zlib.error:
                return zlib.decompress(raw, -zlib.MAX_WBITS)
    except (OSError, zlib.error):
        # 审计 §4.7 方案①：解压失败静默 return raw，之后会被误报成 undecodable；
        # 至少在日志里留个真实方向（_decompress 不持有 url 上下文，按时间戳对照）
        try:
            from . import logger as _ring
            _ring.detailed("sns",
                           f"[媒体] 解压失败 enc={enc} got={len(raw)}B（按原始数据处理）")
        except Exception:  # noqa: BLE001  日志永远不能影响下载
            pass
        return raw
    return raw


def fetch(url: str, timeout: float = 15.0, ctx=None) -> tuple[bytes, dict]:
    """下载 URL，返回 (body, headers)。body 已解压。

    审计 D2：响应体按 ``_DOWNLOAD_CHUNK`` 分块读取（累计超过
    ``MAX_MEDIA_BYTES`` 抛 MediaTooLargeError），不再无条件整包 read；
    审计 D3：重定向由 ``_CDNRedirectGuard`` 逐跳复校域名。
    """
    # 曾默认关闭 TLS 校验（check_hostname=False + CERT_NONE），生产链路
    # （/api/sns/media、/api/sns/emoji、贴纸、朋友圈导出）全走这里 —— 中间人
    # 可替换 CDN 返回的任意字节。create_default_context() 本身就校验证书，
    # 显式传 ctx 的调用方（诊断脚本）仍可自定。
    if ctx is None:
        ctx = ssl.create_default_context()
    req = urllib.request.Request(url, headers=DEFAULT_HEADERS)
    # build_opener 传入自定义 HTTPSHandler(context=ctx) 保持既有 TLS 校验；
    # _CDNRedirectGuard 是 HTTPRedirectHandler 的子类，会顶掉默认的跟随器。
    opener = urllib.request.build_opener(
        _CDNRedirectGuard(), urllib.request.HTTPSHandler(context=ctx))
    with opener.open(req, timeout=timeout) as resp:
        headers = {k.lower(): v for k, v in resp.headers.items()}
        # Content-Length 保险丝：声明就超限的直接拒，不白下几百 MB
        cl = headers.get("content-length", "")
        if cl.isdigit() and int(cl) > MAX_MEDIA_BYTES:
            raise MediaTooLargeError(int(cl))
        parts: list[bytes] = []
        total = 0
        while True:
            chunk = resp.read(_DOWNLOAD_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_MEDIA_BYTES:
                raise MediaTooLargeError(total)
            parts.append(chunk)
    return _decompress(b"".join(parts), headers.get("content-encoding")), headers


# ── 解密 ────────────────────────────────────────────────────────────

def decrypt_isaac(data: bytes, key: str | int) -> bytes:
    """ISAAC64 流解密（XOR）。

    ``key`` 来自 XML 的 ``url@key`` 属性，是十进制数字字符串。
    """
    ks = isaac.keystream(int(str(key).strip()), len(data))
    return bytes(a ^ b for a, b in zip(data, ks))


def decrypt_isaac_file(src, dst, key: str | int):
    """审计 D2：大文件按块解密 ``src`` → ``dst``，密钥流与明文不整包入内存。

    与 decrypt_isaac 逐字节一致：``Isaac64.keystream`` 每次调用按 8 字节
    取数、**丢弃 u64 尾部余量**，分块调用会错位——这里按序消费同一个
    实例并用缓冲区把未用完的密钥流接到下一块（有测试钉死逐字节一致）。
    成功后原子改名落 ``dst``；失败清理临时文件后原样抛出。
    """
    it = isaac.Isaac64(int(str(key).strip()))
    ks_buf = bytearray()

    def _ks(n: int) -> bytes:
        # 注意用 extend 而不是 +=：后者是赋值语句，会把闭包变量 ks_buf
        # 变成 _ks 的局部名，触发 UnboundLocalError（回归测试抓过）
        while len(ks_buf) < n:
            ks_buf.extend(it.next_u64().to_bytes(8, "big"))
        out = bytes(ks_buf[:n])
        del ks_buf[:n]
        return out

    src, dst = Path(src), Path(dst)
    tmp = dst.with_suffix(dst.suffix + ".part")
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        with open(src, "rb") as fin, open(tmp, "wb") as fout:
            while True:
                chunk = fin.read(_DOWNLOAD_CHUNK)
                if not chunk:
                    break
                fout.write(bytes(a ^ b for a, b in zip(chunk, _ks(len(chunk)))))
        os.replace(tmp, dst)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass  # 临时文件清理失败不追：原异常照抛，残留碎片由缓存淘汰兜底
        raise
    return dst


# 微信对 CDN 视频（snsvideodownload / encfilekey 类）只加密前 128KB，其余是明文。
# 实测边界：解密 131071/131072 字节时 ffmpeg 解码 0 错误；自 131073 起开始出错，
# 说明后半段若是明文再被 XOR 一遍就会被打乱 —— 表现即「mp4 只有前 1 秒能播」。
VIDEO_ENC_HEAD = 131072

# 视频缓存版本号。修复「整文件 XOR」缺陷后必须让旧缓存失效：老版本写进
# sns_media 的 mp4 是后段被多 XOR 一遍的坏文件，缓存命中会直接返回，导致
# 换了新 exe 仍然「只有前 1 秒能播」。视频缓存名加前缀，旧文件自然不再命中；
# 图片解密逻辑未变，文件名保持原样，避免无谓重下。
VIDEO_CACHE_TAG = "v2"


def decrypt_media(data: bytes, key: str | int) -> bytes:
    """按媒体类型解密朋友圈 CDN 资源（图片整文件加密，视频只加密前 128KB）。"""
    if len(data) <= VIDEO_ENC_HEAD:
        # 不超过 128KB：无论图片还是视频都是「全文件」范围，解一次即可
        return decrypt_isaac(data, key)
    dec_head = decrypt_isaac(data[:VIDEO_ENC_HEAD], key)
    _, mime = detect_mime(dec_head)
    if mime and mime.startswith("video"):
        return dec_head + data[VIDEO_ENC_HEAD:]
    # 图片/其他类型：仍按整文件 XOR
    return decrypt_isaac(data, key)


def _aes_gcm_key_tries(aes_key: str):
    """表情 AES 密钥的候选解释（5 种常见变体，逐个尝试）。"""
    from Crypto.Cipher import AES  # noqa: F401  (延迟导入，仅在需要时用)
    tries = []
    hexs = re.sub(r"\s", "", aes_key or "")
    if len(hexs) >= 32 and re.fullmatch(r"[0-9a-fA-F]+", hexs):
        try:
            tries.append(bytes.fromhex(hexs[:32]))
        except ValueError:
            pass  # 非偶数长度等非法 hex：跳过该候选，后面还有纯文本候选
        tries.append(hexs[:32].encode())
    if len(aes_key) >= 16:
        tries.append(aes_key.encode()[:16])
    tries.append(hashlib.md5(aes_key.encode()).digest())
    try:
        import base64
        b = base64.b64decode(aes_key)
        if len(b) >= 16:
            tries.append(b[:16])
    except Exception:
        pass  # 不是合法 base64：跳过该候选形态，密钥尝试列表照常返回
    # 去重保序
    seen, out = set(), []
    for k in tries:
        if k not in seen:
            seen.add(k)
            out.append(k)
    return out


def decrypt_emoji_aes(enc: bytes, aes_key: str) -> bytes | None:
    """表情评论的 AES-GCM 解密。

    优先按「nonce 在尾部」的格式 ``[ciphertext][nonce 12B][tag 16B]`` 尝试，
    其次按「nonce = key 前 12 字节」。
    """
    from Crypto.Cipher import AES
    if len(enc) <= 16:
        return None

    def try_gcm(key: bytes, nonce: bytes, ct: bytes, tag: bytes):
        if len(key) not in (16, 32):
            return None
        try:
            cipher = AES.new(key, AES.MODE_GCM, nonce=nonce)
            cipher.update(b"")
            pt = cipher.decrypt_and_verify(ct, tag)
        except (ValueError, KeyError):
            return None
        if detect_mime(pt)[0]:
            return pt
        for fn in (zlib.decompress, gzip.decompress):
            try:
                d = fn(pt)
                if detect_mime(d)[0]:
                    return d
            except Exception:
                pass  # 两种解压都失败：按未压缩原文返回
        return pt

    keys = _aes_gcm_key_tries(aes_key)

    # 格式 A：nonce 在尾部
    if len(enc) > 28:
        ct, nonce, tag = enc[:-28], enc[-28:-16], enc[-16:]
        for k in keys:
            r = try_gcm(k, nonce, ct, tag)
            if r and detect_mime(r)[0]:
                return r

    # 格式 B：nonce = key 前 12 字节
    ct, tag = enc[:-16], enc[-16:]
    for k in keys:
        r = try_gcm(k, k[:12], ct, tag)
        if r and detect_mime(r)[0]:
            return r
    return None


# ── 磁盘缓存 ────────────────────────────────────────────────────────

# 审计 D1：enforce 的节流状态。同一目录两次全量扫描的最小间隔（秒）——
# 读路径零开销，只有写入后才可能触发扫描，避免导出逐张落盘时 O(n²) stat。
_ENFORCE_INTERVAL = 60.0
_ENFORCE_LOCK = threading.Lock()
_ENFORCE_LAST: "dict[str, float]" = {}


def _sns_cache_enforce(cache_dir, max_bytes: int = SNS_MEDIA_CACHE_MAX_BYTES,
                       force: bool = False) -> int:
    """审计 D1：把 sns_media 目录淘汰到磁盘预算内（按 mtime LRU，旧者先删）。

    递归扫描（emoji 子目录一并计入）；``.part`` 残片（崩溃留下的半截文件）
    见一个删一个。单文件本身就超预算时保留最新一个文件——删无可删，
    不能把刚下载的文件自己删掉。``force=True`` 跳过节流（测试与手动调用用）。

    :return: 删除的文件数
    """
    d = Path(cache_dir)
    if not d.is_dir():
        return 0
    key = str(d)
    with _ENFORCE_LOCK:
        if not force:
            last = _ENFORCE_LAST.get(key)
            if last is not None and time.monotonic() - last < _ENFORCE_INTERVAL:
                return 0
        _ENFORCE_LAST[key] = time.monotonic()
    files: list[tuple[float, int, Path]] = []   # (mtime, size, path)
    total = 0
    try:
        for p in d.rglob("*"):
            if not p.is_file():
                continue
            if p.suffix == ".part":
                try:
                    p.unlink()
                except OSError:
                    pass  # 残片清不掉不影响预算统计，下次扫描再试
                continue
            try:
                st = p.stat()
            except OSError:
                continue  # 并发删除的竞态：跳过该文件
            files.append((st.st_mtime, st.st_size, p))
            total += st.st_size
    except OSError:
        return 0  # 目录遍历失败（被并发清空等）：本轮放弃，等下次写入再扫
    if total <= max_bytes:
        return 0
    files.sort()                                 # mtime 旧者在前
    removed = 0
    for _mtime, size, p in files[:-1]:           # 最新一个保底不删
        if total <= max_bytes:
            break
        try:
            p.unlink()
        except OSError:
            continue  # 被占用删不掉：跳过，尽力而为，下一轮再补
        total -= size
        removed += 1
    return removed


def _atomic_write(path: Path, data: bytes) -> bool:
    """原子写：先写 .part 再 replace。"""
    tmp = path.with_suffix(path.suffix + ".part")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(data)
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass  # 临时文件清理失败不追：写盘失败已按 False 返回
        return False


def cached_path(cache_dir, url: str, ext: str | None = None,
                tag: str | None = None) -> Path | None:
    """缓存文件路径；``cache_dir`` 为空表示不启用缓存。"""
    if not cache_dir:
        return None
    d = Path(cache_dir)
    suffix = f".{ext}" if ext else ""
    name = f"{cache_key(url)}{suffix}"
    if tag:
        name = f"{tag}_{name}"
    return d / name


def read_cached(cache_dir, url: str, tag: str | None = None):
    """读取已缓存媒体，返回 (bytes, ext, mime)；未命中返回 None。"""
    d = Path(cache_dir) if cache_dir else None
    if not d or not d.is_dir():
        return None
    stem = f"{tag}_{cache_key(url)}" if tag else cache_key(url)
    for p in d.glob(f"{stem}.*"):
        if p.suffix == ".part":
            continue
        try:
            data = p.read_bytes()
        except OSError:
            # 审计 §4.7：读失败被当 miss 会触发重新下载（可恢复），detailed 即可
            try:
                from . import logger as _ring
                _ring.detailed("sns", f"[媒体] 缓存读取失败 file={p.name}")
            except Exception:  # noqa: BLE001
                pass
            return None
        ext = p.suffix.lstrip(".")
        mime = detect_mime(data)[1] or "application/octet-stream"
        return data, ext, mime
    return None


def cached_video_file(cache_dir, url: str) -> Path | None:
    """查找已落盘的视频缓存文件（含视频版本化命名），未命中返回 None。

    预览接口需要把文件交给 ``send_file`` 走 Range/206，不能整份读进内存，
    所以这里只回路径。必须与 :func:`read_cached` 用同一套命名，否则旧版
    「整文件 XOR」写下的坏 mp4 又会被预览直接吐出去。
    """
    if not cache_dir:
        return None
    d = Path(cache_dir)
    if not d.is_dir():
        return None
    stem = f"{VIDEO_CACHE_TAG}_{cache_key(url)}" if is_video_url(url) else cache_key(url)
    for p in d.glob(f"{stem}.*"):
        if p.suffix == ".part":
            continue
        if p.suffix.lower() in (".mp4", ".mov", ".webm"):
            return p
    return None


_QPIC_HOSTS = ("mmsns.qpic.cn", "shmmsns.qpic.cn", "szmmsns.qpic.cn")


def _host_candidates(url: str):
    """域名候选：原样优先，qpic 图片再加备用域名。

    ▲️ 只对 ``*.qpic.cn`` 做回退。视频走 ``*.video.qq.com``，把它塞给
    ``mmsns.qpic.cn`` 只会拿到 400 —— 旧实现对所有域名都回退，于是「视频
    下载成功但认不出来」的真实原因被后面这几个 400 **覆盖**，报出去的错误
    完全指错方向（实测血案）。
    """
    try:
        host = urlsplit(url).netloc
    except ValueError:
        return [url]
    out = [url]
    if host.endswith(".qpic.cn"):
        for alt in _QPIC_HOSTS:
            if alt != host:
                out.append(re.sub(r"//[^/]+/", f"//{alt}/", url, count=1))
    return out


# ── 对外主入口 ──────────────────────────────────────────────────────

def _log_media_failure(url: str, out: dict) -> None:
    """失败必须留痕 —— 这是「图挂了但日志里什么都没有」的根治点。

    日志页会 tail ``logs/siwx.log``，所以这里用标准 logging。
    注意别写 "Not Found"：``server._tail_app_log`` 会过滤掉含该字样的行。
    """
    _file_log.warning(
        "[sns-media] 下载失败 reason=%s status=%s hosts_tried=%s got=%sB err=%s url=%s",
        out.get("reason"), out.get("status"), out.get("hosts_tried"),
        out.get("got_bytes"), out.get("error"), safe_url(url))


def _log_media_ok(url: str, out: dict, tid=None, idx=None) -> None:
    """成功不写文件日志（一次翻页几十张图，会把「运行日志」冲爆）。

    走 ``siwx.logger.detailed``：只有用户把日志切到「详细模式」时才记录。
    审计 §4.7（agent-6 修正）：成功记录本身已存在，缺的是 tid/idx 归属维度——
    由调用方传入，不在 sns_export 侧重复打一条。
    """
    try:
        from . import logger as _ring
        _ring.detailed("sns", f"[媒体] 成功 tid={tid} idx={idx} "
                             f"ext={out.get('ext')} "
                             f"{len(out.get('data') or b'')}B "
                             f"encrypted={out.get('encrypted')} "
                             f"cached={out.get('cached')} url={safe_url(url)}")
    except Exception:  # noqa: BLE001  日志永远不能影响下载
        pass


def fetch_media(url: str, key: str | int | None = None,
                token: str | None = None,
                timeout: float = 15.0,
                cache_dir=None,
                hosts: int = 3,
                tid=None, idx=None) -> dict:
    """下载并按需解密一个朋友圈媒体资源（可选磁盘缓存 + 域名回退）。

    :param cache_dir: 媒体缓存目录；命中缓存时不再访问网络
    :param hosts:     最多尝试几个域名（微信 CDN 域名可能部分失效）
    :param tid/idx:   归属动态与媒体序号（仅用于日志定位，可选）
    :return: ``{ok, data, file, size, ext, mime, error, status, encrypted,
              cached, reason, hosts_tried, got_bytes}``
              超过 ``MEDIA_INLINE_MAX_BYTES`` 的大文件 ``data`` 为 None、
              ``file`` 指向磁盘缓存文件（调用方走 send_file 流式发送）。

    失败时 ``reason`` 是**机器可读**的分类（``not-cdn`` / ``empty-url`` /
    ``http-404`` / ``undecodable`` / ``too-large`` / ``offsite-redirect`` / ...），
    ``error`` 是给人看的中文说明。
    """
    out = {"ok": False, "data": None, "file": None, "size": 0,
           "ext": None, "mime": None,
           "error": None, "status": None, "encrypted": False, "cached": False,
           "reason": None, "hosts_tried": 0, "got_bytes": 0}

    if not url:
        out.update(error="缺少 URL", reason="empty-url")
        _log_media_failure(url, out)
        return out

    if not is_wechat_cdn(url):
        out.update(error="不是微信 CDN 地址（外链卡片不是可下载的媒体）",
                   reason="not-cdn")
        _log_media_failure(url, out)
        return out

    # 视频缓存带版本前缀：旧「整文件 XOR」时代的坏 mp4 不再命中（见 VIDEO_CACHE_TAG）
    ctag = VIDEO_CACHE_TAG if is_video_url(url) else None

    hit = read_cached(cache_dir, url, tag=ctag) if cache_dir else None
    if hit:
        data, ext, mime = hit
        out.update(ok=True, data=data, ext=ext, mime=mime, cached=True)
        _log_media_ok(url, out, tid=tid, idx=idx)
        return out

    # key="0" / "" 是占位值（sns._meta_attr 已归一化，这里再兜一层，
    # 避免旧数据/旧调用方把密文用密钥 0 解得面目全非）
    has_key = bool(key) and str(key).strip().isdigit() and str(key).strip() != "0"

    candidates = _host_candidates(build_media_url(url, token))[: max(1, hosts)]
    first_http_err = None      # 第一次 HTTP 错误：比最后一个域名的错误更可信
    undecodable = None         # 下载成功但认不出内容（最可能的真实原因）
    offsite = None             # 审计 D3：重定向被弹到非 CDN 域
    for target in candidates:
        out["hosts_tried"] += 1
        try:
            body, headers = fetch(target, timeout=timeout)
        except urllib.error.HTTPError as e:
            if first_http_err is None:
                first_http_err = (e.code, f"HTTP {e.code}")
            continue
        except MediaTooLargeError as e:
            # 同一资源的镜像域名不会更小，换域名重试没有意义，直接失败
            out["got_bytes"] = e.size
            out.update(error=f"媒体超过 {MAX_MEDIA_BYTES // 1048576}MB 下载上限，已中止",
                       reason="too-large")
            _log_media_failure(url, out)
            return out
        except OffsiteRedirectError as e:
            offsite = offsite or e     # 换个域名也许能成，先记下，试完统一上报
            continue
        except Exception as e:  # noqa: BLE001
            if first_http_err is None:
                first_http_err = (None, f"{type(e).__name__}: {e}")
            continue

        out["got_bytes"] = len(body)
        x_enc = str(headers.get("x-enc", "")).strip()
        ext, mime = detect_mime(body)
        need = (x_enc == "1" or ext is None) and has_key
        if need:
            try:
                if cache_dir and len(body) > MEDIA_INLINE_MAX_BYTES:
                    # 先判视频前 128KB 边界（视频尾部是明文，整文件 XOR 会破坏后半段）；
                    # 非视频大文件走分块落盘解密，避免 3 倍内存峰值（审计 D2）。
                    dec_head = decrypt_isaac(body[:VIDEO_ENC_HEAD], key) if len(body) > VIDEO_ENC_HEAD else None
                    _, head_mime = detect_mime(dec_head) if dec_head is not None else (None, None)
                    if head_mime and head_mime.startswith("video"):
                        body = dec_head + body[VIDEO_ENC_HEAD:]
                    else:
                        raw = Path(cache_dir) / f"{cache_key(url)}.raw"
                        dec = None
                        try:
                            raw.parent.mkdir(parents=True, exist_ok=True)
                            raw.write_bytes(body)
                            dec = decrypt_isaac_file(raw, raw.with_suffix(".dec"), key)
                            body = dec.read_bytes()
                        finally:
                            raw.unlink(missing_ok=True)
                            if dec is not None:
                                dec.unlink(missing_ok=True)
                else:
                    body = decrypt_media(body, key)
                out["encrypted"] = True
                ext, mime = detect_mime(body)
            except Exception as e:  # noqa: BLE001
                undecodable = f"解密失败：{type(e).__name__}: {e}"
                continue

        if ext is None:
            # 下载本身是成功的（拿到了 N 字节），只是内容认不出来。
            # 这种情况**不能**被后续域名的 400/404 覆盖，否则报错方向全错。
            why = ("无可用密钥，密文解不开" if not has_key
                   else "解密后仍不是已知图片/视频格式（key 可能不匹配）")
            undecodable = (f"已下载 {len(body)}B 但{why}"
                           f"（x-enc={x_enc or '无'}，头部={body[:12]!r}）")
            continue

        cache_file = None
        if cache_dir:
            cp = cached_path(cache_dir, url, ext, tag=ctag)
            # 审计 §4.7：_atomic_write 失败返回 False，此前被静默忽略
            if not _atomic_write(cp, body):
                try:
                    from . import logger as _ring
                    _ring.detailed(
                        "sns",
                        f"[媒体] 缓存写入失败 tid={tid} idx={idx} "
                        f"file={cp.name if cp else '?'} url={safe_url(url)}")
                except Exception:  # noqa: BLE001
                    pass
            else:
                cache_file = cp
                # 审计 D1：写入后把磁盘缓存压回预算内（内部按目录节流）
                _sns_cache_enforce(cache_dir)
        if cache_file is not None and len(body) > MEDIA_INLINE_MAX_BYTES:
            # 审计 D2：大文件不再随响应整包驻留内存——交给 /api/sns/media
            # 走缓存文件 send_file(conditional=True) 流式发送（支持 Range）
            out.update(ok=True, data=None, file=str(cache_file),
                       size=len(body), ext=ext, mime=mime)
            _log_media_ok(url, out, tid=tid, idx=idx)
            return out
        out.update(ok=True, data=body, ext=ext, mime=mime)
        _log_media_ok(url, out, tid=tid, idx=idx)
        return out

    if undecodable:
        out.update(error=undecodable, reason="undecodable")
    elif offsite:
        out.update(error=f"重定向到非微信 CDN 域（{safe_url(offsite.url)}），已拒绝下载",
                   reason="offsite-redirect")
    elif first_http_err:
        out["status"], out["error"] = first_http_err
        out["reason"] = f"http-{first_http_err[0]}" if first_http_err[0] else "network"
    else:
        out.update(error="下载失败", reason="unknown")
    _log_media_failure(url, out)
    return out


def strip_wechat_tail(body: bytes) -> bytes:
    """去掉微信在图片末尾附加的 24 字节（``75f0d33c`` + 4 字节 0 + 自校验 md5）。

    实测 256/256 样本成立；无该尾部时原样返回。顺带可用于校验解密正确性。
    """
    i = body.rfind(b"\xff\xd9")
    if i < 0:
        return body
    tail = body[i + 2:]
    if len(tail) == 24 and tail[:4] == b"\x75\xf0\xd3\x3c":
        return body[:i + 2]
    return body


# ── 评论表情 ────────────────────────────────────────────────────────

def fetch_emoji(emoji: dict, cache_dir=None, timeout: float = 12.0) -> dict:
    """获取评论表情。

    **实测关键**：``sns_emoji_data/url`` 返回的就是**明文图片**
    （GIF / PNG / JPEG 直接可读），**不需要** AES 解密。

    ``encrypt_url`` + ``aes_key`` 只是备用路径 —— 仅当明文 url 不可用时才尝试，
    且需要 AES-GCM 解密（``decrypt_emoji_aes``，该路径**尚无真实样本验证**）。

    :param emoji: ``sns.parse_timeline`` 产出的 emoji dict
    :return: ``{ok, data, ext, mime, error, via}``
    """
    out = {"ok": False, "data": None, "ext": None, "mime": None,
           "error": None, "via": None}

    # 1) 明文 url（实测可用，优先）
    plain = (emoji or {}).get("url") or ""
    if plain:
        key = cache_key(plain)
        hit = read_cached(cache_dir, plain) if cache_dir else None
        if hit:
            data, ext, mime = hit
            return {**out, "ok": True, "data": data, "ext": ext, "mime": mime, "via": "cache"}
        try:
            body, _h = fetch(plain, timeout=timeout)
            ext, mime = detect_mime(body)
            if ext:
                if cache_dir:
                    _atomic_write(cached_path(cache_dir, plain, ext), body)
                    _sns_cache_enforce(cache_dir)   # 审计 D1：写入后维持预算
                return {**out, "ok": True, "data": body, "ext": ext, "mime": mime, "via": "plain"}
        except Exception as e:  # noqa: BLE001
            out["error"] = f"plain: {type(e).__name__}: {e}"

    # 2) encrypt_url + aes_key（备用；未经验证）
    enc_url = (emoji or {}).get("encrypt_url") or ""
    aes_key = (emoji or {}).get("aes_key") or ""
    if enc_url and aes_key:
        try:
            body, _h = fetch(enc_url, timeout=timeout)
            ext, mime = detect_mime(body)
            if not ext:
                pt = decrypt_emoji_aes(body, aes_key)
                if pt:
                    body = pt
                    ext, mime = detect_mime(body)
            if ext:
                if cache_dir:
                    _atomic_write(cached_path(cache_dir, enc_url, ext), body)
                    _sns_cache_enforce(cache_dir)   # 审计 D1：写入后维持预算
                return {**out, "ok": True, "data": body, "ext": ext, "mime": mime, "via": "encrypt"}
        except Exception as e:  # noqa: BLE001
            out["error"] = (out["error"] or "") + f" | encrypt: {type(e).__name__}: {e}"

    out["error"] = out["error"] or "表情获取失败"
    _file_log.warning("[sns-emoji] 获取失败 url=%s err=%s",
                      safe_url(plain or enc_url), out["error"])
    return out
