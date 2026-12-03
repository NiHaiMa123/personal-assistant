"""Build a narrowly patched wrapper for the exact managed legacy quota notifier."""
import argparse
import hashlib
from pathlib import Path

ORIGINAL = "a8c24ac43e1d74d29037537f885e03e7686366d1e76cc1153169364aa9736a36"


def patch(raw):
    if hashlib.sha256(raw).hexdigest() != ORIGINAL:
        raise ValueError("legacy notifier changed; review before applying")
    source = raw.decode("utf-8")
    edits = (
        ("from quota_inputs import extras,render_extra\n",
         "from quota_inputs import extras,render_extra\nfrom assistant_cli import gemini_reset_bridge\n"),
        ('    if kind in ("codex","gemini"):\n',
         '    if kind == "gemini-verified":\n        return gemini_reset_bridge.render(row)\n    if kind in ("codex","gemini"):\n'),
        ("        first=run(db,rows,now,lambda body:asyncio.run(send(body)))\n",
         '        rows=gemini_reset_bridge.integrate(db,rows,now=now,\n'
         '            activation=os.environ.get("PA_GEMINI_SENDER_SINCE"),\n'
         '            path=os.environ.get("PA_GEMINI_SNAPSHOT"))\n'
         '        first=run(db,rows,now,lambda body:asyncio.run(send(body)))\n'),
    )
    for old, new in edits:
        if source.count(old) != 1:
            raise ValueError("legacy notifier patch anchor changed")
        source = source.replace(old, new)
    compile(source, "<legacy-quota-notifier>", "exec")
    return source


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--original", type=Path, required=True)
    p.add_argument("--candidate", type=Path, required=True)
    a = p.parse_args()
    source = patch(a.original.read_bytes())
    with a.candidate.open("x", encoding="utf-8") as out:
        out.write(source)


if __name__ == "__main__":
    main()
