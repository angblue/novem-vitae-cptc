# Novem Vitae CPTC Exam Prep — standalone web app

Backend: FastAPI (`server.py`), SQLite (`cptc.db`), question bank
(`questions.json`, 175 questions). The frontend lives in `static/`
and is served at `/`; the Novi cat image is served at `/novi-cat.webp`.

## Status (Nov 29, 2026)

The app is complete and tested end-to-end on this VM, including a live
Socratic reply from Novi via the stored Anthropic connector key. It is
**not yet publicly hosted** — see "Deploy" below. On this VM the tutor
works through the `custom.anthropic` connector surrogate (no raw key
needed). The connector now holds a NEW never-expiring key (stored
Nov 29, 2026), so the tutor on this VM has no expiry date. On any
other host the tutor needs a real key (see below).

## Seat codes already issued (in cptc.db, unused)

- Jack Poynton — `NV-846VN-WMND6` (jack@bluecatconsulting.onmicrosoft.com)
- Angela Blue — `NV-WLTFD-WG6HF` (angelablue22@outlook.com)

## Deploy (public hosting)

The app is a standard Python web app (FastAPI + SQLite). Deploy it to
any host that runs Python. Fastest path — Render (free tier):

1. Push this folder to a GitHub repo.
2. In Render: New > Blueprint, point it at the repo (`render.yaml`
   creates the web service). Or New > Web Service, build command
   `pip install -r requirements.txt`, start command
   `uvicorn server:app --host 0.0.0.0 --port $PORT`.
3. Set the env var `ANTHROPIC_API_KEY` in the Render dashboard to a
   **fresh Anthropic API key** (create one at console.anthropic.com).
   The connector on this VM now holds a NEW never-expiring key (stored
   Nov 29, 2026, replacing the old one that expired Dec 29, 2026), and
   the tutor works on this VM through that connector surrogate — but
   the raw value of that key is NOT retrievable from the connector, so
   it cannot be copied to Render. For an external host, use the raw
   key value Angela saved when she created the key, or create a second
   key in the Console for the host. Until a real key is set, the tutor
   will show "Novi isn't connected right now". No key is ever in
   client-side code.
4. Optionally set `ADMIN_KEY` (any secret) to enable
   `POST /api/admin/issue-code` for issuing more seat codes.
5. Render gives a public URL (e.g. https://novem-vitae-cptc.onrender.com).
   Jack and Angela sign up there with the seat codes above.

A `Dockerfile` is included for Railway / Fly.io / Docker-based hosts
(same env vars: `ANTHROPIC_API_KEY`, `ADMIN_KEY`).

**Database note:** the app uses SQLite (`cptc.db`). On Render's free
tier the disk is ephemeral — user accounts and progress are lost if the
service restarts or redeploys. For production, attach a Render
persistent disk (paid) or switch the app to a hosted Postgres. For
initial testing with Jack, the ephemeral DB is acceptable (re-issue
seat codes if the service ever resets).

## Run (local / this VM)

```bash
venv/bin/uvicorn server:app --host 0.0.0.0 --port 8000
```

Then open http://localhost:8000/ (or the server's LAN address on port 8000).

## Environment variables

- `ANTHROPIC_API_KEY` — fallback key for the Novi tutor. The tutor
  first tries the `custom.anthropic` connector surrogate; if that fails
  (or isn't available) it falls back to this env var. The key is never
  in any client-side file.
- `ADMIN_KEY` — enables `POST /api/admin/issue-code`. If unset, the
  admin endpoint returns 403 `admin disabled`.

## Seat codes

A seat code (`NV-XXXXX-XXXXX`) is single-use and buys a 4-calendar-month
seat from the signup date. Issue one with:

```bash
venv/bin/python issue_code.py --note "Name email@example.com"
```

It prints the code. (Or `POST /api/admin/issue-code` with
`{"adminKey": "...", "note": "..."}` when `ADMIN_KEY` is set.)

## API (all JSON)

- `GET /api/health` → `{ok, tutor: "connected"|"not_connected", questions: 175}`
- `POST /api/signup {email, password, seatCode}` → `{ok, token, email, seatEnd}`
- `POST /api/signin {email, password}` → `{ok, token, email, seatEnd, seatActive}`
- `POST /api/signout` (Bearer token) → `{ok}`
- `GET /api/me` (Bearer) → `{ok, email, seatEnd, seatActive}`
- `GET /api/questions` (Bearer, active seat) → questions **without**
  answers, rationales, or sources
- `POST /api/answer {questionId, pick, attempt}` (Bearer, active seat) →
  scoring is first-attempt only: attempt 1 records the result (right =
  correct, wrong = a miss counted toward cram mode) and reveals nothing
  if wrong; attempt 2 reveals the correct index, rationale, and source
  but never changes the score — a correct retry still counts as a miss
- `GET /api/progress` (Bearer) → totals, per-domain answered/first-try
  correct, and `missedQuestions` (every question ever missed on a first
  attempt, with per-question `misses`/`attempts`, most-missed first) for
  the missed-questions cram mode
- `POST /api/tutor {questionId, messages}` (Bearer, active seat) → Novi,
  the Socratic tutor cat (Claude). Never reveals the answer or rationale.

## Stripe seat-code automation (Dec 16, 2026)
POST /api/stripe/webhook verifies Stripe signature (STRIPE_WEBHOOK_SECRET),
on checkout.session.completed issues one seat code idempotently by session
id, records stripe_fulfillments, emails buyer via Resend (RESEND_API_KEY,
EMAIL_FROM) or SMTP_* env. No transport = pending_no_transport, visible via
POST /api/admin/fulfillments (ADMIN_KEY). Stripe webhook endpoint:
https://novem-vitae-cptc.onrender.com/api/stripe/webhook, event
checkout.session.completed only.
