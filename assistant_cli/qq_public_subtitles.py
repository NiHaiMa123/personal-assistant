"""Single-video public subtitle requests at the authenticated QQ entry point."""
import re
from . import bilibili_subtitles

BV = re.compile(r"(?<![A-Za-z0-9])BV[A-Za-z0-9]{10}(?![A-Za-z0-9])")
PART = re.compile(r"(?:\?p=|&p=|\bp\s*|第\s*)([0-9]{1,4})(?:\s*[集部段Pp])?(?![0-9])", re.I)
HAN_PART = re.compile(r"第\s*([一二三四五六七八九十])\s*[集部段Pp]")
WANT = re.compile(r"读取|提取|摘要|总结|概括|整理|读.*字幕|看.*字幕")
NO = re.compile(r"不要(?:联网|搜索|请求|读取|查找)|先别(?:查|读)|只讨论|不实际|如何(?:获取|读取)|怎么(?:获取|读取)")
COMPLEX = re.compile(r"对比|比较|(?:全部|所有|多个)(?:分P|集|视频)|翻译|发文件|下载字幕|生成文件|写入知识库|[两二三四五六七八九十]条")
BLOCK_REASON = {"no_subtitle": "匿名公开接口没有返回可读字幕，不代表账号登录后也没有。",
                "empty_subtitle": "找到了字幕轨，但没有可读文本。",
                "invalid_part": "这个分集不存在。", "over_budget": "字幕超过单次处理上限。",
                "invalid_subtitle_source": "字幕来源不符合公开访问规范。"}
URL = re.compile(r"(?i)(?:https?://|www\.)\S+")


def match(text):
    hits = BV.findall(text or "")
    clean = (text or "").replace("不写入知识库", "").replace("不要写入知识库", "")
    if len(hits) != 1 or "平台字幕" not in clean or not WANT.search(clean) or NO.search(clean):
        return None
    # Two requested excerpts are the narrow direct path. Other counts and work orders use ordinary chat.
    if COMPLEX.search(clean.replace("两条", "").replace("二条", "")):
        return None
    parts = {int(p) for p in PART.findall(clean)}
    parts.update("一二三四五六七八九十".index(p) + 1 for p in HAN_PART.findall(clean))
    if len(parts) > 1 or (parts and min(parts) < 1):
        return None
    return hits[0], next(iter(parts), 1)


def plain(text, cap):
    return URL.sub("[链接略]", " ".join(str(text).split()))[:cap]


def reply(target, *, collect=None):
    if collect is None:
        collect = bilibili_subtitles.collect
    bvid, part = target
    r = collect(bvid, part)
    if r["status"] != "ok":
        note = BLOCK_REASON.get(r["status"], "公开字幕暂不可用，这次没有读到内容。")
        return f"{bvid} 第 {part} 集：{note} 未下载视频。"
    source = bilibili_subtitles.public_video_url(bvid, part)
    lines = [f"《{plain(r['title'],100)}》第 {part} 集：实际读取到 {r['cue_count']} 段公开平台字幕。",
             "下面是字幕摘录，不代表内容已经独立核实："]
    for row in r["excerpts"][:2]:
        at = row["second"]
        lines.append(f"• {at//60:02}:{at%60:02}：{plain(row['text'],100)}")
    if r.get("keywords"):
        lines.append("关键词：" + "、".join(plain(k,20) for k in r["keywords"][:5]))
    lines.append(f"来源：{source}\n未下载视频，也未写入记忆或知识库。")
    return "\n".join(lines)
