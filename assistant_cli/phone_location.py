"""Confirm one map pin on the phone before submitting it to the private receiver."""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from .location_pairing import profile_dir


def coordinate(value, limit):
    if not re.fullmatch(r"-?[0-9]{1,3}(?:\.[0-9]{1,16})?", value):
        raise ValueError("地图标记须包含经纬度。")
    number = float(value)
    if not -limit <= number <= limit:
        raise ValueError("地图标记坐标超出范围。")
    return round(number, 2)


def pin(link):
    if len(link) > 2048 or not link.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in link):
        raise ValueError("请分享一条包含标记的地图链接。")
    url = urlsplit(link)
    params = parse_qs(url.query, keep_blank_values=True, max_num_fields=16)
    if url.scheme != "https" or any(len(values) != 1 for values in params.values()):
        raise ValueError("地图链接的格式或参数不明确。")
    if (url.netloc in ("www.openstreetmap.org", "openstreetmap.org") and url.path in ("", "/")
            and params.keys() == {"mlat", "mlon"}):
        lat, lon = params["mlat"][0], params["mlon"][0]
    elif (url.netloc == "www.google.com" and url.path.rstrip("/") == "/maps/search"
          and params.keys() == {"api", "query"} and params["api"] == ["1"]):
        pair = params["query"][0].split(",")
        if len(pair) != 2:
            raise ValueError("请选择带经纬度的标记。")
        lat, lon = pair
    else:
        raise ValueError("请使用 OpenStreetMap 带标记的链接或 Google 地图经纬度搜索链接。")
    return coordinate(lat, 90), coordinate(lon, 180)


def submit(request):
    # All shared data travels on stdin. The SSH key is restricted server-side
    # to location_share receive; the client cannot select a remote command.
    profile = profile_dir()
    config = ["-F", str(profile/"config")] if os.path.lexists(profile) else []
    reply = subprocess.run(
        ["ssh", *config, "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
         "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no", "-o", "IdentitiesOnly=yes",
         "-o", "ConnectTimeout=8", "pa-location"],
        input=json.dumps(request).encode("ascii"), capture_output=True, timeout=20, check=True)
    receipt = json.loads(reply.stdout)
    if not isinstance(receipt, dict) or set(receipt) != {"status"}:
        raise ValueError("unexpected response")
    return receipt["status"]


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    cmd = p.add_subparsers(dest="action", required=True)
    cmd.add_parser("share").add_argument("link")
    cmd.add_parser("clear")
    args = p.parse_args(argv)
    observed = int(time.time())
    if args.action == "share":
        try:
            lat, lon = pin(args.link)
        except ValueError:
            p.exit(2, "无法从此链接确定标记。请选择含明确经纬度的地图链接。\n")
        print(f"将地图标记 {lat:.2f}, {lon:.2f} 分享给私人 VPS，有效期 10 分钟。")
        request = {"id": str(uuid4()), "latitude": lat, "longitude": lon, "observed": observed}
        messages = {"shared": "位置已分享。", "already_handled": "这次分享已处理。",
                    "not_newer": "已有更新的位置或撤销记录。"}
    else:
        print("撤销截至现在分享给私人 VPS 的位置。")
        request = {"clear_through": observed}
        messages = {"cleared": "位置已撤销。", "newer_share_kept": "较早的位置已撤销，后来的分享仍有效。"}
    print("输入 y 确认，其他输入取消。", flush=True)
    if not sys.stdin.isatty() or sys.stdin.readline().strip().lower() != "y":
        print("已取消。")
        return 0
    try:
        status = submit(request)
        if not isinstance(status, str) or status not in messages:
            raise ValueError("unexpected status")
    except (OSError, ValueError, subprocess.SubprocessError):
        p.exit(1, "未取得接收端确认，结果未知。\n")
    print(messages[status])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
