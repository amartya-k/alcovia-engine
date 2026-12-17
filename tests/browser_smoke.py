"""Optional full Chromium interaction test. See tests/README.md.
Runs its own temporary server and DB; never modifies demo data.
"""
from pathlib import Path
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from playwright.sync_api import sync_playwright, expect
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from engine import Engine
from server import make_handler

def run(base):
    errors=[]
    with sync_playwright() as p:
        browser=p.chromium.launch(headless=True)
        page=browser.new_page(viewport={"width":1440,"height":960})
        page.on("pageerror",lambda e:errors.append(str(e)))
        try:
            page.goto(base)
            expect(page.get_by_role("heading",name="Student pipeline")).to_be_visible()
            page.get_by_role("button",name="Simulate payment").click()
            page.get_by_role("button",name="Start onboarding").click()
            expect(page.get_by_text("Aarav Sharma",exact=True)).to_be_visible()
            expect(page.get_by_role("cell",name="2026-12-16 08:00 Deferred from 2026-12-15 22:00",exact=True)).to_be_visible()
            page.locator("#search").fill("unmatched")
            expect(page.get_by_text("No matching students")).to_be_visible()
            page.locator("#search").fill("")
            page.locator("#filter").select_option("active")
            expect(page.get_by_text("No matching students")).to_be_visible()
            page.locator("#filter").select_option("")
            page.get_by_role("button",name="Replay last trigger").click()
            expect(page.get_by_text("Replay safely ignored",exact=False)).to_be_visible()
            page.get_by_role("button",name="+4h",exact=True).click()
            expect(page.get_by_text("2026-12-15 22:00 IST",exact=True)).to_be_visible()
            page.get_by_role("button",name="+10h",exact=True).click()
            expect(page.get_by_text("2026-12-16 08:00 IST",exact=True)).to_be_visible()
            page.get_by_role("button",name="View ›",exact=True).click()
            expect(page.get_by_role("heading",name="Notification history")).to_be_visible()
            expect(page.get_by_text("parent reminder",exact=True)).to_be_visible()
            page.get_by_role("button",name="Pause automation").click()
            expect(page.get_by_role("button",name="Resume")).to_be_visible()
            page.get_by_role("button",name="Resume").click()
            expect(page.get_by_role("button",name="Pause automation")).to_be_visible()
            page.once("dialog",lambda dialog:dialog.accept())
            page.get_by_role("button",name="Resend step").click()
            expect(page.get_by_text("Manual resend queued")).to_be_visible()
            parent=page.get_by_role("link",name="Open ↗").nth(0).get_attribute("href")
            app=page.get_by_role("link",name="Open ↗").nth(1).get_attribute("href")
            parent_page=browser.new_page(viewport={"width":430,"height":820})
            parent_page.on("pageerror",lambda e:errors.append(str(e)))
            parent_page.goto(base+parent)
            parent_page.locator("#student-phone").fill("+919812345678")
            parent_page.get_by_role("button",name="Complete onboarding form").click()
            expect(parent_page.get_by_role("heading",name="Thank you!")).to_be_visible()
            app_page=browser.new_page(viewport={"width":430,"height":820})
            app_page.on("pageerror",lambda e:errors.append(str(e)))
            app_page.goto(base+app)
            app_page.get_by_role("button",name="Simulate install & first open").click()
            app_page.get_by_role("button",name="Simulate first login").click()
            expect(app_page.get_by_role("heading",name="Are you preparing for a competitive exam?")).to_be_visible()
            app_page.get_by_role("button",name="No",exact=True).click()
            expect(app_page.get_by_role("heading",name="What would you most like to work on?")).to_be_visible()
            app_page.get_by_role("button",name="Health",exact=True).click()
            app_page.get_by_role("button",name="Sleep routine",exact=True).click()
            expect(app_page.get_by_role("heading",name="You're ready, Aarav Sharma!")).to_be_visible()
            page.get_by_role("button",name="Refresh",exact=True).click()
            expect(page.get_by_role("heading",name="Engagement")).to_be_visible()
            page.get_by_role("button",name="Simulate missed mentor").click()
            expect(page.get_by_text("mentor missed",exact=True).first).to_be_visible()
            app_page.get_by_role("button",name="Submit today's study log").click()
            expect(app_page.get_by_text("Today's study log: submitted",exact=False)).to_be_visible()
            page.locator('button[data-page="settings"]').click()
            page.locator("#c-max_reminders").fill("4")
            page.get_by_role("button",name="Save configuration").click()
            expect(page.get_by_text("Configuration saved")).to_be_visible()
            page.locator('button[data-page="tree"]').click()
            page.get_by_role("button",name="Publish new version").click()
            expect(page.get_by_text("Published question tree v2")).to_be_visible()
            page.locator('button[data-page="pipeline"]').click()
            page.get_by_role("button",name="Grant trial").click()
            page.locator("#e-parent_phone").fill("invalid")
            page.get_by_role("button",name="Start onboarding").click()
            expect(page.get_by_text("Demo Student 2",exact=True)).to_be_visible()
            page.locator('button[data-page="attention"]').click()
            expect(page.get_by_text("Invalid phone (use E.164)",exact=False)).to_be_visible()
            page.get_by_role("button",name="Acknowledge").first.click()
            expect(page.get_by_text("Case acknowledged")).to_be_visible()
            page.locator('button[data-page="outbox"]').click()
            page.locator("#outbox-filter").select_option("failed")
            expect(page.locator(".error-text").filter(has_text="Invalid phone (use E.164)").first).to_be_visible()
            assert not errors, errors
            print("Browser smoke passed: admin, payment/trial, quiet hours, form, app, branching, ops, config, history, engagement.")
        except Exception:
            Path("test-artifacts").mkdir(exist_ok=True)
            page.screenshot(path="test-artifacts/browser-failure.png",full_page=True)
            raise
        finally:browser.close()

if __name__=="__main__":
    with tempfile.TemporaryDirectory() as directory:
        engine=Engine(Path(directory)/"browser.sqlite3")
        server=ThreadingHTTPServer(("127.0.0.1",0),make_handler(engine))
        worker=threading.Thread(target=server.serve_forever,daemon=True);worker.start()
        try:run(f"http://127.0.0.1:{server.server_port}")
        finally:server.shutdown();server.server_close();worker.join()
