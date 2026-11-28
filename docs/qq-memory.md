# QQ owner memory preview
 
The QQ bridge can opt into `assistant_cli.qq_memory.MemoryReplies` as a separate
read-only feature after its existing `日报` and pairing handlers. No model or
Tencent API is called by this module. The bridge sends its result only as a
private reply to the original event ID (one attempt, no automatic retry).
 
- `查记忆 <记录名>` reads the currently valid record.
- `查旧记忆 <记录名>` reads the prior superseded version.
- Names are exact; the bot does not guess, update memory, or import chat history.
- Bind the configured scope to the assistant project, not to anything supplied
  by the message. The bot process needs read-only project data and a separate
  private writable SQLite receipt file. Keep both files outside the checkout.
- Replayed message IDs are suppressed for seven days. The claim is committed
  before sending, so an uncertain send will not be replayed; the owner can send
  a new query. This is not proof of delivery to a phone.
- The implementation has no dependency on proactive QQ push or the Devin CLI.
