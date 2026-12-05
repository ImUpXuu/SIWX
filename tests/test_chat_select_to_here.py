"""聊天多选「选择到这里」——消息间可点击横线做区间连选（用户反馈）。

交互（按用户确认的 B 方案）：

1. 进入多选，点任意一条消息 → 该条成为**锚点**；
2. 锚点存在后，消息之间出现一条可点击横线（平时很淡，悬停变实线并浮出
   「选择到这里」）；
3. 点横线 → 把 [锚点, 横线下方那条消息] 整段选中；若该区间已全部选中，
   再点一次整段取消（锚点保持不变，可继续点更远的线扩大范围）；
4. 没有锚点时连选没有意义，横线不显示。

本文件只做静态断言与 node 语法检查（无浏览器环境）；真实交互由人工冒烟。
"""
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHAT_JS = ROOT / "siwx" / "ui" / "pages" / "chat.js"
CHAT_CSS = ROOT / "siwx" / "ui" / "pages" / "chat.css"
NODE = shutil.which("node")


def _read(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    assert text.strip(), f"{path.name} 内容为空"
    return text


def _top_level_block(src: str, marker: str) -> str:
    """截取模块级函数：从 marker 到下一个顶格 `}`（页面脚本均为 0 缩进收尾）。"""
    start = src.index(marker)
    end = src.index("\n}\n", start)
    assert end > start, f"找不到 {marker} 的函数结尾"
    return src[start:end + 2]


class TestChatSelectToHere(unittest.TestCase):

    def test_gap_rendered_per_message_with_key(self):
        """横线要带下方消息的 key，点击才能算出区间。"""
        src = _read(CHAT_JS)
        self.assertIn('class="sel-gap"', src)
        self.assertIn("data-gap-key=", src)
        self.assertIn("选择到这里", src)

    def test_gap_click_checked_before_row_click(self):
        """横线不属于任何 .m-row，处理必须先于行点击，否则会误触发单选。"""
        src = _read(CHAT_JS)
        start = src.index("el('c-msgs').addEventListener('click', async (ev) => {")
        click = src[start:]
        gap_at = click.index("closest('.sel-gap')")
        row_at = click.index("closest('.m-row[data-key]')")
        self.assertLess(gap_at, row_at,
                        "「选择到这里」的处理必须排在行点击之前")

    def test_select_to_toggles_whole_range(self):
        block = _top_level_block(_read(CHAT_JS), "function selectTo(")
        self.assertIn("rangeAnchorKey", block)
        self.assertIn("allPicked", block)          # 区间已全选 → 整段取消
        self.assertIn("selectedKeys.delete", block)
        self.assertIn("selectedKeys.add", block)

    def test_select_to_without_anchor_starts_from_this_message(self):
        block = _top_level_block(_read(CHAT_JS), "function selectTo(")
        self.assertIn("anchor < 0", block)
        self.assertIn("rangeAnchorKey = key", block)

    def test_gap_hidden_without_selection_mode_or_anchor(self):
        """只在「多选中且有锚点」时可见：CSS 双条件，避免没有起点时可点。"""
        css = _read(CHAT_CSS)
        self.assertIn(".chat-wrap.selecting.has-anchor .sel-gap", css)
        self.assertIn(".sel-gap:hover::before", css)

    def test_refresh_toggles_has_anchor_class(self):
        src = _read(CHAT_JS)
        self.assertIn("classList.toggle('has-anchor'", src)

    def test_gap_markup_is_escaped_key(self):
        """gap 的 key 必须经 esc()，避免消息 key 里的特殊字符破坏属性。"""
        src = _read(CHAT_JS)
        m = re.search(r'data-gap-key="\$\{([^}]+)\}"', src)
        self.assertIsNotNone(m, "sel-gap 的 data-gap-key 不是模板插值")
        self.assertIn("esc(", m.group(1))


@unittest.skipUnless(NODE, "未安装 node，跳过 JS 语法检查")
class TestChatJsSyntax(unittest.TestCase):

    def test_chat_js_parses(self):
        with tempfile.TemporaryDirectory(prefix="siwx_chatjs_") as td:
            target = Path(td) / "chat.mjs"
            shutil.copyfile(CHAT_JS, target)
            proc = subprocess.run([NODE, "--check", str(target)],
                                  capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0,
                         f"chat.js 语法错误：{proc.stderr.strip()}")


if __name__ == "__main__":
    unittest.main()
