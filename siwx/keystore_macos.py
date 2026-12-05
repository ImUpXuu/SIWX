"""macOS 密钥库加密（M1）：Keychain 包裹文件密钥 + AES-256-GCM。

Windows 用 DPAPI 保护 `keystore.bin`；macOS 没有 DPAPI 等价物，此前是
**明文 JSON + 0600**（任何能读用户目录的进程都能拿走全部数据库密钥）。
本模块用 Security.framework 的 Keychain 存放一个 32 字节随机「文件密钥」
（`kSecAttrAccessibleWhenUnlockedThisDeviceOnly`：不同步 iCloud、不迁移到
其他设备），再用它加密整份密钥库，语义上对应 Windows 的 DPAPI。

文件格式 `SIWXKEY2`：

    [8B  magic "SIWXKEY2"]
    [1B  mode]        1 = macOS Keychain
    [1B  version]     1
    [12B nonce]
    [u32 密文长度 LE]
    [AES-256-GCM 密文 + 16B tag]
    AAD = magic ‖ mode ‖ version

设计约束（仓库红线）：不引入需要编译工具链或外部二进制的依赖。
因此这里只用标准库 `ctypes` 直连系统框架，AES-GCM 复用已有的 pycryptodome。

安全边界（与 DPAPI 对齐）：

- 同机其他用户解不开（Keychain 项属于当前登录用户）；
- 把 `keystore.bin` 拷到别的机器解不开（`ThisDeviceOnly` 不随 iCloud/迁移走）；
- **同一用户下运行的进程仍可请求 Keychain**（与 DPAPI 一样，对当前用户透明）；
  需要更强隔离时后续可加 `kSecAccessControl` + Touch ID（M3，另做）。

可用性自检：第一次使用时写入/读回/删除一条临时 Keychain 项；任何一步失败
（Keychain 被锁、无 GUI 会话、框架加载失败）都判定为不可用，调用方回退到
旧行为（明文 0600），不会把用户锁死在读不出密钥的状态。
`SIWX_KEYCHAIN_DISABLE=1` 可强制关闭（测试/排障用）。
"""
from __future__ import annotations

import ctypes
import ctypes.util
import os
import sys

from Crypto.Cipher import AES

MAGIC = b"SIWXKEY2"
MODE_KEYCHAIN = 1
VERSION = 1
KEY_LEN = 32
NONCE_LEN = 12
TAG_LEN = 16
AAD = MAGIC + bytes([MODE_KEYCHAIN, VERSION])

SERVICE = "com.siwx.keystore"
ACCOUNT = "keystore-default"

# kCFStringEncodingUTF8
_UTF8 = 0x08000100
# OSStatus
_ERR_SUCCESS = 0
_ERR_ITEM_NOT_FOUND = -25300
_ERR_DUPLICATE_ITEM = -25299


# ── 纯函数：格式与加解密（可在任意平台测试）──────────────────────────

def is_encrypted(blob: bytes) -> bool:
    """数据是否为 SIWXKEY2 密文（否则视为旧版明文 JSON）。"""
    return bool(blob) and blob[:len(MAGIC)] == MAGIC


def encrypt_with_key(data: bytes, key: bytes) -> bytes:
    if len(key) != KEY_LEN:
        raise ValueError("文件密钥长度必须是 32 字节")
    nonce = os.urandom(NONCE_LEN)
    cipher = AES.new(key, AES.MODE_GCM, nonce=nonce)
    cipher.update(AAD)
    ct, tag = cipher.encrypt_and_digest(data)
    return (MAGIC + bytes([MODE_KEYCHAIN, VERSION]) + nonce
            + len(ct).to_bytes(4, "little") + ct + tag)


def decrypt_with_key(blob: bytes, key: bytes) -> bytes:
    if not is_encrypted(blob):
        raise ValueError("不是 SIWXKEY2 密文")
    if len(key) != KEY_LEN:
        raise ValueError("文件密钥长度必须是 32 字节")
    head = len(MAGIC)
    mode = blob[head]
    version = blob[head + 1]
    if mode != MODE_KEYCHAIN or version != VERSION:
        raise ValueError(f"不支持的密钥库格式 mode={mode} version={version}")
    off = head + 2
    nonce = blob[off:off + NONCE_LEN]
    off += NONCE_LEN
    ct_len = int.from_bytes(blob[off:off + 4], "little")
    off += 4
    ct = blob[off:off + ct_len]
    tag = blob[off + ct_len:off + ct_len + TAG_LEN]
    if len(nonce) != NONCE_LEN or len(tag) != TAG_LEN or len(ct) != ct_len:
        raise ValueError("密钥库密文被截断或损坏")
    cipher = AES.new(key, AES.MODE_GCM, nonce=nonce)
    cipher.update(AAD)
    try:
        return cipher.decrypt_and_verify(ct, tag)
    except ValueError as e:
        raise ValueError("密钥库校验失败（密钥不对或文件被篡改）") from e


# ── Keychain 后端（Security.framework，仅 macOS）────────────────────

class _SecurityKeychain:
    """ctypes 直连 Security.framework 的最小实现（只做 generic password）。"""

    def __init__(self):
        self._cf = ctypes.CDLL(
            ctypes.util.find_library("CoreFoundation")
            or "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        self._sec = ctypes.CDLL(
            ctypes.util.find_library("Security")
            or "/System/Library/Frameworks/Security.framework/Security")
        self._bind()

    # -- 符号与原型 ---------------------------------------------------
    def _bind(self):
        cf, sec = self._cf, self._sec

        def sym(lib, name):
            return ctypes.c_void_p.in_dll(lib, name)

        class _Callbacks(ctypes.Structure):
            _fields_ = [(f"p{i}", ctypes.c_void_p) for i in range(6)]

        self.k_cf_boolean_true = sym(cf, "kCFBooleanTrue")
        self.kcb_keys = _Callbacks.in_dll(cf, "kCFTypeDictionaryKeyCallBacks")
        self.kcb_vals = _Callbacks.in_dll(cf, "kCFTypeDictionaryValueCallBacks")

        self.k_class = sym(sec, "kSecClass")
        self.k_class_generic = sym(sec, "kSecClassGenericPassword")
        self.k_attr_service = sym(sec, "kSecAttrService")
        self.k_attr_account = sym(sec, "kSecAttrAccount")
        self.k_value_data = sym(sec, "kSecValueData")
        self.k_return_data = sym(sec, "kSecReturnData")
        self.k_match_limit = sym(sec, "kSecMatchLimit")
        self.k_match_one = sym(sec, "kSecMatchLimitOne")
        self.k_attr_accessible = sym(sec, "kSecAttrAccessible")
        self.k_accessible = sym(sec, "kSecAttrAccessibleWhenUnlockedThisDeviceOnly")
        self.k_sec_random_default = sym(sec, "kSecRandomDefault")

        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p,
                                                 ctypes.c_uint32]
        cf.CFDataCreate.restype = ctypes.c_void_p
        cf.CFDataCreate.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long]
        cf.CFDataGetLength.restype = ctypes.c_long
        cf.CFDataGetLength.argtypes = [ctypes.c_void_p]
        cf.CFDataGetBytePtr.restype = ctypes.POINTER(ctypes.c_ubyte)
        cf.CFDataGetBytePtr.argtypes = [ctypes.c_void_p]
        cf.CFDictionaryCreate.restype = ctypes.c_void_p
        cf.CFDictionaryCreate.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_long, ctypes.POINTER(_Callbacks), ctypes.POINTER(_Callbacks)]
        cf.CFRelease.argtypes = [ctypes.c_void_p]

        sec.SecItemAdd.restype = ctypes.c_int32
        sec.SecItemAdd.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        sec.SecItemCopyMatching.restype = ctypes.c_int32
        sec.SecItemCopyMatching.argtypes = [ctypes.c_void_p,
                                            ctypes.POINTER(ctypes.c_void_p)]
        sec.SecItemDelete.restype = ctypes.c_int32
        sec.SecItemDelete.argtypes = [ctypes.c_void_p]
        sec.SecRandomCopyBytes.restype = ctypes.c_int32
        sec.SecRandomCopyBytes.argtypes = [ctypes.c_void_p, ctypes.c_size_t,
                                           ctypes.c_void_p]

    # -- CoreFoundation 小工具 ---------------------------------------
    def _cfstr(self, text: str):
        return self._cf.CFStringCreateWithCString(
            None, text.encode("utf-8"), _UTF8)

    def _cfdata(self, data: bytes):
        return self._cf.CFDataCreate(None, data, len(data))

    def _dict(self, pairs):
        keys = (ctypes.c_void_p * len(pairs))(*[k for k, _ in pairs])
        vals = (ctypes.c_void_p * len(pairs))(*[v for _, v in pairs])
        return self._cf.CFDictionaryCreate(
            None, keys, vals, len(pairs),
            ctypes.byref(self.kcb_keys), ctypes.byref(self.kcb_vals))

    def _release(self, *refs):
        for r in refs:
            if r:
                try:
                    self._cf.CFRelease(r)
                except Exception:
                    pass    # 兜底释放 CF 句柄，避免清理失败掩盖主路径异常

    # -- 公共操作 -----------------------------------------------------
    def get_with(self, service: str, account: str) -> bytes | None:
        svc = self._cfstr(service)
        acc = self._cfstr(account)
        d = self._dict([(self.k_class, self.k_class_generic),
                        (self.k_attr_service, svc),
                        (self.k_attr_account, acc),
                        (self.k_return_data, self.k_cf_boolean_true),
                        (self.k_match_limit, self.k_match_one)])
        result = ctypes.c_void_p()
        try:
            status = self._sec.SecItemCopyMatching(d, ctypes.byref(result))
            if status == _ERR_ITEM_NOT_FOUND:
                return None
            if status != _ERR_SUCCESS:
                raise OSError(f"SecItemCopyMatching 失败 status={status}")
            length = self._cf.CFDataGetLength(result)
            if length <= 0:
                return b""
            ptr = self._cf.CFDataGetBytePtr(result)
            return bytes(bytearray(ptr[:length]))
        finally:
            self._release(d, result, svc, acc)

    def set(self, service: str, account: str, data: bytes) -> None:
        # 先删后加：避免 errSecDuplicateItem，同时保证条目属性（accessible）正确
        self.delete(service, account)
        svc = self._cfstr(service)
        acc = self._cfstr(account)
        val = self._cfdata(data)
        item = self._dict([(self.k_class, self.k_class_generic),
                           (self.k_attr_service, svc),
                           (self.k_attr_account, acc),
                           (self.k_value_data, val),
                           (self.k_attr_accessible, self.k_accessible)])
        try:
            status = self._sec.SecItemAdd(item, None)
            if status != _ERR_SUCCESS:
                raise OSError(f"SecItemAdd 失败 status={status}")
        finally:
            self._release(item, svc, acc, val)

    def delete(self, service: str, account: str) -> None:
        svc = self._cfstr(service)
        acc = self._cfstr(account)
        q = self._dict([(self.k_class, self.k_class_generic),
                        (self.k_attr_service, svc),
                        (self.k_attr_account, acc)])
        try:
            status = self._sec.SecItemDelete(q)
            # 条目不存在是正常情况（首次保存前调用）
            if status not in (_ERR_SUCCESS, _ERR_ITEM_NOT_FOUND):
                raise OSError(f"SecItemDelete 失败 status={status}")
        finally:
            self._release(q, svc, acc)

    def random_bytes(self, n: int) -> bytes:
        buf = ctypes.create_string_buffer(n)
        status = self._sec.SecRandomCopyBytes(self.k_sec_random_default, n, buf)
        if status != _ERR_SUCCESS:
            raise OSError(f"SecRandomCopyBytes 失败 status={status}")
        return buf.raw


# ── 模块级门面（供 keystore.py 使用）─────────────────────────────────

_backend = None
_state = {"checked": False, "ok": False, "reason": ""}


def _disable_requested() -> bool:
    return os.environ.get("SIWX_KEYCHAIN_DISABLE", "").strip().lower() in (
        "1", "true", "yes", "on")


def _get_backend():
    global _backend
    if _backend is None:
        _backend = _SecurityKeychain()
    return _backend


def available() -> bool:
    """Keychain 是否可用（含一次性自检：写入/读回/删除临时项）。

    任何失败都返回 False —— 调用方据此回退到旧行为（明文 0600），
    而不是把用户卡在「读不出密钥」的状态。
    """
    if _state["checked"]:
        return _state["ok"]
    _state["checked"] = True
    if sys.platform != "darwin":
        _state["reason"] = "非 macOS"
        return False
    if _disable_requested():
        _state["reason"] = "SIWX_KEYCHAIN_DISABLE 已设置"
        return False
    try:
        backend = _get_backend()
        probe = SERVICE + ".selftest"
        sample = b"siwx-keychain-probe"
        backend.set(probe, ACCOUNT, sample)
        got = backend.get_with(probe, ACCOUNT)
        backend.delete(probe, ACCOUNT)
        if got != sample:
            raise OSError("Keychain 自检读回不一致")
        _state["ok"] = True
    except Exception as e:  # 框架缺失/钥匙串锁定/无 GUI 会话等
        _state["reason"] = f"{type(e).__name__}: {e}"
        _state["ok"] = False
    return _state["ok"]


def unavailable_reason() -> str:
    return _state["reason"]


def get_key() -> bytes | None:
    return _get_backend().get_with(SERVICE, ACCOUNT)


def set_key(key: bytes) -> None:
    if len(key) != KEY_LEN:
        raise ValueError("文件密钥长度必须是 32 字节")
    _get_backend().set(SERVICE, ACCOUNT, key)


def delete_key() -> None:
    _get_backend().delete(SERVICE, ACCOUNT)


def ensure_key() -> bytes:
    key = get_key()
    if key is None or len(key) != KEY_LEN:
        key = _get_backend().random_bytes(KEY_LEN)
        set_key(key)
    return key


def encrypt(data: bytes) -> bytes:
    """用 Keychain 里的文件密钥加密整份密钥库。"""
    return encrypt_with_key(data, ensure_key())


def decrypt(blob: bytes) -> bytes:
    """解密 SIWXKEY2；Keychain 里没有密钥时抛 OSError（调用方按读取失败处理）。"""
    key = get_key()
    if key is None:
        raise OSError("Keychain 中没有密钥库文件密钥（换机/重置钥匙串后需重新提取密钥）")
    return decrypt_with_key(blob, key)
