"""条款版本检查（siwx/legal.py + /api/legal）单元测试。

覆盖：版本比较、HTML 净化、URL 白名单、sha256 校验、静默降级、缓存与落盘。
全部离线（网络层用替身），不访问 GitHub。
"""
import hashlib
import json
import unittest
from pathlib import Path
from unittest import mock

from tests._base import IsolatedRootCase

ROOT = Path(__file__).resolve().parent.parent
APP_JS = ROOT / "siwx" / "ui" / "app.js"
DISCLAIMER = ROOT / "siwx" / "ui" / "pages" / "disclaimer.html"
MANIFEST = ROOT / "legal.json"

GOOD_TEXT_URL = ("https://raw.githubusercontent.com/ImUpXuu/SIWX/main/"
                 "siwx/ui/pages/disclaimer.html")
RAW_TEXT = ('<script>alert(1)</script>'
            '<p onclick="evil()" style="x">条款 <b>正文</b> &amp; 说明</p>'
            '<ul><li>条目一</li><li>条目二</li></ul>'
            '<h4>小节标题</h4><p>这是一段用于测试净化与长度下限的正文。</p>' * 4)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class TestVersionAndUrl(unittest.TestCase):

    def setUp(self):
        from siwx import legal
        self.legal = legal

    def test_version_tuple_and_compare(self):
        self.assertEqual(self.legal.version_tuple("20261205"), (2, 0, 2, 6, 1, 2, 0, 5))
        self.assertTrue(self.legal.is_newer("20261205", "20260925"))
        self.assertFalse(self.legal.is_newer("20260925", "20261205"))
        self.assertFalse(self.legal.is_newer("bad", "20260925"))

    def test_url_allowlist(self):
        ok = self.legal._check_url(GOOD_TEXT_URL)
        self.assertIsNone(ok)
        for bad in (
            "http://raw.githubusercontent.com/ImUpXuu/SIWX/main/x.html",
            "https://evil.example.com/ImUpXuu/SIWX/main/x.html",
            "https://raw.githubusercontent.com/Other/Repo/main/x.html",
        ):
            self.assertIsNotNone(self.legal._check_url(bad), bad)


class TestSanitize(unittest.TestCase):

    def test_script_and_attributes_removed(self):
        from siwx import legal
        out = legal.sanitize_html(RAW_TEXT)
        self.assertNotIn("script", out.lower())
        self.assertNotIn("alert(1)", out)
        self.assertNotIn("onclick", out)
        self.assertNotIn("style=", out)
        self.assertIn("<b>正文</b>", out)
        self.assertIn("<li>条目一</li>", out)
        # 文本里的实体被转义成安全形式
        self.assertIn("&amp;", out)


class TestCheck(IsolatedRootCase):

    def setUp(self):
        super().setUp()
        from siwx import legal
        self.legal = legal
        self.legal.reset_cache()
        self.calls = []

    def tearDown(self):
        self.legal.reset_cache()
        super().tearDown()

    def _fake_get(self, manifest=None, text=None, manifest_raises=False):
        def _get(url, limit, timeout=5.0):
            self.calls.append(url)
            if url.endswith("legal.json"):
                if manifest_raises:
                    raise OSError("模拟网络不可达")
                return json.dumps(manifest).encode("utf-8")
            return text.encode("utf-8")
        return _get

    def test_outdated_downloads_and_sanitizes(self):
        man = {"version": "20270101", "text_url": GOOD_TEXT_URL,
               "sha256": _sha(RAW_TEXT)}
        with mock.patch.object(self.legal, "_https_get",
                               self._fake_get(man, RAW_TEXT)):
            out = self.legal.check("20261205")
        self.assertTrue(out["outdated"], out)
        self.assertEqual(out["remote"], "20270101")
        got = self.legal.cached_text()
        self.assertIsNotNone(got)
        version, body = got
        self.assertEqual(version, "20270101")
        self.assertIn("<b>正文</b>", body)
        self.assertNotIn("onclick", body)

    def test_sha_mismatch_is_rejected(self):
        man = {"version": "20270101", "text_url": GOOD_TEXT_URL,
               "sha256": "0" * 64}
        with mock.patch.object(self.legal, "_https_get",
                               self._fake_get(man, RAW_TEXT)):
            out = self.legal.check("20261205")
        self.assertFalse(out["outdated"])
        self.assertIn("sha256", out["error"])
        self.assertIsNone(self.legal.cached_text())

    def test_not_newer_does_nothing(self):
        man = {"version": "20261205", "text_url": GOOD_TEXT_URL}
        with mock.patch.object(self.legal, "_https_get",
                               self._fake_get(man, RAW_TEXT)):
            out = self.legal.check("20261205")
        self.assertFalse(out["outdated"])
        self.assertIsNone(self.legal.cached_text())

    def test_network_failure_is_silent(self):
        with mock.patch.object(self.legal, "_https_get",
                               self._fake_get(manifest_raises=True)):
            out = self.legal.check("20261205")
        self.assertFalse(out["outdated"])
        self.assertTrue(out["error"])

    def test_manifest_cached_within_ttl(self):
        man = {"version": "20261205", "text_url": GOOD_TEXT_URL}
        with mock.patch.object(self.legal, "_https_get",
                               self._fake_get(man, RAW_TEXT)):
            self.legal.check("20261205")
            n1 = len(self.calls)
            self.legal.check("20261205")
            n2 = len(self.calls)
            self.legal.check("20261205", force=True)
            n3 = len(self.calls)
        self.assertEqual(n1, n2, "TTL 内不应重复请求")
        self.assertGreater(n3, n2, "force=True 应绕过缓存")


class TestSourceSync(unittest.TestCase):
    """本地版本号与线程/清单三处必须一致，防止改一处漏一处。"""

    def test_local_version_matches_app_js(self):
        from siwx import legal
        js = APP_JS.read_text(encoding="utf-8")
        self.assertIn(f"DISCLAIMER_VERSION = '{legal.LOCAL_VERSION}'", js)

    def test_manifest_matches_source(self):
        from siwx import legal
        man = json.loads(MANIFEST.read_text(encoding="utf-8"))
        self.assertEqual(man["version"], legal.LOCAL_VERSION)
        norm = legal._normalize(DISCLAIMER.read_bytes())
        self.assertEqual(man["sha256"], hashlib.sha256(norm).hexdigest())

    def test_frontend_wiring_present(self):
        js = APP_JS.read_text(encoding="utf-8")
        for needle in ("/api/legal/check", "siwx-legal-remote-version",
                       "effectiveLegalVersion", "/api/legal/text"):
            self.assertIn(needle, js, f"app.js 缺少接线：{needle}")
        server = (ROOT / "siwx" / "server.py").read_text(encoding="utf-8")
        self.assertIn("api_legal", server, "server.py 未注册条款接口蓝图")


if __name__ == "__main__":
    unittest.main()
