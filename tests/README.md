# Quality gates

Run from the repository root. Python standard-library unittest and Node 18+ are enough for the first two gates.

| Suite | Run | Coverage |
| --- | --- | --- |
| Domain, reliability and HTTP | `python3 -m unittest discover -s tests -v` | Enrollment/trial, concurrent replay, transaction rollback, persistence/restart, dispatch and quiet-hour limits, retries/bounces/fallback, token scope/expiry, signed webhook, pause/resume/resend, settings validation, versioned decision branches, engagement, access control, malformed payloads, burst load |
| Frontend rendering | `node --test tests/test_frontend.js` | Actual frontend rendering functions, safe escaping, search/filter, status and due dates, detail links, config, tree and all public screens |
| Full browser | `python3 -m pip install playwright && python3 -m playwright install chromium && python3 tests/browser_smoke.py` | Real Chromium clicks through payment, duplicate replay, clock, parent form, login and questions, study log, missed mentor, pause/resume/resend, configuration, trial, attention and filtering |
| Syntax | `node --check static/app.js` | JS parser |
| CI | `.github/workflows/tests.yml` | Python 3.10/3.12, Node tests, separate Chromium E2E job |

The tests use disposable databases, not credentials or real contacts. The scheduling matrix exercises 552 possible open/close-window pairs at 96 points each (52,992 cases), plus host timezone variations. The synthetic 300-student burst verifies 900 initial receipts and 600 reminder receipts after restart, a clean database integrity check, and no duplicates.

**Build-environment result:** 48 Python tests and 10 Node rendering tests passed, plus JavaScript syntax check. The Chromium executable was absent and downloading it was blocked by the environment (HTTP 403), so browser automation is provided but **not verified in this build environment**. Run the Chromium suite locally or in GitHub Actions before recording the Loom. This is not a production load/cross-browser benchmark; the messaging gateway and app identity are intentionally mocked.
