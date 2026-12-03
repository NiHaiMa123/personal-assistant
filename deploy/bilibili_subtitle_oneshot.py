"""Synthetic and optional public checks for one-part Bilibili platform-subtitle summaries."""
import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from assistant_cli import bilibili_subtitles as bili

BVID = "BV1abc234xyz"
PUBLIC_BVID = "BV1y8Eu6EExD"


def view_doc():
    return {"code": 0, "data": {"bvid": BVID, "aid": 123456, "cid": 111, "pubdate": 1700000000,
        "title": "合成公开视频", "duration": 180,
        "pages": [{"page": 1, "cid": 111, "part": "第一分P"}, {"page": 2, "cid": 222, "part": "第二分P"}]}}


def cue_rows():
    return [
        {"from": 1, "to": 5, "content": "现在介绍合成电动车的改装背景"},
        {"from": 6, "to": 10, "content": "电动车改装前要检查车架和刹车"},
        {"from": 11, "to": 15, "content": "电动车电池要固定并做好散热"},
        {"from": 50, "to": 55, "content": "控制器线路需要绝缘保护"},
        {"from": 95, "to": 100, "content": "最后总结电动车保养周期"},
    ]


class FakeClient:
    def __init__(self, tracks=None):
        self.tracks = [{"lan": "ai-zh", "lan_doc": "中文（自动生成）",
                        "subtitle_url": "http://aisubtitle.hdslb.com/bfs/ai_subtitle/prod/synthetic?auth_key=secret"}] \
            if tracks is None else tracks
        self.requests = []

    def get_json(self, host, path, *, limit, api=False):
        self.requests.append((host, path))
        if host == "api.bilibili.com" and path.startswith("/x/web-interface/view"):
            return view_doc()
        if host == "api.bilibili.com" and path.startswith("/x/v2/dm/view"):
            return {"code": 0, "data": {"subtitle": {"subtitles": self.tracks}}}
        if host == "aisubtitle.hdslb.com":
            return {"body": cue_rows()}
        raise AssertionError((host, path))


def synthetic_check():
    client = FakeClient()
    result = bili.collect(BVID, 2, client)
    assert result["status"] == "ok" and result["cid"] == 222 and result["cue_count"] == len(cue_rows())
    assert result["summary_mode"] == "deterministic_extract" and result["excerpts"]
    assert any("电动车" in row["text"] for row in result["excerpts"])
    encoded = json.dumps(result, ensure_ascii=False)
    assert "auth_key" not in encoded and "secret" not in encoded and "buvid" not in encoded
    assert "oid=222" in next(path for host, path in client.requests if path.startswith("/x/v2/dm/view"))

    silent = FakeClient(tracks=[])
    skipped = bili.collect(BVID, 1, silent)
    assert skipped["status"] == "no_subtitle"
    assert not any(host == "aisubtitle.hdslb.com" for host, path in silent.requests)
    wrong = bili.collect(BVID, 3, FakeClient())
    assert wrong["status"] == "invalid_part"
    with TemporaryDirectory() as folder:
        target = Path(folder)/"summary.json"
        size = bili.write_result(target, result)
        assert size < bili.MAX_RESULT and target.is_file()
        assert sorted(path.name for path in Path(folder).iterdir()) == ["summary.json"]


def public_check():
    result = bili.collect(PUBLIC_BVID, 1)
    assert result["status"] == "ok", result
    assert result["video_url"] == f"https://www.bilibili.com/video/{PUBLIC_BVID}/?p=1"
    assert result["cue_count"] > 50 and result["excerpts"]
    assert result["subtitle"]["kind"] in ("automatic", "manual")
    encoded = json.dumps(result, ensure_ascii=False)
    assert all(token not in encoded for token in ("auth_key", "buvid", "SESSDATA"))
    with TemporaryDirectory() as folder:
        target = Path(folder)/"summary.json"
        size = bili.write_result(target, result)
        assert size < bili.MAX_RESULT
        assert sorted(path.name for path in Path(folder).iterdir()) == ["summary.json"]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public", action="store_true", help="also read one documented public video without login")
    args = parser.parse_args()
    synthetic_check()
    if args.public:
        result = public_check()
        print("public subtitle check passed:", result["bvid"], "cues", result["cue_count"],
              "keywords", ",".join(result["keywords"][:4]))
    print("bilibili-subtitle oneshot passed: exact part, anonymous platform captions, bounded deterministic summary,"
          " no-subtitle skip, no media/OCR/ASR and no credential or signed URL leakage")


if __name__ == "__main__":
    main()
