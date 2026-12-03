import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from assistant_cli import bilibili_subtitles as bili


BVID = "BV1abc234xyz"


def view():
    return {"code": 0, "message": "OK", "data": {
        "bvid": BVID, "aid": 123456, "cid": 111, "pubdate": 1700000000,
        "title": "合成公开视频", "duration": 240,
        "pages": [
            {"page": 1, "cid": 111, "part": "第一分P"},
            {"page": 2, "cid": 222, "part": "第二分P"},
        ]}}


def cues_body(count=None):
    rows = [
        {"from": 1.2, "to": 4.0, "content": "现在介绍这台合成电动车的改装背景"},
        {"from": 4.0, "to": 9.0, "content": "电动车改装前要先检查车架和刹车"},
        {"from": 9.0, "to": 15.0, "content": "电池固定位置会影响整车重心"},
        {"from": 15.0, "to": 20.0, "content": "电动车电池要留出散热空间"},
        {"from": 20.0, "to": 25.0, "content": "控制器线路需要用绝缘套管保护"},
        {"from": 25.0, "to": 30.0, "content": "安装完成后先做低速刹车测试"},
        {"from": 55.0, "to": 60.0, "content": "电动车改装后要定期检查螺丝"},
        {"from": 95.0, "to": 100.0, "content": "雨天骑行前要确认电池盒密封"},
        {"from": 150.0, "to": 155.0, "content": "最后总结改装成本和保养周期"},
    ]
    if count is None:
        return rows
    return [{"from": float(i), "to": float(i) + 0.5, "content": f"字幕{i}"} for i in range(count)]


def track(url="http://aisubtitle.hdslb.com/bfs/ai_subtitle/prod/123456222secret?auth_key=secret"):
    return {"lan": "ai-zh", "lan_doc": "中文（自动生成）", "subtitle_url": url}


def dm(tracks):
    return {"code": 0, "message": "OK", "data": {"subtitle": {"subtitles": tracks}}}


def subtitle(body=None):
    return {"body": cues_body() if body is None else body}


class FakeClient:
    def __init__(self, tracks=None, body=None, view_doc=None):
        self.tracks = [track()] if tracks is None else tracks
        self.body = cues_body() if body is None else body
        self.view_doc = view() if view_doc is None else view_doc
        self.requests = []

    def get_json(self, host, path, *, limit, api=False):
        self.requests.append((host, path, api))
        if host == "api.bilibili.com" and path.startswith("/x/web-interface/view"):
            return self.view_doc
        if host == "api.bilibili.com" and path.startswith("/x/v2/dm/view"):
            return dm(self.tracks)
        if host == "aisubtitle.hdslb.com":
            return subtitle(self.body)
        raise AssertionError((host, path))


class BilibiliSubtitleTests(unittest.TestCase):
    def test_selects_exact_part_and_returns_bounded_deterministic_summary(self):
        client = FakeClient()
        result = bili.collect(BVID, 2, client)
        self.assertEqual(result["status"], "ok")
        self.assertEqual((result["cid"], result["part"], result["published"]), (222, 2, 1700000000))
        self.assertEqual(result["subtitle"]["kind"], "automatic")
        self.assertEqual(result["summary_mode"], "deterministic_extract")
        self.assertLessEqual(len(result["excerpts"]), bili.MAX_EXCERPTS)
        self.assertEqual([row["second"] for row in result["excerpts"]], sorted(row["second"] for row in result["excerpts"]))
        self.assertTrue(any("电动车" in row["text"] for row in result["excerpts"]))
        encoded = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("auth_key", encoded)
        self.assertNotIn("secret", encoded)
        self.assertNotIn("buvid", encoded)
        dm_request = next(path for host, path, api in client.requests if path.startswith("/x/v2/dm/view"))
        self.assertIn("oid=222", dm_request)
        self.assertIn("aid=123456", dm_request)

    def test_no_subtitle_and_wrong_part_skip_before_body_fetch(self):
        client = FakeClient(tracks=[])
        missing = bili.collect(BVID, 1, client)
        self.assertEqual(missing["status"], "no_subtitle")
        self.assertFalse(any(host == "aisubtitle.hdslb.com" for host, path, api in client.requests))
        wrong_client = FakeClient()
        wrong = bili.collect(BVID, 3, wrong_client)
        self.assertEqual((wrong["status"], wrong["page_count"]), ("invalid_part", 2))
        self.assertFalse(any(path.startswith("/x/v2/dm/view") for host, path, api in wrong_client.requests if host == "api.bilibili.com"))

    def test_invalid_source_empty_and_too_many_cues_are_bounded_skips(self):
        bad = bili.collect(BVID, 1, FakeClient(tracks=[track("https://example.invalid/private.json")]))
        self.assertEqual(bad["status"], "invalid_subtitle_source")
        empty = bili.collect(BVID, 1, FakeClient(body=[]))
        self.assertEqual(empty["status"], "empty_subtitle")
        many = bili.collect(BVID, 1, FakeClient(body=cues_body(count=bili.MAX_CUES + 1)))
        self.assertEqual((many["status"], many["reason"]), ("over_budget", "too_many_cues"))

    def test_adjacent_duplicate_or_invalid_cues_are_removed(self):
        body = [
            {"from": 1, "to": 2, "content": "同一句话"},
            {"from": 2, "to": 3, "content": "同一句话"},
            {"from": 3, "to": 3, "content": "坏时间"},
            {"from": 4, "to": 5, "content": "  下一句话  "},
        ]
        result = bili.collect(BVID, 1, FakeClient(body=body))
        self.assertEqual(result["cue_count"], 2)
        self.assertEqual([row["text"] for row in result["excerpts"]], ["同一句话", "下一句话"])


    def test_spoken_fillers_do_not_become_keywords_or_dominate_excerpts(self):
        body = [
            {"from": 1, "to": 5, "content": "嗯这个这个是嗯然后那个"},
            {"from": 6, "to": 10, "content": "电动车改装前要检查车架和刹车"},
            {"from": 11, "to": 15, "content": "电动车电池要固定并做好散热"},
            {"from": 16, "to": 20, "content": "最后检查电动车线路绝缘"},
        ]
        result = bili.collect(BVID, 1, FakeClient(body=body))
        self.assertEqual(result["status"], "ok")
        self.assertTrue(any("电动车" in term for term in result["keywords"]))
        for bad in ("这个是", "的这个", "个嗯", "嗯", "呃"):
            self.assertNotIn(bad, result["keywords"])
        self.assertNotEqual(result["excerpts"][0]["text"], "嗯这个这个是嗯然后那个")

    def test_write_result_is_atomic_bounded_and_respects_free_space(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)/"summary.json"
            result = {"status": "ok", "excerpts": [{"second": 1, "text": "短"}]}
            size = bili.write_result(path, result)
            self.assertEqual(path.read_bytes(), (json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n").encode())
            self.assertLess(size, bili.MAX_RESULT)
            self.assertEqual(os.listdir(folder), ["summary.json"])
            class Full:
                f_bavail = 1
                f_frsize = 1
            with self.assertRaises(ValueError):
                bili.write_result(path, result, statvfs=lambda _: Full())

    def test_anonymous_cookie_is_generated_once_and_never_logged(self):
        calls = []
        def reader(host, path, *, limit, cookie=None, timeout=8):
            calls.append((path, cookie))
            if path == "/x/frontend/finger/spi":
                return {"code": 0, "data": {"b_3": "ABCDEF12-3456-7890-ABCD-EF1234567890", "b_4": "abcdef0123456789"}}
            return {"code": 0, "data": {}}
        client = bili.BilibiliClient(reader)
        cookie = client.anonymous_cookie()
        self.assertEqual(cookie, client.anonymous_cookie())
        self.assertEqual(len(calls), 1)
        self.assertIn("buvid3=", cookie)
        self.assertNotIn("SESSDATA", cookie)


if __name__ == "__main__":
    unittest.main()
