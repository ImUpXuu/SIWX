"""macOS 密钥库加密（M1）：SIWXKEY2 格式 + keystore 接线 + 迁移/回退。

M1 设计：Keychain 保管 32B 文件密钥，整份密钥库用 AES-256-GCM 加密。
本套件在任意平台都能跑：格式与接线用固定密钥/替身，不依赖真实 Keychain；
真实 Keychain 的端到端验证靠 macOS 上的手工冒烟（CI 的钥匙串可能锁定）。
"""
import json
import os
import sys
import unittest
from unittest import mock

from tests._base import IsolatedRootCase

MAGIC = b"SIWXKEY2"
KEY = bytes(range(32))
STORE = {"ab" * 32: {"key": "cd" * 32, "strategy": "test", "updated": 1}}


class TestKeyFormat(unittest.TestCase):
    """格式与加解密是纯函数，任何平台都可测。"""

    def setUp(self):
        from siwx import keystore_macos
        self.m = keystore_macos

    def test_roundtrip(self):
        blob = self.m.encrypt_with_key(b"hello-keystore", KEY)
        self.assertTrue(self.m.is_encrypted(blob))
        self.assertEqual(self.m.decrypt_with_key(blob, KEY), b"hello-keystore")

    def test_magic_and_header(self):
        blob = self.m.encrypt_with_key(b"x", KEY)
        self.assertEqual(blob[:8], MAGIC)
        self.assertEqual(blob[8], self.m.MODE_KEYCHAIN)
        self.assertEqual(blob[9], self.m.VERSION)

    def test_plaintext_is_not_marked_encrypted(self):
        self.assertFalse(self.m.is_encrypted(b'{"a": 1}'))
        self.assertFalse(self.m.is_encrypted(b""))

    def test_tamper_is_rejected(self):
        blob = bytearray(self.m.encrypt_with_key(b"payload", KEY))
        blob[-1] ^= 0xFF                       # 破坏 tag
        with self.assertRaises(ValueError):
            self.m.decrypt_with_key(bytes(blob), KEY)

    def test_wrong_key_is_rejected(self):
        blob = self.m.encrypt_with_key(b"payload", KEY)
        with self.assertRaises(ValueError):
            self.m.decrypt_with_key(blob, bytes(range(1, 33)))

    def test_bad_header_is_rejected(self):
        blob = bytearray(self.m.encrypt_with_key(b"payload", KEY))
        blob[8] = 9                            # 未知 mode
        with self.assertRaises(ValueError):
            self.m.decrypt_with_key(bytes(blob), KEY)

    def test_truncated_is_rejected(self):
        blob = self.m.encrypt_with_key(b"payload", KEY)
        with self.assertRaises(ValueError):
            self.m.decrypt_with_key(blob[:20], KEY)

    def test_non_macos_does_not_probe_framework(self):
        # Windows/Linux 上 available() 必须立即返回 False（不加载 Security.framework）
        if sys.platform == "darwin":
            self.skipTest("macOS 上会真实探测钥匙串")
        self.m._state.update({"checked": False, "ok": False, "reason": ""})
        self.assertFalse(self.m.available())


class TestKeystoreWiring(IsolatedRootCase):
    """keystore.load/save 在 macOS 分支下的行为（Keychain 用替身，任意平台可跑）。"""

    def setUp(self):
        super().setUp()
        from siwx import keystore
        self.k = keystore
        self._patches = [
            mock.patch.object(keystore, "_USE_DPAPI", False),
            mock.patch.object(keystore, "_IS_MACOS", True),
        ]
        for p in self._patches:
            p.start()
        from siwx import keystore_macos
        self.km = keystore_macos
        self._km = [
            mock.patch.object(keystore_macos, "available", lambda: True),
            mock.patch.object(keystore_macos, "ensure_key", lambda: KEY),
            mock.patch.object(keystore_macos, "get_key", lambda: KEY),
        ]
        for p in self._km:
            p.start()

    def tearDown(self):
        for p in self._km + self._patches:
            p.stop()
        super().tearDown()

    def _path(self):
        return self.k.store_path()

    def test_save_writes_ciphertext_and_load_roundtrips(self):
        self.k.save(STORE)
        raw = self._path().read_bytes()
        self.assertTrue(self.km.is_encrypted(raw), "macOS 上落盘必须是 SIWXKEY2 密文")
        self.assertEqual(self.k.load(), STORE)

    def test_legacy_plaintext_is_migrated(self):
        p = self._path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(STORE), encoding="utf-8")

        loaded = self.k.load()
        self.assertEqual(loaded, STORE, "迁移前必须先读出旧数据")
        # 迁移后应已是密文，且再次读回一致
        self.assertTrue(self.km.is_encrypted(p.read_bytes()))
        self.assertEqual(self.k.load(), STORE)

    def test_missing_keychain_key_degrades_to_empty_store(self):
        p = self._path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(self.km.encrypt_with_key(json.dumps(STORE).encode(), KEY))
        with mock.patch.object(self.km, "get_key", lambda: None):
            # 换机/重置钥匙串：读不出密钥时按旧语义返回空库（不抛、不崩溃）
            self.assertEqual(self.k.load(), {})
            self.assertTrue(p.is_file(), "读取失败不得删除密钥库文件")

    def test_keychain_unavailable_falls_back_to_plaintext(self):
        with mock.patch.object(self.km, "available", lambda: False):
            self.k.save(STORE)
        raw = self._path().read_bytes()
        self.assertFalse(self.km.is_encrypted(raw), "不可用时应回退旧行为（明文）")
        with mock.patch.object(self.km, "available", lambda: False):
            self.assertEqual(self.k.load(), STORE)

    def test_encrypt_failure_falls_back_without_losing_data(self):
        with mock.patch.object(self.km, "encrypt",
                               side_effect=OSError("模拟 Keychain 写入失败")):
            self.k.save(STORE)
        raw = self._path().read_bytes()
        self.assertFalse(self.km.is_encrypted(raw))
        self.assertEqual(json.loads(raw.decode("utf-8")), STORE)


class TestLinuxStillPlaintext(IsolatedRootCase):
    """Linux（及任何非 macOS / 非 Windows）保持明文 0600，行为不变（用替身模拟）。"""

    def test_plaintext_unchanged(self):
        from siwx import keystore
        with mock.patch.object(keystore, "_USE_DPAPI", False), \
             mock.patch.object(keystore, "_IS_MACOS", False):
            keystore.save(STORE)
            raw = keystore.store_path().read_bytes()
            self.assertFalse(raw.startswith(MAGIC))
            self.assertEqual(keystore.load(), STORE)


if __name__ == "__main__":
    unittest.main()
