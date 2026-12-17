"""HTTP contract tests, including signed webhook and scoped student links."""
import hashlib
import hmac
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from engine import Engine
from server import make_handler, ADMIN_KEY, WEBHOOK_SECRET

class HTTPTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.engine=Engine(Path(self.temp.name)/"test.db")
        self.server=ThreadingHTTPServer(("127.0.0.1",0),make_handler(self.engine))
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.base=f"http://127.0.0.1:{self.server.server_port}"
    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.thread.join();self.temp.cleanup()
    def request(self,path,data=None,admin=False,signature=None):
        headers={"Content-Type":"application/json"}
        if admin:headers["X-Admin-Key"]=ADMIN_KEY
        if signature:headers["X-Razorpay-Signature"]=signature
        raw=json.dumps(data).encode() if data is not None else None
        try:
            with urlopen(Request(self.base+path,data=raw,headers=headers),timeout=3) as r:
                response=r.read()
                return r.status,json.loads(response) if "application/json" in r.headers["Content-Type"] else response
        except HTTPError as e:return e.code,json.loads(e.read())
    def test_signed_payment_complete_flow(self):
        data={"event":"payment.captured","event_id":"pay-001","student":{"student_ref":"s1","name":"Demo","parent_phone":"+919876543210","parent_email":"p@example.com"}}
        raw=json.dumps(data).encode();sig=hmac.new(WEBHOOK_SECRET.encode(),raw,hashlib.sha256).hexdigest()
        self.assertEqual(self.request("/api/webhooks/payment",data,signature="bad")[0],401)
        code,result=self.request("/api/webhooks/payment",data,signature=sig);self.assertEqual(code,200)
        sid=result["id"];self.assertFalse(result["duplicate"])
        self.assertTrue(self.request("/api/webhooks/payment",data,signature=sig)[1]["duplicate"])
        self.assertEqual(self.request("/api/admin/state")[0],401)
        self.assertEqual(self.request("/api/admin/student/"+sid)[0],401)
        self.assertEqual(self.request("/")[0],200)
        self.assertEqual(self.request("/static/app.js")[0],200)
        detail=self.request("/api/admin/student/"+sid,admin=True)[1];p="/api"+detail["parent_link"];a="/api"+detail["app_link"]
        self.assertEqual(self.request(p)[1]["name"],"Demo")
        self.assertEqual(self.request(a)[0],409)
        self.assertEqual(self.request("/api/admin/advance",{"hours":14},admin=True)[0],200)
        self.assertEqual(self.request(p,{"student_phone":"+919812345678"})[0],200)
        self.assertEqual(self.request(a+"/event",{"event":"install"})[1]["stage"],"app_install")
        self.assertEqual(self.request(a+"/event",{"event":"login"})[1]["stage"],"in_app")
        self.assertEqual(self.request(a+"/answer",{"question_id":"exam_type","value":"JEE"})[0],409)
        for q,v in [("exam","No"),("goal","Health"),("health","Sleep routine")]:
            status,r=self.request(a+"/answer",{"question_id":q,"value":v});self.assertEqual(status,200)
        self.assertEqual(r["stage"],"active")
        state=self.request("/api/admin/state",admin=True)[1];self.assertEqual(state["students"][0]["stage"],"active")
        self.assertEqual(self.request("/api/parent/invalid")[0],404)
        self.assertNotIn("parent_email",self.request(p)[1])
    def test_trial_and_bad_config(self):
        data={"source":"trial","event_id":"trial-1","student_ref":"s2","name":"Trial","parent_phone":"bad","parent_email":"bounce@example.com"}
        self.assertEqual(self.request("/api/admin/enroll",data,admin=True)[0],200)
        state=self.request("/api/admin/state",admin=True)[1]
        self.assertEqual(len(state["students"]),1)
        self.assertTrue(any(a["kind"]=="invalid_contact" for a in state["attention"]))
        self.assertEqual(self.request("/api/admin/config",{},admin=True)[0],400)
        self.assertEqual(self.request("/api/admin/tree",{"tree":[]},admin=True)[0],400)

    def test_security_headers_and_bad_request(self):
        with urlopen(self.base+"/") as response:
            self.assertIn("frame-ancestors 'none'",response.headers["Content-Security-Policy"])
            self.assertEqual(response.headers["Referrer-Policy"],"no-referrer")
            self.assertEqual(response.headers["Cache-Control"],"no-store")
        for raw,content_type,expected in [(b"{broken","application/json",400),(b"[]","application/json",400),(b"{}","text/plain",415)]:
            req=Request(self.base+"/api/admin/enroll",data=raw,headers={"Content-Type":content_type,"X-Admin-Key":ADMIN_KEY})
            with self.assertRaises(HTTPError) as ctx:urlopen(req,timeout=3)
            self.assertEqual(ctx.exception.code,expected)
        self.assertEqual(self.request("/api/admin/advance",{"hours":169},admin=True)[0],400)
        self.assertEqual(self.request("/api/admin/advance",{"hours":0},admin=True)[0],400)
    def test_student_admin_operations_and_attention_ack(self):
        data={"source":"trial","event_id":"trial-x","student_ref":"sx","name":"Trial","parent_phone":"invalid","parent_email":"test@example.com"}
        sid=self.request("/api/admin/enroll",data,admin=True)[1]["id"]
        dest="/api/admin/student/"+sid
        self.assertEqual(self.request(dest+"/pause",{"paused":True},admin=True)[0],200)
        self.assertTrue(self.request("/api/admin/state",admin=True)[1]["students"][0]["paused"])
        self.assertEqual(self.request(dest+"/resend",{"request_id":"request-1"},admin=True)[0],200)
        before=self.request(dest,admin=True)[1]["messages"]
        self.assertEqual(self.request(dest+"/resend",{"request_id":"request-1"},admin=True)[0],200)
        self.assertEqual(len(self.request(dest,admin=True)[1]["messages"]),len(before))
        case=self.request("/api/admin/state",admin=True)[1]["attention"][0]["id"]
        self.assertEqual(self.request(dest+"/resolve",{"id":case},admin=True)[0],200)
        self.assertNotIn(case,[a["id"] for a in self.request("/api/admin/state",admin=True)[1]["attention"]])
        self.assertEqual(self.request(dest+"/pause",{"paused":False},admin=True)[0],200)
        self.assertEqual(self.request(dest+"/pause",{"paused":"no"},admin=True)[0],400)
        self.assertEqual(self.request(dest+"/mentor",{"event_id":"e1","context":"Session"},admin=True)[0],409)

if __name__=="__main__":unittest.main()
