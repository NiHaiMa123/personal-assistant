import unittest
from assistant_cli.qq_public_subtitles import match, reply


class SubtitleRoute(unittest.TestCase):
    def test_one_explicit_public_subtitle_request(self):
        self.assertEqual(match("请读取 B 站 BV1y8Eu6EExD 第 1 集的公开平台字幕，挑两条。不要写入知识库。"),
                         ("BV1y8Eu6EExD", 1))
        self.assertEqual(match("请总结 BV1y8Eu6EExD 第三集平台字幕"), ("BV1y8Eu6EExD", 3))
        for t in ("先别读取平台字幕 BV1y8Eu6EExD", "为什么这个视频没有平台字幕 BV1y8Eu6EExD",
                  "对比 BV1y8Eu6EExD 和 BV1y8Eu6EExD 的平台字幕", "请读取 BV1y8Eu6EExD 第1集和第2集平台字幕"):
            self.assertIsNone(match(t), t)

    def test_source_confidence_and_safe_formatting(self):
        record = {"status":"ok","title":"样例","cue_count":94,
                  "excerpts":[{"second":89,"text":"公开片段 https://example.com/external"}]}
        rendered = reply(("BV1y8Eu6EExD", 1), collect=lambda *_:record)
        for expected in ("94 段", "01:29", "未写入", "https://www.bilibili.com/video/BV1y8Eu6EExD"):
            self.assertIn(expected, rendered)
        self.assertNotIn("https://example.com", rendered)
        self.assertIn("没有返回可读字幕", reply(("BV1y8Eu6EExD", 1),
                                             collect=lambda *_:{"status":"no_subtitle"}))
