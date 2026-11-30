"""Build a small synthetic media part and use the same worker as a local file."""
import json
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, "/")
from media_captions import MAX_INPUT, request


def verify_ocr():
    # Monochrome glyphs spelling "FRAME 42". Render locally without assuming
    # the restricted root has fonts, a graphics stack, or a display server.
    bitmap = """
    03ff1ff00780f83e3ff800381f80 03ff1ff807c0fc7e3ff800783fc0
    03ff1ffc07c0fc7e3ff8007879e0 03801c1c0ee0ec6e380000f870e0
    03801c1c0ee0ec6e380000f800e0 03801c1c0ee0ec6e380001b800e0
    03fe1ffc1c70eeee3ff0033801c0 03fe1ff81c70eeee3ff0033803c0
    03fe1fe03838e6ce3ff006380780 03801c703ff8e6ce38000c380f00
    03801c783ff8e7ce38000ffe1e00 03801c387ffce7ce38000ffe1c00
    03801c1c701ce7ce3ff800383800 03801c1c701ce38e3ff800387fe0
    03801c0ee00ee38e3ff800387fe0
    """
    width = (112 + 16) * 3
    white = bytes([255]) * width
    rows = [white] * 12
    for line in bitmap.split():
        bits = f"{int(line, 16):0112b}"
        pixels = bytes(0 if c == "1" else 255 for c in "0"*8 + bits + "0"*8 for _ in range(3))
        rows.extend([pixels] * 3)
    rows.extend([white] * 12)
    header = f"P5\n{width} {len(rows)}\n255\n".encode()
    for second in range(3):
        Path(f"slide{second}.pgm").write_bytes(header + (b"".join(rows) if second == 2 else white * len(rows)))
    movie = Path("slides.mkv")
    subprocess.run(["/ffmpeg", "-nostdin", "-v", "error", "-framerate", "1", "-i", "slide%d.pgm",
                    "-c:v", "ffv1", "-threads", "1", str(movie)], check=True)
    wire = request(movie, "BV0000000000", 3, "frame", ocr_at=[0, 2, 2, 8])
    result = json.loads(subprocess.check_output([sys.executable, "-IB", "/media_captions.py", "--worker"], input=wire))
    assert result["status"] == "needs_review", result
    assert result["scanned_seconds"] == [0, 2] and result["skipped_seconds"] == [8], result
    row, = result["candidates"]
    assert row["method"] == "ocr" and row["needs_visual"] and "42" in row["excerpt"], row
    assert row["second"] == 2 and row["url"].endswith("BV0000000000/?p=3&t=2")
    assert not any(Path(name).exists() for name in ("part.media", "captions.srt", "frame.pgm", "ocr.txt"))
    print("OCR recovered FRAME 42 on part 3 at second 2; blank and past-end frames produced no candidate.")


def main():
    if sys.argv[1:] == ["--ocr"]:
        verify_ocr()
        return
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
