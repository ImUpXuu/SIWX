import hashlib
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from siwx import sns, sns_cdn, sns_isaac64
from tests._base import IsolatedRootCase
from tests import fixtures as fx


class TestSnsPrimitives(unittest.TestCase):
    def test_official_isaac_vector(self):
        self.assertTrue(sns_isaac64.self_test())

    def test_signed_tid_roundtrip(self):
        tid = -3726233932341759299
        self.assertEqual(sns.sns_id_to_ms(tid), 1754821555777)
        self.assertEqual(sns.sns_id_to_seconds(tid), 1754821555)

    def test_media_url_uses_attribute_token(self):
        url = "http://shmmsns.qpic.cn/mmsns/abc/150?token=old&idx=0"
        got = sns_cdn.build_media_url(url, "attribute-token")
        self.assertTrue(got.startswith("https://shmmsns.qpic.cn/mmsns/abc/0?"))
        self.assertIn("token=attribute-token", got)
        self.assertIn("idx=1", got)
        self.assertNotIn("token=old", got)

    def test_cache_key_ignores_rotating_tokens(self):
        a = "https://h.example/mmsns/a/0?token=one&idx=1"
        b = "https://h.example/mmsns/a/0?token=two&idx=1"
        self.assertEqual(sns_cdn.cache_key(a), sns_cdn.cache_key(b))

    def test_parse_timeline_media_attributes(self):
        xml = (
            "<SnsDataItem><TimelineObject>"
            "<id>x</id><username>wxid_a</username><createTime>1700000000</createTime>"
            "<ContentObject><type>2</type><mediaList><media>"
            "<id>1</id><type>2</type><size width='100' height='80' totalSize='9'/>"
            "<url md5='a'*32 token='tok' key='123'>https://x/150</url>"
            "</media></mediaList></ContentObject>"
            "</TimelineObject></SnsDataItem>"
        ).replace("'a'*32", "'" + "a" * 32 + "'")
        feed = sns.parse_timeline(xml)
        self.assertEqual(feed["content_kind"], "image")
        self.assertEqual(feed["medias"][0]["token"], "tok")
        self.assertEqual(feed["medias"][0]["width"], 100)

    def test_host_fallback_candidates(self):
        url = "https://shmmsns.qpic.cn/mmsns/a/0?token=t&idx=1"
        cands = sns_cdn._host_candidates(url)
        self.assertEqual(cands[0], url)
        self.assertGreater(len(cands), 1)

    def test_disk_cache_roundtrip(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            url = "https://h.example/mmsns/a/0?token=x&idx=1"
            self.assertIsNone(sns_cdn.read_cached(d, url))
            p = sns_cdn.cached_path(d, url, "jpg")
            self.assertIsNotNone(p)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"\xff\xd8\xffDATA")
            data, ext, mime = sns_cdn.read_cached(d, url)
            self.assertEqual(data, b"\xff\xd8\xffDATA")
            self.assertEqual(ext, "jpg")

    def test_livephoto_parsed(self):
        """实况照片：liveMedia 是嵌套媒体，key 在 <enc key> 而不是 url@key。"""
        import xml.etree.ElementTree as ET
        xml = ("<media><type>2</type><size width='1920' height='1920' totalSize='398618'/>"
               "<url token='t1' key='k1' enc_idx='1'>http://h/mmsns/a/0</url>"
               "<LivePhoto><liveMedia>"
               "<id>0</id><type>6</type><subType>0</subType>"
               "<videoSize width='0' height='0'/>"
               "<url type='1' md5='" + "c" * 32 + "'>http://h/102/20202/snsvideodownload?encfilekey=x</url>"
               "<thumb type='1'>http://h/150/snsvideodownload?encfilekey=x</thumb>"
               "<size width='288' height='288' totalSize='9884'/>"
               "<videoDuration>2.37800002</videoDuration>"
               "<liveStillImageTimeMs>734</liveStillImageTimeMs>"
               "<enc key='1884729990'>1</enc>"
               "</liveMedia></LivePhoto></media>")
        d = sns._parse_media_el(ET.fromstring(xml))
        # 主图正常
        self.assertEqual(d["width"], 1920)
        self.assertEqual(d["key"], "k1")
        self.assertIsNone(d["enc_key"])          # 主图没有 <enc>

        # 单独解析 liveMedia
        lp_el = ET.fromstring(xml).find("LivePhoto/liveMedia")
        lp = sns._parse_media_el(lp_el)
        self.assertEqual(lp["type"], 6)
        self.assertEqual(lp["width"], 288)
        self.assertEqual(lp["height"], 288)
        self.assertEqual(lp["total_size"], 9884)
        self.assertEqual(lp["video_duration"], "2.37800002")
        self.assertEqual(lp["live_still_ms"], 734)
        # ⚠️ 关键：key 来自 <enc key>，不是 url@key
        self.assertEqual(lp["key"], "1884729990")
        self.assertEqual(lp["enc_key"], "1884729990")
        self.assertEqual(lp["md5"], "c" * 32)
        self.assertIn("snsvideodownload", lp["url"])

    def test_livephoto_attached_to_media(self):
        """parse_timeline 应把 LivePhoto 挂到对应 media 上。"""
        base = ("<SnsDataItem><TimelineObject><id>1</id><username>u</username>"
                "<createTime>1700000000</createTime><ContentObject><type>2</type>"
                "<mediaList><media><type>2</type>"
                "<url token='t' key='k'>http://h/mmsns/a/0</url>"
                "<LivePhoto><liveMedia><type>6</type>"
                "<url>" + "http://h/snsvideodownload?x" + "</url>"
                "<enc key='999'>1</enc></liveMedia></LivePhoto>"
                "</media></mediaList></ContentObject></TimelineObject></SnsDataItem>")
        feed = sns.parse_timeline(base)
        m = feed["medias"][0]
        self.assertIn("live_photo", m)
        self.assertEqual(m["live_photo"]["key"], "999")
        self.assertEqual(m["live_photo"]["type"], 6)

    def test_media_without_livephoto_has_no_key(self):
        base = ("<SnsDataItem><TimelineObject><id>1</id><username>u</username>"
                "<createTime>1700000000</createTime><ContentObject><type>2</type>"
                "<mediaList><media><type>2</type>"
                "<url token='t' key='k'>http://h/mmsns/a/0</url>"
                "</media></mediaList></ContentObject></TimelineObject></SnsDataItem>")
        m = sns.parse_timeline(base)["medias"][0]
        self.assertNotIn("live_photo", m)

    def test_strip_tail(self):
        body = b"\xff\xd8\xffDATA\xff\xd9"
        tail = b"\x75\xf0\xd3\x3c\x00\x00\x00\x00" + hashlib.md5(body).digest()
        self.assertEqual(sns_cdn.strip_wechat_tail(body + tail), body)


def _to_signed64(v: int) -> int:
    """把无符号 64 位值转成 SQLite 存储的有符号 int64。"""
    v &= 0xFFFFFFFFFFFFFFFF
    return v - (1 << 64) if v >= (1 << 63) else v


def _make_sns_db(path: Path, posts):
    """建一个最小的 sns.db（SnsTimeLine 只有 tid/user_name/content）。"""
    import sqlite3
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY DESC, "
                "user_name TEXT, content TEXT, pack_info_buf TEXT)")
    for tid, user, text in posts:
        xml = (f"<SnsDataItem><TimelineObject><id>{tid}</id>"
               f"<username>{user}</username><createTime>1700000000</createTime>"
               f"<contentDesc>{text}</contentDesc>"
               f"<ContentObject><type>1</type><mediaList/></ContentObject>"
               f"</TimelineObject></SnsDataItem>")
        con.execute("INSERT INTO SnsTimeLine VALUES (?,?,?,?)", (tid, user, xml, ""))
    con.commit()
    con.close()


def _make_sns_db_raw(path: Path, posts):
    """建一个最小的 sns.db，posts = ``[(tid, user_name, xml)]``（原样存 XML）。"""
    import sqlite3
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY DESC, "
                "user_name TEXT, content TEXT, pack_info_buf TEXT)")
    for tid, user, xml in posts:
        con.execute("INSERT INTO SnsTimeLine VALUES (?,?,?,?)", (tid, user, xml, ""))
    con.commit()
    con.close()


def _post_xml(i, text, user="wxid_a", ts=1700000000):
    """一条纯文字动态的 XML（关键词搜索分页测试用）。"""
    return (f"<SnsDataItem><TimelineObject><id>{i}</id><username>{user}</username>"
            f"<createTime>{ts}</createTime><contentDesc>{text}</contentDesc>"
            "<ContentObject><type>1</type><mediaList/></ContentObject>"
            "</TimelineObject></SnsDataItem>")


class TestSnsExport(unittest.TestCase):
    def setUp(self):
        import tempfile
        # Windows 上临时目录清理偶尔会被索引/杀软瞬时占用，不应让测试变红
        self._tmp = tempfile.TemporaryDirectory(prefix="siwx_sns_exp_",
                                                ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)
        self.db = self.tmp / "sns" / "sns.db"
        # 构造合法 tid：(createTime_ms << 23) | rand，再转有符号 int64 存储
        base = (1700000000 * 1000) << 23
        _make_sns_db(self.db, [(_to_signed64(base + 1), "wxid_a", "第一条动态 hello"),
                               (_to_signed64(base + 2), "wxid_b", "第二条动态 world")])

    def tearDown(self):
        self._tmp.cleanup()

    def test_export_json_and_markdown(self):
        from siwx import sns_export as E
        for fmt, suffix in (("json", ".json"), ("markdown", ".md"),
                            ("txt", ".txt"), ("html", ".html")):
            with self.subTest(fmt=fmt):
                r = E.run_sns_export(self.db, fx.DEMO_SELF, fmt=fmt,
                                     export_root=self.tmp / "out")
                self.assertTrue(r["ok"], r.get("error"))
                self.assertEqual(r["count"], 2)
                f = Path(r["file"])
                self.assertTrue(f.is_file())
                self.assertEqual(f.suffix, suffix)
                self.assertGreater(f.stat().st_size, 0)

    def test_export_keyword_filter(self):
        from siwx import sns_export as E
        r = E.run_sns_export(self.db, fx.DEMO_SELF, fmt="json",
                             export_root=self.tmp / "out", keyword="world")
        self.assertEqual(r["count"], 1)

    def test_export_author_filter(self):
        from siwx import sns_export as E
        r = E.run_sns_export(self.db, fx.DEMO_SELF, fmt="json",
                             export_root=self.tmp / "out", usernames=["wxid_a"])
        self.assertEqual(r["count"], 1)

    def test_export_rejects_unknown_format(self):
        from siwx import sns_export as E
        r = E.run_sns_export(self.db, fx.DEMO_SELF, fmt="yaml",
                             export_root=self.tmp / "out")
        self.assertFalse(r["ok"])

    def test_export_empty_result(self):
        """筛选后没有动态 = 空结果成功（旧契约 ok=False 会被 UI 渲染成红色"导出失败"）。"""
        from siwx import sns_export as E
        r = E.run_sns_export(self.db, fx.DEMO_SELF, fmt="json",
                             export_root=self.tmp / "out", keyword="不存在的内容")
        self.assertTrue(r["ok"])
        self.assertTrue(r["empty"])
        self.assertEqual(r["count"], 0)
        self.assertIsNone(r["file"])


# P2-5 回归夹具：带 token/thumb_token 的主图 + 实况照片（token 全是明显的假串）
_MEDIA_TOKEN_XML = (
    "<SnsDataItem><TimelineObject><id>1</id><username>wxid_a</username>"
    "<createTime>1700000000</createTime><contentDesc>带图动态</contentDesc>"
    "<ContentObject><type>2</type><mediaList><media>"
    "<id>1</id><type>2</type>"
    "<size width='100' height='80' totalSize='9'/>"
    "<url token='tok_example_01' key='12345'>"
    "http://shmmsns.qpic.cn/mmsns/a/150?token=old&amp;idx=0</url>"
    "<thumb token='thumb_example_02'>http://shmmsns.qpic.cn/mmsns/a/150</thumb>"
    "<LivePhoto><liveMedia><id>0</id><type>6</type>"
    "<url token='live_example_03'>"
    "http://snsvideo.c2c.wechat.com/102/20202/snsvideodownload?encfilekey=x</url>"
    "<size width='288' height='288' totalSize='9884'/>"
    "<videoDuration>2.378</videoDuration><liveStillImageTimeMs>734</liveStillImageTimeMs>"
    "<enc key='424242'>1</enc></liveMedia></LivePhoto>"
    "</media></mediaList></ContentObject></TimelineObject></SnsDataItem>"
)


class TestSnsExportMediaUrl(unittest.TestCase):
    """P2-5：默认不导媒体时，链接必须带 token（裸 CDN URL 会 400），
    JSON 保留 token/key 供事后补下载；有 localFile 时仍优先本地文件。"""

    TID = 424242

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory(prefix="siwx_sns_media_",
                                                ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _feed(self):
        feed = sns.parse_timeline(_MEDIA_TOKEN_XML)
        feed["tid"] = self.TID
        return feed

    def test_feed_to_dict_keeps_token_and_builds_download_url(self):
        from siwx import sns_export as E
        m = E._feed_to_dict(self._feed())["media"][0]
        # 图片：150 档换成原图，旧 token 去掉，换成 XML 属性里的新 token
        self.assertTrue(m["downloadUrl"].startswith("https://shmmsns.qpic.cn/"))
        self.assertIn("/mmsns/a/0?", m["downloadUrl"])
        self.assertIn("token=tok_example_01", m["downloadUrl"])
        self.assertIn("idx=1", m["downloadUrl"])
        self.assertNotIn("token=old", m["downloadUrl"])
        # JSON 字段：token/key/thumb_token 保留，原 url/thumb 兼容
        self.assertEqual(m["token"], "tok_example_01")
        self.assertEqual(m["key"], "12345")
        self.assertEqual(m["thumb_token"], "thumb_example_02")
        self.assertEqual(m["url"], "http://shmmsns.qpic.cn/mmsns/a/150?token=old&idx=0")
        self.assertIn("token=thumb_example_02", m["thumbDownloadUrl"])
        self.assertTrue(m["thumbDownloadUrl"].startswith("https://"))
        # 实况照片同样有带 token 的下载链接
        live = m["livePhoto"]
        self.assertIn("token=live_example_03", live["downloadUrl"])
        self.assertTrue(live["downloadUrl"].startswith("https://"))
        self.assertEqual(live["token"], "live_example_03")

    def test_writers_prefer_download_url_without_media(self):
        from siwx import sns_export as E
        feed = self._feed()
        md_path = self.tmp / "a.md"
        E._write_markdown(md_path, [feed], {}, None)
        md = md_path.read_text(encoding="utf-8")
        self.assertIn("![image](https://shmmsns.qpic.cn/mmsns/a/0"
                      "?token=tok_example_01&idx=1)", md)
        self.assertIn("[实况照片](https://snsvideo.c2c.wechat.com/102/20202/"
                      "snsvideodownload?encfilekey=x&token=live_example_03&idx=1)", md)
        self.assertNotIn("token=old", md)

        txt_path = self.tmp / "a.txt"
        E._write_txt(txt_path, [feed], {}, None)
        txt = txt_path.read_text(encoding="utf-8")
        self.assertIn("<image> https://shmmsns.qpic.cn/mmsns/a/0"
                      "?token=tok_example_01&idx=1", txt)
        self.assertIn("<livephoto> https://snsvideo.c2c.wechat.com/", txt)

        html_path = self.tmp / "a.html"
        E._write_html(html_path, [feed], {}, None)
        html = html_path.read_text(encoding="utf-8")
        self.assertIn("token=tok_example_01", html)
        self.assertIn("token=live_example_03", html)
        # 无本地文件时标注「远程链接可能过期」
        self.assertIn("远程 CDN 链接，可能过期", html)
        self.assertNotIn("token=old", html)

    def test_local_file_still_wins(self):
        from siwx import sns_export as E
        feed = self._feed()
        media_map = {(self.TID, 0, ""): "media/p_0.jpg",
                     (self.TID, 0, "_live"): "media/p_0_live.mp4"}
        md_path = self.tmp / "b.md"
        E._write_markdown(md_path, [feed], media_map, None)
        md = md_path.read_text(encoding="utf-8")
        self.assertIn("![image](media/p_0.jpg)", md)
        self.assertIn("[实况照片](media/p_0_live.mp4)", md)
        self.assertNotIn("token=tok_example_01", md)

        html_path = self.tmp / "b.html"
        E._write_html(html_path, [feed], media_map, None)
        html = html_path.read_text(encoding="utf-8")
        self.assertIn('src="media/p_0.jpg"', html)
        self.assertIn('src="media/p_0_live.mp4"', html)
        self.assertNotIn("远程 CDN 链接，可能过期", html)


_EMOJI_XML = (
    "<SnsDataItem><TimelineObject><id>1</id><username>wxid_a</username>"
    "<createTime>1700000000</createTime><contentDesc>带表情的评论</contentDesc>"
    "<ContentObject><type>1</type><mediaList/></ContentObject></TimelineObject>"
    "<LocalExtraInfo><comment_user_list><user_comment>"
    "<username>wxid_b</username><nickname>小明</nickname>"
    "<content>哈哈</content><create_time>1700000001</create_time><type>2</type>"
    "<emojilist><emojiinfo><md5>" + "a" * 32 + "</md5>"
    "<width>86</width><height>86</height><size>1782</size>"
    "<sns_emoji_data>"
    "<url>http://vweixinf.tc.qq.com/110/20401/stodownload?m=abc</url>"
    "<thumb_url>http://vweixinf.tc.qq.com/110/20401/thumb</thumb_url>"
    "<encrypt_url>http://wxapp.tc.qq.com/262/20304/stodownload?m=def</encrypt_url>"
    "<aes_key>" + "d0" * 16 + "</aes_key>"
    "<extern_md5>" + "e4" * 16 + "</extern_md5>"
    "</sns_emoji_data></emojiinfo></emojilist>"
    "<imagelist><imageinfo>"
    "<url token='ctok' key='12345' enc_idx='1' md5='" + "b" * 32 + "'>"
    "http://shmmsns.qpic.cn/mmcomment/abc/0</url>"
    "<thumb_url token='ctok2' key='12345'>http://shmmsns.qpic.cn/mmcomment/abc/60</thumb_url>"
    "<width>964</width><height>1208</height><file_size>96147</file_size>"
    "<media_id>14817026313653858851</media_id><md5>" + "b" * 32 + "</md5>"
    "</imageinfo></imagelist>"
    "</user_comment></comment_user_list>"
    "<like_user_list><user_comment><username>wxid_c</username>"
    "<nickname>小红</nickname></user_comment></like_user_list>"
    "</LocalExtraInfo></SnsDataItem>"
)


class TestSnsInteraction(unittest.TestCase):
    """评论 / 点赞 / 表情的解析。"""

    def test_comment_and_like_split(self):
        feed = sns.parse_timeline(_EMOJI_XML)
        self.assertEqual(len(feed["comments"]), 1, "有内容+表情的应归为评论")
        self.assertEqual(len(feed["likes"]), 1, "无内容无表情的应归为点赞")
        c = feed["comments"][0]
        self.assertEqual(c["nickname"], "小明")
        self.assertEqual(c["content"], "哈哈")

    def test_emoji_fields_extracted(self):
        feed = sns.parse_timeline(_EMOJI_XML)
        e = feed["comments"][0]["emojis"][0]
        self.assertEqual(e["md5"], "a" * 32)
        self.assertEqual(e["width"], 86)
        self.assertIn("vweixinf.tc.qq.com", e["url"])
        self.assertIn("wxapp.tc.qq.com", e["encrypt_url"])
        self.assertEqual(e["aes_key"], "d0" * 16)
        self.assertEqual(e["extern_md5"], "e4" * 16)
        # 兼容字段仍在
        self.assertEqual(feed["comments"][0]["emoji_md5"], "a" * 32)

    def test_emoji_cached_in_export(self):
        from siwx import sns_export as E
        feed = sns.parse_timeline(_EMOJI_XML)
        d = E._feed_to_dict(feed)
        self.assertEqual(len(d["comments"][0]["emojis"]), 1)
        self.assertEqual(d["comments"][0]["emojis"][0]["md5"], "a" * 32)

    def test_concurrency_clamped(self):
        from siwx import sns_export as E
        self.assertEqual(E.clamp_concurrency(None), E.DEFAULT_CONCURRENCY)
        self.assertEqual(E.clamp_concurrency("abc"), E.DEFAULT_CONCURRENCY)
        self.assertEqual(E.clamp_concurrency(0), 1)
        self.assertEqual(E.clamp_concurrency(-5), 1)
        self.assertEqual(E.clamp_concurrency(999), E.MAX_CONCURRENCY)
        self.assertEqual(E.clamp_concurrency(3), 3)
        self.assertEqual(E.clamp_concurrency("7"), 7)

    def test_fetch_emoji_rejects_empty(self):
        from siwx import sns_cdn
        r = sns_cdn.fetch_emoji({})
        self.assertFalse(r["ok"])

    def test_comment_image_parsed_like_media(self):
        """评论内嵌图片与主图结构一致，token/key/md5 都要解析出来。"""
        feed = sns.parse_timeline(_EMOJI_XML)
        imgs = feed["comments"][0]["images"]
        self.assertEqual(len(imgs), 1)
        im = imgs[0]
        self.assertEqual(im["width"], 964)
        self.assertEqual(im["height"], 1208)
        self.assertEqual(im["total_size"], 96147)
        self.assertEqual(im["md5"], "b" * 32)
        self.assertEqual(im["token"], "ctok")          # 下载必需
        self.assertEqual(im["key"], "12345")
        self.assertEqual(im["enc_idx"], 1)
        self.assertIn("/mmcomment/", im["url"])
        self.assertEqual(im["type"], 2)

    def test_location_zero_coords_filtered(self):
        """实测多数动态的 location 是 0,0 占位，不应当成有效位置。"""
        base = ("<SnsDataItem><TimelineObject><id>1</id><username>u</username>"
                "<createTime>1700000000</createTime>"
                "<ContentObject><type>1</type><mediaList/></ContentObject>{loc}"
                "</TimelineObject></SnsDataItem>")
        zero = base.format(loc="<location latitude='0' longitude='0'/>")
        self.assertIsNone(sns.parse_timeline(zero)["location"])

        named = base.format(
            loc="<location latitude='0' longitude='0' poiName='某地' poiAddress='某路1号'/>")
        loc = sns.parse_timeline(named)["location"]
        self.assertEqual(loc["name"], "某地")
        self.assertEqual(loc["address"], "某路1号")

        coord = base.format(loc="<location latitude='31.23' longitude='121.47'/>")
        self.assertIsNotNone(sns.parse_timeline(coord)["location"])

    def test_media_el_handles_both_shapes(self):
        """media（<size> 属性）与 imageinfo（扁平字段）都要能解析。"""
        import xml.etree.ElementTree as ET
        m = ET.fromstring(
            "<media><type>2</type>"
            "<size width='100' height='80' totalSize='9'/>"
            "<url token='t1' key='k1' enc_idx='1'>http://h/mmsns/a/0</url>"
            "<thumb>http://h/mmsns/a/150</thumb></media>")
        d = sns._parse_media_el(m)
        self.assertEqual((d["width"], d["height"], d["total_size"]), (100, 80, 9))
        self.assertEqual(d["token"], "t1")
        self.assertEqual(d["thumb_url"], "http://h/mmsns/a/150")   # <thumb>
        self.assertEqual(d["enc_idx"], 1)

        ii = ET.fromstring(
            "<imageinfo><width>50</width><height>40</height><file_size>7</file_size>"
            "<thumb_url>http://h/mmcomment/a/60</thumb_url>"
            "<url token='t2'>http://h/mmcomment/a/0</url></imageinfo>")
        d2 = sns._parse_media_el(ii)
        self.assertEqual((d2["width"], d2["height"], d2["total_size"]), (50, 40, 7))
        self.assertEqual(d2["token"], "t2")
        self.assertEqual(d2["thumb_url"], "http://h/mmcomment/a/60")  # <thumb_url>
        self.assertIsNone(d2["key"])


class TestSnsCardParsing(unittest.TestCase):
    """卡片类动态（链接 / 视频号 / 直播 / 音乐 / 笔记）。

    ⭐ 关键事实（实测 5684 条真实库，见 docs/sns-todo.md §1）：
    **不存在 ``<appmsg>`` 节点**，卡片字段是 ``<ContentObject>`` 的直接子元素；
    而且 type 编号与语义会漂移（type 42/47 是音乐、34 是直播、26 是笔记），
    所以 ``card["kind"]`` 必须由**实际字段**推导，不能只看 type。
    """

    @staticmethod
    def _wrap(ctype: str, co_inner: str, desc: str = "", extra: str = "") -> str:
        return ("<SnsDataItem><TimelineObject><id>1</id><username>wxid_a</username>"
                "<createTime>1700000000</createTime>"
                f"<contentDesc>{desc}</contentDesc>"
                f"<ContentObject><type>{ctype}</type>{co_inner}</ContentObject>"
                f"{extra}</TimelineObject></SnsDataItem>")

    def test_link_card_fields(self):
        xml = self._wrap("3",
                         "<title>占位直播标题甲</title>"
                         "<description>7月29日 19:30</description>"
                         "<contentUrl>https://mp.weixin.qq.com/s?__biz=abc</contentUrl>"
                         "<mediaList><media><type>2</type>"
                         "<url token='t' key='k'>http://h/mmsns/cov/0</url>"
                         "</media></mediaList>",
                         extra="<sourceNickName>占位来源甲</sourceNickName>")
        feed = sns.parse_timeline(xml)
        card = feed["card"]
        self.assertEqual(card["kind"], "link")
        self.assertEqual(card["title"], "占位直播标题甲")
        self.assertEqual(card["description"], "7月29日 19:30")
        self.assertIn("mp.weixin.qq.com", card["content_url"])
        self.assertEqual(card["source"], "占位来源甲")
        self.assertEqual(card["cover_url"], "http://h/mmsns/cov/0")

    def test_music_card_kind_from_fields_not_type(self):
        """type 42 在早期文档里叫 finder_live，实际是音乐 —— kind 必须按字段判定。"""
        xml = self._wrap("42",
                         "<title>占位歌曲甲</title><description>占位歌手甲、占位歌手乙</description>"
                         "<contentUrl>https://t1.kugou.com/abc</contentUrl>"
                         "<musicShareItem><mvSingerName>占位歌手甲</mvSingerName>"
                         "<mvAlbumName>占位歌曲甲</mvAlbumName>"
                         "<musicDuration>226000</musicDuration></musicShareItem>")
        card = sns.parse_timeline(xml)["card"]
        self.assertEqual(card["kind"], "music")
        self.assertEqual(card["music"]["singer"], "占位歌手甲")
        self.assertEqual(card["music"]["album"], "占位歌曲甲")
        self.assertEqual(card["music"]["duration_ms"], 226000)

    def test_finder_feed_card(self):
        xml = self._wrap(
            "28",
            "<description>占位视频文案甲</description>"
            "<finderFeed><objectId>14711924164078868603</objectId>"
            "<feedType>4</feedType><nickname>占位主播甲</nickname>"
            "<avatar>http://wx.qlogo.cn/finderhead/abc</avatar>"
            "<mediaCount>1</mediaCount>"
            "<username>v2_060000231003b20f@finder</username>"
            "<mediaList>"
            # 第一条只有封面（实测很多 finderFeed 的 media 没有 <url>），
            # 视频地址要单独往后找，不能只认第一条
            "<media><mediaType>4</mediaType>"
            "<thumbUrl>http://wxapp.tc.qq.com/251/20304/stodownload?filekey=t</thumbUrl>"
            "<coverUrl>http://wxapp.tc.qq.com/251/20304/stodownload?filekey=c</coverUrl>"
            # 实测尺寸字段可能是 "1080.0"（浮点字符串）
            "<width>1080.0</width><height>608.0</height>"
            "<videoPlayDuration>255</videoPlayDuration></media>"
            "<media><mediaType>4</mediaType>"
            "<url>http://wxapp.tc.qq.com/251/20302/stodownload?encfilekey=x</url>"
            "<width>1080</width><height>608</height>"
            "<videoPlayDuration>255</videoPlayDuration></media>"
            "</mediaList></finderFeed>")
        feed = sns.parse_timeline(xml)
        card = feed["card"]
        self.assertEqual(card["kind"], "finder")
        self.assertEqual(card["cover_width"], 1080)
        self.assertEqual(card["cover_height"], 608)
        self.assertEqual(card["duration_s"], 255)
        self.assertIn("filekey=c", card["cover_url"])
        # ⭐ 视频地址来自第二条 media（第一条没有 <url>）
        self.assertIn("encfilekey=x", card["video_url"])
        f = card["finder"]
        self.assertEqual(f["nickname"], "占位主播甲")
        self.assertEqual(f["media_count"], 1)
        self.assertEqual(f["medias"][0]["media_type"], 4)
        self.assertEqual(f["medias"][0]["duration_s"], 255)
        # finderFeed 的媒体**不是**主 mediaList，不应混进 medias
        self.assertEqual(feed["medias"], [])

    def test_finder_live_card(self):
        xml = self._wrap("34",
                         "<finderLive><finderLiveID>2042905931828856520</finderLiveID>"
                         "<nickname>占位媒体甲</nickname>"
                         "<coverUrl>https://wxapp.tc.qq.com/251/20304/stodownload?encfilekey=y</coverUrl>"
                         "<desc>占位活动甲</desc><liveStatus>1</liveStatus>"
                         "<media><coverUrl>https://wxapp.tc.qq.com/251/20304/stodownload?encfilekey=y</coverUrl>"
                         "<width>1440</width><height>1920</height></media></finderLive>")
        card = sns.parse_timeline(xml)["card"]
        self.assertEqual(card["kind"], "live")
        self.assertEqual(card["live"]["nickname"], "占位媒体甲")
        self.assertEqual(card["live"]["desc"], "占位活动甲")
        self.assertEqual(card["live"]["status"], 1)
        self.assertEqual(card["cover_width"], 1440)

    def test_note_card(self):
        xml = self._wrap("26",
                         "<title>占位笔记标题甲</title><description>note description</description>"
                         "<noteinfo><edittime>1770794672</edittime><datalist count='2'>"
                         "<dataitem datatype='1' dataid='a'><datadesc>正文第一段</datadesc></dataitem>"
                         "<dataitem datatype='2' dataid='b'><datasize>1234</datasize></dataitem>"
                         "</datalist></noteinfo>")
        card = sns.parse_timeline(xml)["card"]
        self.assertEqual(card["kind"], "note")
        self.assertEqual(card["note"]["text"], "正文第一段")
        self.assertEqual(card["note"]["image_count"], 1)
        self.assertEqual(card["note"]["edit_time"], 1770794672)

    def test_plain_text_post_has_no_card(self):
        xml = self._wrap("1", "<mediaList/>", desc="只有正文")
        feed = sns.parse_timeline(xml)
        self.assertIsNone(feed["card"])
        # 没有卡片字段的 type 7/54（实测 117 + 91 条）同样为 None
        self.assertIsNone(sns.parse_timeline(self._wrap("7", "<mediaList/>"))["card"])

    def test_public_card_shape_is_stable(self):
        """对外形状由 `public_card` 统一，内部字段改名不能漏到 API/导出。

        （开发中踩过：前端读 ``card.cover``，而 API 直接透传内部 ``cover_url`` →
        封面静默不显示，且当时的测试喂的是导出形状所以没发现。）
        """
        xml = self._wrap(
            "28",
            "<description>文案</description><finderFeed><nickname>昵称</nickname>"
            "<mediaCount>2</mediaCount>"
            "<mediaList><media><mediaType>4</mediaType><coverUrl>http://h/c</coverUrl>"
            "<url>http://h/v</url><width>100</width><height>80</height>"
            "<videoPlayDuration>12</videoPlayDuration></media></mediaList></finderFeed>")
        internal = sns.parse_timeline(xml)["card"]
        # 内部形状（只在本模块内使用）
        self.assertIn("content_url", internal)
        self.assertIn("duration_s", internal)

        pub = sns.public_card(internal)
        self.assertEqual(set(pub), {"kind", "title", "description", "source", "url", "cover",
                                    "cover_width", "cover_height", "duration", "finder"})
        self.assertEqual(pub["url"], internal["content_url"])
        self.assertEqual(pub["cover"], internal["cover_url"])
        self.assertEqual(pub["duration"], internal["duration_s"])
        self.assertEqual(pub["cover_width"], 100)
        f = pub["finder"]
        self.assertEqual(f["media_count"], 2)
        self.assertEqual(f["video_url"], internal["video_url"])
        self.assertEqual(f["media"], internal["finder"]["medias"])
        self.assertIsNone(sns.public_card(None))

    def test_search_text_covers_card_fields(self):
        """卡片动态的 contentDesc 常为空，搜索必须能命中标题/歌手/昵称。"""
        music = sns.parse_timeline(self._wrap(
            "42", "<title>占位歌曲甲</title>"
                  "<musicShareItem><mvSingerName>占位歌手甲</mvSingerName>"
                  "<mvAlbumName>占位歌曲甲</mvAlbumName></musicShareItem>"))
        self.assertEqual(music["content_desc"], "")
        self.assertIn("占位歌曲甲", sns.search_text(music))
        self.assertIn("占位歌手甲", sns.search_text(music))

        finder = sns.parse_timeline(self._wrap(
            "28", "<finderFeed><nickname>占位主播乙</nickname>"
                  "<mediaList><media><mediaType>4</mediaType>"
                  "<coverUrl>http://h/cover</coverUrl></media></mediaList></finderFeed>"))
        self.assertIn("占位主播乙", sns.search_text(finder))

    def test_search_text_covers_media_description_and_location(self):
        """实测 type 54 的正文只存在于 mediaList/media/description；位置也可搜。"""
        xml = self._wrap("54", "<mediaList><media><type>2</type>"
                              "<description>占位正文甲</description>"
                              "<url>http://h/mmsns/a/0</url></media></mediaList>",
                         extra="<location latitude='31.2' longitude='121.4' poiName='外滩'/>")
        feed = sns.parse_timeline(xml)
        blob = sns.search_text(feed)
        self.assertIn("占位正文甲", blob)
        self.assertIn("外滩", blob)


class TestSnsCardExport(unittest.TestCase):
    """卡片 / 位置 / 评论图 进四种导出格式。"""

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory(prefix="siwx_sns_card_",
                                                ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)
        self.db = self.tmp / "sns" / "sns.db"

    def tearDown(self):
        self._tmp.cleanup()

    def _db(self):
        base = (1700000000 * 1000) << 23
        link = ("<SnsDataItem><TimelineObject><id>1</id><username>wxid_a</username>"
                "<createTime>1700000000</createTime><contentDesc>正文</contentDesc>"
                "<ContentObject><type>3</type><title>一篇好文</title>"
                "<description>摘要</description><contentUrl>https://mp.weixin.qq.com/s/x</contentUrl>"
                "<mediaList/></ContentObject>"
                "<location latitude='31.2' longitude='121.4' poiName='外滩' poiAddress='中山东一路'/>"
                "</TimelineObject>"
                "<LocalExtraInfo><comment_user_list><user_comment><username>wxid_b</username>"
                "<nickname>小明</nickname><content>好看</content><type>2</type>"
                "<imagelist><imageinfo><url token='t'>http://h/mmcomment/a/0</url>"
                "<width>100</width><height>80</height></imageinfo></imagelist>"
                "</user_comment></comment_user_list></LocalExtraInfo></SnsDataItem>")
        finder = ("<SnsDataItem><TimelineObject><id>2</id><username>wxid_c</username>"
                  "<createTime>1700000001</createTime><contentDesc>视频号内容</contentDesc>"
                  "<ContentObject><type>28</type><finderFeed>"
                  "<nickname>占位主播乙</nickname><mediaCount>1</mediaCount>"
                  "<mediaList><media><mediaType>4</mediaType>"
                  "<coverUrl>http://h/finder/cover</coverUrl>"
                  "<width>1080</width><height>608</height>"
                  "<videoPlayDuration>255</videoPlayDuration></media></mediaList>"
                  "</finderFeed></ContentObject></TimelineObject></SnsDataItem>")
        _make_sns_db_raw(self.db, [(_to_signed64(base + 2), "wxid_c", finder),
                                   (_to_signed64(base + 1), "wxid_a", link)])

    def test_keyword_matches_card_title(self):
        """真实缺陷回归：卡片标题可搜（此前只搜 contentDesc）。"""
        from siwx import sns_export as E
        self._db()
        r = E.run_sns_export(self.db, fx.DEMO_SELF, fmt="json",
                             export_root=self.tmp / "out", keyword="一篇好文")
        self.assertTrue(r["ok"], r.get("error"))
        self.assertEqual(r["count"], 1)

    def test_keyword_matches_finder_nickname(self):
        from siwx import sns_export as E
        self._db()
        r = E.run_sns_export(self.db, fx.DEMO_SELF, fmt="json",
                             export_root=self.tmp / "out", keyword="占位主播乙")
        self.assertEqual(r["count"], 1)

    def test_json_card_and_comment_image(self):
        import json as _json
        from siwx import sns_export as E
        self._db()
        r = E.run_sns_export(self.db, fx.DEMO_SELF, fmt="json",
                             export_root=self.tmp / "out")
        data = _json.loads(Path(r["file"]).read_text(encoding="utf-8"))
        posts = {p["author"]: p for p in data["posts"]}
        link = posts["wxid_a"]
        self.assertEqual(link["card"]["kind"], "link")
        self.assertEqual(link["card"]["title"], "一篇好文")
        self.assertEqual(link["card"]["url"], "https://mp.weixin.qq.com/s/x")
        self.assertEqual(link["location"]["name"], "外滩")
        self.assertEqual(link["comments"][0]["images"][0]["url"], "http://h/mmcomment/a/0")
        self.assertEqual(posts["wxid_c"]["card"]["finder"]["nickname"], "占位主播乙")

    def test_markdown_txt_html_card_blocks(self):
        from siwx import sns_export as E
        self._db()
        md = Path(E.run_sns_export(self.db, fx.DEMO_SELF, fmt="markdown",
                                   export_root=self.tmp / "out")["file"]).read_text(encoding="utf-8")
        self.assertIn("[一篇好文](https://mp.weixin.qq.com/s/x)", md)
        self.assertIn("📹 视频号 @占位主播乙", md)
        self.assertIn("📍 外滩", md)
        # 评论图有 token 时顺带拼成可下载链接（缺 token 的裸 URL 会 400）
        self.assertIn("![评论图](https://h/mmcomment/a/0?token=t&idx=1)", md)

        txt = Path(E.run_sns_export(self.db, fx.DEMO_SELF, fmt="txt",
                                    export_root=self.tmp / "out")["file"]).read_text(encoding="utf-8")
        self.assertIn("🔗 一篇好文", txt)
        self.assertIn("📍 外滩 中山东一路", txt)
        self.assertIn("<评论图> https://h/mmcomment/a/0?token=t&idx=1", txt)

        html = Path(E.run_sns_export(self.db, fx.DEMO_SELF, fmt="html",
                                     export_root=self.tmp / "out")["file"]).read_text(encoding="utf-8")
        self.assertIn('class="card card--link"', html)
        self.assertIn('class="card card--finder"', html)
        self.assertIn('href="https://mp.weixin.qq.com/s/x"', html)
        self.assertIn("http://h/finder/cover", html)
        self.assertIn("📍 外滩", html)
        self.assertIn('class="cm-img"', html)


class TestSnsTimeRange(unittest.TestCase):
    """时间范围过滤：tid 区间下推 + 秒级边界。"""

    def test_tid_bounds_cover_the_second(self):
        # 2026-09-30 12:00:00 这一秒内的所有随机低位都应落在 [lo, hi]
        sec = 1790740800
        lo, hi = sns.ts_to_tid_bounds(sec, sec)
        base = (sec * 1000) << 23
        self.assertLessEqual(lo, sns._to_signed64(base))
        self.assertLessEqual(sns._to_signed64(base + 999), hi)
        # 相邻秒必须被排除
        self.assertGreater(sns._to_signed64(((sec + 1) * 1000) << 23), hi)
        self.assertLess(sns._to_signed64((sec * 1000 - 1) << 23), lo)
        # 现代时间戳都在同一（负数）区，BETWEEN 语义才成立
        self.assertLess(lo, 0)
        self.assertLess(hi, 0)

    def test_tid_bounds_open_ended(self):
        lo, hi = sns.ts_to_tid_bounds(1790740800, None)
        self.assertIsNotNone(lo)
        self.assertIsNone(hi)
        lo2, hi2 = sns.ts_to_tid_bounds(None, 1790740800)
        self.assertIsNone(lo2)
        self.assertIsNotNone(hi2)
        self.assertEqual(sns.ts_to_tid_bounds(None, None), (None, None))

    def test_parse_ts_arg(self):
        self.assertEqual(sns.parse_ts_arg("1790740800"), 1790740800)
        self.assertEqual(sns.parse_ts_arg(1790740800), 1790740800)
        self.assertIsNone(sns.parse_ts_arg(""))
        self.assertIsNone(sns.parse_ts_arg("昨天"))
        # 日期字符串按本地时区解析
        import datetime as _dt
        got = sns.parse_ts_arg("2026-09-30")
        self.assertEqual(_dt.datetime.fromtimestamp(got).strftime("%Y-%m-%d"), "2026-09-30")
        self.assertEqual(sns.parse_ts_arg("2026-09-30"), sns.parse_ts_arg("2026/09/30"))


def _make_sns_db_times(path: Path, posts):
    """建库，posts = [(tid, user, xml)]（时间范围测试用，语义同 raw）。"""
    _make_sns_db_raw(path, posts)


class TestSnsApi(IsolatedRootCase):
    """API 层：账号隔离、分页、边界、异步导出任务。

    隔离统一到 tests/_base.IsolatedRootCase（此前本类只清 paths._PATH_CACHE，
    api_chat/插件注册表的模块级单例会在 discover 全量跑时跨套件残留）。
    """

    def setUp(self):
        super().setUp()
        self.acc = "wxid_api_test"
        db = self.tmp / "output" / self.acc / "sns" / "sns.db"
        base = (1700000000 * 1000) << 23
        _make_sns_db(db, [(_to_signed64(base + 2), "wxid_a", "hello world"),
                          (_to_signed64(base + 1), "wxid_b", "第二条")])

    @staticmethod
    def _client():
        from siwx.server import app
        return app.test_client()

    def test_accounts_lists_only_sns(self):
        d = self._client().get("/api/sns/accounts").get_json()
        self.assertEqual([a["wxid"] for a in d["accounts"]], [self.acc])
        self.assertEqual(d["accounts"][0]["count"], 2)

    def test_timeline_paging_and_filters(self):
        c = self._client()
        d = c.get(f"/api/sns/timeline?account={self.acc}&limit=1").get_json()
        self.assertEqual(len(d["timeline"]), 1)
        self.assertTrue(d["has_more"])
        self.assertIsNotNone(d["next_before_tid"])

        d2 = c.get(f"/api/sns/timeline?account={self.acc}&keyword=world").get_json()
        self.assertEqual(len(d2["timeline"]), 1)
        self.assertEqual(d2["timeline"][0]["user_name"], "wxid_a")

        d3 = c.get(f"/api/sns/timeline?account={self.acc}&username=wxid_b").get_json()
        self.assertEqual(len(d3["timeline"]), 1)

    def test_keyword_scan_truncated_gives_older_cursor(self):
        """P2-6：关键词超出扫描窗口时，要返回 truncated + 可续扫的游标，
        且按 before_tid 能翻到更早的命中（旧实现更早命中永远看不到）。"""
        from unittest import mock
        from siwx import api_sns
        acc = "wxid_kw_window"
        db = self.tmp / "output" / acc / "sns" / "sns.db"
        base = (1700000000 * 1000) << 23
        posts = []
        for i in range(12):
            text = "占位正文" + (" 关键词命中" if i == 0 else "")
            posts.append((_to_signed64(base + i), "wxid_a", _post_xml(i, text)))
        _make_sns_db_raw(db, posts)
        c = self._client()

        with mock.patch.object(api_sns, "KEYWORD_MAX_SCAN", 5):
            first = c.get(f"/api/sns/timeline?account={acc}"
                          "&keyword=关键词命中&limit=20").get_json()
            # 最新 5 条无命中：不能静默返回空，要标记截断并给出向更早的游标
            self.assertEqual(first["timeline"], [])
            self.assertTrue(first["has_more"])
            self.assertTrue(first["truncated"])
            self.assertIsNotNone(first["next_before_tid"])

            seen, cursor, pages = [], first["next_before_tid"], 0
            while cursor and pages < 10:
                page = c.get(f"/api/sns/timeline?account={acc}&keyword=关键词命中"
                             f"&limit=20&before_tid={cursor}").get_json()
                pages += 1
                seen += page["timeline"]
                if not page["has_more"]:
                    break
                cursor = page["next_before_tid"]
        # 12 条按每轮 5 条扫：11..7 / 6..2 / 1..0，两跳后取到最早的唯一命中
        self.assertEqual(pages, 2)
        self.assertEqual(len(seen), 1)
        self.assertIn("关键词命中", seen[0]["content_desc"])

    def test_keyword_limit_hit_keeps_existing_cursor(self):
        """命中达到 limit 时仍以最后一条命中为游标（与旧语义一致，不标截断）。"""
        from unittest import mock
        from siwx import api_sns
        acc = "wxid_kw_limit"
        db = self.tmp / "output" / acc / "sns" / "sns.db"
        base = (1700000000 * 1000) << 23
        posts = [(_to_signed64(base + i), "wxid_a",
                  _post_xml(i, "关键词命中" if i >= 3 else "占位正文"))
                 for i in range(6)]
        _make_sns_db_raw(db, posts)
        c = self._client()

        with mock.patch.object(api_sns, "KEYWORD_MAX_SCAN", 2):
            d = c.get(f"/api/sns/timeline?account={acc}"
                      "&keyword=关键词命中&limit=2").get_json()
        self.assertEqual(len(d["timeline"]), 2)
        self.assertTrue(d["has_more"])
        self.assertNotIn("truncated", d)
        self.assertEqual(d["next_before_tid"], d["timeline"][-1]["tid"])

    def test_timeline_paging_without_keyword_unchanged(self):
        """无关键词：LIMIT 直取，has_more / 游标语义与旧行为一致，无 truncated。"""
        acc = "wxid_page_plain"
        db = self.tmp / "output" / acc / "sns" / "sns.db"
        base = (1700000000 * 1000) << 23
        _make_sns_db_raw(db, [(_to_signed64(base + i), "wxid_a",
                               _post_xml(i, f"第{i}条")) for i in range(6)])
        c = self._client()
        d1 = c.get(f"/api/sns/timeline?account={acc}&limit=4").get_json()
        self.assertEqual(len(d1["timeline"]), 4)
        self.assertTrue(d1["has_more"])
        self.assertNotIn("truncated", d1)
        d2 = c.get(f"/api/sns/timeline?account={acc}&limit=4"
                   f"&before_tid={d1['next_before_tid']}").get_json()
        self.assertEqual(len(d2["timeline"]), 2)
        self.assertFalse(d2["has_more"])
        self.assertEqual(d2["next_before_tid"], d2["timeline"][-1]["tid"])

    def test_detail_and_errors(self):
        c = self._client()
        tid = c.get(f"/api/sns/timeline?account={self.acc}&limit=1").get_json()["timeline"][0]["tid"]
        self.assertEqual(c.get(f"/api/sns/detail?account={self.acc}&tid={tid}").status_code, 200)
        self.assertEqual(c.get(f"/api/sns/detail?account={self.acc}&tid=1").status_code, 404)
        self.assertEqual(c.get(f"/api/sns/detail?account={self.acc}&tid=abc").status_code, 400)

    def test_path_traversal_blocked(self):
        c = self._client()
        for bad in ("../..", "..", "a/b", "a\\b", ""):
            with self.subTest(account=bad):
                self.assertEqual(
                    c.get(f"/api/sns/timeline?account={bad}").status_code, 404)

    def test_export_validation(self):
        c = self._client()
        self.assertEqual(c.post("/api/sns/export",
                                json={"account": "nope", "format": "json"}).status_code, 404)
        self.assertEqual(c.post("/api/sns/export",
                                json={"account": self.acc, "format": "yaml"}).status_code, 400)

    def test_export_runs_as_job(self):
        """导出应走任务槽（异步），而不是同步阻塞请求。"""
        import time
        from siwx import server
        c = self._client()
        r = c.post("/api/sns/export", json={"account": self.acc, "format": "json"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json().get("started"))
        self.assertEqual(server._job["mode"], "sns_export")

        for _ in range(100):
            j = c.get("/api/job").get_json()
            if not j.get("running"):
                break
            time.sleep(0.1)
        self.assertFalse(j.get("running"), "任务未在预期时间内结束")
        self.assertTrue(j.get("ok"), j.get("logs"))
        rep = j.get("report") or {}
        self.assertEqual(rep.get("kind"), "sns_export")
        self.assertEqual(rep.get("count"), 2)

    def test_export_download_blocks_traversal(self):
        c = self._client()
        self.assertEqual(
            c.get("/api/sns/export/download?path=C:/Windows/win.ini").status_code, 403)
        self.assertEqual(c.get("/api/sns/export/download").status_code, 400)

    def test_friends_aggregated_by_sql(self):
        """发布者聚合走 user_name 列，不解析 XML。"""
        d = self._client().get(f"/api/sns/friends?account={self.acc}").get_json()
        fs = {f["username"]: f["count"] for f in d["friends"]}
        self.assertEqual(fs.get("wxid_a"), 1)
        self.assertEqual(fs.get("wxid_b"), 1)
        self.assertEqual(d["total"], 2)
        # names=0 时不带 display（或 display == username）
        d2 = self._client().get(
            f"/api/sns/friends?account={self.acc}&names=0").get_json()
        for f in d2["friends"]:
            self.assertEqual(f["display"], f["username"])

    def test_username_filter_pushed_to_sql(self):
        """指定 username 时应直接返回 limit 条，而不是「取候选再过滤」被稀释。"""
        c = self._client()
        d = c.get(f"/api/sns/timeline?account={self.acc}&username=wxid_a&limit=20").get_json()
        self.assertEqual(len(d["timeline"]), 1)
        self.assertEqual(d["timeline"][0]["user_name"], "wxid_a")

        # 不存在的发布者 → 空
        d2 = c.get(f"/api/sns/timeline?account={self.acc}&username=nobody&limit=20").get_json()
        self.assertEqual(len(d2["timeline"]), 0)

    def test_export_scoped_to_one_friend(self):
        """导出可限定单个发布者。"""
        import time
        from siwx import server
        c = self._client()
        c.post("/api/sns/export", json={"account": self.acc, "format": "json",
                                        "username": "wxid_a"})
        for _ in range(100):
            j = c.get("/api/job").get_json()
            if not j.get("running"):
                break
            time.sleep(0.1)
        self.assertTrue(j.get("ok"))
        self.assertEqual((j.get("report") or {}).get("count"), 1)

    def test_timeline_time_range_filter(self):
        """时间范围应下推成 tid 区间，并精确按秒过滤。"""
        acc = "wxid_range"
        db = self.tmp / "output" / acc / "sns" / "sns.db"
        days = [1700000000, 1700086400, 1700172800, 1700259200]      # 连续 4 天
        posts = []
        for i, ts in enumerate(days):
            xml = (f"<SnsDataItem><TimelineObject><id>{i}</id><username>wxid_a</username>"
                   f"<createTime>{ts}</createTime><contentDesc>第{i}天</contentDesc>"
                   "<ContentObject><type>1</type><mediaList/></ContentObject>"
                   "</TimelineObject></SnsDataItem>")
            posts.append((_to_signed64((ts * 1000) << 23), "wxid_a", xml))
        _make_sns_db_times(db, posts)
        c = self._client()

        d = c.get(f"/api/sns/timeline?account={acc}&limit=50").get_json()
        self.assertEqual(len(d["timeline"]), 4)

        # 只取中间两天（含端点）
        d2 = c.get(f"/api/sns/timeline?account={acc}&limit=50"
                   f"&start={days[1]}&end={days[2]}").get_json()
        self.assertEqual([p["ts"] for p in d2["timeline"]], [days[2], days[1]])

        # 单秒范围
        d3 = c.get(f"/api/sns/timeline?account={acc}&limit=50"
                   f"&start={days[3]}&end={days[3]}").get_json()
        self.assertEqual([p["ts"] for p in d3["timeline"]], [days[3]])

        # 只有下界 / 只有上界
        d4 = c.get(f"/api/sns/timeline?account={acc}&limit=50&start={days[2]}").get_json()
        self.assertEqual([p["ts"] for p in d4["timeline"]], [days[3], days[2]])
        d5 = c.get(f"/api/sns/timeline?account={acc}&limit=50&end={days[1]}").get_json()
        self.assertEqual([p["ts"] for p in d5["timeline"]], [days[1], days[0]])

        # 空区间
        d6 = c.get(f"/api/sns/timeline?account={acc}&limit=50"
                   f"&start={days[0] - 100}&end={days[0] - 50}").get_json()
        self.assertEqual(d6["timeline"], [])

        # 非法值按「不限」处理，不能 500
        d7 = c.get(f"/api/sns/timeline?account={acc}&limit=50&start=abc&end=昨天").get_json()
        self.assertEqual(len(d7["timeline"]), 4)

    def test_friends_avatar_flags_and_range(self):
        """friends 返回 has_avatar / first_ts / last_ts（供头像 + 排序用）。"""
        acc = "wxid_friends"
        acc_dir = self.tmp / "output" / acc
        db = acc_dir / "sns" / "sns.db"
        t0, t1 = 1700000000, 1700086400
        posts = []
        for i, (user, ts) in enumerate([("wxid_with", t0), ("wxid_with", t1),
                                        ("wxid_without", t1)]):
            xml = (f"<SnsDataItem><TimelineObject><id>{i}</id><username>{user}</username>"
                   f"<createTime>{ts}</createTime><contentDesc>x</contentDesc>"
                   "<ContentObject><type>1</type><mediaList/></ContentObject>"
                   "</TimelineObject></SnsDataItem>")
            posts.append((_to_signed64((ts * 1000) << 23) + i, user, xml))
        _make_sns_db_times(db, posts)

        # 造一个有头像的 head_image.db（image_buffer 为明文 JPEG）
        import sqlite3
        hi_dir = acc_dir / "head_image"
        hi_dir.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(hi_dir / "head_image.db")
        con.execute("CREATE TABLE head_image(username TEXT PRIMARY KEY, md5 TEXT, "
                    "image_buffer BLOB, update_time INTEGER)")
        con.execute("INSERT INTO head_image VALUES (?,?,?,?)",
                    ("wxid_with", "m", b"\xff\xd8\xffFAKE", 0))
        con.commit()
        con.close()

        d = self._client().get(f"/api/sns/friends?account={acc}&names=0").get_json()
        rows = {f["username"]: f for f in d["friends"]}
        self.assertTrue(rows["wxid_with"]["has_avatar"])
        self.assertFalse(rows["wxid_without"]["has_avatar"])
        self.assertEqual(rows["wxid_with"]["count"], 2)
        self.assertEqual(rows["wxid_with"]["first_ts"], t0)
        self.assertEqual(rows["wxid_with"]["last_ts"], t1)

        # names=0 时 display == username（不影响 has_avatar）
        self.assertEqual(rows["wxid_with"]["display"], "wxid_with")

    def test_emoji_requires_url(self):
        c = self._client()
        self.assertEqual(c.get("/api/sns/emoji").status_code, 400)
        self.assertEqual(c.get("/api/sns/emoji?emoji=notjson").status_code, 400)
        self.assertEqual(c.get('/api/sns/emoji?emoji={"foo":1}').status_code, 400)

    def test_timeline_keyword_matches_card_fields(self):
        """卡片标题/歌手可搜（此前只搜 contentDesc，卡片动态搜不到）。"""
        acc = "wxid_cards"
        db = self.tmp / "output" / acc / "sns" / "sns.db"
        base = (1700000000 * 1000) << 23
        link = ("<SnsDataItem><TimelineObject><id>9</id><username>wxid_a</username>"
                "<createTime>1700000000</createTime><contentDesc></contentDesc>"
                "<ContentObject><type>3</type><title>一篇好文</title>"
                "<contentUrl>https://mp.weixin.qq.com/s/x</contentUrl>"
                "<mediaList/></ContentObject></TimelineObject></SnsDataItem>")
        music = ("<SnsDataItem><TimelineObject><id>8</id><username>wxid_a</username>"
                 "<createTime>1700000000</createTime><contentDesc></contentDesc>"
                 "<ContentObject><type>42</type>"
                 "<musicShareItem><mvAlbumName>占位歌曲甲</mvAlbumName>"
                 "<mvSingerName>占位歌手甲</mvSingerName></musicShareItem>"
                 "<mediaList/></ContentObject></TimelineObject></SnsDataItem>")
        finder = ("<SnsDataItem><TimelineObject><id>7</id><username>wxid_a</username>"
                  "<createTime>1700000000</createTime><contentDesc></contentDesc>"
                  "<ContentObject><type>28</type><finderFeed><nickname>占位主播乙</nickname>"
                  "<mediaList><media><mediaType>4</mediaType>"
                  "<coverUrl>http://h/finder/cover</coverUrl>"
                  "<url>http://h/finder/v.mp4</url>"
                  "<videoPlayDuration>255</videoPlayDuration></media></mediaList>"
                  "</finderFeed></ContentObject></TimelineObject></SnsDataItem>")
        _make_sns_db_raw(db, [(_to_signed64(base + 9), "wxid_a", link),
                              (_to_signed64(base + 8), "wxid_a", music),
                              (_to_signed64(base + 7), "wxid_a", finder)])
        c = self._client()

        d = c.get(f"/api/sns/timeline?account={acc}&keyword=好文").get_json()
        self.assertEqual(len(d["timeline"]), 1)
        card = d["timeline"][0]["card"]
        self.assertEqual(card["kind"], "link")
        # ⭐ API 给的是 public_card 形状（url/cover/duration），不是内部字段名
        self.assertEqual(card["url"], "https://mp.weixin.qq.com/s/x")
        self.assertNotIn("content_url", card)

        d2 = c.get(f"/api/sns/timeline?account={acc}&keyword=占位歌手甲").get_json()
        self.assertEqual(len(d2["timeline"]), 1)
        self.assertEqual(d2["timeline"][0]["card"]["kind"], "music")
        self.assertEqual(d2["timeline"][0]["card"]["music"]["album"], "占位歌曲甲")

        d3 = c.get(f"/api/sns/timeline?account={acc}&keyword=占位主播乙").get_json()
        self.assertEqual(len(d3["timeline"]), 1)
        fc = d3["timeline"][0]["card"]
        self.assertEqual(fc["kind"], "finder")
        self.assertEqual(fc["finder"]["nickname"], "占位主播乙")
        self.assertEqual(fc["finder"]["video_url"], "http://h/finder/v.mp4")
        self.assertEqual(fc["cover"], "http://h/finder/cover")
        self.assertNotIn("cover_url", fc)

        # 详情接口同样是 public 形状
        tid = d3["timeline"][0]["tid"]
        post = c.get(f"/api/sns/detail?account={acc}&tid={tid}").get_json()["post"]
        self.assertEqual(post["card"]["finder"]["nickname"], "占位主播乙")

        # 负面用例：搜不到的词仍应为空
        d4 = c.get(f"/api/sns/timeline?account={acc}&keyword=不存在").get_json()
        self.assertEqual(len(d4["timeline"]), 0)


class TestSnsCdnDiagnosis(IsolatedRootCase):
    """CDN 拉不下来时：原因要对、要有日志、要看得见。

    背景（5684 条规模的样本库实测，2026-09-30）：
    * 视频 media 写成 ``<url key="0">`` + ``<enc key="929615230">``，
      旧实现把 ``"0"`` 当真密钥 → 密文 XOR 成乱码 → **100% 视频拉不下来**；
    * 视频域名上失败后又被后续 qpic 域名的 400 覆盖，报错方向全错；
    * 整条链路零日志 → 用户「图挂了但日志里什么都没有」。
    """

    def test_zero_placeholder_key_falls_back_to_enc_key(self):
        """真实 XML 片段：url@key="0" 是占位，真密钥在 <enc key>。"""
        import xml.etree.ElementTree as ET
        xml = ("<media><id>1</id><type>6</type><sub_type>0</sub_type>"
               "<url type='1' md5='" + "a" * 32 + "' key='0' enc_idx='0' "
               "videomd5='" + "b" * 32 + "'>http://h/102/20202/snsvideodownload?x=1</url>"
               "<size width='288' height='512' totalSize='6794'/>"
               "<videoDuration>18.83</videoDuration>"
               "<enc key='929615230'>1</enc></media>")
        d = sns._parse_media_el(ET.fromstring(xml))
        self.assertEqual(d["key"], "929615230")
        self.assertEqual(d["enc_key"], "929615230")

    def test_zero_and_empty_attrs_are_missing(self):
        import xml.etree.ElementTree as ET
        d = sns._parse_media_el(ET.fromstring(
            "<media><type>2</type><url token='0' key='0'>http://h/mmsns/a/0</url>"
            "<enc key='0'>0</enc></media>"))
        self.assertIsNone(d["key"])
        self.assertIsNone(d["token"])
        self.assertIsNone(d["enc_key"])
        self.assertIsNone(sns._meta_attr(None, "", "  ", "0", "none", "NULL"))
        self.assertEqual(sns._meta_attr("0", "42"), "42")

    def test_thumb_token_attribute_parsed(self):
        import xml.etree.ElementTree as ET
        d = sns._parse_media_el(ET.fromstring(
            "<media><type>2</type>"
            "<thumb token='tt'>http://h/mmsns/a/150</thumb>"
            "<url token='ut' key='5'>http://h/mmsns/a/0</url></media>"))
        self.assertEqual(d["token"], "ut")
        self.assertEqual(d["thumb_token"], "tt")

    def test_host_fallback_only_for_qpic(self):
        """视频域名不该被换成 qpic —— 只会多拿几个 400 把真实原因盖掉。"""
        vid = "https://shzjwxsns.video.qq.com/102/20202/snsvideodownload?encfilekey=x"
        self.assertEqual(sns_cdn._host_candidates(vid), [vid])
        img = "https://shmmsns.qpic.cn/mmsns/a/0?token=t&idx=1"
        self.assertEqual(len(sns_cdn._host_candidates(img)), 3)

    def test_is_wechat_cdn(self):
        self.assertTrue(sns_cdn.is_wechat_cdn("https://shmmsns.qpic.cn/mmsns/a/0"))
        self.assertTrue(sns_cdn.is_wechat_cdn("https://shzjwxsns.video.qq.com/x"))
        self.assertTrue(sns_cdn.is_wechat_cdn("https://wx.qlogo.cn/x"))
        # 视频号封面（实测 1606 个）与 c2c 视频域名必须放行
        self.assertTrue(sns_cdn.is_wechat_cdn("http://wxapp.tc.qq.com/251/20304/stodownload?x=1"))
        self.assertTrue(sns_cdn.is_wechat_cdn(
            "http://snsvideo.c2c.wechat.com/102/20202/snsvideodownload?x=1"))
        # 外链卡片：不是媒体，拒绝（顺带堵掉任意 URL 代理）
        self.assertFalse(sns_cdn.is_wechat_cdn("https://b23.tv/LgNWM4c"))
        self.assertFalse(sns_cdn.is_wechat_cdn("https://y.music.163.com/m/song?id=1"))
        self.assertFalse(sns_cdn.is_wechat_cdn("https://live.bilibili.com/21738461"))
        self.assertFalse(sns_cdn.is_wechat_cdn("http://evil.com/qpic.cn/x"))
        self.assertFalse(sns_cdn.is_wechat_cdn(""))
        # 日志里不能出现 token
        self.assertEqual(
            sns_cdn.safe_url("https://h.qpic.cn/mmsns/a/0?token=SECRET&idx=1"),
            "h.qpic.cn/mmsns/a/0")

    def test_fetch_media_rejects_non_cdn_and_logs(self):
        with self.assertLogs("siwx", level="WARNING") as cm:
            r = sns_cdn.fetch_media("https://b23.tv/abc", cache_dir=None)
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "not-cdn")
        self.assertTrue(any("[sns-media]" in line for line in cm.output))

    def test_undecodable_wins_over_later_http_error(self):
        """下载成功但认不出内容时，不能被后续域名的 400 覆盖成「HTTP 400」。"""
        import urllib.error
        calls = {"n": 0, "hosts": []}

        def fake_fetch(url, timeout=15.0, ctx=None):
            calls["n"] += 1
            calls["hosts"].append(url.split("/")[2])
            if calls["n"] == 1:
                return b"\x01\x02\x03" * 8, {"x-enc": "1"}
            raise urllib.error.HTTPError(url, 400, "Bad Request", {}, None)

        url = "https://shmmsns.qpic.cn/mmsns/a/0?token=t"
        old = sns_cdn.fetch
        sns_cdn.fetch = fake_fetch
        try:
            with self.assertLogs("siwx", level="WARNING") as cm:
                r = sns_cdn.fetch_media(url, key="12345", cache_dir=None)
        finally:
            sns_cdn.fetch = old
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "undecodable")
        self.assertEqual(r["hosts_tried"], 3)
        self.assertIn("已下载", r["error"])
        self.assertIsNone(r["status"])
        self.assertIn("[sns-media]", "\n".join(cm.output))

    def test_first_http_error_reported(self):
        """真 404 的图：报 404（而不是最后一个域名的状态码）。"""
        import urllib.error
        codes = []

        def fake_fetch(url, timeout=15.0, ctx=None):
            code = 404 if len(codes) == 0 else 400
            codes.append(code)
            raise urllib.error.HTTPError(url, code, "x", {}, None)

        url = "https://shmmsns.qpic.cn/mmsns/a/0?token=t"
        old = sns_cdn.fetch
        sns_cdn.fetch = fake_fetch
        try:
            r = sns_cdn.fetch_media(url, key="1", cache_dir=None)
        finally:
            sns_cdn.fetch = old
        self.assertFalse(r["ok"])
        self.assertEqual(r["status"], 404)
        self.assertEqual(r["reason"], "http-404")

    def test_encrypted_body_decrypts_with_parsed_key(self):
        """离线闭环：按 <enc key> 加密的体，用 parse_timeline 的 key 能解出 mp4。"""
        import xml.etree.ElementTree as ET
        key = 929615230
        plain = b"\x00\x00\x00 ftypisom" + b"\x00" * 32
        ks = sns_isaac64.keystream(key, len(plain))
        enc = bytes(a ^ b for a, b in zip(plain, ks))
        el = ET.fromstring(
            "<media><type>6</type><url key='0'>http://h/x/snsvideodownload?e=1</url>"
            f"<enc key='{key}'>1</enc></media>")
        parsed = sns._parse_media_el(el)
        self.assertEqual(sns_cdn.detect_mime(sns_cdn.decrypt_isaac(enc, parsed["key"]))[0],
                         "mp4")

    def test_api_media_rejects_external_and_exposes_reason(self):
        """SIWX_ROOT 由 IsolatedRootCase 统一隔离到临时目录。"""
        import urllib.error
        from siwx.server import app
        c = app.test_client()
        r = c.get("/api/sns/media?url=https://b23.tv/abc")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.get_json()["reason"], "not-cdn")

        # 404 的图：响应体要带原因，前端据此提示
        def fake_fetch(url, timeout=15.0, ctx=None):
            raise urllib.error.HTTPError(url, 404, "x", {}, None)

        old_fetch = sns_cdn.fetch
        sns_cdn.fetch = fake_fetch
        try:
            r2 = c.get("/api/sns/media?url=" +
                       "https%3A%2F%2Fshmmsns.qpic.cn%2Fmmsns%2Fa%2F0%3Ftoken%3Dt"
                       "&key=1&account=x")
        finally:
            sns_cdn.fetch = old_fetch
        self.assertEqual(r2.status_code, 404)
        body = r2.get_json()
        self.assertEqual(body["reason"], "http-404")
        self.assertEqual(body["hosts_tried"], 3)


class TestSnsCdnBudgetAndLimits(IsolatedRootCase):
    """审计 D1/D2/D3 回归：sns_media 磁盘预算、下载字节上限、重定向复校。"""

    # ── 审计 D1：sns_media 磁盘缓存字节预算（mtime LRU） ─────────────

    def test_cache_enforce_evicts_oldest_to_budget(self):
        import os
        d = self.tmp / "sns_media"
        d.mkdir(parents=True)
        old = d / "aaaa.jpg"
        new = d / "bbbb.jpg"
        part = d / "cccc.jpg.part"          # 崩溃残留的半截文件
        old.write_bytes(b"x" * 100)
        new.write_bytes(b"y" * 50)
        part.write_bytes(b"z" * 10)
        os.utime(old, (1000, 1000))          # 旧文件应先被淘汰
        removed = sns_cdn._sns_cache_enforce(d, max_bytes=50, force=True)
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        self.assertFalse(part.exists())      # .part 见一个删一个
        total = sum(p.stat().st_size for p in d.rglob("*") if p.is_file())
        self.assertLessEqual(total, 50)
        self.assertGreaterEqual(removed, 1)

    def test_cache_enforce_keeps_newest_single_oversize(self):
        """单文件即超预算：删无可删时保底不删最新文件（不能把刚下的删掉）。"""
        d = self.tmp / "sns_media"
        d.mkdir(parents=True)
        (d / "a.jpg").write_bytes(b"x" * 999)
        removed = sns_cdn._sns_cache_enforce(d, max_bytes=10, force=True)
        self.assertEqual(removed, 0)
        self.assertTrue((d / "a.jpg").exists())

    def test_fetch_media_write_triggers_enforce(self):
        """写入磁盘缓存后必须触发预算 enforce（读路径零开销，写路径兜底）。"""
        calls = []
        orig_enforce = sns_cdn._sns_cache_enforce
        orig_fetch = sns_cdn.fetch
        sns_cdn._sns_cache_enforce = lambda *a, **k: calls.append(a) or 0
        sns_cdn.fetch = lambda url, timeout=15.0, ctx=None: (b"\xff\xd8\xffDATA", {})
        try:
            r = sns_cdn.fetch_media("https://shmmsns.qpic.cn/mmsns/a/0?token=t",
                                    cache_dir=self.tmp / "sns_media")
        finally:
            sns_cdn._sns_cache_enforce = orig_enforce
            sns_cdn.fetch = orig_fetch
        self.assertTrue(r["ok"])
        self.assertTrue(calls)

    # ── 审计 D2：下载字节上限 + 分块落盘解密 ─────────────────────────

    def test_fetch_media_too_large(self):
        """响应体超过 MAX_MEDIA_BYTES：reason=too-large，error 是给人看的中文。"""
        orig_fetch = sns_cdn.fetch

        def fake_fetch(url, timeout=15.0, ctx=None):
            raise sns_cdn.MediaTooLargeError(sns_cdn.MAX_MEDIA_BYTES + 1)

        sns_cdn.fetch = fake_fetch
        try:
            with self.assertLogs("siwx", level="WARNING"):
                r = sns_cdn.fetch_media("https://shmmsns.qpic.cn/mmsns/a/0?token=t",
                                        cache_dir=None)
        finally:
            sns_cdn.fetch = orig_fetch
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "too-large")
        self.assertIn("MB", r["error"])
        self.assertEqual(r["hosts_tried"], 1)     # 镜像域名不会更小，不重试

    def test_fetch_enforces_max_bytes_while_chunked_read(self):
        """fetch 本体：分块读取累计超限立即抛 MediaTooLargeError。"""
        import email.message
        from unittest import mock

        class _FakeResp:
            code, msg = 200, "OK"

            def __init__(self, body):
                self.headers = email.message.Message()
                self._body = body

            def read(self, n=-1):
                out, self._body = self._body[:n], self._body[n:]
                return out

            def info(self):
                return self.headers

            def close(self):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class _FakeOpener:
            def open(self, req, timeout=None):
                return _FakeResp(b"1234567890abcdefghij")   # 20B，按 5B 分块

        old_max, old_chunk = sns_cdn.MAX_MEDIA_BYTES, sns_cdn._DOWNLOAD_CHUNK
        sns_cdn.MAX_MEDIA_BYTES = 10
        sns_cdn._DOWNLOAD_CHUNK = 5
        try:
            with mock.patch.object(sns_cdn.urllib.request, "build_opener",
                                   return_value=_FakeOpener()):
                with self.assertRaises(sns_cdn.MediaTooLargeError):
                    sns_cdn.fetch("https://shmmsns.qpic.cn/mmsns/a/0")
        finally:
            sns_cdn.MAX_MEDIA_BYTES = old_max
            sns_cdn._DOWNLOAD_CHUNK = old_chunk

    def test_chunked_decrypt_matches_oneshot(self):
        """分块解密与一次性解密逐字节一致（块边界不能扰动 ISAAC64 流）。"""
        import random
        old_chunk = sns_cdn._DOWNLOAD_CHUNK
        sns_cdn._DOWNLOAD_CHUNK = 7          # 长度不整除，制造跨块边界
        try:
            rnd = random.Random(42)
            plain = bytes(rnd.randrange(256) for _ in range(100))
            key = 929615230
            ks = sns_isaac64.keystream(key, len(plain))
            enc = bytes(a ^ b for a, b in zip(plain, ks))
            src = self.tmp / "raw"
            dst = self.tmp / "dec"
            src.write_bytes(enc)
            sns_cdn.decrypt_isaac_file(src, dst, key)
            self.assertEqual(dst.read_bytes(), plain)
            self.assertEqual(sns_cdn.decrypt_isaac(enc, key), plain)
        finally:
            sns_cdn._DOWNLOAD_CHUNK = old_chunk

    # ── 审计 D3：重定向后复校 host ───────────────────────────────────

    @staticmethod
    def _fake_transport(loc):
        """带 ``redirect=1`` 的 URL 返回 302 → loc；其余 URL 返回 200 + body。"""
        import email.message

        class _Resp:
            def __init__(self, code, location=None, body=b""):
                self.code = code
                self.msg = "Found" if code == 302 else "OK"
                h = email.message.Message()
                if location:
                    h["Location"] = location
                self.headers = h
                self._body = body

            def read(self, n=-1):
                out, self._body = self._body[:n], self._body[n:]
                return out

            def info(self):
                return self.headers

            def close(self):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_open(handler, req):
            if "redirect=1" in req.full_url:
                return _Resp(302, location=loc["v"])
            return _Resp(200, body=b"IMGDATA")

        return fake_open

    def _patch_transport(self, loc):
        from unittest import mock
        fake = self._fake_transport(loc)
        # http/https 两个入口都换成假传输层，重定向机制走真实 urllib 链路
        return (mock.patch.object(sns_cdn.urllib.request.HTTPHandler, "http_open", fake),
                mock.patch.object(sns_cdn.urllib.request.HTTPSHandler, "https_open", fake))

    def test_redirect_to_cdn_domain_allowed(self):
        """302 到同域（仍是微信 CDN）：正常跟随并拿到目标内容。"""
        loc = {"v": "https://shmmsns.qpic.cn/mmsns/b/0"}
        pa, pb = self._patch_transport(loc)
        with pa, pb:
            body, headers = sns_cdn.fetch("https://shmmsns.qpic.cn/mmsns/a/0?redirect=1")
        self.assertEqual(body, b"IMGDATA")

    def test_redirect_offsite_rejected(self):
        """302 到非 CDN 域：fetch 抛 OffsiteRedirectError，
        fetch_media 转成 reason=offsite-redirect（中文 error）。"""
        loc = {"v": "https://evil.com/steal"}
        pa, pb = self._patch_transport(loc)
        with pa, pb:
            with self.assertRaises(sns_cdn.OffsiteRedirectError):
                sns_cdn.fetch("https://shmmsns.qpic.cn/mmsns/a/0?redirect=1")
            with self.assertLogs("siwx", level="WARNING"):
                r = sns_cdn.fetch_media(
                    "https://shmmsns.qpic.cn/mmsns/a/0?redirect=1&token=t",
                    cache_dir=None)
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "offsite-redirect")
        self.assertIn("重定向", r["error"])

    def test_api_media_large_file_streams_from_cache(self):
        """审计 D2：超过 MEDIA_INLINE_MAX_BYTES 的结果走 file 模式，
        /api/sns/media 用 send_file(conditional=True) 流式发送而不是整包 Response。"""
        from siwx.server import app
        (self.tmp / "output" / "wxid_test_media").mkdir(parents=True, exist_ok=True)
        c = app.test_client()
        orig_fetch, orig_inline = sns_cdn.fetch, sns_cdn.MEDIA_INLINE_MAX_BYTES
        sns_cdn.MEDIA_INLINE_MAX_BYTES = 4          # body 8B > 4B → file 模式
        sns_cdn.fetch = lambda url, timeout=15.0, ctx=None: (b"\xff\xd8\xffDATA", {})
        try:
            r = c.get("/api/sns/media?url=https%3A%2F%2Fshmmsns.qpic.cn%2Fmmsns%2Fa%2F0"
                      "&account=wxid_test_media")
        finally:
            sns_cdn.fetch = orig_fetch
            sns_cdn.MEDIA_INLINE_MAX_BYTES = orig_inline
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data, b"\xff\xd8\xffDATA")
        self.assertEqual(r.headers["X-SIWX-SNS-Cached"], "0")

    def test_api_overview_reports_media_cache(self):
        """审计 D1：/api/settings/overview 带两套缓存的只读占用统计。"""
        from siwx.server import app
        c = app.test_client()
        mc = c.get("/api/settings/overview").get_json()["media_cache"]
        self.assertIn("chat", mc)
        self.assertIn("bytes", mc["sns_media"])
        self.assertEqual(mc["sns_media"]["max_bytes"],
                         sns_cdn.SNS_MEDIA_CACHE_MAX_BYTES)


class TestSnsMcp(IsolatedRootCase):
    """MCP 层：直接调用 mcp_server 的 SNS 工具处理函数（不经 HTTP）。"""

    def setUp(self):
        super().setUp()
        self.acc = "wxid_mcp_test"
        db = self.tmp / "output" / self.acc / "sns" / "sns.db"
        base = (1700000000 * 1000) << 23
        _make_sns_db(db, [(_to_signed64(base + 2), "wxid_a", "hello world"),
                          (_to_signed64(base + 1), "wxid_b", "第二条动态"),
                          (_to_signed64(base + 3), "wxid_a", "第三条 hello again")])
        self.base = base

    def _tool(self, name, args):
        import json as _json
        from siwx import mcp_server as M
        return _json.loads(getattr(M, f"tool_{name}")(args))

    def test_sns_tools_registered(self):
        from siwx import mcp_server as M
        names = {t["name"] for t in M.TOOLS}
        for n in ("list_sns_accounts", "get_sns_timeline", "get_sns_detail",
                  "get_sns_friends", "export_sns"):
            self.assertIn(n, names)
            self.assertIn(n, M._HANDLERS)

    def test_list_sns_accounts(self):
        d = self._tool("list_sns_accounts", {})
        self.assertEqual([a["wxid"] for a in d["accounts"]], [self.acc])
        self.assertEqual(d["accounts"][0]["count"], 3)

    def test_timeline_paging_and_filters(self):
        d = self._tool("get_sns_timeline", {"account": self.acc, "limit": 2})
        self.assertEqual(d["total"], 2)
        self.assertTrue(d["has_more"])
        self.assertIsNotNone(d["next_before_tid"])
        # 游标翻页：before_tid 之后的更早动态
        d2 = self._tool("get_sns_timeline",
                        {"account": self.acc, "limit": 10,
                         "before_tid": d["next_before_tid"]})
        self.assertEqual(d2["total"], 1)

        # 关键词（含多词命中：hello 在两条里）
        d3 = self._tool("get_sns_timeline",
                        {"account": self.acc, "keyword": "hello"})
        self.assertEqual(d3["total"], 2)

        # 发布者过滤
        d4 = self._tool("get_sns_timeline",
                        {"account": self.acc, "username": "wxid_b"})
        self.assertEqual(d4["total"], 1)
        self.assertEqual(d4["posts"][0]["user_name"], "wxid_b")

        # 时间范围（合成库三条动态同秒，范围应全命中）
        newest = self._tool("get_sns_timeline", {"account": self.acc, "limit": 1})
        ts = newest["posts"][0]["ts"]
        d5 = self._tool("get_sns_timeline",
                        {"account": self.acc, "start": ts, "end": ts})
        self.assertEqual(d5["total"], 3)
        # 下一秒起应为空
        d6 = self._tool("get_sns_timeline",
                        {"account": self.acc, "start": ts + 1})
        self.assertEqual(d6["total"], 0)

    def test_timeline_slim_shape_strips_urls(self):
        """精简形状：不得携带 CDN URL（AI 客户端取不了媒体）。"""
        d = self._tool("get_sns_timeline", {"account": self.acc})
        blob = _to_json_text(d)
        self.assertNotIn("http", blob)
        # 精简形状应带互动计数与卡片键
        p = d["posts"][0]
        for k in ("tid", "ts", "user_name", "kind", "content_desc",
                  "media_count", "like_count", "comment_count"):
            self.assertIn(k, p)

    def test_detail_full_comments(self):
        import json as _json
        # 用带评论/点赞的库（复用 TestSnsInteraction 的 _EMOJI_XML）
        from siwx import paths
        db = (self.tmp / "output" / "wxid_mcp_detail" / "sns" / "sns.db")
        base = (1700000000 * 1000) << 23
        _make_sns_db_raw(db, [(_to_signed64(base + 9), "wxid_a", _EMOJI_XML)])
        old_acc = self.acc
        d = self._tool("get_sns_detail",
                       {"account": "wxid_mcp_detail", "tid": _to_signed64(base + 9)})
        self.assertEqual(d["comment_count"], 1)
        self.assertEqual(d["comments"][0]["content"], "哈哈")
        self.assertEqual(d["comments"][0]["nickname"], "小明")
        self.assertTrue(d["comments"][0]["has_emoji"])
        self.assertEqual(d["comments"][0]["image_count"], 1)
        self.assertEqual(d["like_count"], 1)
        self.assertIn("小红", d["likes"])
        # URL 不得出现在详情里
        self.assertNotIn("http", _to_json_text(d))

    def test_friends_aggregation(self):
        d = self._tool("get_sns_friends", {"account": self.acc})
        self.assertEqual(d["total"], 2)
        top = d["friends"][0]        # 按动态数降序：wxid_a 有 2 条
        self.assertEqual(top["username"], "wxid_a")
        self.assertEqual(top["count"], 2)
        self.assertIn("display", top)

    def test_export_sns(self):
        d = self._tool("export_sns", {"account": self.acc, "format": "json"})
        self.assertTrue(d["ok"], d.get("error"))
        self.assertEqual(d["count"], 3)
        self.assertTrue(Path(d["file"]).is_file())

        # 关键词过滤
        d2 = self._tool("export_sns",
                        {"account": self.acc, "format": "json", "keyword": "world"})
        self.assertEqual(d2["count"], 1)

        # 非法格式
        with self.assertRaises(ValueError):
            self._tool("export_sns", {"account": self.acc, "format": "yaml"})

    def test_account_validation(self):
        from siwx import mcp_server as M
        for bad in ("", "../..", "a/b", "a\\b", "nope"):
            with self.subTest(account=bad):
                with self.assertRaises(ValueError):
                    M.tool_get_sns_timeline({"account": bad})

    def test_mcp_jsonrpc_tools_list(self):
        """tools/list 应返回全部内置工具（含 5 个 SNS 工具），且 schema 为 object。"""
        import json as _json
        from siwx import mcp_server as M
        names = {t["name"] for t in M._all_tools()}
        self.assertTrue({"list_sns_accounts", "get_sns_timeline",
                         "get_sns_detail", "get_sns_friends", "export_sns"} <= names)
        for t in M.TOOLS:
            self.assertEqual(t["inputSchema"]["type"], "object")
            self.assertTrue(t["description"])


# ── 小黄脸（微信内置表情）─────────────────────────────────────────────
# 朋友圈正文/评论里存的是 `[庆祝]` 这类文本标签，三处出口要一致：
# 前端 v-html 渲染 /api/sns/face 的图、HTML 导出内联 base64、其余格式留原文。

class TestSnsFaceHtml(unittest.TestCase):
    """导出侧替换器：只换权威表里的名字，且替换发生在转义之后。"""

    def test_known_face_becomes_inline_img(self):
        from siwx import sns_export as E
        html = E._face_html("开工了[庆祝]")
        self.assertIn('<img class="wx-face"', html)
        self.assertIn("data:image/png;base64,", html)
        self.assertIn('alt="[庆祝]"', html)
        self.assertIn("开工了", html)
        # 标签只保留在 alt/title（无障碍与鼠标悬停），正文位置不再有 [庆祝]
        self.assertEqual(html.count("[庆祝]"), 2)
        self.assertNotIn(">[庆祝]<", html)

    def test_unknown_token_kept_verbatim(self):
        from siwx import sns_export as E
        self.assertEqual(E._face_html("抬一手[这是不存在的表情]"),
                         "抬一手[这是不存在的表情]")

    def test_mixed_only_known_replaced(self):
        from siwx import sns_export as E
        html = E._face_html("[微笑]配[瞎写的]")
        self.assertEqual(html.count("<img"), 1)
        self.assertIn("[瞎写的]", html)

    def test_escape_happens_before_replace(self):
        from siwx import sns_export as E
        html = E._face_html("<script>alert(1)</script>[微笑]")
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn('<img class="wx-face"', html)

    def test_empty(self):
        from siwx import sns_export as E
        self.assertEqual(E._face_html(""), "")
        self.assertEqual(E._face_html(None), "")

    def test_only_used_faces_inlined(self):
        """只注入用到的图：146 个全量塞进去会让导出文件膨胀近 1MB。"""
        from siwx import sns_export as E
        html = E._face_html("[微笑]")
        self.assertEqual(html.count("data:image/png;base64,"), 1)


class TestSnsExportFaces(unittest.TestCase):
    """导出管线：HTML 内联表情，markdown/json/txt 保持 `[表情名]` 原文。"""

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory(prefix="siwx_sns_face_",
                                                ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)
        self.db = self.tmp / "sns" / "sns.db"
        base = (1700000000 * 1000) << 23
        _make_sns_db(self.db, [(_to_signed64(base + 1), "wxid_a", "今天[庆祝]真好"),
                               (_to_signed64(base + 2), "wxid_b", "纯文字动态")])

    def tearDown(self):
        self._tmp.cleanup()

    def test_html_export_inlines_face(self):
        from siwx import sns_export as E
        r = E.run_sns_export(self.db, fx.DEMO_SELF, fmt="html",
                             export_root=self.tmp / "out")
        self.assertTrue(r["ok"], r.get("error"))
        html = Path(r["file"]).read_text(encoding="utf-8")
        self.assertIn('<img class="wx-face"', html)
        self.assertIn("data:image/png;base64,", html)
        self.assertNotIn(">[庆祝]<", html)     # 正文位置已换成图
        self.assertEqual(html.count('alt="[庆祝]"'), 1)
        # 样式随文件自带，离线也能对齐基线
        self.assertIn(".wx-face{width:20px", html)

    def test_other_formats_keep_token(self):
        from siwx import sns_export as E
        for fmt in ("markdown", "json", "txt"):
            with self.subTest(fmt=fmt):
                r = E.run_sns_export(self.db, fx.DEMO_SELF, fmt=fmt,
                                     export_root=self.tmp / "out")
                self.assertTrue(r["ok"], r.get("error"))
                text = Path(r["file"]).read_text(encoding="utf-8")
                self.assertIn("[庆祝]", text)
                self.assertNotIn("wx-face", text)


class TestSnsFaceApi(IsolatedRootCase):
    """表情接口：名单来自 wx_faces 权威表，单图按名字查表定序号。"""

    @staticmethod
    def _client():
        from siwx.server import app
        return app.test_client()

    def test_faces_lists_authoritative_names(self):
        from siwx import wx_faces
        r = self._client().get("/api/sns/faces")
        self.assertEqual(r.status_code, 200)
        names = r.get_json()["names"]
        self.assertEqual(len(names), len(wx_faces.NAMES))
        self.assertIn("庆祝", names)
        # 前端按"不带方括号"的名字比对 token
        self.assertNotIn("[庆祝]", names)
        self.assertIn("max-age=86400", r.headers.get("Cache-Control", ""))

    def test_face_returns_png(self):
        c = self._client()
        for name in ("庆祝", "微笑"):
            with self.subTest(name=name):
                r = c.get("/api/sns/face", query_string={"name": name})
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.mimetype, "image/png")
                self.assertTrue(r.data.startswith(b"\x89PNG"))

    def test_face_rejects_unknown_and_path_like(self):
        c = self._client()
        # 名字先查表再定序号，路径穿越串不可能命中
        for bad in ("", "不存在", "[庆祝]", "../emoji/f000.png", "f000"):
            with self.subTest(name=bad):
                r = c.get("/api/sns/face", query_string={"name": bad})
                self.assertEqual(r.status_code, 404)
                self.assertIn("error", r.get_json())


class TestSnsFrontendFaces(unittest.TestCase):
    """前端静态断言：正文与评论都走 faceHtml，名单在首屏渲染前就位。"""

    def setUp(self):
        self.js = (ROOT / "siwx" / "ui" / "pages" / "sns.js").read_text(encoding="utf-8")
        self.css = (ROOT / "siwx" / "ui" / "pages" / "sns.css").read_text(encoding="utf-8")

    def test_text_and_comment_use_face_html(self):
        self.assertIn('v-html="faceHtml(post.content_desc)"', self.js)
        self.assertIn('v-html="faceHtml(c.content)"', self.js)
        self.assertNotIn('class="sns-text">{{ post.content_desc }}', self.js)

    def test_escape_before_replace(self):
        # faceHtml 内部先 esc()，替换的是转义后的文本，不新增 XSS 面
        self.assertIn("safeUrl, esc } = window.SX;", self.js)
        self.assertIn("const s = esc(text || '');", self.js)

    def test_degrades_without_names(self):
        self.assertIn("if (!faceNames.size) return s;", self.js)

    def test_names_loaded_before_first_paint(self):
        self.assertIn("/api/sns/faces", self.js)
        self.assertIn("await loadFaceNames();", self.js)

    def test_css_has_wx_face(self):
        self.assertIn(".wx-face { width: 20px; height: 20px;", self.css)


# ── 动态图片（实况照片 mp4）只加密前 128KB ─────────────────────────────
# 微信 CDN 对 snsvideodownload 类资源只加密前 128KB，其后是明文。旧实现整文件
# XOR 会把明文尾部再异或一遍，mp4 从 128KB 起全部损坏（现象「只有前 1 秒能播」）。
# 这组用例把边界、旧缺陷位置、以及「图片不受影响」钉死，避免后续再退回整文件解密。

class TestSnsMediaHeadDecrypt(unittest.TestCase):
    KEY = 1234567890
    H = sns_cdn.VIDEO_ENC_HEAD

    @staticmethod
    def _fake_mp4(n: int) -> bytes:
        head = b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00isomiso2mp41"
        return head + bytes((i * 37 + 11) % 256 for i in range(n - len(head)))

    def test_video_roundtrip_when_only_head_encrypted(self):
        plain = self._fake_mp4(self.H + 200_000)
        cipher = sns_cdn.decrypt_isaac(plain[:self.H], self.KEY) + plain[self.H:]
        # 前提：密文认不出格式，否则 fetch_media 根本不会走解密分支
        self.assertIsNone(sns_cdn.detect_mime(cipher)[0])
        self.assertEqual(sns_cdn.decrypt_media(cipher, self.KEY), plain)

    def test_exactly_head_size_is_fully_encrypted(self):
        plain = self._fake_mp4(self.H)
        cipher = sns_cdn.decrypt_isaac(plain, self.KEY)
        self.assertEqual(sns_cdn.decrypt_media(cipher, self.KEY), plain)

    def test_smaller_than_head_is_fully_encrypted(self):
        plain = self._fake_mp4(self.H // 2)
        cipher = sns_cdn.decrypt_isaac(plain, self.KEY)
        self.assertEqual(sns_cdn.decrypt_media(cipher, self.KEY), plain)

    def test_large_image_still_whole_file_encrypted(self):
        """图片仍是整文件加密：>128KB 也不能走「头部解密 + 尾部透传」。"""
        plain = b"\x89PNG\r\n\x1a\n" + bytes((i * 13) % 256 for i in range(self.H + 5000))
        cipher = sns_cdn.decrypt_isaac(plain, self.KEY)
        self.assertEqual(sns_cdn.decrypt_media(cipher, self.KEY), plain)

    def test_legacy_whole_file_xor_breaks_exactly_at_boundary(self):
        """固化旧实现缺陷位置：首个坏字节恰在 128KB，与「只播 1 秒」的观感对应。"""
        plain = self._fake_mp4(self.H + 50_000)
        cipher = sns_cdn.decrypt_isaac(plain[:self.H], self.KEY) + plain[self.H:]
        legacy = sns_cdn.decrypt_isaac(cipher, self.KEY)
        self.assertNotEqual(legacy, plain)
        first = next(i for i, (a, b) in enumerate(zip(legacy, plain)) if a != b)
        self.assertEqual(first, self.H)


class TestSnsVideoCacheVersioning(unittest.TestCase):
    """缓存版本化：旧「整文件 XOR」产物必须失效，新旧命名不能互相命中。"""

    URL = "https://snsvideodownload.qpic.cn/mmsns/demo/0?k=1"
    KEY = 1234567890

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory(prefix="siwx_sns_vcache_",
                                                ignore_cleanup_errors=True)
        self.cache = Path(self._tmp.name)
        self.stem = sns_cdn.cache_key(self.URL)

    def tearDown(self):
        self._tmp.cleanup()

    def test_cached_video_file_ignores_legacy_artifact(self):
        legacy = self.cache / f"{self.stem}.mp4"
        legacy.write_bytes(b"legacy-broken")
        self.assertIsNone(sns_cdn.cached_video_file(self.cache, self.URL))
        fresh = self.cache / f"{sns_cdn.VIDEO_CACHE_TAG}_{self.stem}.mp4"
        fresh.write_bytes(b"fresh")
        self.assertEqual(sns_cdn.cached_video_file(self.cache, self.URL), fresh)

    def test_tagged_path_and_read_cached_agree(self):
        p = sns_cdn.cached_path(self.cache, self.URL, "mp4",
                                tag=sns_cdn.VIDEO_CACHE_TAG)
        self.assertEqual(p.name, f"{sns_cdn.VIDEO_CACHE_TAG}_{self.stem}.mp4")
        p.write_bytes(b"fresh")
        data, ext, _mime = sns_cdn.read_cached(self.cache, self.URL,
                                               tag=sns_cdn.VIDEO_CACHE_TAG)
        self.assertEqual((data, ext), (b"fresh", "mp4"))
        # 不带 tag 的读取看不到 v2 产物（图片路径保持原命名，互不影响）
        self.assertIsNone(sns_cdn.read_cached(self.cache, self.URL))

    def test_untagged_cache_invisible_to_tagged_read(self):
        (self.cache / f"{self.stem}.mp4").write_bytes(b"legacy")
        self.assertIsNone(sns_cdn.read_cached(self.cache, self.URL,
                                              tag=sns_cdn.VIDEO_CACHE_TAG))

    def test_fetch_media_redownloads_and_writes_tagged_cache(self):
        """旧坏缓存存在时必须重下并写成 v2_ 文件，第二次才允许命中缓存。"""
        from unittest import mock
        H = sns_cdn.VIDEO_ENC_HEAD
        plain = TestSnsMediaHeadDecrypt._fake_mp4(H + 40_000)
        cipher = (sns_cdn.decrypt_isaac(plain[:H], self.KEY)
                  + plain[H:])
        (self.cache / f"{self.stem}.mp4").write_bytes(b"legacy-broken")
        with mock.patch.object(sns_cdn, "fetch", return_value=(cipher, {})):
            r = sns_cdn.fetch_media(self.URL, key=self.KEY,
                                    cache_dir=self.cache, hosts=1)
        self.assertTrue(r["ok"], r.get("error"))
        self.assertTrue(r["encrypted"])
        self.assertFalse(r["cached"])
        self.assertEqual(r["data"], plain)
        fresh = self.cache / f"{sns_cdn.VIDEO_CACHE_TAG}_{self.stem}.mp4"
        self.assertTrue(fresh.is_file())
        self.assertEqual(fresh.read_bytes(), plain)
        with mock.patch.object(sns_cdn, "fetch",
                               side_effect=AssertionError("不应重新下载")):
            r2 = sns_cdn.fetch_media(self.URL, key=self.KEY,
                                     cache_dir=self.cache, hosts=1)
        self.assertTrue(r2["ok"], r2.get("error"))
        self.assertTrue(r2["cached"])
        self.assertEqual(r2["data"], plain)


def _to_json_text(obj) -> str:
    import json as _json
    return _json.dumps(obj, ensure_ascii=False)


if __name__ == "__main__":
    unittest.main()
