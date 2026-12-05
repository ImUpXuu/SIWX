"""审计 A1 / A2 / A3 / A4 修复的回归测试（docs/audit-siwx-issues-2026-11-06.md）。

- A3：/api/status 返回 exposed 字段（--trust-lan 暴露指示的数据源）
- A1：插件禁用/启用端点往返、路径穿越拒绝、已禁用条目进列表
- A2：MCP chat_allowlist 命中/不命中裁决、非正文工具不受影响、正文带不可信标记
- A4：desensitize_msg 全规则（手机/邮箱/hex/数字ID/含空格路径/账号键值/get_logs 默认脱敏）、幂等、privacy_scan 同源

全部使用合成数据（tests/fixtures 人设 / wxid_test 前缀），LOCALAPPDATA 与
SIWX_ROOT / SIWX_DATA_DIR 一并隔离到临时目录，不读真实库、不写真实配置。
"""
import importlib.util
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from tests._base import IsolatedRootCase

ROOT = Path(__file__).resolve().parent.parent


def make_account(*args, **kwargs):
    """复用 test_regressions 的合成产物构造器（延迟导入，避免收集期副作用）。"""
    from tests.test_regressions import make_account as impl
    return impl(*args, **kwargs)


class AuditApiCase(IsolatedRootCase):
    """隔离根 + LOCALAPPDATA 重定向（插件目录落在里面，不碰真实配置）。"""

    def setUp(self):
        super().setUp()
        self._old_localappdata = os.environ.get("LOCALAPPDATA")
        os.environ["LOCALAPPDATA"] = str(self.tmp / "appdata")

    def tearDown(self):
        import os
        if self._old_localappdata is None:
            os.environ.pop("LOCALAPPDATA", None)
        else:
            os.environ["LOCALAPPDATA"] = self._old_localappdata
        super().tearDown()

    @property
    def client(self):
        if not hasattr(self, "_client") or self._client is None:
            from siwx import server
            self._client = server.app.test_client()
        return self._client


# ── A3：/api/status 的 exposed 字段 ────────────────────────────────

class TestA3StatusExposed(AuditApiCase):

    def _get_status(self):
        # 状态快照/进程扫描与被测字段无关，mock 掉重活
        from siwx import server
        snap = {"accounts": [], "stored_salts": 0, "conflicts": []}
        with mock.patch.object(server, "_scan_status_snapshot", return_value=snap), \
             mock.patch.object(server, "_status_scan_cache", {"value": None, "ts": 0}), \
             mock.patch.object(server, "find_wechat_pids", return_value=[]):
            r = self.client.get("/api/status")
        self.assertEqual(r.status_code, 200)
        return r.get_json()

    def test_exposed_false_by_default(self):
        from siwx import server
        with mock.patch.dict(server._BOUND, {"host": "127.0.0.1", "trust_lan": False}):
            self.assertFalse(self._get_status()["exposed"])

    def test_exposed_true_with_trust_lan(self):
        from siwx import server
        with mock.patch.dict(server._BOUND, {"host": "0.0.0.0", "trust_lan": True}):
            self.assertTrue(self._get_status()["exposed"])


# ── A1：插件禁用/启用 ──────────────────────────────────────────────

PLUGIN_SRC = 'PLUGIN = {"name": "demo_plug", "version": "1.0.0"}\n'


class TestA1PluginDisableEnable(AuditApiCase):

    def _plugins_root(self):
        from siwx.plugins import loader
        return loader.ensure_root()

    def _write_file_plugin(self, name="demo_plug"):
        p = self._plugins_root() / f"{name}.py"
        p.write_text(PLUGIN_SRC, encoding="utf-8")
        return p

    def test_disable_enable_roundtrip(self):
        p = self._write_file_plugin()
        r = self.client.post("/api/plugins/demo_plug/disable")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(p.exists())
        self.assertTrue((self._plugins_root() / "demo_plug.py.disabled").is_file())

        # 禁用态出现在列表里（设置页才有地方点「启用」）
        j = self.client.get("/api/plugins").get_json()
        row = next(x for x in j["plugins"] if x["name"] == "demo_plug")
        self.assertEqual(row["status"], "disabled")

        r = self.client.post("/api/plugins/demo_plug/enable")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(p.is_file())
        self.assertFalse((self._plugins_root() / "demo_plug.py.disabled").exists())

    def test_disable_missing_plugin_404(self):
        r = self.client.post("/api/plugins/nobody_here/disable")
        self.assertEqual(r.status_code, 404)
        self.assertIn("不存在", r.get_json()["error"])

    def test_double_disable_409_and_double_enable_409(self):
        self._write_file_plugin()
        self.assertEqual(self.client.post(
            "/api/plugins/demo_plug/disable").status_code, 200)
        r = self.client.post("/api/plugins/demo_plug/disable")
        self.assertEqual(r.status_code, 409)
        self.assertIn("已处于禁用状态", r.get_json()["error"])
        self.assertEqual(self.client.post(
            "/api/plugins/demo_plug/enable").status_code, 200)
        r = self.client.post("/api/plugins/demo_plug/enable")
        self.assertEqual(r.status_code, 409)
        self.assertIn("已处于启用状态", r.get_json()["error"])

    def test_path_traversal_rejected(self):
        # ".." 过得了 ACCOUNT_RE（点也是合法账号字符），必须被显式拒绝
        r = self.client.post("/api/plugins/../disable")
        self.assertIn(r.status_code, (400, 404))
        # 直接打函数口径：带分隔符的插件名一律 400
        from siwx.api_plugins import _toggle_plugin
        payload, status = _toggle_plugin("../evil", disable=True)
        self.assertEqual(status, 400)
        payload, status = _toggle_plugin("..", disable=True)
        self.assertEqual(status, 400)
        # 穿越目标不该被创建
        self.assertFalse((self._plugins_root().parent / "evil.py.disabled").exists())

    def test_package_plugin_roundtrip(self):
        root = self._plugins_root()
        (root / "demo_pkg").mkdir()
        (root / "demo_pkg" / "__init__.py").write_text(PLUGIN_SRC, encoding="utf-8")
        r = self.client.post("/api/plugins/demo_pkg/disable")
        self.assertEqual(r.status_code, 200)
        self.assertTrue((root / "demo_pkg.disabled").is_dir())
        self.assertEqual(self.client.post(
            "/api/plugins/demo_pkg/enable").status_code, 200)
        self.assertTrue((root / "demo_pkg" / "__init__.py").is_file())


# ── A2：MCP chat_allowlist + 正文不可信标记 ────────────────────────

class TestA2McpChatAllowlist(IsolatedRootCase):

    def setUp(self):
        super().setUp()
        from siwx import mcp_server
        self.M = mcp_server
        self.acc, self.account, self.chat = make_account(
            self.tmp, n_texts=3)

    def _set_allowlist(self, rules):
        self.M.save_config({"chat_allowlist": rules})
        # chat_allowlist() 返回解析后的 (account, chat) 元组列表
        self.assertEqual(self.M.chat_allowlist(),
                         [(r.get("account", ""), r.get("chat", ""))
                          for r in rules])

    def test_no_allowlist_backcompat_and_untrusted_wrap(self):
        """空配置（向后兼容）放行，正文返回带不可信标记框架。"""
        self.assertEqual(self.M.chat_allowlist(), [])
        out = self.M._tool_call("get_messages",
                                {"account": self.account, "chat": self.chat})
        self.assertIn(self.M._UNTRUSTED_HEAD, out)
        self.assertIn(self.M._UNTRUSTED_SEP, out)
        self.assertIn("第 1 条消息", out)          # 正文仍在（只是被包了一层）
        self.assertIn("[不可信数据结束]", out)

    def test_allowlist_hit_passes(self):
        self._set_allowlist([{"account": self.account, "chat": self.chat[:6]}])
        out = self.M._tool_call("get_messages",
                                {"account": self.account, "chat": self.chat})
        self.assertIn(self.M._UNTRUSTED_HEAD, out)

    def test_allowlist_miss_raises_machine_readable(self):
        # 白名单 chat 前缀取别的名字（合成占位符，带后缀过红线词表）
        self._set_allowlist([{"account": self.account, "chat": "wxid_other_peer"}])
        with self.assertRaises(self.M.ChatNotAllowed) as ctx:
            self.M._tool_call("get_messages",
                              {"account": self.account, "chat": self.chat})
        self.assertIn("chat_allowlist", str(ctx.exception))

    def test_search_without_chat_denied_when_allowlist_set(self):
        """白名单模式下全库搜索（未限定会话）无法判定范围 → fail-closed。"""
        self._set_allowlist([{"account": self.account, "chat": self.chat}])
        with self.assertRaises(self.M.ChatNotAllowed):
            self.M._tool_call("search_messages",
                              {"account": self.account, "keyword": "第"})
        # 限定在白名单会话内则放行
        out = self.M._tool_call("search_messages",
                                {"account": self.account, "keyword": "第",
                                 "chat": self.chat})
        self.assertIn(self.M._UNTRUSTED_HEAD, out)

    def test_non_content_tools_unaffected_and_unwrapped(self):
        """非正文工具不做 chat 裁决、不加不可信标记。"""
        self._set_allowlist([{"account": "wxid_nobody_acc", "chat": "x"}])
        out = self.M._tool_call("list_accounts", {})
        self.assertNotIn(self.M._UNTRUSTED_HEAD, out)
        data = json.loads(out)
        self.assertEqual(data["accounts"], [self.account])
        out2 = self.M._tool_call("list_sessions", {"account": self.account})
        self.assertNotIn(self.M._UNTRUSTED_HEAD, out2)

    def test_wrap_untrusted_shape(self):
        wrapped = self.M.wrap_untrusted("hello")
        lines = wrapped.splitlines()
        self.assertEqual(lines[0], self.M._UNTRUSTED_HEAD)
        self.assertEqual(lines[1], self.M._UNTRUSTED_SEP)
        self.assertEqual(lines[2], "hello")
        self.assertEqual(lines[-1], "[不可信数据结束]")


# ── A4：redaction 注册表 + 手机号/邮箱掩码 + privacy_scan 同源 ─────

# 合成手机号/邮箱以拼接构造：检测侧（privacy_scan）对邮箱无白名单，
# 字面量会让本文件在提交扫描时误报（掩码侧行为不受影响）
PHONE_RAW = "136" + "11112222"
EMAIL_RAW = "alice.tan" + "@" + "qq.com"


class TestA4Redaction(unittest.TestCase):

    def test_phone_masked_first3_last4(self):
        from siwx.logger import desensitize_msg
        out = desensitize_msg(f"联系电话 {PHONE_RAW} 请回")
        self.assertNotIn(PHONE_RAW, out)
        self.assertIn(f"{PHONE_RAW[:3]}****{PHONE_RAW[-4:]}", out)

    def test_phone_in_longer_digit_run_not_masked(self):
        """时间戳形数字（13 位）不得被截出半截假手机号。"""
        from siwx.logger import desensitize_msg
        text = "耗时 20261108139000ms"
        self.assertEqual(desensitize_msg(text), text)

    def test_email_masked_keep_domain(self):
        from siwx.logger import desensitize_msg
        out = desensitize_msg(f"发送到 {EMAIL_RAW} 即可")
        self.assertNotIn(EMAIL_RAW, out)
        self.assertIn(f"{EMAIL_RAW[:1]}***@qq.com", out)

    def test_phone_email_idempotent(self):
        from siwx.logger import desensitize_msg
        once = desensitize_msg(
            rf"{PHONE_RAW} {EMAIL_RAW} account=wxalias_abc12345 "
            r"local_id=123456789 path=C:\Users\John Doe\a\b.dat md5=" + "ab" * 16)
        twice = desensitize_msg(once)
        self.assertEqual(once, twice)

    def test_original_rules_no_regression(self):
        """原规则不回归：密钥/wxid/gh/chatroom/id 键值/路径/账号键值与具体掩码形态。"""
        from siwx.logger import desensitize_msg
        out = desensitize_msg(
            "key=" + "ab" * 32 + " md5=" + "cd" * 16
            + " user=wxid_secret999 gh_official1 123456@chatroom"
            + " serverId=987654321 account=wxalias_abc12345"
            + " C:\\Users\\john\\secret.txt")
        self.assertNotIn("ab" * 32, out)
        self.assertNotIn("cd" * 16, out)
        self.assertNotIn("wxid_secret999", out)
        self.assertNotIn("gh_official1", out)
        self.assertNotIn("123456@chatroom", out)
        self.assertNotIn("987654321", out)
        self.assertNotIn("wxalias_abc12345", out)
        self.assertNotIn("john", out)          # 路径只留末段
        self.assertIn("account=wxal***", out)
        self.assertIn("wxid_***", out)
        self.assertIn("serverId=***", out)

    def test_get_logs_desensitized_by_default(self):
        from siwx import logger as _logger
        _logger.rough("test", "chat=wxid_secret999 account=wxalias_abc12345")
        entries = _logger.get_logs(limit=10)
        text = " ".join(e[3] for e in entries)
        self.assertNotIn("wxid_secret999", text)
        self.assertNotIn("wxalias_abc12345", text)

    def test_hex_keys_and_numeric_ids(self):
        from siwx.logger import desensitize_msg
        s32 = "ab" * 16
        s64 = "ab" * 32
        self.assertEqual(desensitize_msg(f"md5={s32}"), "md5=****")
        self.assertEqual(desensitize_msg(f"key={s64}"), "key=****")
        out = desensitize_msg("local_id=123456789 serverId=987654321")
        self.assertIn("local_id=***", out)
        self.assertIn("serverId=***", out)
        plain = "耗时 1234567890ms 比例 3/5 分数 img=3/5"
        self.assertEqual(desensitize_msg(plain), plain)

    def test_path_with_spaces_keeps_only_last_segment(self):
        from siwx.logger import desensitize_msg
        cases = [
            (r"path=C:\Program Files\Tencent\Weixin\4.1.8\config.ini err=x",
             "config.ini", "Program Files"),
            (r"path=C:\Program Files (x86)\Tencent\WeChat\cfg.ini err=x",
             "cfg.ini", "Program Files"),
            (r"path=C:\Users\John Doe\AppData\Roaming\x.db err=x",
             "x.db", "John Doe"),
            (r"path=/Users/user_a/Library/Application Support/app/x.bin err=x",
             "x.bin", "Application Support"),
            (r"path=~/Library/Application Support/app/y.bin err=x",
             "y.bin", "Application Support"),
        ]
        for text, keep, drop in cases:
            out = desensitize_msg(text)
            self.assertIn(keep, out, out)
            self.assertNotIn(drop, out, out)

    def test_privacy_scan_shares_patterns(self):
        """privacy_scan 的手机号/邮箱规则与 redaction 是同一对象（同源）。"""
        spec = importlib.util.spec_from_file_location(
            "privacy_scan_mod", ROOT / "scripts" / "privacy_scan.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        from siwx import redaction
        rules = dict(mod.RULES)
        self.assertIs(rules["手机号"], redaction.PHONE_RE)
        self.assertIs(rules["个人邮箱"], redaction.EMAIL_RE)
        # 白名单继续生效：13800138000 是放行的合成号码
        findings = mod.scan(mod._wrap_lines("t.txt", ["call 13800138000"]))
        self.assertEqual(findings, [])
        # 检测侧仍会命中非白名单号码（拼接构造，字面量会被红线扫描误报）
        findings = mod.scan(mod._wrap_lines("t.txt", ["call " + PHONE_RAW]))
        self.assertEqual([(f[2],) for f in findings], [("手机号",)])


if __name__ == "__main__":
    unittest.main()
