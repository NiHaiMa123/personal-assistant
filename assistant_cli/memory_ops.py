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


def _compact_text(text):
    return re.sub(r"[^\w\u4e00-\u9fff]+","",(text or "").casefold())


_QUESTION_NOISE=re.compile("请问|我想知道|你知道|告诉我|我的|我们|一下|需不需要|要不要|能不能|应该|应当|可以|什么时候|啥时候|几时|怎么办|是什么|什么是|怎样|怎么|如何|何时|几点|哪天|多少|为什么|吗|呢|吧|啊|了")
_TEMPORAL=re.compile(r"下周|本周|这周|周[一二三四五六日天]|星期[一二三四五六日天]|早上|上午|中午|下午|晚上|晚间|凌晨|每天|通常|一般|以后|常常|经常|\d{1,2}[:：]\d{2}|\d{1,2}点(?:半|\d{1,2}分?)?")


def _questionless(text):
    return _QUESTION_NOISE.sub("",_compact_text(text))


def _content_without_temporal(text):
    return _compact_text(_TEMPORAL.sub("",(text or "").casefold()))


def _key_core(key):
    core=_compact_text(key)
    for suffix in ("时间","安排","习惯","偏好","方式","方法","步骤"):
        if core.endswith(suffix) and len(core)>len(suffix)+1:
            core=core[:-len(suffix)]
    return core


def _lcs_len(left,right):
    if not left or not right: return 0
    previous=[0]*(len(right)+1)
    best=0
    for a in left:
        current=[0]
        for index,b in enumerate(right,1):
            length=previous[index-1]+1 if a==b else 0
            best=max(best,length)
            current.append(length)
        previous=current
    return best


def _shared_concept(query,hay):
    groups=(("写作","创作","文稿","写东西"),("整理","打扫","清洁","家务","阳台","大扫除"),
            ("运动","锻炼","羽毛球","跑步"),("读书","阅读","看书"),
            ("晨报","早报","日报","简报","brief"))
    for group in groups:
        if any(word in query for word in group) and any(word in hay for word in group):
            return True
    return False


def _time_terms(text):
    patterns=(r"周[一二三四五六日天]",r"星期[一二三四五六日天]",r"早上|上午|中午|下午|晚上|晚间",r"\d{1,2}[:：]\d{2}",r"\d{1,2}点(?:半|\d{1,2}分?)?")
    return [term for pattern in patterns for term in re.findall(pattern,text or "")]


def _time_overlap(query,hay):
    return any(term in (hay or "") for term in _time_terms(query))


_WEEK_DAYS = re.compile(r"(?:周|星期|礼拜)([一二三四五六日天])")
_DAY_PARTS = re.compile(r"凌晨|清晨|早上|上午|中午|下午|傍晚|晚上|晚间")
_CANONICAL_PARTS = {"清晨":"上午","早上":"上午","傍晚":"晚上","晚间":"晚上"}


def _availability_overlap(query, hay):
    """A weekday preference is not a conflict on another matching half-day."""
    qdays = {"日" if d == "天" else d for d in _WEEK_DAYS.findall(query)}
    hdays = {"日" if d == "天" else d for d in _WEEK_DAYS.findall(hay)}
    if qdays and not qdays.intersection(hdays) and not re.search(r"每天|每日|天天", hay):
        return False
    qparts = {_CANONICAL_PARTS.get(x, x) for x in _DAY_PARTS.findall(query)}
    hparts = {_CANONICAL_PARTS.get(x, x) for x in _DAY_PARTS.findall(hay)}
    if qparts and hparts and not qparts.intersection(hparts):
        return False
    return bool(qdays.intersection(hdays) or qparts.intersection(hparts) or _time_overlap(query,hay))



_TIME_ASK=re.compile(r"什么时候|啥时候|何时|几时|几点|哪天|周几|何日")
_LOOKUP=re.compile(
    r"我的|我(?:的|之前|上次|平时|一般|通常|以前|保存|记下|设置|设定|定的)"
    r"|你(?:记[得住]|之前记)|(?:查|找|看|翻|按|照)(?:一下)?(?:我|已|之前|保存|记录|记忆)"
    r"|(?:之前|以前|上次|先前|早先|刚才)(?:存|记|留|说|设|写|发)(?:过|下|好)?的?"
    r"|存下的?|记下的?|留下的?|设定的?|设置的?|已保存|存过|记过|保存的|记录的"
    r"|是多少|是什么|是啥|叫什么|叫啥|在哪(?:里)?"
)
_PERSONAL_RECALL=re.compile(
    r"我的|我(?:之前|以前|上次|平时|一般|通常|保存|记下|设置|设定|定的|存|记)"
    r"|你(?:记[得住]|之前记)|(?:查|找|看|翻)(?:一下)?(?:我|已|之前|保存|记录|记忆)"
    r"|(?:之前|以前|上次|先前|早先|刚才)(?:存|记|留|说|设|写|发)(?:过|下|好)?的?"
    r"|已保存|存过|记过|存下的?|记下的?|留下的?"
)
_STRONG_MEMORY_CUE=re.compile(
    r"(?:查|找|看|翻)(?:一下|看)?(?:我的?|之前|以前|本地|历史)?(?:的)?记忆"
    r"|记忆(?:里|中)"
    r"|(?:之前|以前|上次|先前|早先|刚才)(?:存|记|留|保存|记录|设)(?:过|下|好)?的?"
    r"|我(?:之前|以前|上次)?(?:存过|记过|存的|记的|保存的|记录的|留下的|设定的|设置的)"
    r"|已保存|存过|记过|你(?:记[得住]|之前记)"
)
_NON_MEMORY_TASK=re.compile(
    r"翻译(?:成|为|一下)?|英译|中译"
    r"|润色|改写|扩写|缩写|仿写|造句|押韵|谐音|拆字|解释一下|字面意思|画面感"
    r"|是什么(?:意思|梗|植物|动物|概念|风格)"
    r"|写一?(?:句|段|首|篇|个)|生成一?(?:句|段|个)|起(?:个)?名|命名|配一?(?:个)?(?:副标题|标题)"
    r"|适?合(?:用作|用来|当作|当成|做|作为)|适不适合(?:用作|用来|当作|当成|做|作为)"
    r"|关卡(?:标题|名)|虚构(?:游戏|小说|故事)|宣传语|口号|广告语|书名|歌名|网名|队名"
    r"|读起来(?:顺口|怎么样)"
)
_NO_MEMORY_LOOKUP=re.compile(
    r"(?:不要|别|不用|不必|无需|切勿|勿|禁止|不准|不得|不)"
    r"(?:去|再|主动|自动|顺便|顺手|额外)?"
    r"(?:(?:查(?:找|询|阅|看)?|翻(?:查|看)?|检索|读(?:取)?|调(?:用|取)?|看|参考|结合|依赖|使用|用)"
    r"(?:一下|一)?(?:我(?:之前|以前)?(?:存|记|保存|留下)的|我的?|个人|本地|长期|历史|已有|已存|之前(?:的)?|任何|相关){0,2}(?:记忆|回忆)"
    r"|回忆(?:我的?|之前|以前|历史)?)"
)
_NO_MEMORY_LOOKUP_EN=re.compile(
    r"(?i)\b(?:do\s+not|don['’]t|dont|never|stop)\s+(?:check|search|query|read|use|lookup|look\s+up|recall)\s+(?:my\s+|local\s+|personal\s+)?memory\b"
)


def memory_lookup_suppressed(text):
    """Return True only when the text explicitly instructs not consulting memory."""
    raw = text or ""
    return bool(_NO_MEMORY_LOOKUP.search(raw) or _NO_MEMORY_LOOKUP_EN.search(raw))
_PROCEDURE=re.compile(r"怎么|如何|怎样|怎么办|步骤|教程|什么时候|啥时候|何时|几时|几点|哪天|周几|会不会|会下|会有")
_AVAILABILITY=re.compile(r"适合(?:约|安排)?(?:谈|讨论|开会|会面)|(?:约|安排|腾出|空出).{0,6}(?:讨论|会议|开会|会面|时间)|(?:有|没)时间|我.{0,10}(?:能|要|想).{0,5}(?:约|安排)")
_BRIEF_TERMS=r"晨报|早报|日报|简报|brief"

_FACET_GROUPS = (
    ("passcode", ("暗号", "口令", "密码", "密钥", "密语", "口诀", "密令", "pin")),
    ("identifier", ("货架号", "编号", "代号", "工号", "库位", "单号", "编码", "序号", "id", "code", "key", "token")),
    ("verify", ("测试", "验收", "核验", "联调", "预演", "校验", "验证", "演练", "试验", "试跑")),
    ("prod_env", ("生产", "正式", "线上", "现网", "主网", "prod")),
    ("preference", ("偏好", "喜好", "口味", "习惯", "风格", "常用", "默认")),
    ("schedule", ("时间", "几点", "周几", "哪天", "安排", "日程", "排期", "档期", "频率", "周期", "例会", "周会")),
    ("rule", ("规范", "规则", "约定", "要求", "标准", "口径", "原则", "准则", "流程")),
    ("release", ("发布", "上线", "发版", "部署")),
    ("location", ("地址", "位置", "地点", "在哪", "去处", "坐标", "房间", "楼层")),
    ("account", ("账户名", "用户名", "登录名", "账号", "账户", "邮箱", "account", "user")),
    ("writing", ("写作", "创作", "文稿", "写东西")),
    ("cleaning", ("整理", "打扫", "清洁", "家务", "阳台", "大扫除")),
    ("exercise", ("运动", "锻炼", "羽毛球", "跑步")),
    ("reading", ("读书", "阅读", "看书")),
    ("brief", ("晨报", "早报", "日报", "简报", "brief")),
)


def _facet_pattern(term):
    if term.isascii():
        return re.compile(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])")
    return re.compile(re.escape(term))


_FACET_PATTERNS = tuple(
    (facet, _facet_pattern(term), term)
    for facet, terms in _FACET_GROUPS
    for term in sorted(terms, key=len, reverse=True)
)
_FACET_STRIP_PATTERNS = tuple(
    item[1]
    for item in sorted(_FACET_PATTERNS, key=lambda entry: len(entry[2]), reverse=True)
)
_RECALL_WRAPPER = re.compile(
    "|".join(
        sorted(
            (
                "请问一下", "帮我查一下", "帮你查一下", "你帮我查", "你还记得", "我记得", "你记得",
                "我想问一下", "我想知道", "告诉我", "请问", "帮我", "查一下", "查查", "找一下",
                "找找", "看一下", "翻一下", "之前存的", "以前存的", "上次存的", "之前记的",
                "以前记的", "上次记的", "之前说的", "以前说的", "之前留的", "之前设的",
                "之前定好的", "先前", "早先", "以前", "之前", "上次", "刚才", "存过的", "记过的",
                "存下的", "记下的", "留下的", "保存的", "记录的", "设定的", "设置的", "定好的",
                "叫什么名字", "是什么来着", "什么来着", "叫什么", "是多少", "是什么", "什么是",
                "怎么说", "是啥", "叫啥", "啥来着", "来着", "那个", "这个", "那条", "这条",
                "那份", "这份", "某个", "哪个", "我的", "我们的", "平时", "一般", "通常",
                "一下", "存过", "记过", "存下", "记下", "留下", "存的", "记的", "留的",
                "说的", "设的", "定的", "问下", "吧", "呢", "吗", "啊",
            ),
            key=len,
            reverse=True,
        )
    )
)


def _decompose_terms(text, *, strip_wrappers=False):
    lowered = re.sub(r"[^\w\u4e00-\u9fff]+", " ", (text or "").casefold())
    facets = {facet for facet, pattern, _ in _FACET_PATTERNS if pattern.search(lowered)}
    residual = lowered
    if strip_wrappers:
        residual = _RECALL_WRAPPER.sub(" ", residual)
    for pattern in _FACET_STRIP_PATTERNS:
        residual = pattern.sub(" ", residual)
    if strip_wrappers:
        residual = _RECALL_WRAPPER.sub(" ", residual)
    residual = re.sub(r"\b的\b", " ", residual)
    tokens = []
    for chunk in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", residual):
        if len(chunk) >= 2 and re.fullmatch(r"[\u4e00-\u9fff]+", chunk):
            chunk = chunk.strip("的")
        if len(chunk) >= 2:
            tokens.append(chunk)
    return tokens, "".join(tokens), facets


def _semantic_match_score(raw, row, *, explicit, procedural, temporal_key, explicit_lookup):
    """Score entity + semantic-facet alignment while guarding unrelated/procedural queries."""
    if temporal_key:
        return 0
    if procedural and not explicit and not explicit_lookup:
        return 0
    q_entities, q_residual, q_facets = _decompose_terms(raw, strip_wrappers=True)
    k_entities, k_residual, k_facets = _decompose_terms(row["key"])
    _, _, v_facets = _decompose_terms(row["value"])
    h_facets = k_facets | v_facets
    shared_k_facets = q_facets & k_facets
    shared_h_facets = q_facets & h_facets

    if q_facets and k_facets and not shared_h_facets:
        return 0

    entity_strength = 0
    exact_entity = False
    if k_entities:
        if all(ke in q_residual for ke in k_entities):
            entity_strength = 2
            exact_entity = q_residual == k_residual
        elif any(qe in k_residual for qe in q_entities):
            entity_strength = 1
    elif (explicit or explicit_lookup) and shared_h_facets and q_entities:
        value_compact = _compact_text(row["value"])
        if any(qe in value_compact for qe in q_entities):
            entity_strength = 1

    if entity_strength and shared_h_facets:
        if procedural and not explicit and not explicit_lookup:
            return 0
        if entity_strength == 2 and exact_entity:
            base = 74
        elif entity_strength == 2:
            base = 64
        else:
            base = 58
        bonus = 12 * min(2, len(shared_k_facets)) if shared_k_facets else 6
        return base + bonus

    personal_cue = bool(_PERSONAL_RECALL.search(raw))
    if entity_strength and not q_facets:
        if explicit_lookup and len(q_residual) >= 2 and (q_residual in k_residual or k_residual in q_residual):
            return 76 if exact_entity else 64
        if personal_cue and not procedural and exact_entity:
            return 68

    if not k_entities and not q_entities and len(shared_k_facets) >= 2 and (personal_cue or explicit_lookup):
        return 78

    return 0


def _retrieval_score(query,row,*,explicit_lookup=False):
    raw=query or ""
    if not explicit_lookup and memory_lookup_suppressed(raw):
        return 0
    compact=_compact_text(raw)
    questionless=_questionless(raw)
    content_query=_QUESTION_NOISE.sub("",_content_without_temporal(raw))
    key=_compact_text(row["key"])
    key_core=_key_core(row["key"])
    value=_compact_text(row["value"])
    hay=_compact_text(row["key"]+" "+row["value"])
    explicit=bool(_LOOKUP.search(raw))
    personal_cue=bool(_PERSONAL_RECALL.search(raw))
    strong_memory_cue=bool(_STRONG_MEMORY_CUE.search(raw))
    non_memory_task=bool(_NON_MEMORY_TASK.search(raw))
    procedural=bool(_PROCEDURE.search(raw))
    temporal_key=bool(key and not _content_without_temporal(row["key"]))
    time_question=bool(_TIME_ASK.search(raw))
    availability=bool(_AVAILABILITY.search(raw))
    time_related=row["kind"] in ("preference","habit") and row["key"].endswith("时间")
    concept=_shared_concept(compact,hay)
    direct=0
    if len(key)>=2 and (key in compact or key in questionless):
        # Keep precise stored procedures, but mentioning a bare noun or weekday
        # in a different question is not sufficient evidence of recall intent.
        if ((len(key)>=4 and not temporal_key) or explicit or explicit_lookup or key==questionless or
            (not procedural and not temporal_key and len(questionless)-len(key)<=1)):
            direct=120
    if not direct and len(key_core)>=2 and key_core in questionless:
        if key_core==questionless or explicit or explicit_lookup or (key_core!=key and time_question):
            direct=105
    if len(value)>=2 and (value in compact or value in questionless):
        if (explicit_lookup or value==compact or value==questionless or strong_memory_cue or
                (personal_cue and not non_memory_task)):
            direct=max(direct,100)
    if not direct and any(len(key_core)>n and key_core[-n:] in questionless for n in (4,3,2)):
        if not non_memory_task and (explicit_lookup or strong_memory_cue or personal_cue):
            overlap=_lcs_len(content_query,_content_without_temporal(row["value"]))
            if overlap>=4:
                direct=35+min(15,overlap)
    if direct:
        return direct+(10 if concept else 0)
    semantic=_semantic_match_score(
        raw, row,
        explicit=explicit,
        procedural=procedural,
        temporal_key=temporal_key,
        explicit_lookup=explicit_lookup,
    )
    if semantic:
        return semantic
    if concept and ((time_question and bool(re.search(_BRIEF_TERMS,compact) and re.search(_BRIEF_TERMS,hay)))
                    or (row["kind"] in ("preference","habit") and (time_question or availability or not procedural))):
        return 60+(10 if _time_overlap(raw,row["key"]+" "+row["value"]) else 0)
    if time_related and availability and not re.search(_BRIEF_TERMS,hay):
        if _availability_overlap(raw,row["key"]+" "+row["value"]):
            return 35
        if not (_time_terms(raw) or _WEEK_DAYS.search(raw) or _DAY_PARTS.search(raw)):
            return 25
    return 0


def search(db,*,scope,query,now,limit=8,offset=0,since=None,until=None,explicit_lookup=False):
    if not explicit_lookup and memory_lookup_suppressed(query):
        return []
    rows=db.execute("""SELECT * FROM memory WHERE scope=? AND since<=? AND (superseded IS NULL OR superseded>?)
        AND (expires IS NULL OR expires>?)""",(scope,now,now,now)).fetchall()
    rows=effective_rows(rows,now)
    ranked=[]
    for row in rows:
        if since is not None and row["since"] < int(since):
            continue
        if until is not None and row["since"] > int(until):
            continue
        score=_retrieval_score(query,row,explicit_lookup=explicit_lookup) if (query or "").strip() else 10
        if score:
            ranked.append((score,row["since"],row["id"],row))
    ranked.sort(reverse=True)
    if (query or "").strip() and ranked and ranked[0][0]>=50:
        ranked=[item for item in ranked if item[0]>=40]
    start=max(0,int(offset or 0))
    fields=("id","kind","key","value","source","since","valid_from","valid_to","record_role","assertion","source_message_id")
    return [{k:r[k] for k in fields} for *_,r in ranked[start:start+int(limit)]]


def core_memory_rows(db,*,scope,now,limit=24):
    """Active baseline rows and currently valid exceptions for the compact core packet."""
    rows=db.execute("""SELECT * FROM memory WHERE scope=? AND forgotten IS NULL AND superseded IS NULL
        AND since<=? AND (expires IS NULL OR expires>?)""",(scope,now,now)).fetchall()
    rows=effective_rows(rows,now)
    rows=sorted(rows,key=lambda r:(0 if (r["record_role"] or BASELINE)==EXCEPTION else 1,-(r["since"] or 0),-(r["id"] or 0)))
    fields=("id","kind","key","value","record_role","valid_from","valid_to","source","assertion","source_message_id")
    return [{k:r[k] for k in fields} for r in rows[:limit]]


def history_exclusions(db,*,scope,limit=100):
    """Expand forget selectors into filters for historical QQ turn recall."""
    try:
        events=db.execute("SELECT forget_version,selector,created FROM memory_forget WHERE scope=? ORDER BY id DESC LIMIT ?",
                          (scope,limit)).fetchall()
    except sqlite3.Error:
        return {"source_message_ids":[],"fragments":[]}
    source={}; fragments={}
    for event in events:
        try: selector=json.loads(event["selector"])
        except (TypeError,ValueError): continue
        before=int(event["created"])
        mids=[]
        if isinstance(selector.get("source_message_id"),str): mids.append(selector["source_message_id"])
        keys=[]; ids=[]
        if isinstance(selector.get("key"),str): keys.append(selector["key"])
        if isinstance(selector.get("record_ids"),list): ids.extend(x for x in selector["record_ids"] if type(x) is int)
        if keys or ids:
            marks=",".join("?" for _ in ids) or "NULL"
            key_marks=",".join("?" for _ in keys) or "NULL"
            rows=db.execute(f"""SELECT source_message_id FROM memory WHERE scope=?
                AND (key IN ({key_marks}) OR id IN ({marks}))""",(scope,*keys,*ids)).fetchall()
            mids.extend(row[0] for row in rows if row[0])
        for mid in mids:
            if 0<len(mid)<=256: source[mid]=min(source.get(mid,before),before)
        fragment=selector.get("fragment")
        if isinstance(fragment,str) and fragment:
            fragments[fragment[:200]]=min(fragments.get(fragment[:200],before),before)
    return {"source_message_ids":[{"message_id":k,"before":v} for k,v in sorted(source.items())],
            "fragments":[{"text":k,"before":v} for k,v in sorted(fragments.items())]}


def validate_extractor_writes(data,*,scope,message_id,session,now):
    """Validate the small JSON schema accepted from a pluggable semantic extractor."""
    if not isinstance(data,dict) or set(data)!={"writes"} or not isinstance(data["writes"],list) or len(data["writes"])>4:
        raise ValueError("extractor output must be exactly one object with a bounded writes list")
    allowed={"kind","key","value","role","valid_from","valid_to","assertion"}
    writes=[]
    for item in data["writes"]:
        if not isinstance(item,dict) or set(item)-allowed or not {"kind","key","value"}<=set(item):
            raise ValueError("extractor write has invalid fields")
        kind,key,value=item["kind"],item["key"],item["value"]
        if not all(isinstance(x,str) and x.strip() for x in (kind,key,value)) or len(kind)>48 or len(key)>120 or len(value)>1000:
            raise ValueError("extractor write has invalid memory text")
        role=item.get("role",BASELINE)
        assertion=item.get("assertion","assistant_inference")
        valid_from=item.get("valid_from"); valid_to=item.get("valid_to")
        if role not in (BASELINE,EXCEPTION) or assertion not in ASSERTIONS:
            raise ValueError("extractor write has invalid role or assertion")
        if valid_from is not None and type(valid_from) is not int: raise ValueError("valid_from must be unix seconds")
        if valid_to is not None and type(valid_to) is not int: raise ValueError("valid_to must be unix seconds")
        if role==EXCEPTION and valid_to is None: raise ValueError("exceptions require valid_to")
        operation_key=opkey(scope,message_id,kind,key,"extract",value,valid_from,valid_to,role)
        write=_write_item(scope,kind,key,value,"后台异步整理",now,message_id,session,
                          role=role,valid_from=valid_from,valid_to=valid_to)
        write["assertion"]=assertion
        write["operation_key"]=operation_key
        writes.append(write)
    return writes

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


def extract_one(db,*,scope,worker,now,extractor=None):
    claims=claim_event(db,scope=scope,worker=worker,now=now,limit=1)
    if not claims: return {"status":"idle"}
    row=claims[0]
    event={"scope":scope,"message_id":row["message_id"],"session":row["session"],
           "content":row["content"],"attachments":json.loads(row["attachments"] or "[]"),"received":row["received"]}
    writes=None
    if extractor is not None:
        try:
            raw=extractor.extract(dict(event)) if hasattr(extractor,"extract") else extractor(dict(event))
            writes=validate_extractor_writes(raw,scope=scope,message_id=row["message_id"],session=row["session"],now=now)
        except Exception:
            writes=None
    if writes is None:
        # The deterministic extractor is the offline/degraded fallback; an
        # unavailable or malformed semantic extractor never writes unvalidated data.
        writes=infer(row["content"],scope,row["message_id"],row["session"],now)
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
