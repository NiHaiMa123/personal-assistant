"""Read and safely hand off the verified public daily brief."""
import argparse
from datetime import datetime
import os
from pathlib import Path
import stat
import sys
import tempfile

from .public_brief import BEIJING

MAX_REPORT = 65536
QQ_REPORT = Path("/var/lib/pa-qq-report/latest.md")
PUBLIC_REPORT = Path("/var/lib/pa-public-brief/latest.md")


def _read_nofollow(path, limit=MAX_REPORT):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        attrs = os.fstat(stream.fileno())
        if not stat.S_ISREG(attrs.st_mode) or not 0 < attrs.st_size <= limit:
            raise ValueError("report is not a bounded regular file")
        return stream.read(limit + 1)


def validate_report(body, now):
    if len(body) > MAX_REPORT:
        raise ValueError("report too large")
    text = body.decode("utf-8")
    today = now.astimezone(BEIJING).date()
    first = text.split("\n", 1)[0]
    if first != f"{today:%m/%d} AI 早报（北京时间）":
        raise ValueError("report is not today's verified Beijing brief")
    if "\x00" in text:
        raise ValueError("invalid report content")
    return text.strip()


def read_current(path=QQ_REPORT, now=None):
    now = now or datetime.now(BEIJING)
    try:
        return validate_report(_read_nofollow(path), now)
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def publish(source, target, now=None):
    """Copy one validated public report atomically, without following links."""
    now = now or datetime.now(BEIJING)
    source, target = Path(source), Path(target)
    body = _read_nofollow(source)
    validate_report(body, now)
    if source.resolve() == target.resolve():
        raise ValueError("source and target must differ")
    target.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".latest.", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, 0o640)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return len(body)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=PUBLIC_REPORT)
    parser.add_argument("--target", type=Path, default=QQ_REPORT)
    args = parser.parse_args(argv)
    try:
        size = publish(args.source, args.target)
    except (OSError, ValueError) as exc:
        print("daily brief publish failed: " + type(exc).__name__, file=sys.stderr)
        return 1
    print(f"daily brief published ({size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
