"""Send a synthetic QQ SDK image event through the live owner conversation socket."""
import io
from pathlib import Path
import re
import secrets
import struct
import tempfile
import time
from unittest.mock import patch
import zlib

from qqbot_agent_sdk import EventParser
from assistant_cli.qq_memory import MemoryReplies


def challenge():
    alphabet = {"2":"01110 10001 00001 00010 00100 01000 11111",
                "3":"11110 00001 00001 01110 00001 00001 11110",
                "4":"00010 00110 01010 10010 11111 00010 00010",
                "5":"11111 10000 10000 11110 00001 00001 11110",
                "7":"11111 00001 00010 00010 00100 01000 01000",
                "8":"01110 10001 10001 01110 10001 10001 01110"}
    code = "".join(secrets.choice(list(alphabet)) for _ in range(5))
    width, height = 384, 124
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        for x in range(width):
            digit, inner = divmod(x-18, 72)
            cy, cx = (y-20)//12, inner//12
            ink = 0 <= digit < len(code) and 0 <= cx < 5 and 0 <= cy < 7 and alphabet[code[digit]][6*cy+cx] == "1"
            rows.append(10 if ink else 255)
    def chunk(tag, data):
        return struct.pack(">I", len(data))+tag+data+struct.pack(">I", zlib.crc32(tag+data))
    return code, (b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",struct.pack(">IIBBBBB",width,height,8,0,0,0,0))
                  +chunk(b"IDAT",zlib.compress(rows))+chunk(b"IEND",b""))


def main():
    expected, png = challenge()
    event = EventParser.parse("C2C_MESSAGE_CREATE", {
        "id": secrets.token_hex(16), "author": {"user_openid": "synthetic-owner"},
        "content": "请用原生读图功能看随消息发来的截图，只回复图里从左到右的五位数字。",
        "attachments": [{"content_type": "image/png", "filename": "image.png",
                         "url": "//multimedia.nt.qq.com.cn/synthetic-vision-check"}]})
    class Response(io.BytesIO):
        status = 200
        def getheader(self, name):
            return str(len(png)) if name == "Content-Length" else None
    with tempfile.TemporaryDirectory() as tmp, patch("http.client.HTTPSConnection") as transport:
        transport.return_value.getresponse.return_value = Response(png)
        gateway = MemoryReplies(Path(tmp)/"memory", Path(tmp)/"receipts", scope="fixture",
                                dialogue_session="synthetic", chat_socket="/run/pa-qq-chat/chat.sock")
        now = int(time.time())
        assert gateway.reply(event,"unbound",now) is None
        transport.assert_not_called()
        answer = gateway.reply(event,"synthetic-owner",now)
        assert gateway.reply(event,"synthetic-owner",now) is None
        transport.return_value.request.assert_called_once_with("GET","/synthetic-vision-check")
        if not answer or not re.search(r"(?<!\d)"+expected+r"(?!\d)",answer):
            raise RuntimeError("Synthetic image expected "+expected+"; answer: "+str(answer)[:360])
        print("QQ SDK event -> bound gateway -> native model: visual challenge passed ("+expected+")")

if __name__ == "__main__":
    main()
