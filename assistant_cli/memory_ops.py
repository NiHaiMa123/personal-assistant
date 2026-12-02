"""Versioned owner memory writes, extraction claims, recall filtering and forgetting."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4

BASELINE="baseline"; EXCEPTION="exception"
ASSERTIONS={"owner_statement","assistant_inference","legacy"}


def ensure(db):
    cols={r[1] for r in db.execute("PRAGMA table_info(memory)")}
    additions={
      "valid_from":"INTEGER","valid_to":"INTEGER","record_role":"TEXT NOT NULL DEFAULT 'baseline'",
      "base_id":"INTEGER","source_message_id":"TEXT","source_session":"TEXT",
      "assertion":"TEXT NOT NULL DEFAULT 'legacy'","operation_key":"TEXT","forgotten":"INTEGER"}
    for name,typ in additions.items():
        if name not in cols: db.execute(f"ALTER TABLE memory ADD COLUMN {name} {typ}")
    db.execute("UPDATE memory SET valid_from=since WHERE valid_from IS NULL")
    db.execute("UPDATE memory SET valid_to=expires WHERE valid_to IS NULL AND expires IS NOT NULL")
    db.execute("DROP INDEX IF EXISTS memory_active")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS memory_baseline_active ON memory(scope,kind,key)
        WHERE superseded IS NULL AND forgotten IS NULL AND record_role='baseline'""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS memory_operation_once ON memory(scope,operation_key)
        WHERE operation_key IS NOT NULL""")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS memory_revision(
      scope TEXT PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 0,
      forget_version INTEGER NOT NULL DEFAULT 0, markdown_revision INTEGER NOT NULL DEFAULT -1);
    CREATE TABLE IF NOT EXISTS memory_change(
      scope TEXT NOT NULL, revision INTEGER NOT NULL, memory_id INTEGER, action TEXT NOT NULL,
      operation_key TEXT, created INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS memory_event(
      id INTEGER PRIMARY KEY, scope TEXT NOT NULL, message_id TEXT NOT NULL, session TEXT NOT NULL,
      content TEXT NOT NULL, attachments TEXT NOT NULL, received INTEGER NOT NULL,
      state TEXT NOT NULL, claim_token TEXT, claim_expires INTEGER, worker TEXT,
      UNIQUE(scope,message_id));
    CREATE TABLE IF NOT EXISTS memory_forget(
      id INTEGER PRIMARY KEY, scope TEXT NOT NULL, forget_version INTEGER NOT NULL,
      selector TEXT NOT NULL, created INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS memory_index_pending(scope TEXT PRIMARY KEY, revision INTEGER NOT NULL);
    """)
    for row in db.execute("SELECT DISTINCT scope FROM memory").fetchall():
        db.execute("INSERT OR IGNORE INTO memory_revision VALUES(?,0,0,-1)",(row[0],))
    for row in db.execute("SELECT scope FROM memory_index_pending").fetchall():
        try: flush_index(db,row[0])
        except (OSError,sqlite3.Error): pass
    if db.in_transaction:
        db.commit()


def revision_state(db,scope):
    db.execute("INSERT OR IGNORE INTO memory_revision VALUES(?,0,0,-1)",(scope,))
    return dict(db.execute("SELECT * FROM memory_revision WHERE scope=?",(scope,)).fetchone())


def bump(db,scope,memory_id,action,operation_key,now):
    db.execute("INSERT OR IGNORE INTO memory_revision VALUES(?,0,0,-1)",(scope,))
    db.execute("UPDATE memory_revision SET revision=revision+1 WHERE scope=?",(scope,))
    rev=db.execute("SELECT revision FROM memory_revision WHERE scope=?",(scope,)).fetchone()[0]
    db.execute("INSERT INTO memory_change VALUES(?,?,?,?,?,?)",(scope,rev,memory_id,action,operation_key,now))
    db.execute("INSERT INTO memory_index_pending VALUES(?,?) ON CONFLICT(scope) DO UPDATE SET revision=excluded.revision",(scope,rev))
    return rev

@contextmanager
def atomic(db):
    if db.in_transaction:
        yield; return
    db.execute("BEGIN IMMEDIATE")
    try: yield
    except BaseException:
        db.rollback(); raise
    else: db.commit()


def opkey(scope,message_id,kind,key,operation,value="",valid_from=None,valid_to=None,role=BASELINE):
    parts=[scope,message_id or "manual",kind,key,operation,value,str(valid_from),str(valid_to),role]
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


def _overlap_text(left,right):
    if not left or not right: return False
    if left in right or right in left: return min(len(left),len(right))>=4
    units=lambda x:{x[i:i+2] for i in range(max(1,len(x)-1))}
    a,b=units(left),units(right)
    return bool(a&b) and len(a&b)/max(1,min(len(a),len(b)))>=0.55


def _write(db,*,scope,kind,key,value,source,now,valid_from=None,valid_to=None,role=BASELINE,
           source_message_id=None,source_session=None,assertion="owner_statement",operation="write",operation_key=None):
    if assertion not in ASSERTIONS or role not in (BASELINE,EXCEPTION): raise ValueError("invalid memory role or assertion")
    if not all(isinstance(v,str) and v.strip() for v in (scope,kind,key,value,source)): raise ValueError("invalid memory fields")
    if len(key)>120 or len(value)>1000 or len(kind)>48: raise ValueError("memory fields too large")
    valid_from=now if valid_from is None else int(valid_from)
    if valid_to is not None: valid_to=int(valid_to)
    if valid_to is not None and valid_to<=valid_from: raise ValueError("memory validity must be positive")
    operation_key=operation_key or opkey(scope,source_message_id,kind,key,operation,value,valid_from,valid_to,role)
    prior=db.execute("SELECT * FROM memory WHERE scope=? AND operation_key=?",(scope,operation_key)).fetchone()
    if prior: return prior["id"],False
    if source_message_id:
        same_source=db.execute("""SELECT * FROM memory WHERE scope=? AND source_message_id=? AND forgotten IS NULL
            AND superseded IS NULL""",(scope,source_message_id)).fetchall()
        for existing in same_source:
            if _overlap_text(existing["value"],value) or (existing["kind"]==kind and
                    (existing["key"]==key or _overlap_text(existing["key"],key))):
                return existing["id"],False
    if role==BASELINE:
        old=db.execute("""SELECT * FROM memory WHERE scope=? AND kind=? AND key=? AND superseded IS NULL
            AND forgotten IS NULL AND record_role='baseline'""",(scope,kind,key)).fetchone()
        if old and old["since"]>now: raise ValueError("cannot replace with retroactive write")
        if old and (old["value"],old["source"],old["valid_to"])==(value,source,valid_to): return old["id"],False
        base_id=None
        if old:
            db.execute("UPDATE memory SET superseded=? WHERE id=?",(now,old["id"]))
            base_id=old["id"]
    else:
        if valid_to is None: raise ValueError("exceptions require an end time")
        base=db.execute("""SELECT id FROM memory WHERE scope=? AND kind=? AND key=? AND superseded IS NULL
            AND forgotten IS NULL AND record_role='baseline'""",(scope,kind,key)).fetchone()
        base_id=base["id"] if base else None
        overlaps=db.execute("""SELECT * FROM memory WHERE scope=? AND kind=? AND key=? AND superseded IS NULL
            AND forgotten IS NULL AND record_role='exception' AND valid_from<? AND (valid_to IS NULL OR valid_to>?)""",
            (scope,kind,key,valid_to,valid_from)).fetchall()
        for old_exception in overlaps:
            if (old_exception["value"],old_exception["source"],old_exception["valid_from"],old_exception["valid_to"]) == (value,source,valid_from,valid_to):
                return old_exception["id"],False
            if old_exception["since"]>now: raise ValueError("cannot replace with retroactive write")
        for old_exception in overlaps:
            db.execute("UPDATE memory SET superseded=? WHERE id=?",(now,old_exception["id"]))
    cur=db.execute("""INSERT INTO memory(scope,kind,key,value,source,since,superseded,expires,valid_from,valid_to,
        record_role,base_id,source_message_id,source_session,assertion,operation_key)
        VALUES(?,?,?,?,?,?,NULL,?,?,?,?,?,?,?,?,?)""",(scope,kind,key,value,source,now,valid_to,valid_from,valid_to,
        role,base_id,source_message_id,source_session,assertion,operation_key))
    bump(db,scope,cur.lastrowid,"write",operation_key,now)
    return cur.lastrowid,True


def write_fact(db,**kw):
    scope=kw["scope"]
    with atomic(db):
        result=_write(db,**kw)
    flush_index(db,scope)
    return result[0]


def effective_rows(rows,at):
    rows=list(rows); covered=set(); out=[]
    for row in rows:
        if row["forgotten"] is not None: continue
        vf=row["valid_from"] if "valid_from" in row.keys() else row["since"]
        vt=row["valid_to"] if "valid_to" in row.keys() else row["expires"]
        if vf is not None and vf>at: continue
        if vt is not None and vt<=at: continue
        if (row["record_role"] if "record_role" in row.keys() else BASELINE)==EXCEPTION:
            covered.add((row["scope"],row["kind"],row["key"]))
    for row in rows:
        if row["forgotten"] is not None: continue
        vf=row["valid_from"] if "valid_from" in row.keys() else row["since"]
        vt=row["valid_to"] if "valid_to" in row.keys() else row["expires"]
        if vf is not None and vf>at: continue
        if vt is not None and vt<=at: continue
        role=row["record_role"] if "record_role" in row.keys() else BASELINE
        if role==BASELINE and (row["scope"],row["kind"],row["key"]) in covered: continue
        out.append(row)
    return out


def search(db,*,scope,query,now,limit=8):
    rows=db.execute("""SELECT * FROM memory WHERE scope=? AND since<=? AND (superseded IS NULL OR superseded>?)
        AND (expires IS NULL OR expires>?)""",(scope,now,now,now)).fetchall()
    rows=effective_rows(rows,now)
    terms=[t.casefold() for t in re.findall(r"[\w\u4e00-\u9fff]+",query or "")][:8]
    synonym_groups=(("写","写作","创作","文稿"),("整理","打扫","清洁","家务","阳台","大扫除"),
                    ("运动","锻炼","羽毛球","跑步"),("读","读书","阅读","看书"))
    scheduling=bool(re.search(r"讨论|会议|约|安排|腾出|空出|时间|什么时候|何时|哪天|周几",query or ""))
    ranked=[]
    for row in rows:
        hay=(row["key"]+" "+row["value"]).casefold()
        hits=sum(t in hay for t in terms)
        boost=2 if row["kind"] in ("preference","habit","decision") else 0
        if scheduling and row["kind"] in ("preference","habit") and row["key"].endswith("时间"):
            boost+=2
        for group in synonym_groups:
            if any(word in (query or "") for word in group) and any(word in hay for word in group):
                boost+=3
                break
        if terms and not hits and not boost: continue
        ranked.append((hits+boost,row["since"],row["id"],row))
    ranked.sort(reverse=True)
    fields=("id","kind","key","value","source","since","valid_from","valid_to","record_role","assertion","source_message_id")
    return [{k:r[k] for k in fields} for *_,r in ranked[:limit]]


def record_event(db,*,scope,message_id,session,content,attachments=None,now):
    with atomic(db):
        db.execute("INSERT OR IGNORE INTO memory_event(scope,message_id,session,content,attachments,received,state) VALUES(?,?,?,?,?,?,'pending')",
                   (scope,message_id,session,content,json.dumps(attachments or [],ensure_ascii=False),now))


def claim_event(db,*,scope,worker,now,limit=1):
    rows=[]
    with atomic(db):
        candidates=db.execute("""SELECT * FROM memory_event WHERE scope=? AND (state='pending'
            OR (state='claimed' AND claim_expires<=?)) ORDER BY id LIMIT ?""",(scope,now,limit)).fetchall()
        for row in candidates:
            token=uuid4().hex
            db.execute("""UPDATE memory_event SET state='claimed',claim_token=?,claim_expires=?,worker=? WHERE id=?""",
                       (token,now+120,worker,row["id"]))
            item=dict(row); item["claim_token"]=token
            item.update(revision_state(db,scope))
            rows.append(item)
    return rows


def complete_event(db,*,scope,event_id,token,expected_forget_version,writes,now):
    with atomic(db):
        row=db.execute("SELECT * FROM memory_event WHERE id=? AND scope=?",(event_id,scope)).fetchone()
        if not row or row["claim_token"]!=token: return "lost_claim"
        if row["state"]=="suppressed": return "forgotten_before_write"
        if row["state"]!="claimed": return "lost_claim"
        if revision_state(db,scope)["forget_version"]!=expected_forget_version:
            db.execute("UPDATE memory_event SET state='suppressed',claim_token=NULL WHERE id=?",(event_id,))
            return "forgotten_before_write"
        made=[]
        for item in writes:
            made.append(_write(db,**item)[0])
        db.execute("UPDATE memory_event SET state='done',claim_token=NULL WHERE id=?",(event_id,))
    flush_index(db,scope)
    return {"status":"done","memory_ids":made}


def _week_bounds(now,weeks=0):
    zone=timezone(timedelta(hours=8))
    day=datetime.fromtimestamp(now,zone).date()
    start=datetime.combine(day-timedelta(days=day.weekday()-7*weeks),datetime.min.time(),zone)
    return int(start.timestamp()),int((start+timedelta(days=7)).timestamp())


def _schedule_parts(text):
    m=re.search(r"(周[一二三四五六日天])(早上|上午|中午|下午|晚上|晚间)?",text)
    if not m: return None
    rest=re.split(r"[，。；,.!?！？]",text[m.end():],1)[0][:40]
    rest=re.sub(r"^(?:我)?(?:通常|一般|习惯|常常|经常|都)?(?:会|要)?(?:先)?","",rest)
    rest=re.sub(r"^(?:安排|用来|用于)","",rest).strip("的了啊 ")
    if len(rest)>24 or not rest or any(word in rest for word in ("记住","记忆","这个长期安排")):
        rest=re.sub(r"(?:记住|记忆|这个长期安排).*$", "", rest).strip("的了啊 ")
    activity=rest or "安排"
    return m.group(1)+(m.group(2) or ""),activity


def _write_item(scope,kind,key,value,source,now,message_id,session,role=BASELINE,valid_from=None,valid_to=None):
    return dict(scope=scope,kind=kind,key=key[:120],value=value[:1000],source=source,now=now,
                valid_from=valid_from,valid_to=valid_to,role=role,source_message_id=message_id,
                source_session=session,operation="extract")


def infer(content,scope,message_id,session,now):
    """Conservative deterministic extraction for explicit or clearly recurring owner statements."""
    text=" ".join((content or "").split())
    writes=[]
    parts=_schedule_parts(text)
    explicit=bool(re.search(r"记住|记一下|帮我记住",text))
    habitual=bool(re.search(r"通常|一般|习惯|常常|经常|以后",text))
    exception=bool(re.search(r"本周|这周|下周",text) and re.search(r"破例|例外|改成|改为|挪到",text))
    correction=bool(re.search(r"以后.*(?:挪到|改成|改为)",text))
    if parts and (explicit or habitual or exception or correction):
        when,activity=parts
        key=(activity+"时间") if activity not in ("写东西","写作") else "写作时间"
        manner="以后" if correction else "通常" if "通常" in text else "一般" if "一般" in text else "习惯" if "习惯" in text else ""
        value=(manner+when+activity).strip()
        if exception:
            weeks=1 if "下周" in text else 0
            start,end=_week_bounds(now,weeks)
            writes.append(_write_item(scope,"preference",key,("下周例外：" if weeks else "本周例外：")+value,
                                      "本人陈述",now,message_id,session,role=EXCEPTION,valid_from=start,valid_to=end))
        else:
            source="本人更正" if correction else "本人陈述"
            writes.append(_write_item(scope,"preference",key,value,source,now,message_id,session))
        return writes
    if explicit:
        body=re.sub(r"^.*?(?:帮我记住|记住|记一下)[，,：:]?","",text,1).strip(" 。，,")
        body=re.sub(r"(?:这个)?(?:长期安排|永久偏好|长期偏好)$", "", body).strip(" 。，,")
        if body:
            pair=re.search(r"我的(.{1,24}?)是(.{1,120})",body)
            key=pair.group(1) if pair else "本人交代"
            value=(pair.group(2) if pair else body).strip(" 。，,")
            if value:
                writes.append(_write_item(scope,"owner_fact",key,value,"本人陈述",now,message_id,session))
    return writes


def extract_one(db,*,scope,worker,now):
    claims=claim_event(db,scope=scope,worker=worker,now=now,limit=1)
    if not claims: return {"status":"idle"}
    row=claims[0]; writes=infer(row["content"],scope,row["message_id"],row["session"],now)
    if not writes:
        with atomic(db): db.execute("UPDATE memory_event SET state='ignored',claim_token=NULL WHERE id=?",(row["id"],))
        return {"status":"ignored","event_id":row["id"]}
    result=complete_event(db,scope=scope,event_id=row["id"],token=row["claim_token"],
                          expected_forget_version=row["forget_version"],writes=writes,now=now)
    if isinstance(result,dict): result["event_id"]=row["id"]
    return result


def forget(db,*,scope,now,record_ids=(),key=None,fragment=None,source_message_id=None):
    selector={"record_ids":list(record_ids or []),"key":key,"fragment":fragment,"source_message_id":source_message_id}
    ids=set(int(x) for x in selector["record_ids"])
    rows=db.execute("SELECT * FROM memory WHERE scope=? AND forgotten IS NULL",(scope,)).fetchall()
    for row in rows:
        if row["id"] in ids or (key and row["key"]==key) or (fragment and fragment in (row["key"]+row["value"])) or \
           (source_message_id and row["source_message_id"]==source_message_id): ids.add(row["id"])
    with atomic(db):
        db.execute("INSERT OR IGNORE INTO memory_revision VALUES(?,0,0,-1)",(scope,))
        db.execute("UPDATE memory_revision SET forget_version=forget_version+1 WHERE scope=?",(scope,))
        version=db.execute("SELECT forget_version FROM memory_revision WHERE scope=?",(scope,)).fetchone()[0]
        db.execute("INSERT INTO memory_forget(scope,forget_version,selector,created) VALUES(?,?,?,?)",
                   (scope,version,json.dumps(selector,ensure_ascii=False),now))
        while True:
            extra={row["id"] for row in db.execute("SELECT * FROM memory WHERE scope=? AND forgotten IS NULL",(scope,)).fetchall()
                     if row["base_id"] in ids or (row["record_role"]==EXCEPTION and row["key"] in
                        {r["key"] for r in rows if r["id"] in ids})}
            extra-=ids
            if not extra: break
            ids.update(extra)
        source_ids={source_message_id} if source_message_id else set()
        source_ids.update(row["source_message_id"] for row in rows if row["id"] in ids and row["source_message_id"])
        for mid in sorted(ids): db.execute("UPDATE memory SET forgotten=? WHERE id=? AND forgotten IS NULL",(now,mid))
        if fragment:
            db.execute("UPDATE memory_event SET state='suppressed' WHERE scope=? AND state IN ('pending','claimed') AND content LIKE ?",
                       (scope,"%"+fragment+"%"))
        for source in sorted(source_ids):
            db.execute("UPDATE memory_event SET state='suppressed' WHERE scope=? AND state IN ('pending','claimed') AND message_id=?",
                       (scope,source))
        bump(db,scope,None,"forget",None,now)
    flush_index(db,scope)
    return {"status":"forgotten","forget_version":version,"forgotten_ids":sorted(ids),"reset_required":True}


def database_path(db):
    row=db.execute("PRAGMA database_list").fetchone()
    return None if row[2] in ("",":memory:") else Path(row[2])


def flush_index(db,scope):
    path=database_path(db)
    if path is None: return
    rev=revision_state(db,scope)["revision"]
    now=int(time.time())
    rows=db.execute("SELECT * FROM memory WHERE scope=? AND superseded IS NULL AND forgotten IS NULL ORDER BY kind,key,valid_from",(scope,)).fetchall()
    rows=effective_rows(rows,now+366*86400)
    lines=["# 私人记忆索引（由 SQLite 原子重建，勿手改）",""]
    for row in rows:
        lines.append(f"- [{row['kind']}] {row['key']}：{row['value']}（记录 {row['id']}，来源：{row['source']}）")
    target=path.with_suffix(path.suffix+".memory.md")
    tmp=target.with_name(target.name+".tmp")
    tmp.write_text("\n".join(lines)+"\n",encoding="utf-8")
    os.chmod(tmp,0o660)
    os.replace(tmp,target)
    db.execute("UPDATE memory_revision SET markdown_revision=? WHERE scope=?",(rev,scope))
    db.execute("DELETE FROM memory_index_pending WHERE scope=?",(scope,))
    db.commit()
