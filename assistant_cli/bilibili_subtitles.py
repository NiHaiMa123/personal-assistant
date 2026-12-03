"""Summarize platform subtitles for one public Bilibili video part without login or media download."""
import argparse
from collections import Counter
import http.client
import json
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.parse import urlsplit

MAX_METADATA = 128 * 1024
MAX_SUBTITLE = 512 * 1024
MAX_RESULT = 64 * 1024
MAX_CUES = 2000
MAX_EXCERPTS = 8
MIN_FREE_AFTER_WRITE = 64 * 1024
BVID = re.compile(r"BV[0-9A-Za-z]{10}")
COOKIE_VALUE = re.compile(r"[A-Za-z0-9_=-]{8,160}")
ASCII_TERM = re.compile(r"[A-Za-z0-9][A-Za-z0-9_+.-]{1,30}")
HAN_RUN = re.compile(r"[\u4e00-\u9fff]{2,}")
STOP_TERMS = {
    "我们", "你们", "大家", "这个", "那个", "就是", "然后", "现在", "一个", "一些", "可以", "因为", "所以",
    "如果", "的话", "真的", "什么", "怎么", "知道", "看到", "视频", "今天", "介绍", "时候", "没有", "还是",
    "这里", "其实", "可能", "应该", "比较", "非常", "有点", "这种", "这样", "那么", "不是", "是的", "觉得",
    "大概", "估计", "整个",
    "嗯", "呃", "额", "啊", "哦", "噢",
}
FILLER = re.compile(r"[嗯呃额啊哦噢]")
EDGE_CHARS = "的了是在和与及对个要有先后把被将就从到上中下里内外再也很都这那你我他她它们咱给"


class FetchError(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def read_json(host, path, *, limit, cookie=None, timeout=8):
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/125 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Referer": "https://www.bilibili.com/",
    }
    if cookie:
        headers["Cookie"] = cookie
    connection = http.client.HTTPSConnection(host, timeout=timeout)
    try:
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            raise FetchError(f"http_{response.status}")
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise FetchError("response_over_budget")
        try:
            return json.loads(raw)
        except (UnicodeDecodeError, ValueError):
            raise FetchError("invalid_json") from None
    except (OSError, http.client.HTTPException) as exc:
        raise FetchError(type(exc).__name__) from None
    finally:
        connection.close()


class BilibiliClient:
    """Small anonymous JSON client. The buvid cookie is random, memory-only and not a login."""

    def __init__(self, reader=read_json):
        self.reader = reader
        self.cookie = None

    def anonymous_cookie(self):
        if self.cookie is not None:
            return self.cookie
        doc = self.reader("api.bilibili.com", "/x/frontend/finger/spi", limit=MAX_METADATA)
        data = expect_data(doc)
        first, second = data.get("b_3"), data.get("b_4")
        if not all(isinstance(value, str) and COOKIE_VALUE.fullmatch(value) for value in (first, second)):
            raise FetchError("invalid_anonymous_cookie")
        self.cookie = f"buvid3={first}; buvid4={second}"
        return self.cookie

    def get_json(self, host, path, *, limit, api=False):
        cookie = self.anonymous_cookie() if api or host.endswith(".hdslb.com") else None
        return self.reader(host, path, limit=limit, cookie=cookie)


def valid_input(bvid, part):
    return isinstance(bvid, str) and BVID.fullmatch(bvid) and type(part) is int and 1 <= part <= 1000


def expect_data(doc):
    if not isinstance(doc, dict) or doc.get("code") != 0 or not isinstance(doc.get("data"), (dict, list)):
        raise FetchError("api_error")
    return doc["data"]


def clean_text(value, limit=300):
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    if not text or len(text) > limit or not text.isprintable():
        return None
    return text


def select_page(view, bvid, part):
    data = expect_data(view)
    if data.get("bvid") != bvid or type(data.get("aid")) is not int or data["aid"] <= 0:
        raise FetchError("unexpected_video_metadata")
    pages = data.get("pages")
    if not isinstance(pages, list) or not pages:
        raise FetchError("missing_pages")
    matches = [row for row in pages if isinstance(row, dict) and row.get("page") == part
               and type(row.get("cid")) is int and row["cid"] > 0]
    if len(matches) != 1:
        return data, None, len(pages)
    return data, matches[0], len(pages)


def choose_track(tracks):
    usable = [track for track in tracks if isinstance(track, dict) and isinstance(track.get("subtitle_url"), str)]
    if not usable:
        return None
    def chinese(track):
        return "zh" in str(track.get("lan", "")).casefold() or "中文" in str(track.get("lan_doc", ""))
    def automatic(track):
        return str(track.get("lan", "")).casefold().startswith("ai") or "自动" in str(track.get("lan_doc", ""))
    for predicate in (
        lambda track: chinese(track) and not automatic(track),
        lambda track: not automatic(track),
        lambda track: chinese(track),
    ):
        for track in usable:
            if predicate(track):
                return track
    return usable[0]


def subtitle_url(raw):
    if raw.startswith("//"):
        raw = "https:" + raw
    elif raw.startswith("http://"):
        raw = "https://" + raw[len("http://"):]
    if len(raw) > 2048 or any(ch.isspace() for ch in raw):
        raise ValueError("invalid subtitle URL")
    parts = urlsplit(raw)
    host = (parts.hostname or "").casefold()
    allowed = host == "aisubtitle.hdslb.com" or host.endswith(".hdslb.com") or host.endswith(".bilibili.com")
    if parts.scheme != "https" or not allowed or parts.username is not None or parts.password is not None:
        raise ValueError("invalid subtitle URL")
    return parts.hostname, parts.path + ("?" + parts.query if parts.query else "")


def parse_cues(doc):
    if not isinstance(doc, dict) or not isinstance(doc.get("body"), list):
        raise FetchError("unexpected_subtitle_document")
    if len(doc["body"]) > MAX_CUES:
        return None
    cues, previous = [], None
    for item in doc["body"]:
        if not isinstance(item, dict):
            continue
        start, end = item.get("from"), item.get("to")
        if (isinstance(start, bool) or isinstance(end, bool) or not isinstance(start, (int, float))
                or not isinstance(end, (int, float)) or not 0 <= start < end <= 86400 or end - start > 300):
            continue
        text = clean_text(item.get("content"))
        if text is None or text == previous:
            continue
        cues.append({"start": float(start), "end": float(end), "text": text})
        previous = text
    return cues


def cue_terms(text):
    terms = []
    for match in ASCII_TERM.finditer(text):
        token = match.group(0).casefold().strip("._+-")
        if len(token) >= 2 and token not in STOP_TERMS:
            terms.append(token)
    cleaned = FILLER.sub("|", text)
    for phrase in STOP_TERMS:
        if len(phrase) > 1:
            cleaned = cleaned.replace(phrase, "|")
    cleaned = re.sub(r"[\s，。！？；：、,.!?;:()（）【】\[\]「」『』]+", "|", cleaned)
    for match in HAN_RUN.finditer(cleaned):
        run = match.group(0)
        if len(run) <= 6:
            candidates = [run]
        else:
            candidates = [run[i:i+n] for n in (4, 3, 2) for i in range(0, len(run)-n+1)]
        for candidate in candidates:
            term = candidate.strip(EDGE_CHARS)
            if (len(term) >= 2 and term not in STOP_TERMS and not FILLER.search(term)
                    and not any(char in term for char in "的了是在和与及")):
                terms.append(term)
    return terms


def keywords(cues, limit=8):
    frequency = Counter()
    for cue in cues:
        frequency.update(set(cue_terms(cue["text"])))
    ordered = sorted(frequency, key=lambda term: (frequency[term] * min(len(term), 4) ** 2, len(term), term), reverse=True)
    selected = []
    for term in ordered:
        if frequency[term] < 2:
            continue
        if any(term in old or old in term for old in selected):
            continue
        selected.append(term)
        if len(selected) == limit:
            break
    return selected


def excerpt(text, limit=88):
    return text if len(text) <= limit else text[:limit-1].rstrip() + "…"


def summarize(cues, max_items=MAX_EXCERPTS):
    if not cues:
        return {"keywords": [], "excerpts": [], "summary": "没有可用字幕文本。"}
    keys = keywords(cues)
    keyset = set(keys)
    chunks = {}
    for cue in cues:
        chunks.setdefault(int(cue["start"] // 45), []).append(cue)
    def score(cue):
        length = len(cue["text"])
        length_score = 1.0 - min(abs(length - 36), 60) / 60
        term_score = sum(0.35 for term in keyset if term in cue["text"])
        filler_penalty = 0.18 * len(FILLER.findall(cue["text"]))
        return length_score + term_score - filler_penalty
    candidates = []
    for index, group in chunks.items():
        best = max(group, key=score)
        candidates.append((score(best), index, best))
    ranked = sorted(candidates, key=lambda item: (-item[0], item[1]))[:max_items]
    if len(ranked) < max_items:
        used = {id(item[2]) for item in ranked}
        remainder = [cue for group in chunks.values() for cue in group if id(cue) not in used]
        extra = [cue for cue in sorted(remainder, key=lambda cue: (-score(cue), cue["start"]))
                 if score(cue) > 0.25][:max_items-len(ranked)]
        ranked.extend((score(cue), int(cue["start"] // 45), cue) for cue in extra)
    chosen = sorted(ranked, key=lambda item: item[2]["start"])
    excerpts = [{"second": int(cue["start"]), "text": excerpt(cue["text"])} for _, _, cue in chosen]
    if keys:
        summary = "字幕围绕" + "、".join(keys[:4]) + "展开；以下为按时间排列的机械摘录。"
    else:
        summary = "字幕较短或缺少重复要点；以下为按时间排列的机械摘录。"
    return {"keywords": keys, "excerpts": excerpts, "summary": summary}


def public_video_url(bvid, part):
    return f"https://www.bilibili.com/video/{bvid}/?p={part}"


def unavailable(stage, error):
    return {"status": "unavailable", "stage": stage, "reason": getattr(error, "reason", type(error).__name__)}


def collect(bvid, part, client=None):
    if not valid_input(bvid, part):
        raise ValueError("expected one BV ID and a 1-based part number")
    client = BilibiliClient() if client is None else client
    try:
        view = client.get_json("api.bilibili.com", f"/x/web-interface/view?bvid={bvid}", limit=MAX_METADATA, api=True)
        data, page, page_count = select_page(view, bvid, part)
    except FetchError as error:
        return unavailable("video_metadata", error)
    if page is None:
        return {"status": "invalid_part", "bvid": bvid, "part": part, "page_count": page_count}
    aid, cid = data["aid"], page["cid"]
    base = {"bvid": bvid, "part": part, "cid": cid, "video_url": public_video_url(bvid, part),
            "title": clean_text(data.get("title"), 200), "part_title": clean_text(page.get("part"), 200)}
    if type(data.get("pubdate")) is int and 0 <= data["pubdate"] <= int(time.time()):
        base["published"] = data["pubdate"]
    try:
        dm = client.get_json("api.bilibili.com", f"/x/v2/dm/view?aid={aid}&oid={cid}&type=1",
                             limit=MAX_METADATA, api=True)
        subtitle = expect_data(dm).get("subtitle") or {}
        track = choose_track(subtitle.get("subtitles") or [])
    except FetchError as error:
        return unavailable("subtitle_metadata", error) | base
    if track is None:
        return {"status": "no_subtitle", **base}
    try:
        host, path = subtitle_url(track["subtitle_url"])
    except ValueError:
        return {"status": "invalid_subtitle_source", **base}
    try:
        doc = client.get_json(host, path, limit=MAX_SUBTITLE, api=False)
    except FetchError as error:
        return unavailable("subtitle_body", error) | base
    cues = parse_cues(doc)
    if cues is None:
        return {"status": "over_budget", "reason": "too_many_cues", **base}
    if not cues:
        return {"status": "empty_subtitle", **base}
    brief = summarize(cues)
    language = str(track.get("lan") or "")
    return {"status": "ok", **base, "duration": data.get("duration") if type(data.get("duration")) is int else None,
            "subtitle": {"language": language, "label": clean_text(track.get("lan_doc"), 80),
                         "kind": "automatic" if language.casefold().startswith("ai") else "manual"},
            "cue_count": len(cues), "summary_mode": "deterministic_extract", **brief}


def write_result(path, result, *, statvfs=os.statvfs):
    data = (json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    if len(data) > MAX_RESULT:
        raise ValueError("summary output exceeds 64 KiB")
    parent = path.parent
    if not parent.is_dir() or parent.is_symlink() or path.is_symlink():
        raise ValueError("expected a regular output path in a real directory")
    filesystem = statvfs(parent)
    free = filesystem.f_bavail * filesystem.f_frsize
    if free < len(data) + MIN_FREE_AFTER_WRITE:
        raise ValueError("not enough free space for bounded summary output")
    fd, name = tempfile.mkstemp(dir=parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    return len(data)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bvid")
    parser.add_argument("part", type=int)
    parser.add_argument("--out", type=Path, help="atomically write the bounded JSON summary")
    args = parser.parse_args(argv)
    try:
        result = collect(args.bvid, args.part)
        if args.out:
            try:
                result["output_bytes"] = write_result(args.out, result)
            except (OSError, ValueError):
                result = {"status": "over_budget", "reason": "summary_output_write"}
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False))
    if result["status"] == "ok" or result["status"] in ("no_subtitle", "empty_subtitle", "invalid_part"):
        return 0
    return 2 if result["status"] != "over_budget" else 3


if __name__ == "__main__":
    raise SystemExit(main())
