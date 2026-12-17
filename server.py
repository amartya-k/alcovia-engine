"""Local demo HTTP adapter. No dependencies beyond Python 3.10+ and tzdata."""
import argparse
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse
from engine import Engine, Problem, iso

ROOT=Path(__file__).parent
LOG=logging.getLogger("alcovia")
ADMIN_KEY=os.environ.get("ALCOVIA_ADMIN_KEY","demo-admin")
WEBHOOK_SECRET=os.environ.get("ALCOVIA_WEBHOOK_SECRET","demo-webhook-secret")

def make_handler(engine):
    class Handler(BaseHTTPRequestHandler):
        server_version="AlcoviaDemo/1.0"
        def log_message(self,fmt,*args):
            # Do not log capability tokens or PII in URL/access logs.
            LOG.info("%s %s",self.command,self.path.split("/")[1] or "home")
        def send(self,status,data,kind="application/json; charset=utf-8"):
            if isinstance(data,(dict,list)): data=json.dumps(data).encode()
            elif isinstance(data,str): data=data.encode()
            self.send_response(status)
            self.send_header("Content-Type",kind)
            self.send_header("Content-Length",str(len(data)))
            self.send_header("Cache-Control","no-store")
            self.send_header("X-Content-Type-Options","nosniff")
            self.send_header("Referrer-Policy","no-referrer")
            self.send_header("X-Frame-Options","DENY")
            self.send_header("Content-Security-Policy","default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
            self.end_headers()
            self.wfile.write(data)
        def admin(self):
            if not hmac.compare_digest(self.headers.get("X-Admin-Key","").encode(),ADMIN_KEY.encode()): raise Problem("Admin key required.",401)
        def body(self):
            try:
                n=int(self.headers.get("Content-Length","0"))
                if n<0 or n>131072: raise Problem("Request too large.",413)
                if not self.headers.get("Content-Type","").startswith("application/json"): raise Problem("JSON expected.",415)
                raw=self.rfile.read(n); data=json.loads(raw)
                if not isinstance(data,dict): raise ValueError()
                return raw,data
            except (ValueError,UnicodeDecodeError): raise Problem("Invalid JSON.")
        def handle_request(self):
            path=urlparse(self.path).path.rstrip("/") or "/"; method=self.command
            parts=path.strip("/").split("/")
            if method=="GET" and (path=="/" or (len(parts)==2 and parts[0] in ("parent","app"))):
                return self.send(200,(ROOT/"static/index.html").read_bytes(),"text/html; charset=utf-8")
            if method=="GET" and path in ("/static/style.css","/static/app.js"):
                return self.send(200,(ROOT/path.lstrip("/")).read_bytes(),"text/css; charset=utf-8" if path.endswith(".css") else "text/javascript; charset=utf-8")
            if method=="GET" and path=="/health": return self.send(200,{"ok":True})
            if method=="POST":
                raw,d=self.body()
            else: d={}
            if method=="POST" and path=="/api/webhooks/payment":
                signature=hmac.new(WEBHOOK_SECRET.encode(),raw,hashlib.sha256).hexdigest()
                if not hmac.compare_digest(self.headers.get("X-Razorpay-Signature","").encode(),signature.encode()): raise Problem("Bad webhook signature.",401)
                if d.get("event")!="payment.captured": raise Problem("Only payment.captured is accepted.")
                payload=d.get("student")
                if not isinstance(payload,dict): raise Problem("Missing student metadata.")
                result=engine.start("payment",d.get("event_id"),payload); engine.tick()
                return self.send(200,result)
            if len(parts)>=3 and parts[:2]==["api","parent"]:
                if len(parts)!=3: raise Problem("Not found.",404)
                result=engine.parent_view(parts[2]) if method=="GET" else engine.submit_form(parts[2],d.get("student_phone",""))
                engine.tick(); return self.send(200,result)
            if len(parts)>=3 and parts[:2]==["api","app"]:
                token=parts[2]
                if method=="GET" and len(parts)==3: result=engine.app_view(token)
                elif method=="POST" and len(parts)==4 and parts[3]=="event": result=engine.app_event(token,d.get("event"))
                elif method=="POST" and len(parts)==4 and parts[3]=="answer": result=engine.answer(token,d.get("question_id"),d.get("value"))
                else: raise Problem("Not found.",404)
                engine.tick(); return self.send(200,result)
            if parts[:2]!=["api","admin"]: raise Problem("Not found.",404)
            self.admin()
            if method=="GET" and path=="/api/admin/state": return self.send(200,engine.snapshot())
            if method=="GET" and len(parts)==4 and parts[2]=="student":
                with engine.tx() as db:
                    s=engine.student(db,parts[3]); tok=engine.secrets(db,s["id"])
                    messages=[]
                    for m in db.execute("SELECT * FROM messages WHERE student_id=? ORDER BY id DESC",(s["id"],)):
                        messages.append({**dict(m),"created":iso(m["created"]),"due":iso(m["due"]),"raw_due":iso(m["raw_due"]),"sent_at":iso(m["sent_at"])})
                    attempts=[{**dict(a),"at":iso(a["at"])} for a in db.execute("SELECT a.* FROM attempts a JOIN messages m ON m.id=a.message_id WHERE m.student_id=? ORDER BY a.id DESC",(s["id"],))]
                    return self.send(200,{"messages":messages,"attempts":attempts,"parent_link":"/parent/"+tok["form_token"],"app_link":"/app/"+tok["app_token"],"form_expires":iso(s["form_expires"])})
            if method!="POST": raise Problem("Not found.",404)
            if path=="/api/admin/enroll":
                result=engine.start(d.get("source"),d.get("event_id"),d); engine.tick(); return self.send(200,result)
            if path=="/api/admin/advance": return self.send(200,engine.advance(d.get("hours")))
            if path=="/api/admin/tick": return self.send(200,{"processed":engine.tick()})
            if path=="/api/admin/config": engine.update_config(d); return self.send(200,{"ok":True})
            if path=="/api/admin/tree": return self.send(200,{"version":engine.publish_tree(d.get("tree"))})
            if len(parts)==5 and parts[2]=="student":
                sid,action=parts[3:]
                if action=="pause":
                    if type(d.get("paused")) is not bool: raise Problem("paused must be boolean.")
                    engine.pause(sid,d["paused"])
                elif action=="resend": engine.resend(sid,d.get("request_id"))
                elif action=="mentor": engine.mentor_missed(sid,d.get("event_id"),d.get("context"))
                elif action=="resolve":
                    with engine.tx() as db:
                        engine.student(db,sid); db.execute("UPDATE attention SET resolved=? WHERE student_id=? AND id=? AND resolved IS NULL",(engine.now(db),sid,d.get("id"))); engine.audit(db,sid,"attention acknowledged",str(d.get("id")))
                else: raise Problem("Unknown action.",404)
                return self.send(200,{"ok":True})
            raise Problem("Not found.",404)
        def dispatch(self):
            try: self.handle_request()
            except Problem as e: self.send(e.status,{"error":str(e)})
            except (BrokenPipeError,ConnectionResetError): pass
            except Exception:
                LOG.exception("Unexpected request failure")
                self.send(500,{"error":"Unexpected server error; see server logs."})
        do_GET=dispatch
        do_POST=dispatch
    return Handler

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--db",default=os.environ.get("ALCOVIA_DB","demo.sqlite3"))
    parser.add_argument("--port",type=int,default=8000)
    parser.add_argument("--host",default="127.0.0.1")
    parser.add_argument("--real-clock",action="store_true")
    args=parser.parse_args()
    if args.host not in ("127.0.0.1","localhost","::1") and (ADMIN_KEY=="demo-admin" or WEBHOOK_SECRET=="demo-webhook-secret"):
        parser.error("Non-local binding requires ALCOVIA_ADMIN_KEY and ALCOVIA_WEBHOOK_SECRET.")
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s")
    engine=Engine(args.db,demo=not args.real_clock)
    stop=threading.Event()
    def worker():
        while not stop.wait(1 if args.real_clock else 3):
            try: engine.tick()
            except Exception: LOG.exception("Worker tick failed; will retry; durable work remains pending")
    thread=threading.Thread(target=worker,daemon=True); thread.start()
    server=ThreadingHTTPServer((args.host,args.port),make_handler(engine))
    LOG.info("Alcovia at http://%s:%s (%s)",args.host,args.port,"real time" if args.real_clock else "demo clock")
    try: server.serve_forever()
    except KeyboardInterrupt: pass
    finally: stop.set(); server.server_close()

if __name__=="__main__": main()
