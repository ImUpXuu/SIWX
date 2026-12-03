"""导出视频附件必须与网页预览取同一个副本（issue #51 附带发现）。

旧实现自己扫 `msg/video/`：只扫单个数据根、同 md5 用 setdefault「先到先得」。
换盘/迁移残留或中断下载的半成品可能顶掉完整文件，于是同一视频
"网页里清楚、导出却糊"。现在导出复用 media.video_index（合并所有数据根、
同 md5 取更大文件）。
"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from siwx import exporter, media


class TestExportVideoSource(unittest.TestCase):
    MD5 = "ab" * 16
    ACCOUNT = "wxid_demo_a"

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        media._VIDEO_IDX_MEMO.clear()

    def tearDown(self):
        media._VIDEO_IDX_MEMO.clear()
        self._tmpdir.cleanup()

    def _video(self, root: Path, month: str, size: int, md5: str = None) -> Path:
        d = root / "msg" / "video" / month
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{md5 or self.MD5}.mp4"
        f.write_bytes(b"v" * size)
        return f

    def _export(self, roots, extra_root=None, md5=None, local_id=7, ts=100):
        md5 = md5 or self.MD5
        # 多数据根是「同一账号」在换盘/迁移后留下的多份目录，wxid 必须相同，
        # 否则 video_index 会按账号过滤掉其它根。
        disc = [(self.ACCOUNT, str(r / "db_storage")) for r in roots]
        with mock.patch("siwx.discover.find_wechat_data_dirs", lambda: disc), \
             mock.patch.object(exporter, "_account_msg_root", lambda _a: extra_root):
            media_map = {}
            stats = exporter._export_video_media(
                self.ACCOUNT, [(md5, local_id, ts)], media_map, self.tmp / "out")
        return stats, media_map

    def test_prefers_larger_copy_across_roots(self):
        """两个数据根各有同 md5 副本：取更大的那份（旧实现取先扫到的）。"""
        root_a = self.tmp / "rootA"
        root_b = self.tmp / "rootB"
        self._video(root_a, "2026-09", 10)     # 半成品/残留小文件
        self._video(root_b, "2026-10", 500)    # 完整文件

        stats, media_map = self._export([root_a, root_b], extra_root=root_a)

        self.assertEqual(stats["ok"], 1)
        out = next((self.tmp / "out").glob("video_*.mp4"))
        self.assertEqual(out.stat().st_size, 500,
                         "导出取到了较小的副本，与网页预览口径不一致")
        self.assertIn(exporter._video_key(self.MD5, 7, 100), media_map)

    def test_prefers_larger_copy_within_same_root(self):
        """同一数据根跨月份目录的同 md5 副本，同样取更大者。"""
        root = self.tmp / "rootC"
        self._video(root, "2026-08", 12)
        self._video(root, "2026-10", 900)

        stats, _ = self._export([root], extra_root=None)

        self.assertEqual(stats["ok"], 1)
        out = next((self.tmp / "out").glob("video_*.mp4"))
        self.assertEqual(out.stat().st_size, 900)

    def test_thumb_from_index_used_as_poster(self):
        root = self.tmp / "rootD"
        self._video(root, "2026-10", 64)
        (root / "msg" / "video" / "2026-10" / f"{self.MD5}_thumb.jpg").write_bytes(
            b"\xff\xd8\xffthumb")

        _, media_map = self._export([root], extra_root=None)

        poster = media_map.get(exporter._vpost_key(7, 100))
        self.assertIsNotNone(poster)
        self.assertTrue(poster.endswith("_thumb.jpg"))

    def test_missing_video_counted_as_skipped(self):
        root = self.tmp / "rootE"
        (root / "msg" / "video").mkdir(parents=True)

        stats, _ = self._export([root], extra_root=None, md5="cd" * 16)

        self.assertEqual(stats["ok"], 0)
        self.assertEqual(stats["skipped"], 1)

    def test_index_memo_keeps_extra_roots_distinct(self):
        """memo 键要含 extra_roots：否则一次带根的调用会污染后续无根查询。"""
        root = self.tmp / "rootF"
        self._video(root, "2026-10", 32)
        with mock.patch("siwx.discover.find_wechat_data_dirs", lambda: []):
            base = media.video_index(self.ACCOUNT)
            with_extra = media.video_index(self.ACCOUNT, extra_roots=(root,))
        self.assertEqual(base, {})
        self.assertIn(self.MD5, with_extra)


if __name__ == "__main__":
    unittest.main()
