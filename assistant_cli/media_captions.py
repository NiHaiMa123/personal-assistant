"""Find candidate text captions in one already-local media part under a shared disk cap."""
import argparse
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

MAX_INPUT = 6 * 1024**2
MAX_SUBTITLES = 512 * 1024
TIMING = re.compile(r"([0-9]{2}):([0-5][0-9]):([0-5][0-9]),[0-9]{3} --> ")
VISUAL_CUE = re.compile(r"这里|这里面|这个位置|看画面|看屏幕|如图|往[左右上下]移|向[左右上下]移")


def validate_times(seconds):
    if (not isinstance(seconds, (list, tuple)) or len(seconds) > 4
            or any(type(s) is not int or not 0 <= s < 86400 for s in seconds)):
        raise ValueError("expected up to four frame times in seconds")
    return list(dict.fromkeys(seconds))


def request(media, bvid, part, term, *, ocr_at=()):
    if (not re.fullmatch(r"BV[A-Za-z0-9]{10}", bvid) or type(part) is not int or not 1 <= part <= 1000
            or not term.strip() or not term.isprintable() or len(term) > 64):
        raise ValueError("expected one BV, one part, and a short search term")
    seconds = validate_times(ocr_at)
    info = media.stat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_INPUT:
        return None
    with os.fdopen(os.open(media, os.O_RDONLY | os.O_NONBLOCK), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or opened.st_size != info.st_size:
            return None
        data = stream.read(info.st_size + 1)
    if len(data) != info.st_size:
        return None
    header = [bvid, part, term, len(data)]
    if seconds:
        header.append(seconds)
    return json.dumps(header).encode() + b"\n" + data


def candidates(srt, bvid, part, term):
    rows, seen = [], set()
    for block in re.split(r"\n\s*\n", srt.replace("\r\n", "\n").strip()):
        lines = block.splitlines()
        timing = TIMING.match(lines[1]) if len(lines) >= 3 and lines[0].isdigit() else None
        if not timing:
            continue
        hour, minute, sec = map(int, timing.groups())
        second = hour * 3600 + minute * 60 + sec
        caption = " ".join(" ".join(lines[2:]).split())
        hit = re.search(re.escape(term), caption, re.IGNORECASE)
        if not hit or second >= 86400 or caption in seen:
            continue
        seen.add(caption)
        # Keep enough context for finding the cue again, never its whole transcript.
        start = max(0, hit.start() - 40)
        rows.append(dict(second=second, excerpt=caption[start:start+160], needs_visual=bool(VISUAL_CUE.search(caption)),
                         url=f"https://www.bilibili.com/video/{bvid}/?p={part}&t={second}"))
        if len(rows) == 8:
            break
    return {"status": "needs_review" if rows else "no_match", "candidates": rows}


def scan_frames(media, container, bvid, part, term, seconds):
    # An optional extracted Ubuntu runtime is used by the staging service.
    vendor = Path("/ocr")
    binary = vendor/"bin/tesseract" if vendor.is_dir() else Path("/usr/bin/tesseract")
    if not binary.is_file():
        return {"status": "ocr_unavailable", "candidates": []}
    env = dict(os.environ, OMP_THREAD_LIMIT="1")
    if vendor.is_dir():
        import sysconfig
        env.update(LD_LIBRARY_PATH=str(vendor/"lib"/sysconfig.get_config_var("MULTIARCH")),
                   TESSDATA_PREFIX=str(vendor/"share/tesseract-ocr/5/tessdata"))
    langs = subprocess.run([str(binary), "--list-langs"], env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, check=False)
    if langs.returncode or not {b"chi_sim", b"eng"} <= set(langs.stdout.splitlines()):
        return {"status": "ocr_unavailable", "candidates": []}
    frame = media.with_name("frame.pgm")
    output = media.with_name("ocr.txt")
    rows, scanned, skipped = [], [], []
    log = tempfile.TemporaryFile(dir=media.parent)
    try:
        for second in seconds:
            frame.unlink(missing_ok=True)
            output.unlink(missing_ok=True)
            decode = subprocess.run(["/ffmpeg", "-nostdin", "-v", "error", "-threads", "1",
                "-protocol_whitelist", "file", "-ss", str(second), "-f", container, "-i", str(media),
                "-map", "0:v:0", "-frames:v", "1", "-filter_threads", "1", "-vf",
                "scale=w='min(960,iw)':h='min(540,ih)':force_original_aspect_ratio=decrease",
                "-threads", "1", "-f", "image2", "-c:v", "pgm", str(frame)],
                stdout=log, stderr=log)
            if decode.returncode or not frame.exists() or not frame.stat().st_size:
                skipped.append(second)
                continue
            proc = subprocess.run([str(binary), str(frame), str(output.with_suffix("")), "-l", "chi_sim+eng",
                "--psm", "6"], env=env, stdout=log, stderr=log)
            if proc.returncode or not output.exists() or output.stat().st_size > 65536:
                skipped.append(second)
                continue
            scanned.append(second)
            text = " ".join(output.read_text(encoding="utf-8").split())
            text = re.sub(r"(?<=[\u3400-\u9fff]) (?=[\u3400-\u9fff])", "", text)
            hit = re.search(re.escape(term), text, re.IGNORECASE)
            if hit:
                start = max(0, hit.start() - 40)
                rows.append(dict(second=second, excerpt=text[start:start+160], method="ocr", needs_visual=True,
                                 url=f"https://www.bilibili.com/video/{bvid}/?p={part}&t={second}"))
        status = "needs_review" if rows else ("ocr_incomplete" if skipped else "no_ocr_match")
        return {"status": status, "candidates": rows, "scanned_seconds": scanned, "skipped_seconds": skipped}
    finally:
        log.close()
        frame.unlink(missing_ok=True)
        output.unlink(missing_ok=True)


def extract(stream):
    # This entry runs inside the read-only root, with /work as its only writable filesystem.
    header = stream.readline(1025)
    if len(header) > 1024 or not header.endswith(b"\n"):
        raise ValueError("invalid media request")
    bvid, part, term, size, *extra = json.loads(header)
    if len(extra) > 1:
        raise ValueError("invalid media request")
    seconds = validate_times(extra[0] if extra else ())
    work = Path("/work")
    fs = os.statvfs(work)
    if (not 0 < fs.f_blocks * fs.f_frsize <= 8 * 1024**2
            or type(size) is not int or not 0 < size <= min(MAX_INPUT, fs.f_bavail * fs.f_frsize)):
        return {"status": "over_budget"}
    data = stream.read(size + 1)
    if len(data) != size:
        raise ValueError("media size changed")
    if data[:4] == bytes.fromhex("1a45dfa3"):
        container = "matroska"
    elif data[4:8] == b"ftyp":
        container = "mov"
    else:
        return {"status": "unsupported_container"}
    media, output = work / "part.media", work / "captions.srt"
    try:
        media.write_bytes(data)
        with tempfile.TemporaryFile(dir=work) as log:
            process = subprocess.run(["/ffmpeg", "-nostdin", "-v", "error", "-n", "-threads", "1",
                "-protocol_whitelist", "file", "-f", container, "-i", str(media), "-map", "0:s:0",
                "-c:s", "srt", "-f", "srt", str(output)], stdout=log, stderr=log)
        result = {"status": "no_readable_text_track"}
        if not process.returncode and output.is_file():
            if output.stat().st_size > MAX_SUBTITLES:
                return {"status": "over_budget"}
            result = candidates(output.read_text(encoding="utf-8-sig"), bvid, part, term)
        if seconds and result["status"] != "needs_review":
            output.unlink(missing_ok=True)
            return scan_frames(media, container, bvid, part, term, seconds)
        return result
    finally:
        media.unlink(missing_ok=True)
        output.unlink(missing_ok=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("media", type=Path)
    p.add_argument("bvid")
    p.add_argument("part", type=int)
    p.add_argument("term")
    p.add_argument("--ocr-at", type=int, action="append", default=[], metavar="SECOND",
                   help="on a subtitle miss, read screen text at up to four specified seconds")
    args = p.parse_args()
    try:
        wire = request(args.media, args.bvid, args.part, args.term, ocr_at=args.ocr_at)
        if wire is None:
            print(json.dumps({"status": "unknown_size_or_over_budget"}))
            return 0
        runner = Path(__file__).resolve().parents[1] / "deploy" / "run-media-sandbox.sh"
        return subprocess.run(["sh", str(runner), "captions"], input=wire).returncode
    except (ValueError, OSError):
        p.exit(2, "invalid or unavailable local media input\n")


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        print(json.dumps(extract(sys.stdin.buffer), ensure_ascii=False))
    else:
        raise SystemExit(main())
