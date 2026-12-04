"""Owner-scoped memory JSON front door used by the unified QQ assistant."""
from contextlib import closing
from datetime import datetime
import json
import sqlite3
import time

from .__main__ import connect
from .dev_session import contains_secret
from .memory_ops import (
    extract_one,
    forget,
    history_exclusions,
    memory_lookup_suppressed,
    record_event,
    revision_state,
    search,
    write_fact,
)
from .public_brief import BEIJING

ACTIONS={"query","write","forget","extract"}
OWNER_RECORD_SUBJECT = "这些记忆中的作息、偏好和计划属于当前与你聊天的本人，不属于助理。回复本人时用「你」转述，不能把记忆里的「我」当成助理自己。"

def _records_payload(rows):
    data = {"records": rows}
    if rows:
        data.update(record_subject="owner", attribution=OWNER_RECORD_SUBJECT)
    return data


def parse_time(value,now):
    if value is None: return None
    if type(value) is int: return value
    if not isinstance(value,str): raise ValueError("time must be unix seconds or Beijing YYYY-MM-DD HH:MM")
    text=value.strip()
    for fmt in ("%Y-%m-%d %H:%M","%Y-%m-%dT%H:%M","%Y-%m-%d"):
        try:
            point=datetime.strptime(text,fmt).replace(tzinfo=BEIJING)
            return int(point.timestamp())
        except ValueError: pass
    raise ValueError("time must be unix seconds or Beijing YYYY-MM-DD HH:MM")

def execute(db,session,scope,raw,now=None):
    now=int(time.time()) if now is None else int(now)
    if not isinstance(session,str) or len(session)<8: raise ValueError("invalid owner session")
    if len(raw)>1800 or contains_secret(raw): raise ValueError("memory instruction is too large or sensitive")
    try: data=json.loads(raw)
    except (TypeError,ValueError): raise ValueError("memory instructions must be one JSON object") from None
    if not isinstance(data,dict) or data.get("action") not in ACTIONS: raise ValueError("unsupported memory action")
    action=data["action"]
    if action=="query":
        if set(data)-{"action","query","limit","offset","since","until","at"}: raise ValueError("invalid memory query fields")
        limit=data.get("limit",8)
        offset=data.get("offset",0)
        if type(limit) is not int or not 1<=limit<=50: raise ValueError("invalid memory query limit")
        if type(offset) is not int or offset<0: raise ValueError("invalid memory query offset")
        at=parse_time(data.get("at"),now) or now
        since=parse_time(data.get("since"),now)
        until=parse_time(data.get("until"),now)
        rows=search(db,scope=scope,query=str(data.get("query",""))[:500],now=at,limit=limit,offset=offset,since=since,until=until,explicit_lookup=True)
        return {"status":"ok","scope":scope,"at":at,"offset":offset,**_records_payload(rows),**revision_state(db,scope)}
    if action=="extract":
        return extract_one(db,scope=scope,worker="qq-"+session[:12],now=now)
    if action=="write":
        allowed={"action","kind","key","value","role","valid_from","valid_to","source_message_id","assertion"}
        if set(data)-allowed: raise ValueError("invalid memory write fields")
        role=data.get("role","baseline")
        ident=write_fact(db,scope=scope,kind=str(data.get("kind","")),key=str(data.get("key","")),
            value=str(data.get("value","")),source="本人 QQ 陈述",now=now,
            valid_from=parse_time(data.get("valid_from"),now),valid_to=parse_time(data.get("valid_to"),now),role=role,
            source_message_id=data.get("source_message_id"),source_session=session,
            assertion=data.get("assertion","owner_statement"),operation="write")
        return {"status":"ok","id":ident,**revision_state(db,scope)}
    allowed={"action","record_ids","key","fragment","source_message_id"}
    if set(data)-allowed: raise ValueError("invalid memory forget fields")
    if not any(data.get(k) for k in ("record_ids","key","fragment","source_message_id")):
        raise ValueError("choose the memory to forget")
    return forget(db,scope=scope,now=now,record_ids=data.get("record_ids") or (),key=data.get("key"),
                  fragment=data.get("fragment"),source_message_id=data.get("source_message_id"))

def execute_path(path,session,scope,raw,now=None):
    with closing(connect(path)) as db:
        return execute(db,session,scope,raw,now)

def context_path(path,scope,query,now=None,limit=6):
    now=int(time.time()) if now is None else int(now)
    try:
        with closing(connect(path)) as db:
            if memory_lookup_suppressed(query):
                return {"available":True,"suppressed":True,"records":[],
                        "core":{"available":True,"entries":[],"bytes":0,"suppressed":True},**revision_state(db,scope)}
            from .owner_context import core_memory_packet
            return {"available":True,**_records_payload(search(db,scope=scope,query=query,now=now,limit=limit)),
                    "core":core_memory_packet(path,scope,now),**revision_state(db,scope)}
    except (OSError,sqlite3.Error,ValueError):
        return {"available":False,"records":[],"core":{"available":False,"entries":[],"bytes":0}}


def history_exclusions_path(path,scope):
    try:
        with closing(connect(path)) as db:
            return history_exclusions(db,scope=scope)
    except (OSError,sqlite3.Error,ValueError):
        return {"source_message_ids":[],"fragments":[]}

def record_event_path(path,**kw):
    with closing(connect(path)) as db: record_event(db,**kw)

def extract_path(path,scope,now=None,extractor=None):
    now=int(time.time()) if now is None else int(now)
    with closing(connect(path)) as db: return extract_one(db,scope=scope,worker="qq-chat",now=now,extractor=extractor)
