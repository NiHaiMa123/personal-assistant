"""Collect public release metadata and publish a dated digest in an explicit staging directory."""

import argparse
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import http.client
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import mkstemp


BEIJING = timezone(timedelta(hours=8))
# GitHub includes asset metadata even when only the release tag is needed.
MAX_INPUT = 1024 * 1024
MAX_REPORT = 65536
REPO = "openai/codex"
RELEASE_SOURCES = {"codex": ("Codex", REPO), "gemini-cli": ("Gemini CLI", "google-gemini/gemini-cli")}


@dataclass(frozen=True)
class Offer:
    benefit: str
    plan: str
    region: str
    conditions: str
    url: str
    checked: date
    ends: date | None = None


# Dates record manual review of the linked offer. Fetching unrelated release
# metadata must never renew a plan's verification or establish personal eligibility.
OFFERS = (
    Offer("部分 Gemini 模型有免费调用额度", "Gemini Developer API 免费层", "待核对",
          "仅限支持免费层的型号，受用量限制", "https://aistudio.google.com/docs/pricing",
          date(2026, 11, 30)),
    Offer("每月 10 美元 Google Cloud credits", "Google AI Pro", "美国页面",
          "通过 Google Developer Program 提供；个人领取状态待核对",
          "https://one.google.com/about/google-ai-plans/", date(2026, 11, 30)),
    Offer("学生订阅优惠", "JetBrains 学生订阅", "待核对",
          "面向符合条件的学生，免费订阅须每年续期",
          "https://education.github.com/pack", date(2026, 11, 30)),
)


def fetch_release(product="codex"):
    # Only the reviewed repository identifiers can enter the anonymous request.
    _, repo = RELEASE_SOURCES[product]
    connection = http.client.HTTPSConnection("api.github.com", timeout=8)
    try:
        connection.request("GET", f"/repos/{repo}/releases/latest", headers={
            "User-Agent": "personal-assistant-public-brief", "Accept": "application/vnd.github+json"})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError("release source unavailable")
        return read_release(response)
    finally:
        connection.close()


def read_release(stream):
    data = stream.read(MAX_INPUT + 1)
    if len(data) > MAX_INPUT:
        raise ValueError("release metadata too large")
    return json.loads(data)


def release_evidence(row, now, product="codex"):
    if not isinstance(row, dict) or row.get("draft") is not False or row.get("prerelease") is not False:
        raise ValueError("expected a stable release")
    tag = row.get("tag_name")
    if not isinstance(tag, str) or not re.fullmatch(r"[a-zA-Z0-9._-]{1,100}", tag):
        raise ValueError("invalid release tag")
    _, repo = RELEASE_SOURCES[product]
    url = f"https://github.com/{repo}/releases/tag/{tag}"
    if row.get("html_url") != url or not isinstance(row.get("published_at"), str):
        raise ValueError("invalid release reference")
    published = datetime.fromisoformat(row["published_at"])
    if published.tzinfo is None or published > now:
        raise ValueError("invalid release date")
    return tag, url, published


def release_line(row, now):
    tag, url, published = release_evidence(row, now)
    if now - published > timedelta(days=7):
        return "近七天未见新的 Codex 稳定版。"
    return f"Codex 稳定版 {tag} · {published.astimezone(BEIJING):%m/%d}\n{url}"


def render(now, release, offers=OFFERS):
    today = now.astimezone(BEIJING).date()
    lines = [f"{today:%m/%d} AI 早报（北京时间）", "", release, "", "订阅与额度"]
    for offer in offers:
        if offer.checked > today or (offer.ends is not None and offer.ends < today):
            continue
        status = "已核对官方条款" if (today - offer.checked).days <= 7 else "待重新核验"
        lines.extend([f"{offer.benefit}（{status}，核对日 {offer.checked}）",
                      f"套餐：{offer.plan}；地区：{offer.region}；条件：{offer.conditions}；"
                      f"截止：{offer.ends or '未核实'}", offer.url])
    return "\n".join(lines) + "\n"


def collect(db, now, fetch):
    try:
        release = release_line(fetch(), now)
        quality = "ok"
    except (OSError, ValueError, http.client.HTTPException):
        release, quality = "Codex 发布来源本轮未能核实。", "partial"
    day = now.astimezone(BEIJING).date().isoformat()
    body = render(now, release)
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS public_brief(
            day TEXT PRIMARY KEY, generated INTEGER NOT NULL, quality TEXT NOT NULL, body TEXT NOT NULL)""")
        db.execute("""INSERT INTO public_brief VALUES(?,?,?,?) ON CONFLICT(day) DO UPDATE SET
            generated=excluded.generated, quality=excluded.quality, body=excluded.body
            WHERE excluded.generated>=public_brief.generated
            AND (excluded.quality='ok' OR public_brief.quality='partial')""",
            (day, int(now.timestamp()), quality, body))
    return quality


def _report(db, now, day):
    row = db.execute("SELECT generated, quality, body FROM public_brief WHERE day=?",
                     (day.isoformat(),)).fetchone()
    if row is None or row[0] > int(now.timestamp()):
        raise ValueError("no current report")
    generated, quality, body = row
    data = body.encode("utf-8")
    if not body.startswith(f"{day:%m/%d} AI 早报（北京时间）\n") or len(data) > MAX_REPORT:
        raise ValueError("invalid report")
    return generated, quality, data


def publish(db, target, now):
    db.execute("BEGIN IMMEDIATE")
    with db:
        generated, quality, data = _report(db, now, now.astimezone(BEIJING).date())
        fd, name = mkstemp(dir=target.parent)
        temp = Path(name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.utime(temp, (generated, generated))
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)
    return quality


def health(db, target, now):
    local = now.astimezone(BEIJING)
    with target.open("rb") as stream:
        stamp = int(os.fstat(stream.fileno()).st_mtime)
        day = datetime.fromtimestamp(stamp, BEIJING).date()
        previous_allowed = (local.hour, local.minute) < (8, 30) and day == local.date() - timedelta(days=1)
        if (day != local.date() and not previous_allowed) or now.timestamp() - stamp > 26 * 3600:
            raise ValueError("report is out of date")
        generated, quality, data = _report(db, now, day)
        if stamp != generated or stream.read(MAX_REPORT + 1) != data:
            raise ValueError("published report does not match collected report")
    return quality


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("collect", "run"):
        inputs = commands.add_parser(name).add_mutually_exclusive_group(required=True)
        inputs.add_argument("--release-file", type=Path)
        inputs.add_argument("--public", action="store_true", help="read the public GitHub release API")
    commands.add_parser("publish")
    commands.add_parser("health")
    args = parser.parse_args(argv)
    now = datetime.now(BEIJING)
    database = (args.state_dir / "brief.sqlite").resolve()
    target = args.state_dir / "latest.md"
    try:
        if args.action in ("collect", "run"):
            args.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        mode = {"health": "ro", "publish": "rw", "collect": "rwc", "run": "rwc"}[args.action]
        with closing(sqlite3.connect(database.as_uri() + "?mode=" + mode, uri=True)) as db:
            if args.action in ("collect", "run"):
                def read_fixture():
                    with args.release_file.open("rb") as stream:
                        return read_release(stream)
                quality = collect(db, now, fetch_release if args.public else read_fixture)
                if args.action == "run":
                    publish(db, target, now)
                    health(db, target, now)
            elif args.action == "publish":
                quality = publish(db, target, now)
            else:
                quality = health(db, target, now)
    except (OSError, sqlite3.Error, ValueError):
        print(json.dumps({"operation": args.action, "status": "failed"}))
        return 1
    print(json.dumps({"operation": args.action, "status": quality}))
    return 0 if quality == "ok" else 2


if __name__ == "__main__":
    raise SystemExit(main())
