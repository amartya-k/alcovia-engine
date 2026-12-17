import copy
import tempfile
import threading
import unittest
from pathlib import Path
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from engine import Engine, Problem, DEFAULT_TREE, DEFAULT_CONFIG, IST, quiet_due, iso

class EngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/"test.db"
        self.e=Engine(self.path)
        self.data={"student_ref":"S001","name":"Aarav","parent_phone":"+919876543210","parent_email":"parent@example.com","cro_email":"cro@example.com","student_phone":"+919812345678"}
    def tearDown(self): self.tmp.cleanup()
    def start(self,source="payment",event="evt-1",**overrides):
        result=self.e.start(source,event,{**self.data,**overrides});self.e.tick();return result["id"]
    def tokens(self,sid):
        with self.e.tx() as db: return tuple(self.e.secrets(db,sid)[k] for k in ("form_token","app_token"))
    def student(self,sid): return next(x for x in self.e.snapshot()["students"] if x["id"]==sid)
    def messages(self,sid,template=None):
        return [m for m in self.e.snapshot()["messages"] if m["student_id"]==sid and (template is None or m["template"]==template)]
    def finish(self,sid):
        p,a=self.tokens(sid);self.e.submit_form(p,self.data["student_phone"]);self.e.app_event(a,"login")
        self.e.answer(a,"exam","No");self.e.answer(a,"goal","Health");self.e.answer(a,"health","Sleep routine")
        return a

    def test_payment_and_trial_same_reference_idempotent_and_restart(self):
        sid=self.start()
        self.assertEqual(len(self.messages(sid)),3)
        self.assertTrue(self.e.start("payment","evt-1",self.data)["duplicate"])
        self.assertTrue(self.e.start("trial","trial-1",self.data)["duplicate"])
        self.e=Engine(self.path); self.e.tick(); self.assertEqual(len(self.messages(sid)),3)
        self.assertEqual(len(self.e.snapshot()["students"]),1)
        with self.assertRaises(Problem): self.e.start("payment","evt-1",{**self.data,"name":"Changed"})
    def test_concurrent_trigger_single_student_and_outbox(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            ids=list(pool.map(lambda i:self.e.start("payment",f"evt-{i}",self.data)["id"],range(16)))
        self.assertEqual(len(set(ids)),1)
        with ThreadPoolExecutor(max_workers=4) as pool:list(pool.map(lambda _:self.e.tick(),range(8)))
        self.assertEqual(len(self.messages(ids[0])),3)
        self.assertEqual(sum(m["attempts"] for m in self.messages(ids[0])),3)
    def test_quiet_hours_and_restart(self):
        sid=self.start()
        s=self.student(sid)
        self.assertEqual(s["raw_due"],"2026-12-15T22:00+05:30")
        self.assertEqual(s["next"],"2026-12-16T08:00+05:30")
        self.e.advance(4); self.assertEqual(len(self.messages(sid,"parent_reminder")),0)
        self.e=Engine(self.path); self.e.advance(10)
        m=self.messages(sid,"parent_reminder")
        self.assertEqual(len(m),1);self.assertEqual(m[0]["sent_at"],"2026-12-16T08:00+05:30")
        self.e.tick();self.assertEqual(len(self.messages(sid,"parent_reminder")),1)
    def test_initial_delivery_respects_quiet_hours(self):
        self.e.advance(4)
        sid=self.start()
        self.assertTrue(all(m["status"]=="queued" for m in self.messages(sid)))
        self.e.advance(10)
        self.assertTrue(all(m["sent_at"]=="2026-12-16T08:00+05:30" for m in self.messages(sid)))
    def test_form_and_install_cancel_obsolete_work(self):
        sid=self.start();p,a=self.tokens(sid)
        self.e.advance(4)
        self.e.submit_form(p,"+919812345678");self.e.tick()
        self.assertTrue(self.e.submit_form(p,"")["duplicate"])
        self.assertEqual(self.student(sid)["stage"],"app_install")
        self.e.advance(10)
        self.assertFalse(self.messages(sid,"parent_reminder"))
        self.assertEqual(len(self.messages(sid,"app_install")),2)
        self.e.app_event(a,"install");self.assertEqual(self.student(sid)["stage"],"app_install")
        self.e.app_event(a,"login");self.e.app_event(a,"login")
        self.e.advance(24)
        self.assertEqual(self.student(sid)["stage"],"in_app")
        self.assertEqual(len(self.messages(sid,"app_reminder")),0) # no reminder until 4 hours after the initial delivery window
    def test_form_cancels_queued_welcome_and_app_queued_cancelled_by_login(self):
        self.e.advance(4);sid=self.start();p,a=self.tokens(sid)
        self.e.submit_form(p,"");self.e.app_event(a,"login");self.e.advance(10)
        self.assertTrue(all(m["status"]=="cancelled" for m in self.messages(sid)))
    def test_branching_and_pinned_version(self):
        sid=self.start();p,a=self.tokens(sid);self.e.submit_form(p,"");self.e.app_event(a,"login")
        tree=copy.deepcopy(DEFAULT_TREE);tree[0]["text"]="Changed question";self.assertEqual(self.e.publish_tree(tree),2)
        self.assertEqual(self.e.app_view(a)["question"]["text"],DEFAULT_TREE[0]["text"])
        with self.assertRaises(Problem): self.e.answer(a,"exam_type","JEE")
        self.assertEqual(self.e.answer(a,"exam","No")["question"]["id"],"goal")
        with self.assertRaises(Problem): self.e.answer(a,"exam_type","NEET")
        with self.assertRaises(Problem): self.e.answer(a,"exam","Yes")
        self.e.answer(a,"goal","Building a business");r=self.e.answer(a,"business","Not yet")
        self.assertEqual(r["stage"],"active")
        self.assertNotIn("exam_type",self.student(sid)["answers"])
        self.assertEqual(self.e.answer(a,"business","Not yet")["stage"],"active")
    def test_invalid_tree(self):
        t=copy.deepcopy(DEFAULT_TREE);t[0]["when"]={"later":"Yes"}
        with self.assertRaises(Problem):self.e.publish_tree(t)
    def test_expired_token_regenerated_and_wrong_token_rejected(self):
        sid=self.start();p,a=self.tokens(sid)
        with self.assertRaises(Problem):self.e.parent_view("not-a-valid-token")
        with self.assertRaises(Problem):self.e.app_event(a,"login")
        self.e.advance(168)
        with self.assertRaises(Problem):self.e.parent_view(p)
        self.e.resend(sid,"manual-test-1");p2,a2=self.tokens(sid)
        self.assertNotEqual(p,p2);self.assertEqual(a,a2);self.assertFalse(self.e.parent_view(p2)["completed"])
        with self.assertRaises(Problem):self.e.parent_view(p)
        before=len(self.messages(sid));self.e.resend(sid,"manual-test-1");self.assertEqual(before,len(self.messages(sid)))
    def test_retry_fallback_and_no_double_fallback(self):
        sid=self.start(parent_phone="+919876540000")
        self.assertEqual(next(m for m in self.messages(sid) if m["channel"]=="sms")["status"],"retry")
        self.e.advance(1)
        sms=next(m for m in self.messages(sid) if m["channel"]=="sms")
        self.assertEqual(sms["status"],"failed");self.assertEqual(sms["attempts"],3)
        self.assertEqual(len([m for m in self.messages(sid) if m["recipient"]=="parent" and m["channel"]=="email"]),1)
        self.e.advance(13)
        self.assertEqual(len(self.messages(sid,"parent_reminder")),1) # first attempt at 08:00; fall back after retries
        self.e.advance(1)
        self.assertEqual(len([m for m in self.messages(sid,"parent_reminder") if m["channel"]=="email"]),1)
        self.assertTrue(any(a["kind"]=="failed_send" for a in self.e.snapshot()["attention"]))
    def test_invalid_bounce_is_visible_and_fallback_suppressed(self):
        sid=self.start(parent_email="bounce@example.com")
        self.assertEqual(len(self.messages(sid)),3)
        self.assertTrue(any(m["status"]=="failed" and m["attempts"]==1 for m in self.messages(sid)))
        self.assertTrue(any(a["kind"]=="invalid_contact" for a in self.e.snapshot()["attention"]))
    def test_pause_resume_and_override(self):
        sid=self.start(); self.e.pause(sid,True);self.e.advance(14)
        self.assertFalse(self.messages(sid,"parent_reminder"))
        self.e.resend(sid,"manual-req-1");self.assertEqual(len(self.messages(sid,"parent_form")),4)
        self.e.pause(sid,False);self.assertEqual(len(self.messages(sid,"parent_reminder")),1)
    def test_config_interval_and_escalation(self):
        sid=self.start();c=copy.deepcopy(DEFAULT_CONFIG);c["interval_hours"]=1;c["max_reminders"]=1
        self.e.update_config(c);self.assertEqual(self.student(sid)["next"],"2026-12-15T19:00+05:30")
        self.e.advance(1)
        self.assertEqual(len(self.messages(sid,"parent_reminder")),1)
        self.assertEqual(len(self.messages(sid,"escalation")),1)
        self.assertTrue(any(a["kind"]=="stuck" for a in self.e.snapshot()["attention"]))
        self.e.advance(24);self.assertEqual(len(self.messages(sid,"parent_reminder")),1)
    def test_engagement_and_log_cancels_parent_nudge(self):
        sid=self.start();a=self.finish(sid);self.e.advance(23)
        self.assertEqual(len(self.messages(sid,"study_student")),1)
        self.e.app_event(a,"study_log");self.e.advance(2);self.assertFalse(self.messages(sid,"study_parent"))
        self.e.advance(72);self.assertTrue(self.messages(sid,"study_parent"));self.assertTrue(self.messages(sid,"study_cro"))
        self.e.mentor_missed(sid,"mentor-1","Math session");self.e.mentor_missed(sid,"mentor-1","Math session")
        self.assertEqual(len(self.messages(sid,"mentor_missed")),3)
    def test_transaction_rollback_and_recovery_no_silent_loss(self):
        sid=self.e.start("payment","evt-1",self.data)["id"]
        with self.assertRaises(RuntimeError):
            with self.e.tx() as db:
                message=db.execute("SELECT * FROM messages ORDER BY id LIMIT 1").fetchone()
                self.e.process_message(db,message)
                raise RuntimeError("simulated crash before commit")
        self.e=Engine(self.path)
        self.assertTrue(all(m["status"]=="queued" for m in self.messages(sid)))
        self.e.tick();self.e.tick()
        with self.e.tx() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0],3)
        self.assertEqual(sum(m["attempts"] for m in self.messages(sid)),3)
    def test_retry_defers_across_quiet_hours(self):
        self.e.advance(1.99)
        sid=self.start(parent_phone="+919876540000")
        message=next(m for m in self.messages(sid) if m["channel"]=="sms")
        self.assertEqual(message["status"],"retry")
        self.assertEqual(message["due"],"2026-12-16T08:00+05:30")
        self.e.advance(2)
        self.assertEqual(next(m for m in self.messages(sid) if m["channel"]=="sms")["attempts"],1)
        self.e.advance(11)
        self.assertEqual(next(m for m in self.messages(sid) if m["channel"]=="sms")["status"],"failed")
    def test_quiet_window_boundary_and_overnight(self):
        def t(hour):return datetime(2026,12,15,hour,tzinfo=IST).timestamp()
        self.assertEqual(quiet_due(t(8),DEFAULT_CONFIG),t(8))
        self.assertEqual(iso(quiet_due(t(20),DEFAULT_CONFIG)),"2026-12-16T08:00+05:30")
        c={**DEFAULT_CONFIG,"quiet_start":20,"quiet_end":8}
        self.assertEqual(quiet_due(t(5),c),t(5));self.assertEqual(quiet_due(t(8),c),t(20))

if __name__=="__main__":unittest.main()
