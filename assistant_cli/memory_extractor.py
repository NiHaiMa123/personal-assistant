"""Pluggable bounded CLI extractor for asynchronous owner-memory organization."""
import json
import os
from pathlib import Path
import subprocess
import tomllib

PROMPT = """你是私人助理的记忆整理器。只从本人这条消息中提取值得跨对话保留的长期偏好、决定、一次性例外区间或更正。
不要提取客套、即时请求、已完成事项或秘密。最多输出 4 条。只输出一个 JSON 对象，格式严格为：
{"writes":[{"kind":"preference|decision|owner_fact","key":"短名称","value":"事实","role":"baseline|exception","valid_from":null,"valid_to":null,"assertion":"owner_statement|assistant_inference"}]}
没有值得保留的内容时输出 {"writes":[]}。时间使用 Unix 秒；baseline 更正直接写新值，exception 必须有 valid_to。
"""


def parse_json_object(text):
    """Parse the first complete JSON object in bounded CLI stdout."""
    if len(text) > 65536:
        raise ValueError("extractor output too large")
    start = text.find("{")
    if start < 0:
        raise ValueError("extractor returned no JSON object")
    data, end = json.JSONDecoder().raw_decode(text[start:])
    if not isinstance(data, dict):
        raise ValueError("extractor JSON is not an object")
    return data


class CliMemoryExtractor:
    """Synchronous bounded command adapter; callers run it in a background worker."""

    def __init__(self, binary, args=(), timeout=45):
        self.binary = str(binary)
        self.args = [str(x) for x in args]
        self.timeout = max(5, min(int(timeout), 120))

    def extract(self, event):
        payload = {"received": event.get("received"), "content": event.get("content", "")[:4000]}
        prompt = PROMPT + "\n消息 JSON：\n" + json.dumps(payload, ensure_ascii=False)
        done = subprocess.run([self.binary, *self.args], input=prompt, text=True, capture_output=True,
                              timeout=self.timeout, check=False)
        if done.returncode != 0:
            raise RuntimeError("extractor_cli_exit")
        return parse_json_object(done.stdout)


def configured_extractor(root=None):
    """Return the optional configured extractor, or None for the deterministic fallback."""
    binary = os.environ.get("PA_MEMORY_EXTRACTOR_BINARY")
    args = []
    timeout = 45
    if binary:
        try:
            raw = json.loads(os.environ.get("PA_MEMORY_EXTRACTOR_ARGS", "[]"))
            if isinstance(raw, list):
                args = raw
        except ValueError:
            args = []
        try:
            timeout = int(os.environ.get("PA_MEMORY_EXTRACTOR_TIMEOUT", "45"))
        except ValueError:
            timeout = 45
        return CliMemoryExtractor(binary, args, timeout)
    candidates = [Path("/etc/pa-owner-agent/brain.toml")]
    if root is not None:
        candidates.append(Path(root) / "agent" / "brain.toml")
    else:
        candidates.append(Path(__file__).resolve().parents[1] / "agent" / "brain.toml")
    for path in candidates:
        try:
            doc = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        section = doc.get("memory_extractor")
        if isinstance(section, dict) and isinstance(section.get("binary"), str) and section["binary"]:
            return CliMemoryExtractor(section["binary"], section.get("args") or [], section.get("timeout", 45))
    return None
