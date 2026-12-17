"""Transactional workflow engine. All times are UTC epoch seconds; business time is IST."""
from contextlib import contextmanager, closing
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import hashlib
import json
import re
import secrets
import sqlite3
import time

IST = ZoneInfo("Asia/Kolkata")
STAGES = ("parent_form", "app_install", "in_app", "active")
TEMPLATES = {
    "parent_form": "Welcome to Alcovia, {name}! Complete the parent form: {form_link}",
    "parent_reminder": "A friendly reminder: finish {name}'s parent form: {form_link}",
    "cro_new": "{name} has entered onboarding.",
    "cro_reminder": "{name} is still waiting at {stage} (reminder {number}).",
    "app_install": "{name}'s app is ready. Download and open: {app_link}",
    "app_reminder": "Please download Alcovia and sign in for {name}: {app_link}",
    "escalation": "Action needed: {name} is stuck at {stage} after {number} reminders. Review contact details and reach out.",
    "in_app_stuck": "{name} started in-app onboarding but has not finished. Review the session and reach out.",
    "study_student": "Hi {name}, your study log is missing today. Take a moment to submit it.",
    "study_parent": "{name}'s study log is still missing. Please encourage them to log their day.",
    "study_cro": "{name} missed {number} consecutive daily study logs. Check in with the family.",
    "mentor_missed": "{name} missed a mentor session: {context}. Please arrange a follow-up.",
}
DEFAULT_CONFIG = {
    "interval_hours": 4, "quiet_start": 8, "quiet_end": 20, "max_reminders": 3,
    "retry_limit": 3, "study_hour": 17, "parent_delay_hours": 2,
    "inactivity_days": 3, "templates": TEMPLATES,
}
DEFAULT_TREE = [
    {"id":"exam", "text":"Are you preparing for a competitive exam?", "options":["Yes","No"],"when":{}},
    {"id":"exam_type", "text":"Which exam are you preparing for?", "options":["JEE","NEET","Other"],"when":{"exam":"Yes"}},
    {"id":"goal", "text":"What would you most like to work on?", "options":["Study habits","Health","Building a business"],"when":{}},
    {"id":"business", "text":"Do you already have a business idea?", "options":["Yes","Not yet"],"when":{"goal":"Building a business"}},
    {"id":"study", "text":"How often would you like to plan your studies?", "options":["Daily","Weekly"],"when":{"goal":"Study habits"}},
    {"id":"health", "text":"What health habit would you like to build?", "options":["Sleep routine","Movement","Mindfulness"],"when":{"goal":"Health"}},
]
SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS question_versions(id INTEGER PRIMARY KEY, tree TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS students(
 id TEXT PRIMARY KEY, ref TEXT UNIQUE NOT NULL, name TEXT NOT NULL, parent_phone TEXT NOT NULL,
 parent_email TEXT NOT NULL, student_phone TEXT, cro_email TEXT NOT NULL, cro_phone TEXT,
 source TEXT NOT NULL, created REAL NOT NULL, form_hash TEXT UNIQUE NOT NULL, form_expires REAL NOT NULL,
 app_hash TEXT UNIQUE NOT NULL, form_at REAL, install_at REAL, login_at REAL, active_at REAL,
 paused INTEGER NOT NULL DEFAULT 0, tree_version INTEGER REFERENCES question_versions(id),
 answers TEXT NOT NULL DEFAULT '{}', missed_days INTEGER NOT NULL DEFAULT 0,
 last_log_day TEXT, last_checked_day TEXT
);
CREATE TABLE IF NOT EXISTS events(source TEXT NOT NULL, event_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
 student_id TEXT NOT NULL REFERENCES students(id), created REAL NOT NULL, PRIMARY KEY(source,event_id));
CREATE TABLE IF NOT EXISTS jobs(
 id INTEGER PRIMARY KEY, key TEXT UNIQUE NOT NULL, student_id TEXT NOT NULL REFERENCES students(id),
 kind TEXT NOT NULL, stage TEXT NOT NULL, number INTEGER NOT NULL DEFAULT 0,
 raw_due REAL NOT NULL, due REAL NOT NULL, state TEXT NOT NULL DEFAULT 'pending', context TEXT
);
CREATE TABLE IF NOT EXISTS messages(
 id INTEGER PRIMARY KEY, logical_key TEXT NOT NULL, student_id TEXT NOT NULL REFERENCES students(id),
 stage TEXT NOT NULL, template TEXT NOT NULL, recipient TEXT NOT NULL, channel TEXT NOT NULL,
 address TEXT NOT NULL, body TEXT NOT NULL, raw_due REAL NOT NULL, due REAL NOT NULL,
 status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
 last_error TEXT, created REAL NOT NULL, sent_at REAL, override INTEGER NOT NULL DEFAULT 0,
 UNIQUE(logical_key,channel)
);
CREATE TABLE IF NOT EXISTS attempts(
 id INTEGER PRIMARY KEY, message_id INTEGER NOT NULL REFERENCES messages(id), attempt INTEGER NOT NULL,
 at REAL NOT NULL, result TEXT NOT NULL, detail TEXT NOT NULL, UNIQUE(message_id,attempt)
);
CREATE TABLE IF NOT EXISTS receipts(message_id INTEGER PRIMARY KEY REFERENCES messages(id), at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS attention(
 id INTEGER PRIMARY KEY, student_id TEXT NOT NULL REFERENCES students(id), key TEXT UNIQUE NOT NULL,
 kind TEXT NOT NULL, detail TEXT NOT NULL, created REAL NOT NULL, resolved REAL
);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, student_id TEXT, event TEXT NOT NULL, at REAL NOT NULL, detail TEXT);
CREATE TABLE IF NOT EXISTS secrets(student_id TEXT PRIMARY KEY REFERENCES students(id), form_token TEXT NOT NULL, app_token TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS study_logs(student_id TEXT NOT NULL REFERENCES students(id), day TEXT NOT NULL,
 created REAL NOT NULL, PRIMARY KEY(student_id,day));
CREATE INDEX IF NOT EXISTS job_due ON jobs(state,due);
CREATE INDEX IF NOT EXISTS message_due ON messages(status,due);
CREATE INDEX IF NOT EXISTS message_student ON messages(student_id,created);
CREATE INDEX IF NOT EXISTS attention_open ON attention(resolved,created);
"""

class Problem(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status

def dump(v): return json.dumps(v, separators=(",",":"), sort_keys=True)
def token_hash(token): return hashlib.sha256(token.encode()).hexdigest()
def local(ts): return datetime.fromtimestamp(ts, IST)
def stamp(dt): return dt.timestamp()
def iso(ts): return local(ts).isoformat(timespec="minutes") if ts is not None else None
def stage(s):
    return "active" if s["active_at"] is not None else "in_app" if s["login_at"] is not None else "app_install" if s["form_at"] is not None else "parent_form"
def stage_since(s): return s["active_at"] or s["login_at"] or s["form_at"] or s["created"]
def quiet_due(ts,c):
    """Allowed window [start, end), same-day or overnight; next opening is never skipped."""
    d=local(ts); start=c["quiet_start"]; end=c["quiet_end"]; h=d.hour
    if start < end:
        if start <= h < end: return ts
        day=d if h<start else d+timedelta(days=1)
    else:
        if h>=start or h<end: return ts
        day=d
    return stamp(day.replace(hour=start,minute=0,second=0,microsecond=0))

def day_at(ts,hour,following=False):
    d=local(ts).replace(hour=hour,minute=0,second=0,microsecond=0)
    if following and d.timestamp()<=ts: d+=timedelta(days=1)
    return d.timestamp()

def validate_tree(tree):
    if not isinstance(tree,list) or not 1<=len(tree)<=50: raise Problem("Tree needs 1–50 questions.")
    known={}; implications={}
    for q in tree:
        if not isinstance(q,dict) or set(q)!={"id","text","options","when"}: raise Problem("Each question needs id, text, options, when.")
        ident=q["id"]; opts=q["options"]; rules=q["when"]
        if not isinstance(ident,str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}",ident) or ident in known: raise Problem("Question IDs must be unique and URL-safe.")
        if not isinstance(q["text"],str) or not q["text"].strip() or len(q["text"])>300: raise Problem("Question text required (max 300 characters).")
        if not isinstance(opts,list) or not 2<=len(opts)<=15 or any(not isinstance(o,str) or not o.strip() or len(o)>100 for o in opts) or len(set(opts))!=len(opts): raise Problem("Each question needs 2–15 distinct options.")
        if not isinstance(rules,dict) or any(k not in known or v not in known[k] for k,v in rules.items()): raise Problem("Conditions must reference earlier questions and valid answers.")
        implied={}
        for k,v in rules.items():
            for ancestor,answer in {**implications[k],k:v}.items():
                if ancestor in implied and implied[ancestor]!=answer:
                    raise Problem(f"Question {ident} has contradictory inherited conditions.")
                implied[ancestor]=answer
        known[ident]=opts; implications[ident]=implied
    if tree[0]["when"]: raise Problem("First question must always be visible.")
    return tree

def next_question(tree,answers):
    for q in tree:
        if q["id"] not in answers and all(answers.get(k)==v for k,v in q["when"].items()):
            return q
    return None

def validate_config(c):
    mapping={"interval_hours":(1,168),"quiet_start":(0,23),"quiet_end":(0,23),"max_reminders":(1,20),"retry_limit":(1,5),"study_hour":(0,23),"parent_delay_hours":(1,24),"inactivity_days":(1,14)}
    if set(c)!=set(DEFAULT_CONFIG): raise Problem("Missing or unknown configuration fields.")
    for k,(lo,hi) in mapping.items():
        if type(c[k]) is not int or not lo<=c[k]<=hi: raise Problem(f"{k} must be {lo}–{hi}.")
    if c["quiet_start"]==c["quiet_end"]: raise Problem("Quiet-hours open and close must differ.")
    if not isinstance(c["templates"],dict) or set(c["templates"])!=set(TEMPLATES): raise Problem("Template keys cannot change.")
    allowed={"name","form_link","app_link","stage","number","context"}
    import string
    for key,txt in c["templates"].items():
        if not isinstance(txt,str) or not txt.strip() or len(txt)>1500: raise Problem(f"Invalid template {key}.")
        try:
            for _,field,fmt,conv in string.Formatter().parse(txt):
                if field is not None and (field not in allowed or fmt or conv): raise ValueError()
        except ValueError: raise Problem(f"Invalid placeholder in {key}.")
        required="form_link" if key in ("parent_form","parent_reminder") else "app_link" if key in ("app_install","app_reminder") else None
        if required and "{"+required+"}" not in txt: raise Problem(f"{key} must include {{{required}}}.")
    return c

class Engine:
    def __init__(self,path,demo=True):
        self.path=path; self.demo=demo
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            db.execute("INSERT OR IGNORE INTO settings VALUES('config',?)",(dump(DEFAULT_CONFIG),))
            db.execute("INSERT OR IGNORE INTO settings VALUES('clock',?)",(str(stamp(datetime(2026,12,15,18,tzinfo=IST))),))
            db.execute("INSERT OR IGNORE INTO settings VALUES('mode',?)",("demo" if demo else "real",))
            if db.execute("SELECT value FROM settings WHERE key='mode'").fetchone()[0]!=("demo" if demo else "real"):
                raise RuntimeError("Use a separate DB for demo and real-clock modes.")
            db.execute("INSERT OR IGNORE INTO question_versions VALUES(1,?,?)",(dump(DEFAULT_TREE),self.now(db)))

    def connect(self):
        db=sqlite3.connect(self.path,timeout=15,isolation_level=None)
        db.row_factory=sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=15000")
        return db

    @contextmanager
    def tx(self):
        db=self.connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback(); raise
        finally: db.close()

    def now(self,db):
        return float(db.execute("SELECT value FROM settings WHERE key='clock'").fetchone()[0]) if self.demo else time.time()
    def config(self,db): return json.loads(db.execute("SELECT value FROM settings WHERE key='config'").fetchone()[0])
    def student(self,db,sid):
        s=db.execute("SELECT * FROM students WHERE id=?",(sid,)).fetchone()
        if not s: raise Problem("Student not found.",404)
        return s
    def audit(self,db,sid,event,detail=""):
        db.execute("INSERT INTO audit(student_id,event,at,detail) VALUES(?,?,?,?)",(sid,event,self.now(db),detail))
    def issue(self,db,sid,key,kind,detail):
        db.execute("INSERT OR IGNORE INTO attention(student_id,key,kind,detail,created) VALUES(?,?,?,?,?)",(sid,key,kind,detail,self.now(db)))
    def resolve(self,db,sid,kind):
        db.execute("UPDATE attention SET resolved=? WHERE student_id=? AND kind=? AND resolved IS NULL",(self.now(db),sid,kind))
    def secrets(self,db,sid): return db.execute("SELECT * FROM secrets WHERE student_id=?",(sid,)).fetchone()
    def job(self,db,sid,key,kind,st,num,raw,context=None):
        db.execute("INSERT OR IGNORE INTO jobs(key,student_id,kind,stage,number,raw_due,due,context) VALUES(?,?,?,?,?,?,?,?)",
            (key,sid,kind,st,num,raw,quiet_due(raw,self.config(db)),context))
    def addresses(self,s,recipient):
        if recipient=="parent": return {"sms":s["parent_phone"],"email":s["parent_email"]}
        if recipient=="student": return {"sms":s["student_phone"],"email":None}
        return {"email":s["cro_email"],"sms":s["cro_phone"]}
    def queue(self,db,s,step,template,rec,channel,*,number=0,context="",override=False,body=None):
        sid=s["id"]; raw=self.now(db); c=self.config(db); tokens=self.secrets(db,sid)
        address=self.addresses(s,rec).get(channel)
        if not address:
            self.issue(db,sid,f"{step}:{rec}:{channel}:missing","invalid_contact",f"{rec} has no {channel} destination.")
            return
        if body is None:
            body=c["templates"][template].format(name=s["name"],form_link="/parent/"+tokens["form_token"],app_link="/app/"+tokens["app_token"],stage=stage(s).replace("_"," "),number=number,context=context)
        db.execute("""INSERT OR IGNORE INTO messages(logical_key,student_id,stage,template,recipient,channel,address,body,raw_due,due,created,override)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",(f"{sid}:{step}:{rec}",sid,stage(s),template,rec,channel,address,body,raw,quiet_due(raw,c),raw,int(override)))

    def start(self,source,event_id,data):
        if source not in ("payment","trial"): raise Problem("Unknown trigger.")
        required=("student_ref","name","parent_phone","parent_email")
        if not isinstance(event_id,str) or not event_id or len(event_id)>100: raise Problem("Event ID required.")
        d={k:str(data.get(k) or "").strip() for k in (*required,"student_phone","cro_email","cro_phone")}
        if any(not d[k] or len(d[k])>200 for k in required): raise Problem("Student reference, name, parent phone and email are required.")
        d["cro_email"]=d["cro_email"] or "cro@demo.example"; d["cro_phone"]=d["cro_phone"] or "+919999000001"
        fingerprint=token_hash(dump(d))
        with self.tx() as db:
            e=db.execute("SELECT * FROM events WHERE source=? AND event_id=?",(source,event_id)).fetchone()
            if e:
                if e["fingerprint"]!=fingerprint: raise Problem("Event ID reused with different payload.",409)
                return {"id":e["student_id"],"duplicate":True}
            old=db.execute("SELECT * FROM students WHERE ref=?",(d["student_ref"],)).fetchone()
            t=self.now(db)
            if old:
                db.execute("INSERT INTO events VALUES(?,?,?,?,?)",(source,event_id,fingerprint,old["id"],t))
                self.audit(db,old["id"],"duplicate enrollment ignored",source)
                return {"id":old["id"],"duplicate":True}
            sid=secrets.token_hex(8); form=secrets.token_urlsafe(32); app=secrets.token_urlsafe(32)
            db.execute("""INSERT INTO students(id,ref,name,parent_phone,parent_email,student_phone,cro_email,cro_phone,source,created,form_hash,form_expires,app_hash)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",(sid,d["student_ref"],d["name"],d["parent_phone"],d["parent_email"],d["student_phone"] or None,d["cro_email"],d["cro_phone"],source,t,token_hash(form),t+7*86400,token_hash(app)))
            db.execute("INSERT INTO secrets VALUES(?,?,?)",(sid,form,app))
            db.execute("INSERT INTO events VALUES(?,?,?,?,?)",(source,event_id,fingerprint,sid,t))
            s=self.student(db,sid); self.audit(db,sid,"enrolled",source)
            self.step(db,s,"welcome",False); self.reminder(db,s,1,quiet_due(t,self.config(db)))
            return {"id":sid,"duplicate":False}

    def step(self,db,s,key,override,number=0):
        st=stage(s)
        def q(template,rec,channel): self.queue(db,s,key,template,rec,channel,number=number,override=override)
        if st=="parent_form":
            if s["form_expires"]<=self.now(db):
                self.issue(db,s["id"],f"{s['id']}:expired:{s['form_expires']}","expired_link","Parent link expired; regenerate via manual resend.")
                return
            q("parent_form","parent","sms"); q("parent_form","parent","email"); q("cro_new","cro","email")
        elif st=="app_install":
            q("app_install","parent","sms")
            if s["student_phone"]: q("app_install","student","sms")
        else: raise Problem("No delivery step to resend at this stage.")
    def reminder(self,db,s,n,anchor):
        st=stage(s); self.job(db,s["id"],f"{s['id']}:{st}:reminder:{n}","reminder",st,n,anchor+self.config(db)["interval_hours"]*3600)
    def cancel_stage(self,db,sid,st):
        db.execute("UPDATE jobs SET state='cancelled' WHERE student_id=? AND stage=? AND state='pending'",(sid,st))
        db.execute("UPDATE messages SET status='cancelled' WHERE student_id=? AND stage=? AND status IN ('queued','retry')",(sid,st))
        self.resolve(db,sid,"stuck"); self.resolve(db,sid,"expired_link"); self.resolve(db,sid,"send_retry")

    def from_token(self,db,token,which):
        if not isinstance(token,str) or len(token)>100: raise Problem("Invalid link.",404)
        field="form_hash" if which=="form" else "app_hash"
        s=db.execute(f"SELECT * FROM students WHERE {field}=?",(token_hash(token),)).fetchone()
        if not s: raise Problem("Invalid link.",404)
        if which=="form" and s["form_expires"]<=self.now(db): raise Problem("Link expired. Ask your Alcovia coordinator for a new one.",410)
        return s
    def parent_view(self,token):
        with self.tx() as db:
            s=self.from_token(db,token,"form")
            return {"name":s["name"],"completed":s["form_at"] is not None,"expires":iso(s["form_expires"])}
    def submit_form(self,token,phone):
        if not isinstance(phone,str) or len(phone)>40: raise Problem("Invalid student phone.")
        with self.tx() as db:
            s=self.from_token(db,token,"form"); sid=s["id"]
            if s["form_at"] is not None: return {"completed":True,"duplicate":True}
            self.cancel_stage(db,sid,"parent_form")
            t=self.now(db)
            db.execute("UPDATE students SET form_at=?,student_phone=COALESCE(NULLIF(?,''),student_phone) WHERE id=?",(t,phone.strip(),sid))
            s=self.student(db,sid); self.audit(db,sid,"parent form submitted")
            self.step(db,s,"app-link",False); self.reminder(db,s,1,quiet_due(t,self.config(db)))
            return {"completed":True,"duplicate":False}
    def app_view(self,token):
        with self.tx() as db:
            s=self.from_token(db,token,"app")
            if not s["form_at"]: raise Problem("Parent form is not complete.",409)
            return self.app_state(db,s)
    def app_state(self,db,s):
        q=None
        if stage(s)=="in_app":
            tree=json.loads(db.execute("SELECT tree FROM question_versions WHERE id=?",(s["tree_version"],)).fetchone()[0])
            q=next_question(tree,json.loads(s["answers"]))
        return {"name":s["name"],"installed":s["install_at"] is not None,"logged_in":s["login_at"] is not None,"stage":stage(s),"question":q,"log_day":s["last_log_day"],"today":local(self.now(db)).date().isoformat()}
    def app_event(self,token,event):
        if event not in ("install","login","study_log"): raise Problem("Unknown app event.")
        with self.tx() as db:
            s=self.from_token(db,token,"app"); sid=s["id"]; t=self.now(db)
            if not s["form_at"]: raise Problem("Parent form is not complete.",409)
            if event in ("install","login") and s["install_at"] is None:
                db.execute("UPDATE students SET install_at=? WHERE id=?",(t,sid)); self.audit(db,sid,"first app open")
            if event=="login" and s["login_at"] is None:
                self.cancel_stage(db,sid,"app_install")
                v=db.execute("SELECT MAX(id) FROM question_versions").fetchone()[0]
                db.execute("UPDATE students SET login_at=?,tree_version=? WHERE id=?",(t,v,sid)); self.audit(db,sid,"first login",f"tree v{v}")
                c=self.config(db)
                self.job(db,sid,f"{sid}:in-app-stuck","in_app_stuck","in_app",0,t+c["interval_hours"]*c["max_reminders"]*3600)
            if event=="study_log":
                if stage(s)!="active": raise Problem("Complete onboarding first.",409)
                day=local(t).date().isoformat()
                db.execute("INSERT OR IGNORE INTO study_logs VALUES(?,?,?)",(sid,day,t))
                db.execute("UPDATE students SET last_log_day=?,missed_days=0 WHERE id=?",(day,sid))
                db.execute("UPDATE jobs SET state='cancelled' WHERE student_id=? AND kind='study_parent' AND context=? AND state='pending'",(sid,day))
                db.execute("UPDATE messages SET status='cancelled' WHERE student_id=? AND template IN ('study_student','study_parent') AND status IN ('queued','retry') AND logical_key LIKE ?",(sid,f"%study:{day}:%"))
                self.resolve(db,sid,"inactivity"); self.audit(db,sid,"study log submitted",day)
            return self.app_state(db,self.student(db,sid))
    def answer(self,token,qid,value):
        if not isinstance(qid,str) or not isinstance(value,str): raise Problem("Question ID and answer must be strings.")
        with self.tx() as db:
            s=self.from_token(db,token,"app"); sid=s["id"]
            answers=json.loads(s["answers"])
            if qid in answers:
                if answers[qid]!=value: raise Problem("Answer already recorded; reload to continue.",409)
                return self.app_state(db,s)
            if stage(s)!="in_app": raise Problem("Not accepting questions.",409)
            tree=json.loads(db.execute("SELECT tree FROM question_versions WHERE id=?",(s["tree_version"],)).fetchone()[0])
            q=next_question(tree,answers)
            if not q or q["id"]!=qid or value not in q["options"]: raise Problem("Answer does not match the current eligible question.",409)
            answers[qid]=value; db.execute("UPDATE students SET answers=? WHERE id=?",(dump(answers),sid))
            if next_question(tree,answers) is None:
                t=self.now(db); self.cancel_stage(db,sid,"in_app"); db.execute("UPDATE students SET active_at=? WHERE id=?",(t,sid)); self.audit(db,sid,"onboarding complete")
                raw=day_at(t,self.config(db)["study_hour"],True)
                self.job(db,sid,f"{sid}:study:{local(raw).date()}","study_daily","active",0,raw,local(raw).date().isoformat())
            return self.app_state(db,self.student(db,sid))

    def process_job(self,db,j):
        s=self.student(db,j["student_id"]); sid=s["id"]; t=self.now(db); c=self.config(db)
        if stage(s)!=j["stage"]:
            db.execute("UPDATE jobs SET state='cancelled' WHERE id=?",(j["id"],)); return
        if j["kind"]=="reminder":
            n=j["number"]
            if n>c["max_reminders"]:
                self.escalate(db,s,n-1)
            elif stage(s)=="parent_form" and s["form_expires"]<=t:
                self.issue(db,sid,f"{sid}:expired:{s['form_expires']}","expired_link","Parent link expired; regenerate via manual resend.")
                self.escalate(db,s,n-1)
            else:
                if n==1:
                    # Pause or downtime can defer the initial delivery beyond its original
                    # slot. Do not send a reminder at the same moment as first contact.
                    template="parent_form" if stage(s)=="parent_form" else "app_install"
                    first=db.execute("""SELECT MIN(a.at) FROM attempts a JOIN messages m ON m.id=a.message_id
                        WHERE m.student_id=? AND m.stage=? AND m.template=? AND m.recipient='parent' AND m.override=0""",(sid,stage(s),template)).fetchone()[0]
                    earliest=(first if first is not None else t)+c["interval_hours"]*3600
                    if earliest>t:
                        db.execute("UPDATE jobs SET raw_due=?,due=? WHERE id=?",(earliest,quiet_due(earliest,c),j["id"]))
                        return
                step=f"{stage(s)}:reminder:{n}"
                template="parent_reminder" if stage(s)=="parent_form" else "app_reminder"
                self.queue(db,s,step,template,"parent","sms",number=n)
                self.queue(db,s,step,"cro_reminder","cro","email",number=n)
                if stage(s)=="app_install" and s["student_phone"]: self.queue(db,s,step,template,"student","sms",number=n)
                if n>=c["max_reminders"]: self.escalate(db,s,n)
                else: self.reminder(db,s,n+1,t)
        elif j["kind"]=="in_app_stuck":
            self.issue(db,sid,f"{sid}:in-app-stuck","stuck","In-app questions not completed; CRO follow-up needed.")
            self.queue(db,s,"in-app-stuck","in_app_stuck","cro","email")
        elif j["kind"]=="study_daily":
            # Check the latest elapsed scheduled day, not the new calendar day
            # if a late-night check was deferred until the next morning.
            now_local=local(t)
            latest=(now_local.date() if now_local.hour>=c["study_hour"] else (now_local-timedelta(days=1)).date()).isoformat()
            day=max(j["context"],latest)
            logged=db.execute("SELECT 1 FROM study_logs WHERE student_id=? AND day=?",(sid,day)).fetchone()
            if not logged and s["last_checked_day"]!=day:
                n=s["missed_days"]+1
                db.execute("UPDATE students SET missed_days=?,last_checked_day=? WHERE id=?",(n,day,sid))
                self.queue(db,s,f"study:{day}","study_student","student","sms")
                self.job(db,sid,f"{sid}:study-parent:{day}","study_parent","active",0,t+c["parent_delay_hours"]*3600,day)
                if n>=c["inactivity_days"]:
                    existing=db.execute("SELECT id FROM attention WHERE student_id=? AND kind='inactivity' AND resolved IS NULL",(sid,)).fetchone()
                    if existing:
                        db.execute("UPDATE attention SET detail=? WHERE id=?",(f"{n} missed daily study logs.",existing[0]))
                    else:
                        self.issue(db,sid,f"{sid}:inactivity:{day}","inactivity",f"{n} missed daily study logs.")
                        self.queue(db,s,f"study-cro:{day}","study_cro","cro","email",number=n)
            elif logged:
                db.execute("UPDATE students SET missed_days=0,last_checked_day=? WHERE id=?",(day,sid))
            raw=day_at(t,c["study_hour"],True)
            self.job(db,sid,f"{sid}:study:{local(raw).date()}","study_daily","active",0,raw,local(raw).date().isoformat())
        elif j["kind"]=="study_parent":
            if not db.execute("SELECT 1 FROM study_logs WHERE student_id=? AND day=?",(sid,j["context"])).fetchone():
                self.queue(db,s,f"study:{j['context']}","study_parent","parent","sms")
        db.execute("UPDATE jobs SET state='done' WHERE id=?",(j["id"],))

    def escalate(self,db,s,n):
        st=stage(s); sid=s["id"]
        self.issue(db,sid,f"{sid}:escalation:{st}","stuck",f"{st.replace('_',' ')} after {n} reminders; automatic follow-ups stopped.")
        self.queue(db,s,f"{st}:escalation","escalation","cro","email",number=n)

    def process_message(self,db,m):
        sid=m["student_id"]; s=self.student(db,sid); t=self.now(db); c=self.config(db)
        if stage(s)!=m["stage"] or (m["template"] in ("parent_form","parent_reminder") and s["form_expires"]<=t):
            db.execute("UPDATE messages SET status='cancelled' WHERE id=?",(m["id"],))
            if stage(s)=="parent_form" and s["form_expires"]<=t:
                self.issue(db,sid,f"{sid}:expired:{s['form_expires']}","expired_link","Parent link expired; regenerate via manual resend.")
            return
        # Re-check at dispatch in case wall time crossed the boundary during a worker batch.
        opening=quiet_due(t,c)
        if opening>t:
            db.execute("UPDATE messages SET due=? WHERE id=?",(opening,m["id"])); return
        # Mock provider: deterministic failure fixtures, durable idempotency key = message ID.
        n=m["attempts"]+1; address=m["address"]; error=None; permanent=False
        if m["channel"]=="email" and (not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+",address) or "bounce" in address.lower()):
            error="Email bounced / invalid"; permanent=True
        elif m["channel"]=="sms" and not re.fullmatch(r"\+[1-9]\d{7,14}",address):
            error="Invalid phone (use E.164)"; permanent=True
        elif "transient" in address.lower() and n==1: error="Mock provider timeout"
        elif "fail" in address.lower() or address.endswith("0000"): error="Mock provider unavailable"
        if db.execute("SELECT 1 FROM receipts WHERE message_id=?",(m["id"],)).fetchone(): error=None
        if not error:
            db.execute("INSERT OR IGNORE INTO receipts VALUES(?,?)",(m["id"],t))
            db.execute("UPDATE messages SET status='delivered',attempts=?,sent_at=?,last_error=NULL WHERE id=?",(n,t,m["id"]))
            result="delivered"; detail="Mock provider accepted and delivered"
        elif not permanent and n<c["retry_limit"]:
            raw=t+min(5*3**(n-1),60)*60
            db.execute("UPDATE messages SET status='retry',attempts=?,last_error=?,raw_due=?,due=? WHERE id=?",(n,error,raw,quiet_due(raw,c),m["id"]))
            result="retry"; detail=error
            self.issue(db,sid,f"message:{m['id']}:retry","send_retry",f"{m['recipient']} {m['channel']}: {error}")
        else:
            db.execute("UPDATE messages SET status='failed',attempts=?,last_error=? WHERE id=?",(n,error,m["id"]))
            result="failed"; detail=error
            self.issue(db,sid,f"message:{m['id']}:failed","invalid_contact" if permanent else "failed_send",f"{m['recipient']} {m['channel']}: {error}")
            alt="email" if m["channel"]=="sms" else "sms"
            dest=self.addresses(s,m["recipient"]).get(alt)
            if dest:
                db.execute("""INSERT OR IGNORE INTO messages(logical_key,student_id,stage,template,recipient,channel,address,body,raw_due,due,created,override)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",(m["logical_key"],sid,m["stage"],m["template"],m["recipient"],alt,dest,m["body"],t,quiet_due(t,c),t,m["override"]))
        db.execute("INSERT INTO attempts(message_id,attempt,at,result,detail) VALUES(?,?,?,?,?)",(m["id"],n,t,result,detail))
        if result in ("delivered","failed"):
            db.execute("UPDATE attention SET resolved=? WHERE key=? AND resolved IS NULL",(t,f"message:{m['id']}:retry"))

    def drain(self,db,limit=2000):
        """Run due work in a single serialized transaction; never contact provider during quiet hours."""
        t=self.now(db); c=self.config(db)
        if quiet_due(t,c)>t:
            opening=quiet_due(t,c)
            db.execute("UPDATE jobs SET due=? WHERE state='pending' AND due<=?",(opening,t))
            db.execute("UPDATE messages SET due=? WHERE status IN ('queued','retry') AND due<=?",(opening,t))
            return 0
        count=0
        while count<limit:
            j=db.execute("""SELECT j.* FROM jobs j JOIN students s ON s.id=j.student_id
                WHERE j.state='pending' AND j.due<=? AND s.paused=0 ORDER BY j.due,j.id LIMIT 1""",(t,)).fetchone()
            m=db.execute("""SELECT m.* FROM messages m JOIN students s ON s.id=m.student_id
                WHERE m.status IN ('queued','retry') AND m.due<=? AND (s.paused=0 OR m.override=1) ORDER BY m.due,m.id LIMIT 1""",(t,)).fetchone()
            if not j and not m: break
            if j and (not m or j["due"]<=m["due"]): self.process_job(db,j)
            else: self.process_message(db,m)
            count+=1
        return count
    def tick(self):
        with self.tx() as db: return self.drain(db)
    def advance(self,hours):
        if not self.demo: raise Problem("Fast-forward is demo-only.",403)
        if type(hours) not in (int,float) or not 0<hours<=168: raise Problem("Advance must be 0–168 hours.")
        with self.tx() as db:
            target=self.now(db)+hours*3600; total=self.drain(db); iterations=0
            while self.now(db)<target:
                next_due=db.execute("""SELECT MIN(due) FROM (
                   SELECT j.due FROM jobs j JOIN students s ON s.id=j.student_id WHERE j.state='pending' AND s.paused=0
                   UNION ALL SELECT m.due FROM messages m JOIN students s ON s.id=m.student_id WHERE m.status IN ('queued','retry') AND (s.paused=0 OR m.override=1))""").fetchone()[0]
                now=self.now(db)
                nxt=min(target,max(now+0.001,next_due)) if next_due is not None else target
                db.execute("UPDATE settings SET value=? WHERE key='clock'",(str(nxt),))
                total+=self.drain(db); iterations+=1
                if iterations>5000: raise Problem("Too many scheduled actions; advance a shorter interval.",409)
            return {"now":iso(self.now(db)),"processed":total}

    def pause(self,sid,paused):
        with self.tx() as db:
            self.student(db,sid); db.execute("UPDATE students SET paused=? WHERE id=?",(int(paused),sid))
            self.audit(db,sid,"paused" if paused else "resumed"); self.drain(db)
    def resend(self,sid,request_id):
        if not isinstance(request_id,str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,100}",request_id): raise Problem("Request ID required.")
        with self.tx() as db:
            s=self.student(db,sid); key=f"manual:{sid}:{request_id}"
            if db.execute("SELECT 1 FROM events WHERE source='manual' AND event_id=?",(key,)).fetchone(): return
            if stage(s)=="parent_form" and s["form_expires"]<=self.now(db):
                form=secrets.token_urlsafe(32)
                db.execute("UPDATE students SET form_hash=?,form_expires=? WHERE id=?",(token_hash(form),self.now(db)+7*86400,sid))
                db.execute("UPDATE secrets SET form_token=? WHERE student_id=?",(form,sid))
                db.execute("UPDATE messages SET status='cancelled' WHERE student_id=? AND stage='parent_form' AND status IN ('queued','retry')",(sid,))
                self.resolve(db,sid,"expired_link"); s=self.student(db,sid)
            db.execute("INSERT INTO events VALUES('manual',?,?,?,?)",(key,token_hash(sid),sid,self.now(db)))
            self.step(db,s,key,True); self.audit(db,sid,"manual resend"); self.drain(db)
    def update_config(self,c):
        validate_config(c)
        with self.tx() as db:
            old=self.config(db); db.execute("UPDATE settings SET value=? WHERE key='config'",(dump(c),)); t=self.now(db)
            for j in db.execute("SELECT * FROM jobs WHERE state='pending'").fetchall():
                raw=j["raw_due"]
                if j["kind"]=="reminder":
                    raw=raw-old["interval_hours"]*3600+c["interval_hours"]*3600
                    if j["number"]==1:
                        student=self.student(db,j["student_id"])
                        template="parent_form" if j["stage"]=="parent_form" else "app_install"
                        first=db.execute("""SELECT MIN(a.at) FROM attempts a JOIN messages m ON m.id=a.message_id
                            WHERE m.student_id=? AND m.stage=? AND m.template=? AND m.recipient='parent' AND m.override=0""",(student["id"],j["stage"],template)).fetchone()[0]
                        anchor=first if first is not None else quiet_due(max(stage_since(student),t),c)
                        raw=anchor+c["interval_hours"]*3600
                elif j["kind"]=="in_app_stuck":
                    raw=raw-old["interval_hours"]*old["max_reminders"]*3600+c["interval_hours"]*c["max_reminders"]*3600
                elif j["kind"]=="study_daily": raw=day_at(raw,c["study_hour"])
                elif j["kind"]=="study_parent": raw=raw-old["parent_delay_hours"]*3600+c["parent_delay_hours"]*3600
                db.execute("UPDATE jobs SET raw_due=?,due=? WHERE id=?",(raw,quiet_due(max(raw,t),c),j["id"]))
            for m in db.execute("SELECT * FROM messages WHERE status IN ('queued','retry')").fetchall():
                db.execute("UPDATE messages SET due=? WHERE id=?",(quiet_due(max(m["raw_due"],t),c),m["id"]))
            self.audit(db,None,"configuration updated")
            self.drain(db)
    def publish_tree(self,tree):
        validate_tree(tree)
        with self.tx() as db:
            cursor=db.execute("INSERT INTO question_versions(tree,created) VALUES(?,?)",(dump(tree),self.now(db)))
            self.audit(db,None,"question tree published",f"v{cursor.lastrowid}")
            return cursor.lastrowid
    def mentor_missed(self,sid,event_id,context):
        if not isinstance(event_id,str) or not 1<=len(event_id)<=100 or not isinstance(context,str) or not 1<=len(context)<=300:
            raise Problem("Event ID (1–100 characters) and session context (1–300 characters) required.")
        with self.tx() as db:
            s=self.student(db,sid)
            if stage(s)!="active": raise Problem("Student must be active.",409)
            key=f"{sid}:{event_id}"
            fp=token_hash(str(context))
            existing=db.execute("SELECT fingerprint FROM events WHERE source='mentor' AND event_id=?",(key,)).fetchone()
            if existing:
                if existing[0]!=fp: raise Problem("Event ID reused.",409)
                return
            db.execute("INSERT INTO events VALUES('mentor',?,?,?,?)",(key,fp,sid,self.now(db)))
            for rec,ch in (("student","sms"),("parent","sms"),("cro","email")):
                self.queue(db,s,"mentor:"+str(event_id),"mentor_missed",rec,ch,context=context)
            self.audit(db,sid,"mentor session missed",context); self.drain(db)
    def snapshot(self):
        with self.tx() as db:
            now=self.now(db); c=self.config(db); students=[]
            for s in db.execute("SELECT * FROM students ORDER BY created DESC,id").fetchall():
                sid=s["id"]; nxt=db.execute("SELECT * FROM jobs WHERE student_id=? AND state='pending' ORDER BY due LIMIT 1",(sid,)).fetchone()
                students.append({**{k:s[k] for k in ("id","ref","name","source","parent_email","parent_phone","student_phone","cro_email","paused","missed_days","tree_version")},
                    "stage":stage(s),"since":iso(stage_since(s)),"age_hours":round((now-stage_since(s))/3600,1),
                    "created":iso(s["created"]),"form_at":iso(s["form_at"]),"install_at":iso(s["install_at"]),"login_at":iso(s["login_at"]),"active_at":iso(s["active_at"]),
                    "next":iso(nxt["due"]) if nxt else None,"raw_due":iso(nxt["raw_due"]) if nxt else None,"next_kind":nxt["kind"] if nxt else None,
                    "answers":json.loads(s["answers"])})
            messages=[{**dict(m),"created":iso(m["created"]),"due":iso(m["due"]),"raw_due":iso(m["raw_due"]),"sent_at":iso(m["sent_at"])} for m in db.execute("SELECT * FROM messages ORDER BY id DESC LIMIT 1000")]
            attempts=[{**dict(a),"at":iso(a["at"])} for a in db.execute("SELECT * FROM attempts ORDER BY id DESC LIMIT 3000")]
            attention=[{**dict(a),"created":iso(a["created"]),"resolved":iso(a["resolved"])} for a in db.execute("SELECT * FROM attention WHERE resolved IS NULL ORDER BY id DESC")]
            audit=[{**dict(a),"at":iso(a["at"])} for a in db.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 500")]
            v=db.execute("SELECT * FROM question_versions ORDER BY id DESC LIMIT 1").fetchone()
            return {"now":iso(now),"demo":self.demo,"config":c,"students":students,"messages":messages,"attempts":attempts,"attention":attention,"audit":audit,"tree":json.loads(v["tree"]),"tree_version":v["id"]}
