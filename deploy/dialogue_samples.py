"""Create a human comparison sheet from synthetic, fact-checked CLI answers."""

import argparse
from contextlib import closing
from datetime import datetime
import re

from assistant_cli.__main__ import connect, remember
from assistant_cli.public_brief import BEIJING
from assistant_cli.turn_preview import prepare, answer_text


def pair(question, turn, comparison, citations, required):
    current, *sources = answer_text(turn).splitlines()
    if sources != citations:
        raise ValueError(f"evidence references changed for {question}")
    if any(not re.search(pattern, answer) for pattern in required for answer in (current, comparison)):
        raise ValueError(f"one of the answers lost or reassigned a fact for {question}")
    if sorted(re.findall(r"\d+", current)) != sorted(re.findall(r"\d+", comparison)):
        raise ValueError(f"the answers disagree on numbers for {question}")
    return question, comparison, current, sources


def samples():
    with closing(connect(":memory:")) as memory, closing(connect(":memory:")) as profile:
        now = int(datetime(2026, 11, 30, 9, tzinfo=BEIJING).timestamp())
        def ask(question, **options):
            return prepare(memory, profile, scope="demo", topic="日程", query=question, now=now, **options)
        facts = dict(scope="demo", kind="fact", key="集合时间")
        old = remember(memory, **facts, value="08:30，暂定", source="模拟日程", now=now-200)
        q = "集合时间？"
        provisional = r"08:30，暂定|暂定 08:30"
        short = pair(q, ask(q), "08:30，暂定", [f"记录 {old} · 模拟日程"], [provisional])

        tag, day = "v0.0.0-fixture", "2026-11-26"
        url = f"https://github.com/google-gemini/gemini-cli/releases/tag/{tag}"
        release = {"draft": False, "prerelease": False, "tag_name": tag, "html_url": url,
                   "published_at": day+"T00:00:00Z"}
        q = "Gemini CLI 最新稳定版是多少？"
        dated = pair(q, ask(q, release_lookup=lambda: release),
                     f"Gemini CLI 最新稳定版是 {tag}。发布日期是北京时间 {day}。",
                     [url], ["Gemini CLI 最新稳定版是 " + re.escape(tag), "北京时间 " + day])

        new = remember(memory, **facts, value="09:00，已确认", source="模拟更正", now=now-100)
        q = "集合时间跟之前有变化吗？"
        changed = pair(q, ask(q), "之前记的是“08:30，暂定”，现在记的是“09:00，已确认”。",
                       [f"记录 {new} · 模拟更正", f"记录 {old} · 模拟日程"],
                       [r"(?:之前记的是“08:30，暂定|原先暂定 08:30)", r"现在(?:记的是“|是 )09:00，已确认"])
        return [short, dated, changed]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reverse", action="store_true", help="swap both answers in every pair")
    args = parser.parse_args(argv)
    print("合成问答。每组可选 A、B、相当或两者都需修改。两种写法共用所列出处。")
    for index, (q, comparison, current, sources) in enumerate(samples()):
        a, b = (current, comparison) if args.reverse else (comparison, current)
        print(f"\n{index+1}. {q}\nA  {a}\nB  {b}\n" + "\n".join(sources))


if __name__ == "__main__":
    main()
