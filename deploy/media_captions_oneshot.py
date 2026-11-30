"""Build a small synthetic media part and use the same worker as a local file."""
import json
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, "/")
from media_captions import MAX_INPUT, request


def main():
    source, movie = Path("fixture.srt"), Path("fixture.mkv")
    source.write_text("1\n00:00:01,000 --> 00:00:02,000\n无关片段\n\n"
                      "2\n00:00:03,400 --> 00:00:04,800\n虚构参数：向左移到这里。\n", encoding="utf-8")
    ff = ["/ffmpeg", "-nostdin", "-v", "error", "-threads", "1"]
    subprocess.run([*ff, "-f", "lavfi", "-i", "color=s=16x16:r=1:d=5", "-i", str(source),
                    "-map", "0:v:0", "-map", "1:s:0", "-threads", "1", "-c:v", "ffv1", "-c:s", "srt",
                    str(movie)], check=True)

    def lookup(media, term):
        wire = request(media, "BV0000000000", 2, term)
        result = subprocess.check_output([sys.executable, "-IB", "/media_captions.py", "--worker"], input=wire)
        assert not Path("part.media").exists() and not Path("captions.srt").exists()
        return json.loads(result)

    hit = lookup(movie, "虚构参数")
    assert hit == {"status": "needs_review", "candidates": [{"second": 3,
        "excerpt": "虚构参数：向左移到这里。", "needs_visual": True,
        "url": "https://www.bilibili.com/video/BV0000000000/?p=2&t=3"}]}
    assert lookup(movie, "没有这个词")["status"] == "no_match"
    silent = Path("no-text.mkv")
    subprocess.run([*ff, "-i", str(movie), "-map", "0:v:0", "-c:v", "copy", str(silent)], check=True)
    assert lookup(silent, "虚构参数")["status"] == "no_readable_text_track"
    with Path("oversized").open("wb") as output:
        output.truncate(MAX_INPUT + 1)
    assert request(Path("oversized"), "BV0000000000", 2, "虚构参数") is None
    print("Embedded captions: real container decoded, one timestamped candidate, missing term,"
          " no text track and oversized input handled; private scratch cleaned.")


if __name__ == "__main__":
    main()
