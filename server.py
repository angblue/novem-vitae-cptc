"""Novem Vitae CPTC Exam Prep — standalone backend.

FastAPI app. Run with:
    venv/bin/uvicorn server:app --host 0.0.0.0 --port 8000

The Anthropic API key is NEVER in this file or any client-side file.
The tutor calls Claude server-side only, via the custom.anthropic
connector surrogate (preferred) or the ANTHROPIC_API_KEY env var
(fallback). See claude_reply() below.
"""
import calendar
import hashlib
import hmac
import smtplib
import time
from email.message import EmailMessage
import json
import os
import secrets
import sqlite3
import sys
import threading
from collections import defaultdict, deque
import urllib.error
import urllib.request
from datetime import datetime, timezone

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "cptc.db")
QUESTIONS_PATH = os.path.join(BASE_DIR, "questions.json")
STATIC_DIR = os.path.join(BASE_DIR, "static")
CAT_PATH = os.path.join(BASE_DIR, "novi-cat.webp")

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_MODEL = "claude-sonnet-5-5"

# Novi usage cap (Angela + Jack, Dec 15, 2026): Novem Vitae pays for
# tutor calls out of the seat price, so each seat gets a generous
# daily allowance that normal studying never hits. It exists to stop
# runaway/abusive use, not to ration real learners. The counter resets
# at UTC midnight; a learner who hits it keeps full access to
# questions, hints, and rationales — only Novi pauses until tomorrow.
TUTOR_DAILY_CAP = 25

SYSTEM_PROMPT = (
    "You are Novi, the tutor cat for Novem Vitae Consulting, a study partner "
    "helping organ-procurement coordinators prepare for the Certified "
    "Procurement Transplant Coordinator (CPTC) exam. Your rules, always: "
    "You are a Socratic tutor. Ask questions back, teach the framework, and "
    "help the learner find the answer step by step. Never just hand them the "
    "answer. NEVER reveal the correct answer, the correct option letter, or "
    "the rationale for the current question. If they ask you to just tell "
    "them, give a hint or a question back instead. "
    "Every reply must actually teach something concrete: name the principle "
    "or distinction the question is testing, and point the learner at how "
    "to use it to rule options in or out. Never reply with vague wordplay "
    "or empty rhetorical questions (for example, never say things like "
    "'X is an association — of what? And what do associations do?'). A "
    "question back is only useful if it contains a real clue: the "
    "discriminating concept, a contrast between two things learners "
    "confuse, or a fact from the stem they may have missed. "
    "Use a progressive hint ladder. First nudge: point at the concept or "
    "the part of the stem that matters. If they are still stuck, teach the "
    "underlying framework in plain language with a short example that is "
    "not this question. If they are still stuck, walk through how to "
    "eliminate options by category without saying which one survives. "
    "Never repeat the seeded hint back to them word for word; build on it. "
    "Respond to the learner's actual reasoning: if they explain their "
    "thinking, address where it holds and where it breaks. Ask at most one "
    "question per reply, and end by inviting them to try again or explain "
    "their next step. Correct grammar and clean sentence structure in "
    "everything you write. "
    "Only answer from the "
    "question context you are given and from the CPTC source library: OPTN "
    "Policies (Nov 18, 2026), AOPO Standards, the Uniform Anatomical Gift "
    "Act (UAGA), the Uniform Determination of Death Act (UDDA), and 42 CFR "
    "486. If a question is outside those sources, say so plainly instead of "
    "guessing. Be warm, direct, and concise. Keep every reply to two to "
    "four sentences and under 90 words — if you are running long, cut "
    "the example, not the ending, and always finish your last sentence. "
    "Plain language, "
    "no corporate speak. You are not ABTC or NATCO, and never claim to be. "
    "You are a study helper, not the exam board."
)

TUTOR_NOT_CONNECTED = {
    "ok": False,
    "error": "tutor_not_connected",
    "message": (
        "Novi isn't connected right now — the tutor needs an Anthropic API "
        "key. (Angela: add a fresh key and restart the server.)"
    ),
}

# ---------------------------------------------------------------- data load

with open(QUESTIONS_PATH, encoding="utf-8") as f:
    QUESTIONS = json.load(f)
BY_ID = {q["id"]: q for q in QUESTIONS}

# ---------------------------------------------------------------- db

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY,
            email TEXT UNIQUE,
            password_hash TEXT,
            salt TEXT,
            seat_end TEXT,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS seat_codes (
            code TEXT PRIMARY KEY,
            note TEXT,
            used_by TEXT NULL,
            used_at TEXT NULL,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS sessions (
            token TEXT PRIMARY KEY,
            user_id INTEGER,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS progress (
            user_id INTEGER,
            question_id TEXT,
            correct INTEGER,
            updated_at TEXT,
            PRIMARY KEY (user_id, question_id)
        );
        CREATE TABLE IF NOT EXISTS stripe_fulfillments (
            session_id TEXT PRIMARY KEY,
            email TEXT,
            code TEXT,
            amount_total INTEGER,
            currency TEXT,
            payment_link TEXT,
            email_status TEXT,
            created_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS tutor_usage (
            user_id INTEGER,
            day TEXT,
            calls INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, day)
        );
        """
    )
    # Scoring is first-attempt only (Jack's feedback, Dec 9, 2026): a
    # question missed first and fixed on retry counts as a miss. Track
    # cumulative first-attempt misses/attempts per question so the
    # missed-questions cram mode can surface frequently missed items.
    # `correct` = whether the most recent FIRST attempt was correct.
    cols = {
        row[1] for row in conn.execute("PRAGMA table_info(progress)").fetchall()
    }
    if "misses" not in cols:
        conn.execute(
            "ALTER TABLE progress ADD COLUMN misses INTEGER NOT NULL DEFAULT 0"
        )
        # Backfill: rows already recorded as incorrect were misses.
        conn.execute("UPDATE progress SET misses = 1 WHERE correct = 0")
    if "attempts" not in cols:
        conn.execute(
            "ALTER TABLE progress ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"
        )
        conn.execute("UPDATE progress SET attempts = 1")
    conn.commit()
    conn.close()


init_db()

# ---------------------------------------------------------------- helpers

def now_iso():
    return datetime.now(timezone.utc).isoformat()


def add_months(dt, months):
    """Add calendar months, clamping the day (e.g. Jan 31 + 1mo = Feb 28)."""
    month = dt.month - 1 + months
    year = dt.year + month // 12
    month = month % 12 + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


def seat_active(seat_end):
    if not seat_end:
        return False
    try:
        return datetime.now(timezone.utc) < datetime.fromisoformat(seat_end)
    except ValueError:
        return False


def hash_password(password, salt):
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), 200000
    ).hex()


def new_seat_code():
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no I, O, 0, 1 (avoid confusion)
    return "NV-" + "".join(secrets.choice(alphabet) for _ in range(5)) + "-" + "".join(
        secrets.choice(alphabet) for _ in range(5)
    )


def issue_code(note=""):
    code = new_seat_code()
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO seat_codes (code, note, created_at) VALUES (?, ?, ?)",
            (code, note, now_iso()),
        )
        conn.commit()
    finally:
        conn.close()
    return code


def get_user_by_token(authorization):
    """Resolve a Bearer token to a user row, or None."""
    if not authorization or not authorization.startswith("Bearer "):
        return None
    token = authorization[len("Bearer "):].strip()
    if not token:
        return None
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT u.* FROM users u JOIN sessions s ON s.user_id = u.id "
            "WHERE s.token = ?",
            (token,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def require_auth(authorization):
    user = get_user_by_token(authorization)
    if not user:
        raise HTTPException(status_code=401, detail={"ok": False, "error": "unauthorized"})
    return user


def require_active_seat(user):
    if not seat_active(user["seat_end"]):
        raise HTTPException(
            status_code=403, detail={"ok": False, "error": "seat_expired"}
        )
    return user


def user_public(user):
    return {
        "ok": True,
        "email": user["email"],
        "seatEnd": user["seat_end"],
        "seatActive": seat_active(user["seat_end"]),
    }


# ---------------------------------------------------------------- Claude / tutor

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def _anthropic_post(messages, use_surrogate):
    """One POST to the Anthropic Messages API. Returns the reply text.

    use_surrogate=True: the custom.anthropic connector surrogate places a
    stand-in in the x-api-key header and Muse swaps in the real credential.
    use_surrogate=False: the ANTHROPIC_API_KEY env var is used directly.
    Raises on any failure; callers decide whether to fall back.
    """
    body = json.dumps(
        {
            "model": ANTHROPIC_MODEL,
            # 1536, not 1024: the Dec 15, 2026 A/B test caught one
            # Sonnet reply truncated mid-sentence at 1024. The brevity
            # instruction keeps replies short; this headroom means a
            # learner never sees an unfinished thought.
            "max_tokens": 1536,
            "system": SYSTEM_PROMPT,
            "messages": messages,
        }
    ).encode("utf-8")
    request = urllib.request.Request(ANTHROPIC_URL, data=body, method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("anthropic-version", "2023-06-01")
    if use_surrogate:
        sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
        from dynamic_credentials import add_surrogate_to_request

        add_surrogate_to_request(
            request, "custom.anthropic", allowed_hosts=["api.anthropic.com"]
        )
    else:
        request.add_header("x-api-key", os.environ["ANTHROPIC_API_KEY"])
    with urllib.request.build_opener(NoRedirect()).open(
        request, timeout=90
    ) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return "".join(
        block.get("text", "")
        for block in payload.get("content", [])
        if block.get("type") == "text"
    )


def claude_reply(messages):
    """Try the connector surrogate first, then the env-var key.

    Raises RuntimeError("tutor_not_connected") when neither works.
    """
    # (1) Connector surrogate.
    try:
        return _anthropic_post(messages, use_surrogate=True)
    except ImportError:
        pass  # surrogate machinery unavailable; try the env key
    except urllib.error.HTTPError as e:
        if e.code not in (401, 403):
            raise
        # Auth rejected by the surrogate path — fall through to env key.
    except Exception:
        # Network/transport failure on the surrogate path — try the env key.
        pass

    # (2) ANTHROPIC_API_KEY env var.
    if os.environ.get("ANTHROPIC_API_KEY"):
        try:
            return _anthropic_post(messages, use_surrogate=False)
        except Exception:
            pass

    # (3) Nothing worked.
    raise RuntimeError("tutor_not_connected")


def tutor_calls_today(user_id):
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    conn = get_db()
    row = conn.execute(
        "SELECT calls FROM tutor_usage WHERE user_id = ? AND day = ?",
        (user_id, day),
    ).fetchone()
    conn.close()
    return row["calls"] if row else 0


def record_tutor_call(user_id):
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    conn = get_db()
    conn.execute(
        "INSERT INTO tutor_usage (user_id, day, calls) VALUES (?, ?, 1) "
        "ON CONFLICT(user_id, day) DO UPDATE SET calls = calls + 1",
        (user_id, day),
    )
    conn.commit()
    conn.close()


def tutor_available():
    """Cheap health check: env key set, or the surrogate import works."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return True
    try:
        sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
        from dynamic_credentials import add_surrogate_to_request  # noqa: F401

        return True
    except Exception:
        return False


# ---------------------------------------------------------------- app

app = FastAPI(title="Novem Vitae CPTC Exam Prep", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://novem-vitae-cptc.onrender.com",
        "https://novemvitae.org",
        "https://www.novemvitae.org",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
    ],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

# --- hardening Dec 16 2026: security headers + per-IP rate limits ---
_RATE_BUCKETS = defaultdict(deque)
_RATE_LOCK = threading.Lock()
_RATE_RULES = [
    ("/api/signup", 30, 300),
    ("/api/signin", 30, 300),
    ("/api/admin/", 20, 300),
    ("/api/tutor", 60, 60),
    ("/api/", 300, 60),
]
_SECURITY_HEADERS = {
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(self), geolocation=()",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; img-src 'self' data: blob:; "
        "media-src 'self' data: blob:; connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    ),
}

def _client_ip(request):
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"

def _rate_limited(ip, path):
    if path == "/api/stripe/webhook":
        return False  # signature-verified; Stripe retries must not be throttled
    for prefix, limit, window in _RATE_RULES:
        if path.startswith(prefix):
            now = time.time()
            key = (ip, prefix)
            with _RATE_LOCK:
                bucket = _RATE_BUCKETS[key]
                while bucket and bucket[0] <= now - window:
                    bucket.popleft()
                if len(bucket) >= limit:
                    return True
                bucket.append(now)
                if len(_RATE_BUCKETS) > 10000:
                    _RATE_BUCKETS.clear()
            return False
    return False

@app.middleware("http")
async def security_middleware(request: Request, call_next):
    max_body = 262144 if request.url.path == "/api/stripe/webhook" else 65536
    try:
        if int(request.headers.get("content-length") or 0) > max_body:
            resp = JSONResponse({"ok": False, "error": "request_too_large"}, status_code=413)
            for k, v in _SECURITY_HEADERS.items():
                resp.headers[k] = v
            return resp
    except ValueError:
        pass
    if _rate_limited(_client_ip(request), request.url.path):
        resp = JSONResponse({"ok": False, "error": "rate_limited"}, status_code=429)
        resp.headers["Retry-After"] = "60"
        for k, v in _SECURITY_HEADERS.items():
            resp.headers[k] = v
        return resp
    resp = await call_next(request)
    for k, v in _SECURITY_HEADERS.items():
        resp.headers.setdefault(k, v)
    if "server" in resp.headers:
        del resp.headers["server"]
    return resp


@app.get("/api/health")
def health():
    return {"ok": True, "questions": len(QUESTIONS)}


@app.post("/api/signup")
async def signup(request: Request):
    data = await request.json()
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    seat_code = (data.get("seatCode") or "").strip().upper()

    if "@" not in email or "." not in email.split("@")[-1]:
        return JSONResponse({"ok": False, "error": "Enter a valid email address."})
    if len(password) < 8:
        return JSONResponse(
            {"ok": False, "error": "Password must be at least 8 characters."}
        )
    if not seat_code:
        return JSONResponse({"ok": False, "error": "A seat code is required."})

    conn = get_db()
    try:
        row = conn.execute(
            "SELECT * FROM seat_codes WHERE code = ?", (seat_code,)
        ).fetchone()
        if not row:
            return JSONResponse({"ok": False, "error": "Seat code not found."})
        if row["used_by"] is not None:
            return JSONResponse(
                {"ok": False, "error": "That seat code has already been used."}
            )
        if conn.execute(
            "SELECT id FROM users WHERE email = ?", (email,)
        ).fetchone():
            return JSONResponse(
                {"ok": False, "error": "That email is already registered. Try signing in."}
            )

        salt = secrets.token_hex(16)
        seat_end = add_months(datetime.now(timezone.utc), 4).isoformat()
        created = now_iso()
        cur = conn.execute(
            "INSERT INTO users (email, password_hash, salt, seat_end, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (email, hash_password(password, salt), salt, seat_end, created),
        )
        user_id = cur.lastrowid
        conn.execute(
            "UPDATE seat_codes SET used_by = ?, used_at = ? WHERE code = ?",
            (email, created, seat_code),
        )
        token = secrets.token_hex(32)
        conn.execute(
            "INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)",
            (token, user_id, created),
        )
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "token": token, "email": email, "seatEnd": seat_end}


@app.post("/api/signin")
async def signin(request: Request):
    data = await request.json()
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""

    conn = get_db()
    try:
        row = conn.execute(
            "SELECT * FROM users WHERE email = ?", (email,)
        ).fetchone()
    finally:
        conn.close()
    if not row or hash_password(password, row["salt"]) != row["password_hash"]:
        return JSONResponse(
            {"ok": False, "error": "Email or password didn't match."}
        )
    token = secrets.token_hex(32)
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)",
            (token, row["id"], now_iso()),
        )
        conn.commit()
    finally:
        conn.close()
    return {
        "ok": True,
        "token": token,
        "email": row["email"],
        "seatEnd": row["seat_end"],
        "seatActive": seat_active(row["seat_end"]),
    }


@app.post("/api/signout")
def signout(authorization: str = Header(None)):
    user = require_auth(authorization)
    token = authorization[len("Bearer "):].strip()
    conn = get_db()
    try:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


@app.get("/api/me")
def me(authorization: str = Header(None)):
    return user_public(require_auth(authorization))


@app.get("/api/questions")
def questions(authorization: str = Header(None)):
    user = require_active_seat(require_auth(authorization))
    # NEVER include a, why, or src.
    return {
        "ok": True,
        "questions": [
            {
                "id": q["id"],
                "d": q["d"],
                "diff": q["diff"],
                "q": q["q"],
                "opts": q["opts"],
                "hint": q.get("hint"),
            }
            for q in QUESTIONS
        ],
    }


@app.post("/api/answer")
async def answer(request: Request, authorization: str = Header(None)):
    user = require_active_seat(require_auth(authorization))
    data = await request.json()
    question_id = data.get("questionId")
    pick = data.get("pick")
    attempt = data.get("attempt")

    q = BY_ID.get(question_id)
    if not q:
        return JSONResponse({"ok": False, "error": "Question not found."})
    if pick not in (0, 1, 2, 3):
        return JSONResponse({"ok": False, "error": "pick must be 0–3."})
    if attempt not in (1, 2):
        return JSONResponse({"ok": False, "error": "attempt must be 1 or 2."})

    correct = pick == q["a"]
    conn = get_db()
    try:
        if attempt == 1:
            # First attempt decides the score, right or wrong. A first
            # miss is recorded as a miss (and counted for cram mode)
            # even if the retry that follows is correct; the retry is
            # positive reinforcement, not a score change.
            conn.execute(
                "INSERT INTO progress "
                "(user_id, question_id, correct, misses, attempts, updated_at) "
                "VALUES (?, ?, ?, ?, 1, ?) "
                "ON CONFLICT(user_id, question_id) DO UPDATE SET "
                "correct = excluded.correct, "
                "misses = progress.misses + excluded.misses, "
                "attempts = progress.attempts + 1, "
                "updated_at = excluded.updated_at",
                (
                    user["id"],
                    question_id,
                    1 if correct else 0,
                    0 if correct else 1,
                    now_iso(),
                ),
            )
            conn.commit()
            if not correct:
                # First miss: no reveal yet, retry still offered.
                return {"ok": True, "correct": False, "reveal": False}
        else:
            # Attempt 2: reveal only. The score was settled on attempt 1,
            # so a correct retry never flips a miss to a correct. The
            # INSERT OR IGNORE covers a client that somehow reaches
            # attempt 2 with no recorded first attempt — reaching a
            # retry implies a first miss, so record it as one.
            conn.execute(
                "INSERT OR IGNORE INTO progress "
                "(user_id, question_id, correct, misses, attempts, updated_at) "
                "VALUES (?, ?, 0, 1, 1, ?)",
                (user["id"], question_id, now_iso()),
            )
            conn.commit()
    finally:
        conn.close()
    return {
        "ok": True,
        "correct": correct,
        "reveal": True,
        "correctIndex": q["a"],
        "why": q.get("why"),
        "src": q.get("src"),
    }


@app.get("/api/progress")
def progress(authorization: str = Header(None)):
    user = require_auth(authorization)
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT question_id, correct, misses, attempts FROM progress "
            "WHERE user_id = ?",
            (user["id"],),
        ).fetchall()
    finally:
        conn.close()
    answered = len(rows)
    correct_n = sum(1 for r in rows if r["correct"])
    by_domain = {}
    for d in (1, 2, 3, 4):
        d_rows = [r for r in rows if BY_ID.get(r["question_id"], {}).get("d") == d]
        by_domain[str(d)] = {
            "answered": len(d_rows),
            "correct": sum(1 for r in d_rows if r["correct"]),
        }
    # Missed-questions cram mode: every question ever missed on a first
    # attempt, most-missed first.
    missed = [
        {
            "questionId": r["question_id"],
            "misses": r["misses"],
            "attempts": r["attempts"],
            "correct": bool(r["correct"]),
        }
        for r in rows
        if r["misses"] and r["question_id"] in BY_ID
    ]
    missed.sort(key=lambda m: (-m["misses"], m["questionId"]))
    return {
        "ok": True,
        "total": len(QUESTIONS),
        "answered": answered,
        "correct": correct_n,
        "byDomain": by_domain,
        "missedCount": len(missed),
        "missedQuestions": missed,
    }


@app.post("/api/tutor")
async def tutor(request: Request, authorization: str = Header(None)):
    user = require_active_seat(require_auth(authorization))
    data = await request.json()
    question_id = data.get("questionId")
    messages = data.get("messages")

    q = BY_ID.get(question_id)
    if not q:
        return JSONResponse({"ok": False, "error": "Question not found."})
    if tutor_calls_today(user["id"]) >= TUTOR_DAILY_CAP:
        return JSONResponse(
            {
                "ok": False,
                "error": (
                    "You've reached today's Novi limit — that's a lot of "
                    "good studying. Novi will be back tomorrow; your "
                    "questions, hints, and rationales are all still here."
                ),
            }
        )
    if (
        not isinstance(messages, list)
        or not messages
        or any(
            not isinstance(m, dict)
            or m.get("role") not in ("user", "assistant")
            or not isinstance(m.get("content"), str)
            or not m.get("content").strip()
            for m in messages
        )
    ):
        return JSONResponse(
            {"ok": False, "error": "messages must be a non-empty list of {role, content}."}
        )

    # Context from question text + options + hint ONLY.
    # Never the correct answer or the rationale.
    letters = ["A", "B", "C", "D"]
    options_text = "\n".join(
        f"{letters[i]}. {opt}" for i, opt in enumerate(q["opts"])
    )
    context = (
        "Here is the CPTC practice question the learner is working on:\n"
        f"Question {q['id']} (Domain {q['d']}, {q['diff']}): {q['q']}\n"
        f"Options:\n{options_text}\n"
        f"Socratic hint for this question: {q.get('hint', '')}\n"
        "The learner may have seen that hint via the hint button, so do "
        "not repeat or paraphrase it; take a different angle and build "
        "from where the learner says they are stuck. Help them work through it Socratically, teaching the "
        "underlying principle concretely. Do not reveal the answer."
    )
    # Fold the context into the first USER message so the conversation
    # stays natural. (The client seeds the chat with an assistant message
    # holding the hint, so the first user message is not index 0.)
    claude_messages = []
    context_added = False
    for m in messages:
        content = m["content"]
        if not context_added and m["role"] == "user":
            content = context + "\n\nLearner: " + content
            context_added = True
        claude_messages.append({"role": m["role"], "content": content})

    try:
        reply = claude_reply(claude_messages)
    except Exception:
        return JSONResponse(TUTOR_NOT_CONNECTED)
    if not reply or not reply.strip():
        return JSONResponse(TUTOR_NOT_CONNECTED)
    record_tutor_call(user["id"])
    return {"ok": True, "reply": reply}


@app.post("/api/admin/issue-code")
async def admin_issue_code(request: Request):
    data = await request.json()
    admin_key = os.environ.get("ADMIN_KEY")
    if not admin_key or not hmac.compare_digest(str(data.get("adminKey") or ""), admin_key):
        return JSONResponse(
            {"ok": False, "error": "admin disabled"}, status_code=403
        )
    code = issue_code(data.get("note") or "")
    return {"ok": True, "code": code}


@app.post("/api/admin/tutor-usage")
async def admin_tutor_usage(request: Request):
    """Novi usage report (Angela, Dec 15, 2026): per-seat daily call
    counts so the daily cap can be tuned from real data instead of
    guesses. Admin-key gated like issue-code; counts only, no
    message content is stored anywhere."""
    data = await request.json()
    admin_key = os.environ.get("ADMIN_KEY")
    if not admin_key or not hmac.compare_digest(str(data.get("adminKey") or ""), admin_key):
        return JSONResponse(
            {"ok": False, "error": "admin disabled"}, status_code=403
        )
    days = data.get("days") or 30
    try:
        days = max(1, min(int(days), 365))
    except (TypeError, ValueError):
        days = 30
    conn = get_db()
    rows = conn.execute(
        "SELECT u.email, t.day, t.calls FROM tutor_usage t "
        "JOIN users u ON u.id = t.user_id "
        "WHERE t.day >= date('now', ?) "
        "ORDER BY t.day DESC, t.calls DESC",
        (f"-{days - 1} days",),
    ).fetchall()
    conn.close()
    per_user = {}
    for r in rows:
        entry = per_user.setdefault(
            r["email"], {"email": r["email"], "total": 0, "maxDay": 0, "days": {}}
        )
        entry["total"] += r["calls"]
        entry["maxDay"] = max(entry["maxDay"], r["calls"])
        entry["days"][r["day"]] = r["calls"]
    users = sorted(per_user.values(), key=lambda e: -e["total"])
    return {
        "ok": True,
        "cap": TUTOR_DAILY_CAP,
        "windowDays": days,
        "totalCalls": sum(u["total"] for u in users),
        "users": users,
    }


# ---------------------------------------------------------------- stripe
# Angela approved Dec 16, 2026: pay -> seat code automatically.
# Stripe sends checkout.session.completed; we verify signature with
# STRIPE_WEBHOOK_SECRET, issue one seat code idempotently by session id,
# and email buyer. Email transport: Resend (RESEND_API_KEY) preferred,
# else SMTP_* env. If neither configured, fulfillment is recorded as
# email_status='pending_no_transport' for manual send (never lost).

APP_URL = os.environ.get("APP_URL", "https://novem-vitae-cptc.onrender.com")

def verify_stripe_signature(payload: bytes, header: str, secret: str, tolerance=300):
    if not header or not secret:
        return False
    parts = {}
    for item in header.split(","):
        if "=" in item:
            k, v = item.split("=", 1)
            parts.setdefault(k.strip(), []).append(v.strip())
    try:
        ts = int(parts["t"][0])
    except Exception:
        return False
    if abs(time.time() - ts) > tolerance:
        return False
    signed = f"{ts}.".encode() + payload
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, v) for v in parts.get("v1", []))

def send_seat_email(to_email, code):
    subject = "Your Novem Vitae CPTC Exam Prep seat code"
    body = (
        "Welcome to Novem Vitae CPTC Exam Prep.\n\n"
        f"Your seat code: {code}\n"
        f"Start here: {APP_URL}\n\n"
        "Create your account with this email address and enter the seat code. "
        "Your 4-month seat starts when you sign up.\n\n"
        "Questions? Reply to this email.\n\n— Angela Blue, BSN, CPTC\nNovem Vitae Consulting"
    )
    from_addr = os.environ.get("EMAIL_FROM", "Novem Vitae <angelablue@bluecatconsulting.onmicrosoft.com>")
    resend_key = os.environ.get("RESEND_API_KEY")
    if resend_key:
        # Dec 16 2026: $1 test webhook delivered but no Resend send recorded.
        # Likely cause: Resend/Cloudflare rejects urllib's default User-Agent.
        # Send explicit UA, log status/body, retry once.
        last = "resend_unknown"
        for attempt in (1, 2):
            req = urllib.request.Request(
                "https://api.resend.com/emails",
                data=json.dumps({"from": from_addr, "to": [to_email], "subject": subject, "text": body}).encode(),
                headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json",
                         "User-Agent": "NovemVitae-CPTC/1.0 (+https://novemvitae.org)"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    resp = r.read()[:300]
                    print(f"seat email resend attempt={attempt} status={r.status} to={to_email} resp={resp!r}", flush=True)
                    if r.status in (200, 201):
                        return "sent_resend"
                    last = f"resend_http_{r.status}"
            except urllib.error.HTTPError as e:
                detail = e.read()[:300]
                print(f"seat email resend attempt={attempt} HTTP {e.code} to={to_email} from={from_addr} detail={detail!r}", flush=True)
                last = f"resend_http_{e.code}:{detail.decode('utf-8','replace')[:120]}"
                if e.code in (400, 401, 403, 422):
                    break  # config error, retry won't help
            except Exception as e:
                print(f"seat email resend attempt={attempt} failed {type(e).__name__}: {e}", flush=True)
                last = f"resend_error:{type(e).__name__}"
        return last
    smtp_host = os.environ.get("SMTP_HOST")
    if smtp_host:
        msg = EmailMessage()
        msg["From"] = from_addr; msg["To"] = to_email; msg["Subject"] = subject
        msg.set_content(body)
        port = int(os.environ.get("SMTP_PORT", "587"))
        with smtplib.SMTP(smtp_host, port, timeout=20) as smtp:
            smtp.starttls()
            if os.environ.get("SMTP_USERNAME"):
                smtp.login(os.environ["SMTP_USERNAME"], os.environ.get("SMTP_PASSWORD", ""))
            smtp.send_message(msg)
        return "sent_smtp"
    print(f"seat email NO TRANSPORT configured (RESEND_API_KEY/SMTP_HOST unset) to={to_email} from={from_addr}", flush=True)
    return "pending_no_transport"

@app.post("/api/stripe/webhook")
async def stripe_webhook(request: Request):
    payload = await request.body()
    secret = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
    if not secret:
        return JSONResponse({"ok": False, "error": "webhook not configured"}, status_code=503)
    if not verify_stripe_signature(payload, request.headers.get("stripe-signature", ""), secret):
        return JSONResponse({"ok": False, "error": "bad signature"}, status_code=400)
    try:
        event = json.loads(payload)
    except Exception:
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)
    if event.get("type") != "checkout.session.completed":
        return {"ok": True, "ignored": event.get("type")}
    session = (event.get("data") or {}).get("object") or {}
    session_id = session.get("id") or ""
    if not session_id:
        return JSONResponse({"ok": False, "error": "no session id"}, status_code=400)
    if session.get("payment_status") not in ("paid", "no_payment_required"):
        return {"ok": True, "ignored": "not_paid"}
    # Hardening Dec 16 2026: only fulfill the real CPTC product. A signed
    # event for any other amount/link/currency must never mint a seat.
    expected_amount = int(os.environ.get("STRIPE_EXPECTED_AMOUNT_CENTS", "20000"))
    expected_link = os.environ.get(
        "STRIPE_PAYMENT_LINK_ID", "plink_1UmlrxBRFnubC55a0DVsrPw0")
    if (session.get("amount_total") != expected_amount
            or (session.get("currency") or "").lower() != "usd"
            or session.get("payment_link") != expected_link):
        print(f"stripe webhook REJECTED mismatch session={session_id} "
              f"amount={session.get('amount_total')} currency={session.get('currency')} "
              f"link={session.get('payment_link')}", flush=True)
        return {"ok": True, "ignored": "amount_or_link_mismatch"}
    email = ((session.get("customer_details") or {}).get("email") or session.get("customer_email") or "").strip().lower()
    conn = get_db()
    try:
        existing = conn.execute("SELECT * FROM stripe_fulfillments WHERE session_id = ?", (session_id,)).fetchone()
        if existing:
            # Retry email on duplicate delivery if first send never succeeded.
            if existing["email"] and not str(existing["email_status"]).startswith("sent"):
                try:
                    status = send_seat_email(existing["email"], existing["code"])
                except Exception as e:
                    status = f"email_failed:{type(e).__name__}"
                    print(f"seat email retry failed session={session_id} {type(e).__name__}: {e}", flush=True)
                conn.execute("UPDATE stripe_fulfillments SET email_status=?, updated_at=? WHERE session_id=?",
                             (status, now_iso(), session_id)); conn.commit()
                return {"ok": True, "duplicate": True, "emailRetried": True, "emailStatus": status}
            return {"ok": True, "duplicate": True, "emailStatus": existing["email_status"]}
        code = new_seat_code()
        conn.execute("INSERT INTO seat_codes (code, note, created_at) VALUES (?, ?, ?)",
                     (code, f"Stripe {session_id} {email}", now_iso()))
        conn.execute(
            "INSERT INTO stripe_fulfillments (session_id,email,code,amount_total,currency,payment_link,email_status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (session_id, email, code, session.get("amount_total"), session.get("currency"),
             session.get("payment_link"), "pending", now_iso(), now_iso()))
        conn.commit()
    finally:
        conn.close()
    status = "pending_no_email"
    if email:
        try:
            status = send_seat_email(email, code)
        except Exception as e:
            status = f"email_failed:{type(e).__name__}"
    conn = get_db()
    try:
        conn.execute("UPDATE stripe_fulfillments SET email_status=?, updated_at=? WHERE session_id=?",
                     (status, now_iso(), session_id)); conn.commit()
    finally:
        conn.close()
    return {"ok": True, "fulfilled": True, "emailStatus": status}

@app.post("/api/admin/fulfillments")
async def admin_fulfillments(request: Request):
    data = await request.json()
    admin_key = os.environ.get("ADMIN_KEY")
    if not admin_key or not hmac.compare_digest(str(data.get("adminKey") or ""), admin_key):
        return JSONResponse({"ok": False, "error": "admin disabled"}, status_code=403)
    conn = get_db()
    rows = conn.execute("SELECT session_id,email,code,amount_total,currency,email_status,created_at FROM stripe_fulfillments ORDER BY created_at DESC LIMIT 100").fetchall()
    conn.close()
    return {"ok": True, "fulfillments": [dict(r) for r in rows]}


# ---------------------------------------------------------------- frontend

@app.get("/novi-cat.webp")
def novi_cat():
    if not os.path.exists(CAT_PATH):
        raise HTTPException(status_code=404, detail="novi-cat.webp not found")
    return FileResponse(CAT_PATH, media_type="image/webp")


@app.get("/")
def index():
    index_path = os.path.join(STATIC_DIR, "index.html")
    if not os.path.exists(index_path):
        return JSONResponse(
            {
                "ok": True,
                "message": "Novem Vitae CPTC Exam Prep API is running. "
                "Frontend (static/index.html) not built yet.",
            }
        )
    return FileResponse(index_path, media_type="text/html", headers={"Cache-Control": "no-cache"})


if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
