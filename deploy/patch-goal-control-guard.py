"""Make the deployed attach-only watcher decline unsafe background Goal controls."""
import argparse
import hashlib
from pathlib import Path

ORIGINAL = "95bc89556e2fc409ef6869b3cfb99c1f5fe07f530176ef87c156a157f8ea539c"


def patch(raw):
    if hashlib.sha256(raw).hexdigest() != ORIGINAL:
        raise ValueError("attach-only watcher changed; review before applying")
    source = raw.decode("utf-8")
    pauses = 'return "interrupt", "accepted", "暂停请求已送到终端；确认暂停前仍按运行中处理。"'
    resumes = 'return "resume", "accepted", "继续请求已送到终端。"'
    for old, fresh in (
        (pauses, 'return None, "unavailable", "此 Devin 版本的中断会取消正在执行的步骤。为保留原任务，没有发送中断。"'),
        (resumes, 'return None, "unavailable", "当前接口不能核实暂停任务的身份，没有发送自动恢复。"'),
    ):
        if source.count(old) != 1:
            raise ValueError("attach-only watcher control anchor changed")
        source = source.replace(old, fresh)
    compile(source, "<attach-only watcher with guard>", "exec")
    return source


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--original", required=True, type=Path)
    p.add_argument("--candidate", required=True, type=Path)
    a = p.parse_args()
    source = patch(a.original.read_bytes())
    with a.candidate.open("x", encoding="utf-8") as out:
        out.write(source)


if __name__ == "__main__":
    main()
