"""Security, scheduling, configurable branches, engagement and burst regressions."""
import copy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from engine import Engine, Problem, DEFAULT_CONFIG, DEFAULT_TREE, IST, quiet_due, local, iso, token_hash

class Boundaries(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.path=Path(self.temp.name)/"test.sqlite"
        self.e=Engine(self.path)
        self.data={"student_ref":"S-1","name":"Demo","parent_phone":"+919876543210","parent_email":"parent@example.com","student_phone":"+919812345678","cro_email":"cro@example.com"}
    def tearDown(self):self.temp.cleanup()
    def start(self,source="payment",evt="event-1",**extra):
        r=self.e.start(source,evt,{**self.data,**extra});self.e.tick();return r["id"]
    def s(self,sid):return next(s for s in self.e.snapshot()["students"] if s["id"]==sid)
    def m(self,sid,template=None):
        return [m for m in self.e.snapshot()["messages"] if m["student_id"]==sid and (template is None or m["template"]==template)]
    def tokens(self,sid):
        with self.e.tx() as db:
            t=self.e.secrets(db,sid);return t["form_token"],t["app_token"]
    def active(self,sid):
        p,a=self.tokens(sid);self.e.submit_form(p,"");self.e.app_event(a,"login")
        self.e.answer(a,"exam","No");self.e.answer(a,"goal","Health");self.e.answer(a,"health","Sleep routine")
        return a
    def set_clock(self,ts):
        with self.e.tx() as db:db.execute("UPDATE settings SET value=? WHERE key='clock'",(str(ts),))

    def test_every_delivery_window_around_boundaries(self):
        # 552 distinct windows (including overnight), at 15-minute increments.
        day=datetime(2026,12,15,tzinfo=IST)
        for opening in range(24):
            for closing in range(24):
                if opening==closing:continue
                c={**DEFAULT_CONFIG,"quiet_start":opening,"quiet_end":closing}
                for minutes in range(0,1440,15):
                    t=(day+timedelta(minutes=minutes)).timestamp()
                    due=quiet_due(t,c);h=local(t).hour;dh=local(due).hour
                    allowed=lambda x: opening<=x<closing if opening<closing else x>=opening or x<closing
                    self.assertGreaterEqual(due,t)
                    self.assertLess(due-t,86400)
                    self.assertTrue(allowed(dh))
                    if allowed(h):self.assertEqual(due,t)
                    else:
                        self.assertEqual(dh,opening);self.assertEqual(local(due).minute,0)
    def test_independent_of_host_timezone(self):
        # The same UTC epoch must yield the same IST opening in different host TZs.
        code="from engine import *; print(iso(quiet_due(1797352200,DEFAULT_CONFIG)))"
        results=[]
        for tz in ("UTC","America/Los_Angeles","Asia/Kolkata","Pacific/Auckland"):
            env={**os.environ,"TZ":tz}
            results.append(subprocess.check_output([sys.executable,"-c",code],env=env,cwd=Path(__file__).resolve().parents[1]).strip())
        self.assertEqual(len(set(results)),1)
    def test_trial_then_payment_same_reference(self):
        sid=self.start("trial","trial-1")
        self.assertEqual(self.e.start("payment","pay-1",self.data)["id"],sid)
        self.assertEqual(len(self.m(sid)),3)
        self.assertEqual(self.s(sid)["source"],"trial")
    def test_event_ids_are_scoped_to_source(self):
        a=self.start("payment","same")
        b=self.start("trial","same",student_ref="S-2",name="Second")
        self.assertNotEqual(a,b)
        self.assertEqual(len(self.e.snapshot()["students"]),2)
    def test_invalid_trigger_does_not_partially_create(self):
        for source,evt,data in [("unknown","a",self.data),("payment","",self.data),("trial","b",{**self.data,"parent_email":""})]:
            with self.assertRaises(Problem): self.e.start(source,evt,data)
        self.assertFalse(self.e.snapshot()["students"])
        with self.e.tx() as db:
            for table in ("events","jobs","messages","secrets"):
                self.assertEqual(db.execute("SELECT COUNT(*) FROM "+table).fetchone()[0],0)
    def test_token_scope_and_storage_lookup(self):
        a=self.start();b=self.start(evt="event-2",student_ref="S-2",name="Second")
        pa,aa=self.tokens(a);pb,ab=self.tokens(b)
        self.assertEqual(len({pa,aa,pb,ab}),4)
        self.assertEqual(self.e.parent_view(pa)["name"],"Demo")
        self.assertEqual(self.e.parent_view(pb)["name"],"Second")
        with self.assertRaises(Problem):self.e.parent_view(aa)
        with self.assertRaises(Problem):self.e.app_view(pa)
        self.e.submit_form(pa,"")
        self.assertEqual(self.s(a)["stage"],"app_install")
        self.assertEqual(self.s(b)["stage"],"parent_form")
        with self.e.tx() as db:
            r=self.e.student(db,a);self.assertEqual(r["form_hash"],token_hash(pa))
            self.assertNotEqual(r["form_hash"],pa)
    def test_form_race_does_not_duplicate_app_messages(self):
        sid=self.start();p,a=self.tokens(sid)
        with ThreadPoolExecutor(max_workers=6) as pool:
            results=list(pool.map(lambda _:self.e.submit_form(p,"+919812345678"),range(12)))
        self.e.tick()
        self.assertEqual(sum(not x["duplicate"] for x in results),1)
        self.assertEqual(len(self.m(sid,"app_install")),2)
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda _:self.e.app_event(a,"login"),range(12)))
        self.assertEqual(self.s(sid)["stage"],"in_app")
        with self.e.tx() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit WHERE student_id=? AND event='first login'",(sid,)).fetchone()[0],1)
    def test_missing_optional_student_phone_only_parent_app_delivery(self):
        sid=self.start(student_phone="");p,a=self.tokens(sid);self.e.submit_form(p,"");self.e.tick()
        self.assertEqual([m["recipient"] for m in self.m(sid,"app_install")],["parent"])
    def test_invalid_optional_student_phone_surfaces(self):
        sid=self.start(student_phone="");p,a=self.tokens(sid);self.e.submit_form(p,"bad");self.e.tick()
        self.assertTrue(any(m["recipient"]=="student" and m["status"]=="failed" for m in self.m(sid,"app_install")))
        self.assertTrue(any(x["kind"]=="invalid_contact" for x in self.e.snapshot()["attention"]))
    def test_pause_before_first_contact_does_not_send_reminder_on_resume(self):
        self.e.advance(4);sid=self.start()
        self.e.pause(sid,True);self.e.advance(38)  # 17 Dec 12:00; initial contact still queued
        self.e.pause(sid,False)
        self.assertEqual(len(self.m(sid,"parent_reminder")),0)
        self.assertEqual(self.s(sid)["next"],"2026-12-17T16:00+05:30")
        self.e.advance(4)
        self.assertEqual(len(self.m(sid,"parent_reminder")),1)
    def test_schedule_reconfigures_first_reminder_when_initial_still_pending(self):
        self.e.advance(4);sid=self.start();c=copy.deepcopy(DEFAULT_CONFIG)
        c["quiet_start"]=10;c["interval_hours"]=2;self.e.update_config(c)
        self.assertEqual(self.s(sid)["next"],"2026-12-16T12:00+05:30")
        self.e.advance(12)
        self.assertTrue(all(m["status"]=="delivered" for m in self.m(sid,"parent_form")))
        self.assertFalse(self.m(sid,"parent_reminder"))
        self.e.advance(2);self.assertEqual(len(self.m(sid,"parent_reminder")),1)
    def test_manual_resend_respects_quiet_hours_even_when_paused(self):
        sid=self.start();self.e.pause(sid,True);self.e.advance(4)
        self.e.resend(sid,"request-123")
        ms=[m for m in self.m(sid) if m["override"]]
        self.assertEqual(len(ms),3);self.assertTrue(all(m["status"]=="queued" for m in ms))
        self.e.advance(10)
        self.assertTrue(all(m["status"]=="delivered" for m in self.m(sid) if m["override"]))
        self.assertFalse(self.m(sid,"parent_reminder"))
    def test_cro_fallback_sms_if_email_bounces(self):
        sid=self.start(cro_email="bounce@example.com",cro_phone="+919999000001")
        cro=[m for m in self.m(sid) if m["recipient"]=="cro"]
        self.assertEqual({(m["channel"],m["status"]) for m in cro},{("email","failed"),("sms","delivered")})
    def test_retry_recovers_without_fallback(self):
        sid=self.start(cro_email="transient@example.com")
        cro=[m for m in self.m(sid) if m["recipient"]=="cro"]
        self.assertEqual(cro[0]["status"],"retry")
        self.e.advance(.1)
        cro=[m for m in self.m(sid) if m["recipient"]=="cro"]
        self.assertEqual(len(cro),1);self.assertEqual(cro[0]["status"],"delivered");self.assertEqual(cro[0]["attempts"],2)
        self.assertFalse(any(a["kind"]=="send_retry" for a in self.e.snapshot()["attention"]))
    def test_permanent_double_failure_fallback_does_not_loop(self):
        sid=self.start(parent_phone="invalid",parent_email="bounce@example.com")
        self.e.tick();self.e.advance(.1)
        parent=[m for m in self.m(sid) if m["recipient"]=="parent"]
        self.assertEqual(len(parent),2);self.assertTrue(all(m["status"]=="failed" for m in parent))
    def test_queued_retry_cancelled_by_stage_transition(self):
        sid=self.start(parent_phone="+919876540000");p,a=self.tokens(sid)
        self.e.submit_form(p,"");self.e.tick();self.e.advance(1)
        old=[m for m in self.m(sid,"parent_form") if m["channel"]=="sms"]
        self.assertEqual(old[0]["status"],"cancelled");self.assertEqual(old[0]["attempts"],1)
        self.assertFalse(any(a["kind"]=="send_retry" and a["key"]==f"message:{old[0]['id']}:retry" for a in self.e.snapshot()["attention"]))
    def test_terminal_attention_and_no_infinite_reminders(self):
        sid=self.start()
        self.e.advance(72)
        self.assertEqual(len(self.m(sid,"parent_reminder")),3)
        self.assertEqual(len(self.m(sid,"escalation")),1)
        self.assertIsNone(self.s(sid)["next"])
        p,_=self.tokens(sid);self.e.submit_form(p,"")
        self.assertFalse(any(a["kind"]=="stuck" for a in self.e.snapshot()["attention"]))
    def test_config_rejects_invalid_values_and_template_injection(self):
        cases=[{"quiet_start":20,"quiet_end":20},{"max_reminders":0},{"retry_limit":True},{"interval_hours":1.5}]
        for change in cases:
            c=copy.deepcopy(DEFAULT_CONFIG);c.update(change)
            with self.assertRaises(Problem):self.e.update_config(c)
        c=copy.deepcopy(DEFAULT_CONFIG);c["templates"]["parent_form"]="{name.__class__}"
        with self.assertRaises(Problem):self.e.update_config(c)
        c=copy.deepcopy(DEFAULT_CONFIG);c["templates"]["parent_form"]="No link"
        with self.assertRaises(Problem):self.e.update_config(c)
        self.assertEqual(self.e.snapshot()["config"],DEFAULT_CONFIG)
    def test_templates_snapshot_and_new_deliveries_use_new_template(self):
        sid=self.start();old=self.m(sid,"parent_form")[0]["body"]
        c=copy.deepcopy(DEFAULT_CONFIG);c["templates"]["parent_form"]="NEW {name} {form_link}"
        self.e.update_config(c);self.e.resend(sid,"manual-new")
        bodies=[m["body"] for m in self.m(sid,"parent_form")]
        self.assertIn(old,bodies);self.assertTrue(any(x.startswith("NEW Demo") for x in bodies))
    def test_tree_inherited_conflict_duplicate_and_invalid_option(self):
        for change in (
            {"id":"conflict","text":"Bad","options":["a","b"],"when":{"exam":"No","exam_type":"JEE"}},
            {"id":"exam","text":"Duplicate","options":["a","b"],"when":{}},
            {"id":"wrong","text":"Bad option","options":["a","b"],"when":{"exam":"Maybe"}}):
            t=copy.deepcopy(DEFAULT_TREE)+[change]
            with self.assertRaises(Problem):self.e.publish_tree(t)
        self.assertEqual(self.e.snapshot()["tree_version"],1)
    def test_tree_yes_branch_and_in_app_timeout(self):
        sid=self.start();p,a=self.tokens(sid);self.e.submit_form(p,"");self.e.app_event(a,"login")
        self.assertEqual(self.e.answer(a,"exam","Yes")["question"]["id"],"exam_type")
        self.e.advance(14)
        self.assertTrue(any(a["kind"]=="stuck" for a in self.e.snapshot()["attention"]))
        self.assertEqual(len(self.m(sid,"in_app_stuck")),1)
        self.e.answer(a,"exam_type","JEE");self.e.answer(a,"goal","Study habits");self.e.answer(a,"study","Daily")
        self.assertEqual(self.s(sid)["stage"],"active")
        self.assertFalse(any(a["kind"]=="stuck" for a in self.e.snapshot()["attention"]))
    def test_tree_new_session_gets_published_version(self):
        tree=copy.deepcopy(DEFAULT_TREE)
        tree[0]["text"]="New exam question"
        self.e.publish_tree(tree)
        sid=self.start();p,a=self.tokens(sid);self.e.submit_form(p,"");r=self.e.app_event(a,"login")
        self.assertEqual(r["question"]["text"],"New exam question")
        self.assertEqual(self.s(sid)["tree_version"],2)
    def test_study_check_defers_and_uses_original_day(self):
        c=copy.deepcopy(DEFAULT_CONFIG);c["study_hour"]=22;self.e.update_config(c)
        sid=self.start();a=self.active(sid)
        # Current day log submitted before 22:00; next-day deferred check must see it.
        self.e.app_event(a,"study_log");self.e.advance(14)
        self.assertFalse(self.m(sid,"study_student"))
        self.assertEqual(self.s(sid)["missed_days"],0)
        self.e.advance(24)
        self.assertEqual(len(self.m(sid,"study_student")),1)
        self.assertIn("study:2026-12-16:",self.m(sid,"study_student")[0]["logical_key"])
    def test_inactivity_only_one_open_case_and_resets_on_log(self):
        c=copy.deepcopy(DEFAULT_CONFIG);c["inactivity_days"]=2;self.e.update_config(c)
        sid=self.start();a=self.active(sid);self.e.advance(119)
        self.assertEqual(len(self.m(sid,"study_cro")),1)
        self.assertEqual(len([x for x in self.e.snapshot()["attention"] if x["kind"]=="inactivity"]),1)
        self.e.app_event(a,"study_log")
        self.assertEqual(self.s(sid)["missed_days"],0)
        self.assertFalse(any(x["kind"]=="inactivity" for x in self.e.snapshot()["attention"]))
    def test_mentor_validates_and_deduplicates(self):
        sid=self.start()
        with self.assertRaises(Problem):self.e.mentor_missed(sid,"e1","Session")
        self.active(sid)
        with self.assertRaises(Problem):self.e.mentor_missed(sid,"","Session")
        with self.assertRaises(Problem):self.e.mentor_missed(sid,"e1",{"bad":"object"})
        self.e.mentor_missed(sid,"e1","Session");self.e.mentor_missed(sid,"e1","Session")
        self.assertEqual(len(self.m(sid,"mentor_missed")),3)
        with self.assertRaises(Problem):self.e.mentor_missed(sid,"e1","Different")
    def test_real_clock_mode_has_no_fast_forward(self):
        p=Path(self.temp.name)/"real.sqlite";e=Engine(p,demo=False)
        with self.assertRaises(Problem):e.advance(1)
        with self.assertRaises(RuntimeError):Engine(p,demo=True)
    def test_burst_300_students_and_restart(self):
        # Synthetic simultaneous enrollments, followed by an 08:00 quiet-hours burst.
        self.e.advance(4)
        n=300
        def enroll(i):
            return self.e.start("payment",f"evt-{i}",{**self.data,"student_ref":f"REF-{i}","name":f"Student {i}"})["id"]
        with ThreadPoolExecutor(max_workers=8) as pool:ids=list(pool.map(enroll,range(n)))
        self.assertEqual(len(set(ids)),n)
        self.e=Engine(self.path);self.e.advance(10)
        with self.e.tx() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM students").fetchone()[0],n)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0],n*3)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM messages WHERE status='delivered'").fetchone()[0],n*3)
        self.e.advance(4)
        with self.e.tx() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0],n*5)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM messages WHERE template='parent_reminder'").fetchone()[0],n)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0],"ok")

if __name__=="__main__":unittest.main()
