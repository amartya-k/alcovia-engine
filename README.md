# Alcovia · Zero-touch onboarding engine

A dependency-free Python 3.10+ prototype with SQLite, a transactional workflow/outbox, a background worker, and browser-based admin, parent and app experiences. Python must have the IANA Asia/Kolkata timezone (install `tzdata` on systems without it).

```sh
python3 server.py
# open http://127.0.0.1:8000 (default admin key: demo-admin)
python3 -m unittest discover -s tests -v
node --test tests/test_frontend.js # Node 18+
# Optional real-browser suite: see tests/README.md
```

**Demo:** Simulate payment; replay it; advance +4h (22:00 IST), then +10h (08:00 reminder); open the student's parent form and app simulator. Answer No to exam prep. Inspect the active pipeline, history, rules, and attention cases. Use a phone ending in 0000 for retry/fallback, or an email containing bounce. Restart with the same database to recover durable work. For a fresh demo use `--db fresh.sqlite3`.

**Assumptions:** stable student reference across triggers; signed mock payment webhook; delivery window [08:00,20:00) IST; three reminders per incomplete stage, then CRO escalation. First authenticated login (simulated) is activation evidence; first app-open alone is insufficient. Parent links expire after seven days. Question versions pin at login. Daily study checks and missed-mentor events demonstrate engagement. No LLM controls branching.

**Boundaries:** synthetic contacts and mock provider receipts only; no real APK, OTP, gateway, or messages. Local admin key is demo auth; production needs RBAC, encrypted secrets, real provider idempotency/reconciliation, HTTPS, and a PostgreSQL worker queue. Relative outbox links represent production absolute URLs. Set custom admin/webhook secrets before non-local binding. `--real-clock --db live.sqlite3` uses wall time.

**Hosted demo:** Deploy the included `render.yaml` Blueprint on Render (free web service with generated admin and webhook secrets). Free-instance restarts can reset SQLite demo data; this is a short-lived sandbox, not production storage.
