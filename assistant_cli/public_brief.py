"""Collect public release metadata and publish a dated digest in an explicit staging directory."""

import argparse
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
import http.client
import hashlib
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
    source_status: str = "manual"

    def status(self, today):
        if self.checked > today or (self.ends is not None and self.ends < today):
            return "hidden"
        if self.source_status in ("changed", "unavailable"):
            return self.source_status
        return "current" if today - self.checked <= timedelta(days=7) else "stale"


# Dates record manual review of the linked offer. Fetching unrelated release
# metadata must never renew a plan's verification or establish personal eligibility.
COPILOT_PLANS = "https://docs.github.com/en/copilot/get-started/plans"
COPILOT_FREE = Offer("每月最多 2,000 次代码补全", "GitHub Copilot Free", "个人所在地区待核对",
                     "适用于未通过组织或企业获得 Copilot 的个人开发者", COPILOT_PLANS, date(2026, 11, 30))
OFFERS = (
    Offer("部分 Gemini 模型有免费调用额度", "Gemini Developer API 免费层", "Google 列出的可用地区",
          "仅限支持免费层的型号，受用量限制", "https://aistudio.google.com/docs/pricing",
          date(2026, 11, 30)),
    Offer("每月 10 美元 Google Cloud credits", "Google AI Pro", "个人所在地区待核对",
          "须领取开发者权益，按首次激活的日期逐月发放，每笔额度自发放起一年到期",
          "https://developers.google.com/profile/help/benefits?hl=en", date(2026, 11, 30)),
    Offer("学生可免费使用专业 IDE", "JetBrains Student Pack", "个人所在地区待核对",
          "须通过学生身份验证，每年续期，仅供非商业教育用途；AI Pro 为限时试用",
          "https://www.jetbrains.com/academy/student-pack/", date(2026, 11, 30)),
    COPILOT_FREE,
    Offer("每百万输入 token 2 美元、输出 token 10 美元", "Gemini 4 Carbon Standard 付费 API",
          "Gemini API 可用地区，美元计价", "12 月 1 日起分别为 4 和 20 美元，切换时区以提供方为准",
          "https://aistudio.google.com/docs/pricing#gemini-4-carbon", date(2026, 11, 30), date(2026, 11, 30)),
)

# SHA-256 of the complete English Markdown returned by the official documentation API.
COPILOT_TERMS_DIGEST = "bcef5c701a31a399ba8aba21baaca7fb66eb209705fb7c6e703bce65881f9063"


def copilot_digest():
    connection = http.client.HTTPSConnection("docs.github.com", timeout=8)
    try:
        connection.request("GET", "/api/article/body?pathname=/en/copilot/get-started/plans",
                           headers={"Accept": "text/markdown", "User-Agent": "pa-public-offer-review"})
        response = connection.getresponse()
        if response.status != 200 or response.headers.get_content_type() != "text/markdown":
            raise ValueError("Copilot terms unavailable")
        raw = response.read(512 * 1024 + 1)
        if not 0 < len(raw) <= 512 * 1024:
            raise ValueError("unexpected documentation size")
        return hashlib.sha256(raw).hexdigest()
    finally:
        connection.close()


def copilot_terms(today, check=copilot_digest):
    try:
        status = "matched" if check() == COPILOT_TERMS_DIGEST else "changed"
    except (ValueError, OSError, http.client.HTTPException):
        status = "unavailable"
    return replace(COPILOT_FREE, checked=today if status == "matched" else COPILOT_FREE.checked, source_status=status)


def public_offers(today, check=copilot_digest):
    return tuple(copilot_terms(today, check) if o == COPILOT_FREE else o for o in OFFERS)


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
    for offer in sorted(offers, key=lambda o: o.ends or date.max):
        status = offer.status(today)
        if status == "hidden":
            continue
        if status in ("changed", "unavailable"):
            reason = "官方套餐文档已有变动" if status == "changed" else "本次未能读取官方套餐文档"
            lines.extend([f"{offer.plan}：{reason}，额度待重新核验。", offer.url])
            continue
        label = "已核对官方条款" if status == "current" else "待重新核验"
        lines.extend([f"{offer.benefit}（{label}，核对日 {offer.checked}）",
                      f"套餐：{offer.plan}；地区：{offer.region}；条件：{offer.conditions}；"
                      f"截止：{offer.ends or '未核实'}", offer.url])
    return "\n".join(lines) + "\n"


def collect(db, now, fetch, *, offers=OFFERS):
    try:
        release = release_line(fetch(), now)
        quality = "ok"
    except (OSError, ValueError, http.client.HTTPException):
        release, quality = "Codex 发布来源本轮未能核实。", "partial"
    day = now.astimezone(BEIJING).date().isoformat()
    db.execute("BEGIN IMMEDIATE")
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS public_brief(
            day TEXT PRIMARY KEY, generated INTEGER NOT NULL, quality TEXT NOT NULL, body TEXT NOT NULL)""")
        stored_quality = quality
        if quality == "partial":
            prior = db.execute("SELECT body FROM public_brief WHERE day=? AND quality='ok'", (day,)).fetchone()
            if prior:
                # Preserve the successful release section while applying today's
                # offer checks, including the withdrawal of a changed allowance.
                header = f"{now.astimezone(BEIJING):%m/%d} AI 早报（北京时间）\n\n"
                prefix, marker, _ = prior[0].partition("\n\n订阅与额度\n")
                if marker and prefix.startswith(header):
                    release, stored_quality = prefix[len(header):], "ok"
        body = render(now, release, offers)
        db.execute("""INSERT INTO public_brief VALUES(?,?,?,?) ON CONFLICT(day) DO UPDATE SET
            generated=excluded.generated, quality=excluded.quality, body=excluded.body
            WHERE excluded.generated>=public_brief.generated
            """, (day, int(now.timestamp()), stored_quality, body))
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
                offers = public_offers(now.date()) if args.public else OFFERS
                quality = collect(db, now, fetch_release if args.public else read_fixture, offers=offers)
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
    report = {"operation": args.action, "status": quality}
    if args.action in ("collect", "run"):
        report["offers_to_review"] = [{"plan": o.plan, "reason": o.status(now.date()), "source": o.url}
                                      for o in offers if o.status(now.date()) in ("changed", "unavailable", "stale")]
        if args.public:
            report["offer_source_checks"] = [{"source": o.url, "status": o.source_status}
                                             for o in offers if o.source_status != "manual"]
    print(json.dumps(report, ensure_ascii=False))
    return 0 if quality == "ok" else 2


if __name__ == "__main__":
    raise SystemExit(main())
