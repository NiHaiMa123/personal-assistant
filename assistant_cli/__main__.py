"""Local single-owner assistant; no network or external delivery in this build."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time

from .context import build_context, encode

SCHEMA = """
CREATE TABLE IF NOT EXISTS memory(
 id INTEGER PRIMARY KEY, scope TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL,
 value TEXT NOT NULL, source TEXT NOT NULL, since INTEGER NOT NULL,
 superseded INTEGER, expires INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS memory_active ON memory(scope,kind,key)
 WHERE superseded IS NULL;
CREATE TABLE IF NOT EXISTS signals(
 topic TEXT NOT NULL, revision TEXT NOT NULL, stage TEXT NOT NULL,
 summary TEXT NOT NULL, source TEXT NOT NULL, observed INTEGER NOT NULL,
 expires INTEGER NOT NULL, PRIMARY KEY(topic, revision)
);
CREATE TABLE IF NOT EXISTS reviews(
 topic TEXT NOT NULL, revision TEXT NOT NULL, decision TEXT NOT NULL,
 cause TEXT NOT NULL, decided INTEGER NOT NULL, PRIMARY KEY(topic, revision)
);
CREATE TABLE IF NOT EXISTS outbox(
 topic TEXT NOT NULL, revision TEXT NOT NULL, stage TEXT NOT NULL,
 summary TEXT NOT NULL, source TEXT NOT NULL, expires INTEGER NOT NULL,
 state TEXT NOT NULL DEFAULT 'preview', PRIMARY KEY(topic, revision)
);
CREATE TABLE IF NOT EXISTS release_follow(
 scope TEXT NOT NULL, topic TEXT NOT NULL, product TEXT NOT NULL,
 generation TEXT NOT NULL, seen_tag TEXT, expires INTEGER, obsolete_through INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(scope,topic,product)
);
"""

def state_path():
    base = Path(os.environ.get("LOCALAPPDATA") or
                os.environ.get("XDG_STATE_HOME") or Path.home()/".local"/"state")
    path = (base / "personal-assistant" / "assistant.sqlite3").resolve()
    repo = Path(__file__).resolve().parent.parent
    if path.is_relative_to(repo):
        raise ValueError("state must be stored outside the project")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path

def connect(path):
    if os.name == "posix":
        # The application creates its private state before starting any threads.
        os.umask(0o077)
    db = sqlite3.connect(path, timeout=10, isolation_level="IMMEDIATE")
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA secure_delete=ON")
    db.executescript(SCHEMA)
    try:
        db.executescript("""
        CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
          entry, content='', tokenize='trigram'
        );
        CREATE TRIGGER IF NOT EXISTS memory_fts_insert AFTER INSERT ON memory BEGIN
          INSERT INTO memory_fts(rowid,entry)
            VALUES(new.id, lower(new.key || ' ' || new.value));
        END;
        CREATE TRIGGER IF NOT EXISTS memory_fts_delete AFTER DELETE ON memory BEGIN
          INSERT INTO memory_fts(memory_fts,rowid,entry)
            VALUES('delete',old.id,lower(old.key || ' ' || old.value));
        END;
        """)
    except sqlite3.OperationalError as exc:
        if "no such module" not in str(exc) and "no such tokenizer" not in str(exc):
            raise
    from .memory_ops import ensure
    ensure(db)
    return db

def remember(db, *, scope, kind, key, value, source, now, expires=None):
    if not all(isinstance(v, str) and v.strip() for v in (scope, kind, key, value, source)):
        raise ValueError("non-empty scope, kind, key, value and source required")
    if expires is not None and expires <= now:
        raise ValueError("expiry must be in the future")
    # Start the write transaction before reading current state.
    db.execute("BEGIN IMMEDIATE")
    with db:
        ident = write_memory_version(db, scope, kind, key, value, source, now, expires)
    from .memory_ops import flush_index
    flush_index(db, scope)
    return ident


def write_memory_version(db, scope, kind, key, value, source, now, expires):
    """Write validated fields inside the caller's transaction."""
    old = db.execute("""SELECT * FROM memory WHERE scope=? AND kind=? AND key=?
                        AND superseded IS NULL""", (scope, kind, key)).fetchone()
    if old and old["since"] > now:
        raise ValueError("cannot replace with retroactive write")
    if old and (old["value"], old["source"], old["expires"]) == (value, source, expires):
        return old["id"]
    if old:
        db.execute("UPDATE memory SET superseded=? WHERE id=?", (now, old["id"]))
    ident = db.execute("""INSERT INTO memory(scope,kind,key,value,source,since,expires,valid_from,valid_to,
                        record_role,assertion) VALUES(?,?,?,?,?,?,?,?,?,'baseline','legacy')""",
                       (scope,kind,key,value,source,now,expires,now,expires)).lastrowid
    from .memory_ops import bump
    bump(db,scope,ident,"write",None,now)
    return ident

def recall(db, *, scope, query, now, limit=5):
    terms = list(dict.fromkeys(query.casefold().split()))[:8]
    if not terms or not 1 <= limit <= 20:
        return []
    sql = """SELECT * FROM memory WHERE scope=? AND since<=?
             AND (superseded IS NULL OR superseded>?)
             AND (expires IS NULL OR expires>?)"""
    args = (scope,now,now,now)
    # Casefold non-ASCII and mixed/short terms in the literal fallback so
    # an optional tokenizer never changes the result on CJK short queries.
    if all(t.isascii() and len(t)>=3 for t in terms):
        token = " OR ".join('"' + t.replace('"','""') + '"' for t in terms)
        try:
            eligible = db.execute(sql + " AND id IN (SELECT rowid FROM memory_fts WHERE memory_fts MATCH ?)",
                                  (*args, token))
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            eligible = db.execute(sql,args)
    else:
        eligible = db.execute(sql,args)
    from .memory_ops import effective_rows
    eligible = effective_rows(eligible, now)
    links = []
    for row in eligible:
        haystack = (row["key"]+" "+row["value"]).casefold()
        hits = sum(term in haystack for term in terms)
        if hits:
            links.append((hits, row["since"], row["id"], row))
    return [dict(item[3]) for item in sorted(links, reverse=True)[:limit]]

def forget(db, *, scope, kind, key):
    with db:
        return db.execute("DELETE FROM memory WHERE scope=? AND kind=? AND key=?",
                          (scope,kind,key)).rowcount

def signal(db, *, topic, stage, summary, source, observed, expires):
    if stage not in {"hint","confirmed","withdrawn"} or expires <= observed:
        raise ValueError("invalid signal stage or expiry")
    if not all(isinstance(v,str) and v.strip() and len(v)<=1200 for v in (topic,summary,source)):
        raise ValueError("non-empty topic, summary and evidence of at most 1200 characters required")
    # Evidence URLs may differ for syndicated reports. Revision refers to the
    # normalized claim, not the URL or poll time. Connector owns canonical topic.
    revision = hashlib.sha256(json.dumps(
        [topic,stage," ".join(summary.casefold().split())], ensure_ascii=False).encode()).hexdigest()
    with db:
        db.execute("""INSERT OR IGNORE INTO signals
          (topic,revision,stage,summary,source,observed,expires) VALUES(?,?,?,?,?,?,?)""",
                   (topic,revision,stage,summary,source,observed,expires))
    return revision

def review(db, *, topic, now, min_age=60):
    """Recheck current evidence; write previews, never message anyone."""
    db.execute("BEGIN IMMEDIATE")
    with db:
        setting = db.execute("""SELECT value FROM memory
            WHERE scope='watch' AND kind='subscription' AND key=?
            AND since<=? AND (superseded IS NULL OR superseded>?)
            AND (expires IS NULL OR expires>?)""", (topic,now,now,now)).fetchone()
        if not setting or setting["value"] != "on":
            return "quiet", "not-subscribed"
        feedback = db.execute("""SELECT 1 FROM memory WHERE scope='watch'
            AND kind='feedback' AND key=? AND value IN ('done','dismissed')
            AND since<=? AND (superseded IS NULL OR superseded>?)
            AND (expires IS NULL OR expires>?)""", (topic,now,now,now)).fetchone()
        if feedback:
            return "quiet", "already-handled"
        # No backfill from expired evidence. If the newest evidence itself has
        # expired, don't fall back to an older version.
        fresh = db.execute("""SELECT * FROM signals WHERE topic=? AND observed<=?
                              ORDER BY observed DESC, rowid DESC LIMIT 1""",
                           (topic,now)).fetchone()
        if not fresh or fresh["expires"] <= now:
            return "quiet", "no-current-evidence"
        if now - fresh["observed"] < min_age and fresh["stage"] == "hint":
            return "defer", "wait-for-stronger-evidence"
        prior = db.execute("SELECT * FROM reviews WHERE topic=? AND revision=?",
                           (topic,fresh["revision"])).fetchone()
        if prior:
            return "quiet", "already-reviewed"
        last = db.execute("SELECT * FROM outbox WHERE topic=? ORDER BY rowid DESC LIMIT 1",
                          (topic,)).fetchone()
        stage = fresh["stage"]
        if stage == "withdrawn" and not last:
            decision, cause = "quiet", "withdrawal-without-prior-alert"
        elif last and (last["stage"] == stage or
                       (stage == "hint" and last["stage"] in {"confirmed","withdrawn"})):
            decision, cause = "quiet", "not-a-new-alert-stage"
        else:
            decision, cause = "preview", "material-stage-change" if last else "first-evidence"
            db.execute("""INSERT INTO outbox(topic,revision,stage,summary,source,expires)
                           VALUES(?,?,?,?,?,?)""", tuple(fresh[k] for k in
                        ("topic","revision","stage","summary","source","expires")))
        db.execute("INSERT INTO reviews VALUES(?,?,?,?,?)",
                   (topic,fresh["revision"],decision,cause,now))
        return decision,cause

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest="cmd",required=True)
    m=sub.add_parser("remember")
    for attr in ("scope","kind","key","value","source"):
        m.add_argument(attr)
    m.add_argument("--expires",type=int,help="Unix time in seconds")
    q=sub.add_parser("recall")
    q.add_argument("scope"); q.add_argument("query"); q.add_argument("--as-of",type=int)
    f=sub.add_parser("forget")
    for attr in ("scope","kind","key"):
        f.add_argument(attr)
    s=sub.add_parser("signal")
    for attr in ("topic","stage","summary","source"):
        s.add_argument(attr)
    s.add_argument("expires",type=int,help="Unix time in seconds")
    r=sub.add_parser("review"); r.add_argument("topic")
    c=sub.add_parser("context",help="build a bounded packet of project evidence")
    c.add_argument("scope"); c.add_argument("query")
    c.add_argument("--focus"); c.add_argument("--as-of",type=int)
    c.add_argument("--prior",action="store_true")
    c.add_argument("--max-bytes",type=int,default=2400)
    sub.add_parser("outbox")
    v=sub.add_parser("review-due")
    v.add_argument("--limit",type=int,choices=range(1,101),default=20)
    a=vars(p.parse_args(argv)); command=a.pop("cmd"); now=int(time.time())
    with closing(connect(state_path())) as db:
        if command=="remember":
            result={"id":remember(db,now=now,**a)}
        elif command=="recall":
            as_of=a.pop("as_of")
            result=recall(db,now=now if as_of is None else as_of,**a)
        elif command=="context":
            try:
                result=build_context(db,now=now,**a)
            except ValueError as exc:
                p.error(str(exc))
            print(encode(result))
            return
        elif command=="forget":
            result={"deleted_versions":forget(db,**a)}
        elif command=="signal":
            result={"revision":signal(db,observed=now,**a)}
        elif command=="review":
            decision,cause=review(db,now=now,**a)
            result={"decision":decision,"reason":cause}
        elif command=="review-due":
            topics=db.execute("""SELECT s.topic FROM signals s
                LEFT JOIN reviews r ON r.topic=s.topic AND r.revision=s.revision
                WHERE r.revision IS NULL AND s.expires>? AND s.observed<=?
                AND s.rowid=(SELECT rowid FROM signals newest WHERE newest.topic=s.topic
                    AND newest.observed<=? ORDER BY observed DESC,rowid DESC LIMIT 1)
                AND (s.stage!='hint' OR s.observed<=?)
                AND EXISTS (SELECT 1 FROM memory m WHERE m.scope='watch'
                    AND m.kind='subscription' AND m.key=s.topic AND m.value='on'
                    AND m.since<=? AND (m.superseded IS NULL OR m.superseded>?)
                    AND (m.expires IS NULL OR m.expires>?))
                AND NOT EXISTS (SELECT 1 FROM memory m WHERE m.scope='watch'
                    AND m.kind='feedback' AND m.key=s.topic AND m.value IN ('done','dismissed')
                    AND m.since<=? AND (m.superseded IS NULL OR m.superseded>?)
                    AND (m.expires IS NULL OR m.expires>?))
                ORDER BY s.expires ASC LIMIT ?""",(now,now,now,now-60,now,now,now,now,now,now,a["limit"])).fetchall()
            result=[]
            for row in topics:
                decision,cause=review(db,topic=row["topic"],now=now)
                result.append({"topic":row["topic"],"decision":decision,"reason":cause})
        else:
            result=[dict(row) for row in db.execute("""SELECT * FROM outbox AS o
                WHERE expires>? AND rowid=(SELECT MAX(rowid) FROM outbox WHERE topic=o.topic)
                AND EXISTS (SELECT 1 FROM memory m WHERE m.scope='watch'
                    AND m.kind='subscription' AND m.key=o.topic AND m.value='on'
                    AND m.since<=? AND (m.superseded IS NULL OR m.superseded>?)
                    AND (m.expires IS NULL OR m.expires>?))
                AND NOT EXISTS (SELECT 1 FROM memory m WHERE m.scope='watch'
                    AND m.kind='feedback' AND m.key=o.topic AND m.value IN ('done','dismissed')
                    AND m.since<=? AND (m.superseded IS NULL OR m.superseded>?)
                    AND (m.expires IS NULL OR m.expires>?))
                AND NOT EXISTS (SELECT 1 FROM signals s JOIN signals base
                    ON base.topic=o.topic AND base.revision=o.revision
                    WHERE s.topic=o.topic AND s.stage='withdrawn' AND s.observed<=?
                    AND (s.observed>base.observed OR
                         (s.observed=base.observed AND s.rowid>base.rowid)))
                ORDER BY rowid DESC LIMIT 20""",(now,now,now,now,now,now,now,now))]
    print(json.dumps(result, ensure_ascii=False))

if __name__=="__main__":
    main()
