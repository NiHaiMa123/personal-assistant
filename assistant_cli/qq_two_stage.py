"""Two-stage QQ text delivery helpers for fast acknowledgements and late final answers."""
import asyncio

PASSIVE_REPLY_WINDOW = 300
QUOTE_FALLBACK_AFTER = 270


def passive_window_error(exc):
    """Best-effort recognition of an expired Tencent passive-reply quote window."""
    text = str(exc).lower()
    return any(part in text for part in (
        "passive", "window", "expired", "expire", "msg_id", "message id", "reply window",
        "被动", "过期",
    ))


async def send_text_with_reply_fallback(api, chat_type, chat_id, content, *, reply_to,
                                        elapsed=0, timeout=20, markdown=False):
    """Send one final answer, degrading an expired quote to an unquoted message once.

    There is deliberately no retry loop here: the first send uses the SDK's
    single attempt, and only a likely passive-window failure gets one unquoted
    fallback attempt.  If that second result is ambiguous the caller records or
    logs the failure instead of risking duplicates.
    """
    try:
        await asyncio.wait_for(
            api.send_text(chat_type, chat_id, content, reply_to=reply_to,
                          markdown=markdown, retries=1),
            timeout=timeout,
        )
        return "quoted"
    except Exception as exc:
        if elapsed < QUOTE_FALLBACK_AFTER and not passive_window_error(exc):
            raise
    await asyncio.wait_for(
        api.send_text(chat_type, chat_id, content, reply_to=None,
                      markdown=markdown, retries=1),
        timeout=timeout,
    )
    return "fallback"
