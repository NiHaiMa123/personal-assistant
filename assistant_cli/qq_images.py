"""Receive raster images from a bound QQ message without forwarding signed URLs."""
import base64
import http.client
from pathlib import PurePosixPath
import re
from urllib.parse import urljoin, urlsplit


MAX_IMAGES = 4
MAX_BYTES = 8 * 1024 * 1024
WIRE_LIMIT = 4 * ((MAX_BYTES + 2) // 3) + 65536
EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}


def candidates(event):
    result = []
    for item in getattr(event, "attachments", ()) or ():
        mime = (item.content_type or "").lower().partition(";")[0]
        if (mime.startswith("image/") or (not mime or mime == "application/octet-stream")
                and PurePosixPath(item.filename or "").suffix.lower() in EXTENSIONS):
            result.append(item)
    return result


def extension(raw):
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "webp"
    raise ValueError("暂时不能读取这种图片格式，请发 PNG、JPEG、WebP 或 GIF。")


def download(url, limit):
    if url.startswith("//"):
        url = "https:" + url
    for _ in range(4):
        u = urlsplit(url)
        host = (u.hostname or "").lower()
        if (u.scheme not in ("https", "http") or u.username is not None or u.password is not None
                or u.port not in (None, 443) or not re.fullmatch(r"[a-z0-9.-]+", host)
                or not host.endswith((".qq.com", ".qq.com.cn", ".qpic.cn", ".qlogo.cn"))):
            raise ValueError("图片链接不是可读取的 QQ 附件链接，请重新发送原图。")
        conn = http.client.HTTPSConnection(host, timeout=10)
        try:
            conn.request("GET", (u.path or "/") + ("?" + u.query if u.query else ""))
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308) and resp.getheader("Location"):
                url = urljoin(url, resp.getheader("Location"))
                continue
            if resp.status != 200:
                break
            length = resp.getheader("Content-Length")
            if length and int(length) > limit:
                raise ValueError("一条消息的图片合计最多 8 MiB，请分开发或压缩后再发。")
            raw = resp.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("一条消息的图片合计最多 8 MiB，请分开发或压缩后再发。")
            extension(raw)
            return raw
        finally:
            conn.close()
    raise ValueError("这张 QQ 图片下载失败或链接已过期，请重新发送。")


def receive(items):
    if len(items) > MAX_IMAGES:
        raise ValueError("一条消息最多可看四张图，请分开发。")
    result = []
    remaining = MAX_BYTES
    for item in items:
        raw = download(item.url, remaining)
        remaining -= len(raw)
        result.append(base64.b64encode(raw).decode("ascii"))
    return result


def decode(items):
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_IMAGES:
        raise ValueError("图片附件数量无效。")
    result = []
    remaining = MAX_BYTES
    for encoded in items:
        if not isinstance(encoded, str) or len(encoded) > 4 * ((remaining + 2) // 3):
            raise ValueError("图片过大。")
        raw = base64.b64decode(encoded, validate=True)
        remaining -= len(raw)
        if remaining < 0:
            raise ValueError("图片过大。")
        result.append((extension(raw), raw))
    return result
