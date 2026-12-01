import csv
import hashlib
import hmac
import io
import json
import logging
import math
import os
import secrets
import sqlite3
import string
import time
import uuid
from io import BytesIO
from xml.sax.saxutils import escape as xml_escape
from datetime import datetime
from contextlib import contextmanager
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
from flask import Flask, render_template, request, redirect, url_for, flash, Response, session, g, abort, send_file, make_response, jsonify
from dotenv import load_dotenv
from services.event_bus import event_bus
from services.llm import LLMClient, LLMError
from services import assistant as teacher_assistant
from services import coach as study_coach
from services.agents import AgentContext, AgentRunner, build_agents, ensure_schema as agents_ensure_schema
from services.evaluator import evaluate_submission
from services.plagiarism import analyze as plagiarism_analyze
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

load_dotenv()
app = Flask(__name__)
_configured_secret = os.getenv("FLASK_SECRET_KEY", "")
if not _configured_secret or "replace-with" in _configured_secret.lower():
    _configured_secret = secrets.token_hex(32)
app.secret_key = _configured_secret
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("COOKIE_SECURE", "false").lower() == "true",
    MAX_CONTENT_LENGTH=10 * 1024 * 1024,
)
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("intelligrade")
DB_PATH = os.getenv("INTELLIGRADE_DB_PATH", os.path.join(os.path.dirname(__file__), "intelligrade.db"))
UPLOAD_DIR = os.getenv("INTELLIGRADE_UPLOAD_DIR", os.path.join(os.path.dirname(__file__), "private_uploads"))
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
ALLOWED_UPLOAD_EXTENSIONS = {"pdf", "txt", "docx", "png", "jpg", "jpeg"}
DEMO_MODE = os.getenv("INTELLIGRADE_DEMO_MODE", "false").lower() == "true"
app.config["DEMO_MODE"] = DEMO_MODE

# Optional Firebase Authentication (email/password + Google). Local login keeps working alongside it.
FIREBASE_WEB_CONFIG = {
    "apiKey": os.getenv("FIREBASE_API_KEY", "").strip(),
    "authDomain": os.getenv("FIREBASE_AUTH_DOMAIN", "").strip(),
    "projectId": os.getenv("FIREBASE_PROJECT_ID", "").strip(),
    "appId": os.getenv("FIREBASE_APP_ID", "").strip(),
}
FIREBASE_ENABLED = (os.getenv("FIREBASE_ENABLED", "false").lower() == "true"
                    and bool(FIREBASE_WEB_CONFIG["apiKey"]) and bool(FIREBASE_WEB_CONFIG["projectId"]))
app.config["FIREBASE_ENABLED"] = FIREBASE_ENABLED
app.config["FIREBASE_WEB_CONFIG"] = FIREBASE_WEB_CONFIG

def _float_env(name, default):
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return float(default)

# Plagiarism similarity thresholds (0-1). Pairs below MIN_STORE are ignored entirely.
PLAGIARISM_HIGH = _float_env("PLAGIARISM_HIGH", 0.70)
PLAGIARISM_MEDIUM = _float_env("PLAGIARISM_MEDIUM", 0.45)
PLAGIARISM_MIN_STORE = min(_float_env("PLAGIARISM_MIN_STORE", 0.30), PLAGIARISM_MEDIUM)

@contextmanager
def db():
    """Yield a configured SQLite connection and always commit/rollback and close it."""
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def hash_password(password):
    return generate_password_hash(password, method="scrypt")

def password_matches(stored, password):
    # Upgrade older prototype SHA-256 hashes after a successful login.
    if stored == hashlib.sha256(password.encode("utf-8")).hexdigest():
        return True
    try:
        return check_password_hash(stored, password)
    except (ValueError, TypeError):
        return False

def _table_columns(con, table):
    return {row[1] for row in con.execute(f"PRAGMA table_info({table})").fetchall()}


def _add_column_if_missing(con, table, column, definition):
    if column not in _table_columns(con, table):
        con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _migrate_legacy_submission_owners(con):
    """Backfill only unambiguous legacy display-name matches; never guess on duplicates."""
    rows = con.execute("SELECT id, student_name FROM submissions WHERE student_id IS NULL").fetchall()
    for submission in rows:
        matches = con.execute(
            "SELECT id FROM users WHERE role='student' AND lower(trim(name))=lower(trim(?))",
            (submission["student_name"],),
        ).fetchall()
        if len(matches) == 1:
            con.execute("UPDATE submissions SET student_id=? WHERE id=?", (matches[0]["id"], submission["id"]))
        elif len(matches) > 1:
            logger.warning("Legacy submission %s has ambiguous student name; left unassigned", submission["id"])


def _bootstrap_admin(con):
    email = os.getenv("ADMIN_EMAIL", "").strip().lower()
    password = os.getenv("ADMIN_PASSWORD", "")
    name = os.getenv("ADMIN_NAME", "IntelliGrade Administrator").strip() or "IntelliGrade Administrator"
    if not email and not password:
        return
    if not email or len(password) < 12 or "replace-with" in password.lower() or email.endswith("@example.org"):
        logger.warning("Admin bootstrap skipped: set a real ADMIN_EMAIL and a unique ADMIN_PASSWORD (12+ characters).")
        return
    existing = con.execute("SELECT id, is_admin, password_hash, role FROM users WHERE email=?", (email,)).fetchone()
    if existing:
        # Never silently elevate an existing account. Explicitly matching the configured password
        # proves that the operator controls this account before it is promoted.
        if existing["role"] == "teacher" and password_matches(existing["password_hash"], password):
            con.execute("UPDATE users SET is_admin=1, teacher_status='approved' WHERE id=?", (existing["id"],))
        elif not existing["is_admin"]:
            logger.warning("Admin bootstrap skipped: existing account must be a teacher and match the configured password.")
        return
    con.execute(
        "INSERT INTO users(name,email,password_hash,role,created_at,is_admin,teacher_status) VALUES(?,?,?,?,?,?,?)",
        (name, email, hash_password(password), "teacher", datetime.now().isoformat(timespec="seconds"), 1, "approved"),
    )
    logger.info("Bootstrap administrator created from environment configuration.")


def _validate_upload(upload):
    """Validate one optional upload; never trust the browser-supplied MIME type."""
    if not upload or not getattr(upload, "filename", ""):
        return None, None
    original = secure_filename(upload.filename)
    if not original or "." not in original:
        return None, "Choose a file with a supported extension."
    extension = original.rsplit(".", 1)[1].lower()
    if extension not in ALLOWED_UPLOAD_EXTENSIONS:
        return None, "Unsupported file type. Allowed: PDF, TXT, DOCX, PNG, JPG, JPEG."
    content = upload.stream.read(MAX_UPLOAD_BYTES + 1)
    upload.stream.seek(0)
    if not content:
        return None, "The selected file is empty."
    if len(content) > MAX_UPLOAD_BYTES:
        return None, "Each file must be 5 MB or smaller."
    return {"original_name": original, "extension": extension, "size": len(content)}, None


def _store_upload(upload, info, kind, owner_id, assignment_id, submission_id=None):
    """Write to private non-static storage using a random disk name, then record metadata."""
    os.makedirs(UPLOAD_DIR, mode=0o700, exist_ok=True)
    stored_name = uuid.uuid4().hex + "." + info["extension"]
    target = os.path.join(UPLOAD_DIR, stored_name)
    upload.save(target)
    try:
        with db() as con:
            con.execute("""INSERT INTO file_attachments
                (kind,assignment_id,submission_id,uploader_id,original_name,stored_name,extension,size_bytes,created_at)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (kind, assignment_id, submission_id, owner_id, info["original_name"], stored_name,
                 info["extension"], info["size"], datetime.now().isoformat(timespec="seconds")))
    except Exception:
        try: os.remove(target)
        except OSError: pass
        raise


def _audit(con, action, target_type=None, target_id=None, detail=""):
    """Record an administrator action. Never put secrets (passwords) in `detail`."""
    con.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail,created_at) VALUES(?,?,?,?,?,?)",
                (session.get("user_id"), action, target_type, target_id, detail[:500],
                 datetime.now().isoformat(timespec="seconds")))


def _identity(row):
    """Who wrote a submission: the account id when known, else the typed student name."""
    if row["student_id"]:
        return ("id", row["student_id"])
    return ("name", (row["student_name"] or "").strip().lower())


def check_submission_plagiarism(con, submission_id):
    """Compare one submission with every other student's answer to the same assignment.

    Pairs at or above PLAGIARISM_MIN_STORE are stored (once per pair). Resubmissions by the same
    student are never compared with each other. Returns the number of pairs stored."""
    sub = con.execute("""SELECT s.id, s.assignment_id, s.student_id, s.student_name, s.answer,
            a.teacher_id, a.title FROM submissions s JOIN assignments a ON a.id=s.assignment_id
            WHERE s.id=?""", (submission_id,)).fetchone()
    if not sub:
        return 0
    me = _identity(sub)
    stored = 0
    others = con.execute("SELECT id, student_id, student_name, answer FROM submissions WHERE assignment_id=? AND id!=?",
                         (sub["assignment_id"], submission_id)).fetchall()
    for other in others:
        if _identity(other) == me:
            continue
        result = plagiarism_analyze(sub["answer"], other["answer"])
        if result["score"] < PLAGIARISM_MIN_STORE:
            continue
        first, second = sorted((sub["id"], other["id"]))
        existing = con.execute("SELECT id FROM plagiarism_matches WHERE submission_id=? AND other_submission_id=?",
                               (first, second)).fetchone()
        con.execute("""INSERT INTO plagiarism_matches
                (assignment_id,submission_id,other_submission_id,similarity,matched_words,snippets,created_at)
                VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(submission_id,other_submission_id) DO UPDATE SET
                    similarity=excluded.similarity, matched_words=excluded.matched_words, snippets=excluded.snippets""",
            (sub["assignment_id"], first, second, result["score"], result["matched_words"],
             json.dumps(result["snippets"]), datetime.now().isoformat(timespec="seconds")))
        stored += 1
        if not existing and result["score"] >= PLAGIARISM_HIGH and sub["teacher_id"]:
            match_id = con.execute("SELECT id FROM plagiarism_matches WHERE submission_id=? AND other_submission_id=?",
                                   (first, second)).fetchone()["id"]
            con.execute("""INSERT INTO notifications(user_id,submission_id,kind,title,body,target_url,created_at)
                VALUES(?,?,?,?,?,?,?)""",
                (sub["teacher_id"], sub["id"], "plagiarism", "High similarity detected",
                 f"{sub['student_name']} and {other['student_name']} have {round(result['score'] * 100)}% similar answers on {sub['title']}.",
                 f"/plagiarism/{match_id}", datetime.now().isoformat(timespec="seconds")))
    return stored


def _seed_extra_demo_data(con, demo_teacher, demo_student, demo_class):
    """Local-testing extras: a second student, a pending teacher and sample submissions."""
    now = datetime.now().isoformat(timespec="seconds")
    for name, email, password, role, status in [
        ("Demo Student Two", "student2@example.com", "student123", "student", "approved"),
        ("Pending Teacher", "pending@example.com", "teacher123", "teacher", "pending"),
    ]:
        if not con.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
            con.execute(
                "INSERT INTO users(name,email,password_hash,role,created_at,is_admin,teacher_status) VALUES(?,?,?,?,?,?,?)",
                (name, email, hash_password(password), role, now, 0, status))
    student2 = con.execute("SELECT id, name FROM users WHERE email='student2@example.com'").fetchone()
    if demo_class and student2:
        con.execute("INSERT OR IGNORE INTO class_members(class_id,student_id,joined_at) VALUES(?,?,?)",
                    (demo_class["id"], student2["id"], now))
    first = con.execute("SELECT id, title FROM assignments WHERE class_id=? ORDER BY id LIMIT 1",
                        (demo_class["id"],)).fetchone() if demo_class else None
    if not first or not demo_student or not student2 or not demo_teacher:
        return
    if con.execute("SELECT 1 FROM submissions WHERE assignment_id=? LIMIT 1", (first["id"],)).fetchone():
        return
    con.execute("""INSERT INTO submissions(assignment_id,student_name,student_id,answer,score,feedback,status,
            created_at,grade_published,published_at,reviewed_by)
        VALUES(?,?,?,?,?,?,?,?,1,?,?)""",
        (first["id"], "Demo Student", demo_student["id"],
         "AI is the simulation of human intelligence by machines. Machine learning lets systems learn from data, "
         "and supervised learning trains on labelled examples, for instance spam filtering in email.",
         16, "Good coverage of the key concepts.\n\nInstructor review note:\nClear example, well done.",
         "Reviewed", now, now, demo_teacher["id"]))
    con.execute("""INSERT INTO submissions(assignment_id,student_name,student_id,answer,score,feedback,status,
            created_at,grade_published)
        VALUES(?,?,?,?,?,?,?,?,0)""",
        (first["id"], "Demo Student Two", student2["id"],
         "AI is the simulation of human intelligence by machines. Machine learning lets computers learn from data, "
         "and supervised learning trains on labelled examples, for example spam filtering in email.",
         14, "Preliminary estimate (demo data). Awaiting teacher review.", "Evaluated", now))
    for row in con.execute("SELECT id FROM submissions WHERE assignment_id=?", (first["id"],)).fetchall():
        check_submission_plagiarism(con, row["id"])


def init_db():
    """Create tables and apply additive, data-preserving schema upgrades."""
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    with db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('teacher','student')),
            created_at TEXT NOT NULL)""")
        _add_column_if_missing(con, "users", "is_admin", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(con, "users", "firebase_uid", "TEXT")
        _add_column_if_missing(con, "users", "is_active", "INTEGER NOT NULL DEFAULT 1")
        con.execute("""CREATE TABLE IF NOT EXISTS admin_audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, admin_id INTEGER, action TEXT NOT NULL,
            target_type TEXT, target_id INTEGER, detail TEXT, created_at TEXT NOT NULL)""")
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_firebase_uid ON users(firebase_uid) WHERE firebase_uid IS NOT NULL")
        con.execute("""CREATE TABLE IF NOT EXISTS file_attachments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL CHECK(kind IN ('assignment','submission')),
            assignment_id INTEGER NOT NULL,
            submission_id INTEGER,
            uploader_id INTEGER NOT NULL,
            original_name TEXT NOT NULL,
            stored_name TEXT NOT NULL UNIQUE,
            extension TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            created_at TEXT NOT NULL
        )""")
        con.execute("CREATE INDEX IF NOT EXISTS idx_attachments_assignment ON file_attachments(assignment_id)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_attachments_submission ON file_attachments(submission_id)")
        # Existing teacher accounts are preserved as approved for backwards compatibility.
        # New teacher registrations are explicitly inserted as pending below.
        _add_column_if_missing(con, "users", "teacher_status", "TEXT NOT NULL DEFAULT 'approved'")
        con.execute("""CREATE TABLE IF NOT EXISTS assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
            subject TEXT NOT NULL, rubric TEXT NOT NULL, max_marks INTEGER NOT NULL DEFAULT 100,
            created_at TEXT NOT NULL)""")
        _add_column_if_missing(con, "assignments", "teacher_id", "INTEGER")
        _add_column_if_missing(con, "assignments", "class_id", "INTEGER")
        # Existing assignments stay published; new ones can be saved as drafts.
        _add_column_if_missing(con, "assignments", "due_at", "TEXT")
        _add_column_if_missing(con, "assignments", "status", "TEXT NOT NULL DEFAULT 'published'")
        _add_column_if_missing(con, "assignments", "allow_resubmissions", "INTEGER NOT NULL DEFAULT 1")
        con.execute("""CREATE TABLE IF NOT EXISTS classes (
            id INTEGER PRIMARY KEY AUTOINCREMENT, teacher_id INTEGER NOT NULL,
            name TEXT NOT NULL, subject TEXT NOT NULL, join_code TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL, FOREIGN KEY(teacher_id) REFERENCES users(id))""")
        con.execute("""CREATE TABLE IF NOT EXISTS class_members (
            class_id INTEGER NOT NULL, student_id INTEGER NOT NULL, joined_at TEXT NOT NULL,
            PRIMARY KEY(class_id, student_id),
            FOREIGN KEY(class_id) REFERENCES classes(id), FOREIGN KEY(student_id) REFERENCES users(id))""")
        # Milestone 6: teacher announcements scoped to a classroom.
        con.execute("""CREATE TABLE IF NOT EXISTS class_announcements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            class_id INTEGER NOT NULL,
            teacher_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(class_id) REFERENCES classes(id),
            FOREIGN KEY(teacher_id) REFERENCES users(id)
        )""")
        con.execute("CREATE INDEX IF NOT EXISTS idx_announcements_class_created ON class_announcements(class_id, created_at)")
        # Milestone 7: per-user in-app notifications and read tracking.
        con.execute("""CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            class_id INTEGER,
            announcement_id INTEGER,
            submission_id INTEGER,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            target_url TEXT,
            created_at TEXT NOT NULL,
            read_at TEXT,
            FOREIGN KEY(user_id) REFERENCES users(id),
            FOREIGN KEY(class_id) REFERENCES classes(id),
            FOREIGN KEY(announcement_id) REFERENCES class_announcements(id),
            FOREIGN KEY(submission_id) REFERENCES submissions(id)
        )""")
        con.execute("CREATE INDEX IF NOT EXISTS idx_notifications_user_read_created ON notifications(user_id, read_at, id)")
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_notification_announcement_recipient ON notifications(user_id, announcement_id) WHERE announcement_id IS NOT NULL")
        con.execute("""CREATE TABLE IF NOT EXISTS submissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, assignment_id INTEGER NOT NULL,
            student_name TEXT NOT NULL, answer TEXT NOT NULL, score REAL NOT NULL,
            feedback TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'Evaluated',
            created_at TEXT NOT NULL, FOREIGN KEY(assignment_id) REFERENCES assignments(id))""")
        _add_column_if_missing(con, "submissions", "student_id", "INTEGER REFERENCES users(id)")
        _add_column_if_missing(con, "submissions", "reviewed_by", "INTEGER REFERENCES users(id)")
        _add_column_if_missing(con, "submissions", "published_at", "TEXT")
        # Legacy grades remain visible for compatibility; new submissions opt out until published.
        _add_column_if_missing(con, "submissions", "grade_published", "INTEGER NOT NULL DEFAULT 1")
        # Milestone 8: keep AI suggestions separate from instructor-approved grading fields.
        _add_column_if_missing(con, "submissions", "ai_suggestion_score", "REAL")
        _add_column_if_missing(con, "submissions", "ai_suggestion_feedback", "TEXT")
        _add_column_if_missing(con, "submissions", "ai_suggestion_engine", "TEXT")
        _add_column_if_missing(con, "submissions", "ai_suggestion_at", "TEXT")
        con.execute("CREATE INDEX IF NOT EXISTS idx_submissions_student_id ON submissions(student_id)")
        con.execute("""CREATE TABLE IF NOT EXISTS plagiarism_matches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            assignment_id INTEGER NOT NULL,
            submission_id INTEGER NOT NULL,
            other_submission_id INTEGER NOT NULL,
            similarity REAL NOT NULL,
            matched_words INTEGER NOT NULL DEFAULT 0,
            snippets TEXT,
            status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','dismissed','confirmed')),
            reviewed_by INTEGER, reviewed_at TEXT, created_at TEXT NOT NULL,
            UNIQUE(submission_id, other_submission_id),
            FOREIGN KEY(assignment_id) REFERENCES assignments(id),
            FOREIGN KEY(submission_id) REFERENCES submissions(id),
            FOREIGN KEY(other_submission_id) REFERENCES submissions(id))""")
        con.execute("CREATE INDEX IF NOT EXISTS idx_plagiarism_assignment ON plagiarism_matches(assignment_id, status)")
        agents_ensure_schema(con)
        con.execute("CREATE INDEX IF NOT EXISTS idx_assignments_teacher_id ON assignments(teacher_id)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_assignments_class_id ON assignments(class_id)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_class_members_student_id ON class_members(student_id)")
        _migrate_legacy_submission_owners(con)
        if DEMO_MODE:
            for name, email, password, role in [
                ("Demo Teacher", "teacher@example.com", "teacher123", "teacher"),
                ("Demo Student", "student@example.com", "student123", "student"),
            ]:
                exists = con.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
                if not exists:
                    con.execute(
                        "INSERT INTO users(name,email,password_hash,role,created_at,is_admin,teacher_status) VALUES(?,?,?,?,?,?,?)",
                        (name, email, hash_password(password), role, datetime.now().isoformat(timespec="seconds"), 0, "approved"),
                    )
            demo_admin = con.execute("SELECT id FROM users WHERE email='admin@demo.local'").fetchone()
            if not demo_admin:
                con.execute(
                    "INSERT INTO users(name,email,password_hash,role,created_at,is_admin,teacher_status) VALUES(?,?,?,?,?,?,?)",
                    ("Demo Administrator", "admin@demo.local", hash_password("AdminDemo123!"), "teacher", datetime.now().isoformat(timespec="seconds"), 1, "approved"),
                )
            demo_teacher = con.execute("SELECT id FROM users WHERE email='teacher@example.com'").fetchone()
            demo_student = con.execute("SELECT id FROM users WHERE email='student@example.com'").fetchone()
            demo_class = con.execute("SELECT id FROM classes WHERE teacher_id=? ORDER BY id LIMIT 1", (demo_teacher["id"],)).fetchone() if demo_teacher else None
            if demo_teacher and not demo_class:
                con.execute("INSERT INTO classes(teacher_id,name,subject,join_code,created_at) VALUES(?,?,?,?,?)",
                            (demo_teacher["id"], "Demo Classroom", "Computer Science", "DEMO123", datetime.now().isoformat(timespec="seconds")))
                demo_class = con.execute("SELECT id FROM classes WHERE join_code='DEMO123'").fetchone()
            if demo_student and demo_class:
                con.execute("INSERT OR IGNORE INTO class_members(class_id,student_id,joined_at) VALUES(?,?,?)",
                            (demo_class["id"], demo_student["id"], datetime.now().isoformat(timespec="seconds")))
            count = con.execute("SELECT COUNT(*) FROM assignments").fetchone()[0]
            if count == 0 and demo_teacher and demo_class:
                con.executemany(
                    "INSERT INTO assignments(title,subject,rubric,max_marks,created_at,teacher_id,class_id) VALUES(?,?,?,?,?,?,?)",
                    [
                        ("Introduction to Artificial Intelligence", "Computer Science", "Explain AI, machine learning, supervised learning, and give one real-world example.", 20, datetime.now().isoformat(timespec="seconds"), demo_teacher["id"], demo_class["id"]),
                        ("Software Architecture Patterns", "Software Engineering", "Explain MVC, event-driven architecture, and how a hybrid architecture combines them.", 25, datetime.now().isoformat(timespec="seconds"), demo_teacher["id"], demo_class["id"]),
                        ("Python Data Structures", "Programming", "Compare lists, tuples, dictionaries, and sets with examples and use cases.", 20, datetime.now().isoformat(timespec="seconds"), demo_teacher["id"], demo_class["id"]),
                    ],
                )
            _seed_extra_demo_data(con, demo_teacher, demo_student, demo_class)
        _bootstrap_admin(con)


# Centralized role protection and session-bound CSRF checks.
PUBLIC_ENDPOINTS = {"portal_home", "teacher_login", "student_login", "admin_login", "register", "logout", "static", "firebase_session"}
TEACHER_ENDPOINTS = {"dashboard", "assignments", "new_assignment", "submissions", "export_submissions",
    "review_submission", "publish_grade", "generate_ai_suggestion", "evaluate", "submission_detail", "reports", "teacher_classes", "assignment_publish_toggle", "edit_assignment", "class_roster", "remove_class_student", "create_class_announcement", "teacher_class_report_pdf",
    "plagiarism_report", "plagiarism_compare", "plagiarism_review", "submission_plagiarism_check",
    "assistant_page", "assistant_ask"}
STUDENT_ENDPOINTS = {"student_dashboard", "student_submit", "student_submission_detail", "student_join_class", "student_progress", "student_progress_pdf", "export_student_progress_csv", "student_coach", "student_coach_ask"}
ADMIN_ENDPOINTS = {"admin_dashboard", "admin_teacher_review", "admin_users", "admin_user_status", "admin_user_reset_password",
    "admin_users_csv", "admin_classes", "admin_class_regenerate_code", "admin_audit",
    "admin_agents", "admin_agent_toggle", "admin_agent_run", "admin_ai_test"}


@app.context_processor
def inject_csrf_helper():
    return {"csrf_token": lambda: session.get("csrf_token", "")}


@app.template_filter("dt")
def format_datetime(value):
    """'2026-11-07T13:33:16' -> '7 Nov 2026, 13:33'. Falls back to the raw value if it is not ISO."""
    if not value:
        return "—"
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return str(value)
    return f"{parsed.day} {parsed.strftime('%b %Y, %H:%M')}"


@app.context_processor
def inject_plagiarism_thresholds():
    return {"plag": {"high": PLAGIARISM_HIGH, "medium": PLAGIARISM_MEDIUM}}


@app.context_processor
def inject_coach_flag():
    """Show the Study coach nav link to students only when an admin enabled it and an AI provider exists."""
    show = False
    if session.get("role") == "student" and llm_client.available():
        try:
            with db() as con:
                show = agent_runner.is_enabled(con, "study_coach")
        except Exception:
            show = False
    return {"coach_available": show}


@app.context_processor
def inject_notification_count():
    count = 0
    if session.get("user_id") and session.get("role") in {"student", "teacher"}:
        try:
            with db() as con:
                count = con.execute("SELECT COUNT(*) FROM notifications WHERE user_id=? AND read_at IS NULL",
                                    (session["user_id"],)).fetchone()[0]
        except Exception:
            count = 0
    return {"unread_notification_count": count}


@app.before_request
def enforce_security_and_portal_roles():
    if request.endpoint in {"notifications_center", "mark_notification_read", "mark_all_notifications_read"} and session.get("role") not in {"student", "teacher"}:
        return redirect(url_for("portal_home"))
    if not session.get("csrf_token"):
        session["csrf_token"] = secrets.token_urlsafe(32)
    if request.method == "POST":
        submitted = request.form.get("csrf_token", "")
        expected = session.get("csrf_token", "")
        if not submitted or not expected or not hmac.compare_digest(submitted, expected):
            abort(400, description="Invalid or missing CSRF token. Refresh the page and try again.")
    endpoint = request.endpoint or ""
    if not endpoint or endpoint in PUBLIC_ENDPOINTS:
        return
    role = session.get("role")
    if not role:
        target = "admin_login" if endpoint in ADMIN_ENDPOINTS else ("student_login" if endpoint in STUDENT_ENDPOINTS else "teacher_login")
        return redirect(url_for(target))
    if endpoint in ADMIN_ENDPOINTS and role != "admin":
        abort(403)
    if endpoint in TEACHER_ENDPOINTS and role != "teacher":
        flash("Please use the teacher portal for instructor tools.", "error")
        return redirect(url_for("student_dashboard") if role == "student" else url_for("admin_dashboard") if role == "admin" else url_for("teacher_login"))
    if endpoint in STUDENT_ENDPOINTS and role != "student":
        flash("Please use the student portal for learner tools.", "error")
        return redirect(url_for("dashboard") if role == "teacher" else url_for("admin_dashboard") if role == "admin" else url_for("student_login"))
    if role in ("teacher", "student"):
        with db() as con:
            user = con.execute("SELECT teacher_status, is_active FROM users WHERE id=? AND is_admin=0 AND role=?",
                               (session.get("user_id"), role)).fetchone()
        if not user or not user["is_active"] or (role == "teacher" and user["teacher_status"] != "approved"):
            if user and not user["is_active"]:
                message = "Your account has been suspended. Contact the administrator."
            elif role == "teacher":
                message = "Your teacher account is awaiting administrator approval or is not active."
            else:
                message = "Please sign in again."
            session.clear()
            flash(message, "error")
            return redirect(url_for("teacher_login" if role == "teacher" else "student_login"))


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    return response



def _csv_safe(value):
    """Neutralise spreadsheet formula injection in user-controlled text."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def _pdf_response(filename, title, subtitle, rows, columns):
    """Build a small tabular PDF response without exposing private files."""
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, rightMargin=36, leftMargin=36, topMargin=36, bottomMargin=36)
    styles = getSampleStyleSheet()
    story = [Paragraph(xml_escape(title), styles["Title"])]
    if subtitle:
        story += [Spacer(1, 6), Paragraph(xml_escape(subtitle), styles["Normal"])]
    story += [Spacer(1, 12)]
    data = [columns] + [[str(v) if v is not None else "" for v in row] for row in rows]
    table = Table(data, repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#eeeeee")),
        ("GRID", (0,0), (-1,-1), 0.5, colors.grey),
        ("FONTNAME", (0,0), (-1,0), "Helvetica-Bold"),
        ("VALIGN", (0,0), (-1,-1), "TOP"),
        ("FONTSIZE", (0,0), (-1,-1), 8),
        ("BOTTOMPADDING", (0,0), (-1,0), 6),
    ]))
    story.append(table)
    doc.build(story)
    buf.seek(0)
    resp = make_response(buf.getvalue())
    resp.headers["Content-Type"] = "application/pdf"
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    resp.headers["Cache-Control"] = "no-store"
    return resp




@app.route("/teacher/reports/class/<int:class_id>.pdf")
def teacher_class_report_pdf(class_id):
    if session.get("role") != "teacher":
        abort(403)
    teacher_id = session.get("user_id")
    with db() as conn:
        cls = conn.execute("SELECT * FROM classes WHERE id=? AND teacher_id=?", (class_id, teacher_id)).fetchone()
        if not cls:
            abort(404)
        rows = conn.execute("""
            SELECT a.title, a.max_marks,
                   (SELECT COUNT(*) FROM class_members cm WHERE cm.class_id = a.class_id) AS enrolled,
                   (SELECT COUNT(DISTINCT s.student_id) FROM submissions s
                     WHERE s.assignment_id = a.id AND s.student_id IS NOT NULL) AS submitted,
                   (SELECT COUNT(DISTINCT s.student_id) FROM submissions s
                     WHERE s.assignment_id = a.id AND s.grade_published = 1 AND s.student_id IS NOT NULL) AS graded,
                   (SELECT AVG(s.score) FROM submissions s
                     WHERE s.assignment_id = a.id AND s.grade_published = 1) AS avg_score
            FROM assignments a
            WHERE a.class_id = ? AND a.teacher_id = ?
            ORDER BY a.id
        """, (class_id, teacher_id)).fetchall()
    data = []
    for r in rows:
        avg = r["avg_score"]
        pct = (float(avg) / float(r["max_marks"]) * 100) if avg is not None and r["max_marks"] else None
        data.append((r["title"], r["max_marks"], r["enrolled"], r["submitted"], r["graded"],
                     f"{pct:.1f}%" if pct is not None else "—"))
    return _pdf_response(
        f"class_{class_id}_performance.pdf",
        f"Class Performance Report — {cls['name']}",
        f"Subject: {cls['subject']}",
        data,
        ["Assignment", "Max", "Enrolled", "Submitted", "Graded", "Avg %"]
    )


@app.route("/student/progress.pdf")
def student_progress_pdf():
    if session.get("role") != "student":
        abort(403)
    student_id = session.get("user_id")
    with db() as conn:
        rows = conn.execute("""
            SELECT a.title, a.subject, a.max_marks,
                   (SELECT COUNT(*) FROM submissions s
                     WHERE s.assignment_id = a.id AND s.student_id = ?) AS attempts,
                   (SELECT s.score FROM submissions s
                     WHERE s.assignment_id = a.id AND s.student_id = ? AND s.grade_published = 1
                     ORDER BY s.id DESC LIMIT 1) AS score,
                   (SELECT s.published_at FROM submissions s
                     WHERE s.assignment_id = a.id AND s.student_id = ? AND s.grade_published = 1
                     ORDER BY s.id DESC LIMIT 1) AS published_at
            FROM assignments a
            JOIN class_members cm ON cm.class_id = a.class_id AND cm.student_id = ?
            WHERE a.status = 'published'
            ORDER BY a.subject, a.id
        """, (student_id, student_id, student_id, student_id)).fetchall()
    data = []
    for r in rows:
        score = r["score"]
        pct = (float(score) / float(r["max_marks"]) * 100) if score is not None and r["max_marks"] else None
        data.append((r["title"], r["subject"], r["max_marks"], r["attempts"],
                     f"{score:g}" if score is not None else "—",
                     f"{pct:.1f}%" if pct is not None else "—",
                     r["published_at"] or "—"))
    return _pdf_response(
        "student_progress_report.pdf",
        "Student Progress Report",
        "Published grades only; unpublished work is excluded.",
        data,
        ["Assignment", "Subject", "Max", "Attempts", "Score", "Percent", "Published"]
    )


@app.route("/")
def portal_home():
    if session.get("role") == "teacher": return redirect(url_for("dashboard"))
    if session.get("role") == "student": return redirect(url_for("student_dashboard"))
    if session.get("role") == "admin": return redirect(url_for("admin_dashboard"))
    return render_template("portal_home.html")

def portal_login(role):
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        with db() as con:
            user = con.execute("SELECT * FROM users WHERE email=? AND role=? AND is_admin=0", (email, role)).fetchone()
        if user and password_matches(user["password_hash"], password):
            if not user["is_active"]:
                flash("Your account has been suspended. Contact the administrator.", "error")
                return render_template("login.html", role=role)
            if role == "teacher" and user["teacher_status"] != "approved":
                message = "Your teacher account is pending administrator approval." if user["teacher_status"] == "pending" else "Your teacher account has not been approved. Contact the administrator."
                flash(message, "error")
                return render_template("login.html", role=role)
            if user["password_hash"] == hashlib.sha256(password.encode("utf-8")).hexdigest():
                with db() as con:
                    con.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(password), user["id"]))
            session.clear()
            session["csrf_token"] = secrets.token_urlsafe(32)
            session["user_id"] = user["id"]
            session["name"] = user["name"]
            session["email"] = user["email"]
            session["role"] = user["role"]
            return redirect(url_for("dashboard" if role == "teacher" else "student_dashboard"))
        flash("Email or password is incorrect for this portal.", "error")
    return render_template("login.html", role=role)


_firebase_initialised = False


def _verify_firebase_token(id_token):
    """Verify a Firebase ID token with the Admin SDK and return its claims."""
    global _firebase_initialised
    import firebase_admin
    from firebase_admin import auth as firebase_auth, credentials
    if not _firebase_initialised:
        if not firebase_admin._apps:
            key_file = os.getenv("FIREBASE_SERVICE_ACCOUNT_FILE", "").strip()
            cred = credentials.Certificate(key_file) if key_file else None
            firebase_admin.initialize_app(cred, {"projectId": FIREBASE_WEB_CONFIG["projectId"]})
        _firebase_initialised = True
    return firebase_auth.verify_id_token(id_token)


@app.route("/auth/firebase/session", methods=["POST"])
def firebase_session():
    """Exchange a verified Firebase ID token for a normal IntelliGrade server session.

    Firebase proves who the person is; roles and teacher approval stay in the local database.
    Administrators can only sign in through the local admin login.
    """
    if not FIREBASE_ENABLED:
        abort(404)
    role = request.form.get("role", "")
    if role not in ("teacher", "student"):
        return jsonify(error="Unknown portal."), 400
    try:
        claims = _verify_firebase_token(request.form.get("id_token", ""))
    except Exception:
        logger.warning("Firebase token verification failed", exc_info=True)
        return jsonify(error="Sign-in could not be verified. Please try again."), 401
    email = (claims.get("email") or "").strip().lower()
    if not email or not claims.get("email_verified"):
        return jsonify(error="Verify your email address (check your inbox), then sign in again."), 401
    uid = claims.get("uid") or claims.get("sub")
    name = (request.form.get("name", "").strip() or claims.get("name") or email.split("@")[0])[:120]
    created = False
    with db() as con:
        user = con.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        if user:
            if user["is_admin"] or user["role"] != role:
                return jsonify(error="This account is not registered for this portal."), 403
            if not user["is_active"]:
                return jsonify(error="Your account has been suspended. Contact the administrator."), 403
            if not user["firebase_uid"]:
                con.execute("UPDATE users SET firebase_uid=? WHERE id=?", (uid, user["id"]))
            elif user["firebase_uid"] != uid:
                return jsonify(error="This email is linked to a different sign-in."), 403
        else:
            status = "pending" if role == "teacher" else "approved"
            # Firebase owns the credential; the local hash is random and unusable.
            con.execute(
                "INSERT INTO users(name,email,password_hash,role,created_at,is_admin,teacher_status,firebase_uid) VALUES(?,?,?,?,?,?,?,?)",
                (name, email, hash_password(secrets.token_urlsafe(32)), role,
                 datetime.now().isoformat(timespec="seconds"), 0, status, uid))
            created = True
        user = con.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if role == "teacher" and user["teacher_status"] != "approved":
        msg = ("Teacher account created and sent for administrator approval." if created
               else "Your teacher account is pending administrator approval." if user["teacher_status"] == "pending"
               else "Your teacher account has not been approved. Contact the administrator.")
        return jsonify(pending=True, message=msg)
    session.clear()
    session["csrf_token"] = secrets.token_urlsafe(32)
    session["user_id"] = user["id"]
    session["name"] = user["name"]
    session["email"] = user["email"]
    session["role"] = user["role"]
    return jsonify(redirect=url_for("dashboard" if role == "teacher" else "student_dashboard"))


@app.route("/teacher/login", methods=["GET", "POST"])
def teacher_login():
    return portal_login("teacher")

@app.route("/student/login", methods=["GET", "POST"])
def student_login():
    return portal_login("student")

@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        with db() as con:
            user = con.execute("SELECT * FROM users WHERE email=? AND is_admin=1", (email,)).fetchone()
        if user and password_matches(user["password_hash"], password):
            session.clear()
            session["csrf_token"] = secrets.token_urlsafe(32)
            session["user_id"] = user["id"]
            session["name"] = user["name"]
            session["email"] = user["email"]
            session["role"] = "admin"
            return redirect(url_for("admin_dashboard"))
        flash("Invalid administrator credentials.", "error")
    return render_template("admin_login.html")


@app.route("/admin", methods=["GET"])
def admin_dashboard():
    with db() as con:
        pending = con.execute("SELECT id,name,email,created_at FROM users WHERE role='teacher' AND is_admin=0 AND teacher_status='pending' ORDER BY id").fetchall()
        teachers = con.execute("SELECT id,name,email,teacher_status,created_at FROM users WHERE role='teacher' AND is_admin=0 ORDER BY id DESC").fetchall()
        student_count = con.execute("SELECT COUNT(*) FROM users WHERE role='student'").fetchone()[0]
        class_count = con.execute("SELECT COUNT(*) FROM classes").fetchone()[0]
        legacy_assignment_count = con.execute("SELECT COUNT(*) FROM assignments WHERE teacher_id IS NULL").fetchone()[0]
        legacy_submission_count = con.execute("SELECT COUNT(*) FROM submissions s JOIN assignments a ON a.id=s.assignment_id WHERE a.teacher_id IS NULL").fetchone()[0]
        submission_count = con.execute("SELECT COUNT(*) FROM submissions").fetchone()[0]
        suspended_count = con.execute("SELECT COUNT(*) FROM users WHERE is_admin=0 AND is_active=0").fetchone()[0]
        open_flags = con.execute("SELECT COUNT(*) FROM plagiarism_matches WHERE status='open' AND similarity>=?",
                                 (PLAGIARISM_MEDIUM,)).fetchone()[0]
        recent_audit = con.execute("""SELECT l.*, u.name AS admin_name FROM admin_audit_log l
            LEFT JOIN users u ON u.id=l.admin_id ORDER BY l.id DESC LIMIT 6""").fetchall()
        agents_on = sum(1 for a in agent_runner.agents if agent_runner.is_enabled(con, a))
    return render_template("admin_dashboard.html", pending=pending, teachers=teachers, student_count=student_count,
                           class_count=class_count, legacy_assignment_count=legacy_assignment_count,
                           legacy_submission_count=legacy_submission_count, submission_count=submission_count,
                           suspended_count=suspended_count, open_flags=open_flags, recent_audit=recent_audit,
                           agents_on=agents_on, agents_total=len(agent_runner.agents))


@app.route("/admin/teachers/<int:user_id>/review", methods=["POST"])
def admin_teacher_review(user_id):
    action = request.form.get("action", "")
    if action not in {"approve", "reject"}:
        abort(400, description="Unknown teacher approval action.")
    with db() as con:
        user = con.execute("SELECT id, is_admin, role, teacher_status FROM users WHERE id=?", (user_id,)).fetchone()
        if not user or user["role"] != "teacher" or user["is_admin"]:
            abort(404)
        status = "approved" if action == "approve" else "rejected"
        con.execute("UPDATE users SET teacher_status=? WHERE id=?", (status, user_id))
        _audit(con, "teacher_" + status, "user", user_id, f"Teacher account {status}")
        logger.info("Admin %s changed teacher %s status to %s", session.get("user_id"), user_id, status)
    flash("Teacher account " + status + ".", "success")
    return redirect(url_for("admin_dashboard"))


@app.route("/register/<role>", methods=["GET", "POST"])
def register(role):
    if role not in ("teacher", "student"):
        return redirect(url_for("portal_home"))
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        if not name or len(name) > 120 or not email or len(email) > 254 or len(password) < 8:
            flash("Enter a valid name and email, and use a password of at least 8 characters.", "error")
        else:
            status = "pending" if role == "teacher" else "approved"
            try:
                with db() as con:
                    con.execute("INSERT INTO users(name,email,password_hash,role,created_at,is_admin,teacher_status) VALUES(?,?,?,?,?,?,?)",
                                (name,email,hash_password(password),role,datetime.now().isoformat(timespec="seconds"),0,status))
                if role == "teacher":
                    flash("Teacher account created and sent for administrator approval. You can sign in after approval.", "success")
                else:
                    flash("Student account created. Join a class using your teacher's class code.", "success")
                return redirect(url_for("teacher_login" if role == "teacher" else "student_login"))
            except sqlite3.IntegrityError:
                flash("An account with that email already exists.", "error")
    return render_template("register.html", role=role)


@app.route("/teacher/classes", methods=["GET", "POST"])
def teacher_classes():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        subject = request.form.get("subject", "").strip()
        if not name or not subject:
            flash("Enter a class name and subject.", "error")
        else:
            with db() as con:
                code = ''.join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(7))
                while con.execute("SELECT 1 FROM classes WHERE join_code=?", (code,)).fetchone():
                    code = ''.join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(7))
                con.execute("INSERT INTO classes(teacher_id,name,subject,join_code,created_at) VALUES(?,?,?,?,?)",
                            (session["user_id"], name, subject, code, datetime.now().isoformat(timespec="minutes")))
            flash("Class created. Share its join code with your students.", "success")
            return redirect(url_for("teacher_classes"))
    with db() as con:
        rows = con.execute("""SELECT c.*, (SELECT COUNT(*) FROM class_members m WHERE m.class_id=c.id) AS student_count,
            (SELECT COUNT(*) FROM assignments a WHERE a.class_id=c.id) AS assignment_count
            FROM classes c WHERE c.teacher_id=? ORDER BY c.id DESC""", (session["user_id"],)).fetchall()
    return render_template("classes.html", classes=rows, role="teacher")

@app.route("/student/classes/join", methods=["GET", "POST"])
def student_join_class():
    if request.method == "POST":
        code = request.form.get("join_code", "").strip().upper()
        with db() as con:
            cls = con.execute("SELECT * FROM classes WHERE join_code=?", (code,)).fetchone()
            if not cls:
                flash("That class code was not found. Check it and try again.", "error")
            else:
                con.execute("INSERT OR IGNORE INTO class_members(class_id,student_id,joined_at) VALUES(?,?,?)",
                            (cls["id"], session["user_id"], datetime.now().isoformat(timespec="minutes")))
                flash(f"You joined {cls['name']}.", "success")
                return redirect(url_for("student_dashboard"))
    return render_template("join_class.html")

@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    flash("You have been signed out.", "success")
    return redirect(url_for("portal_home"))

@app.route("/student")
def student_dashboard():
    with db() as con:
        assignments = con.execute("""SELECT a.*, (SELECT COUNT(*) FROM submissions s
            WHERE s.assignment_id=a.id AND s.student_id=?) AS my_submissions
            FROM assignments a WHERE a.status='published' AND a.class_id IN
            (SELECT class_id FROM class_members WHERE student_id=?) ORDER BY a.id DESC""",
            (session["user_id"], session["user_id"])).fetchall()
        submissions = con.execute("""SELECT s.*, a.title AS assignment_title, a.max_marks
            FROM submissions s JOIN assignments a ON a.id=s.assignment_id
            WHERE s.student_id=? ORDER BY s.id DESC""", (session["user_id"],)).fetchall()
        announcements = con.execute("""SELECT n.*, c.name AS class_name, u.name AS teacher_name
            FROM class_announcements n
            JOIN classes c ON c.id=n.class_id
            JOIN users u ON u.id=n.teacher_id
            WHERE n.class_id IN (SELECT class_id FROM class_members WHERE student_id=?)
            ORDER BY n.id DESC LIMIT 20""", (session["user_id"],)).fetchall()
    return render_template("student_dashboard.html", assignments=assignments, submissions=submissions,
                           announcements=announcements)

@app.route("/student/submit/<int:assignment_id>", methods=["GET", "POST"])
def student_submit(assignment_id):
    with db() as con:
        assignment = con.execute("""SELECT * FROM assignments WHERE id=? AND
            (class_id IN (SELECT class_id FROM class_members WHERE student_id=?))""",
            (assignment_id, session["user_id"])).fetchone()
    if not assignment or assignment["status"] != "published":
        flash("Assignment not found, not published, or you are not enrolled in its class.", "error")
        return redirect(url_for("student_dashboard"))
    deadline_passed = bool(assignment["due_at"] and datetime.now() > datetime.fromisoformat(assignment["due_at"]))
    with db() as con:
        prior = con.execute("SELECT id FROM submissions WHERE assignment_id=? AND student_id=? ORDER BY id DESC LIMIT 1", (assignment_id, session["user_id"])).fetchone()
    if request.method == "POST" and prior and not assignment["allow_resubmissions"]:
        flash("A submission already exists and resubmissions are disabled for this assignment.", "error")
        return redirect(url_for("student_submission_detail", submission_id=prior["id"]))
    if request.method == "POST" and deadline_passed:
        flash("The deadline has passed. Your work was not submitted.", "error")
        return redirect(url_for("student_dashboard"))
    if request.method == "POST":
        answer = request.form.get("answer", "").strip()
        upload = request.files.get("attachment")
        upload_info, upload_error = _validate_upload(upload)
        if upload_error:
            flash(upload_error, "error")
            return redirect(url_for("student_submit", assignment_id=assignment_id))
        if len(answer) < 10:
            flash("Please write an answer of at least 10 characters.", "error")
        else:
            result = evaluate_submission(assignment["title"], assignment["rubric"], answer, assignment["max_marks"])
            with db() as con:
                cur = con.execute("""INSERT INTO submissions(assignment_id,student_name,student_id,answer,score,feedback,status,created_at,grade_published)
                    VALUES(?,?,?,?,?,?,?,?,0)""", (assignment["id"],session["name"],session["user_id"],answer,result["score"],result["feedback"],"Evaluated",datetime.now().isoformat(timespec="seconds")))
                submission_id = cur.lastrowid
            if upload_info:
                _store_upload(upload, upload_info, "submission", session["user_id"], assignment["id"], submission_id)
            event_bus.publish("submission.created", {"submission_id":submission_id,"assignment_id":assignment["id"],"student":session["name"]})
            flash("Your work was submitted. The displayed AI score is provisional until reviewed by a teacher.", "success")
            return redirect(url_for("student_submission_detail", submission_id=submission_id))
    with db() as con:
        assignment_files = con.execute("SELECT * FROM file_attachments WHERE assignment_id=? AND kind='assignment' ORDER BY id", (assignment_id,)).fetchall()
    return render_template("student_submit.html", assignment=assignment, deadline_passed=deadline_passed, prior_submission=prior, assignment_files=assignment_files)

@app.route("/student/submissions/<int:submission_id>")
def student_submission_detail(submission_id):
    with db() as con:
        row = con.execute("""SELECT s.*, a.title AS assignment_title, a.rubric, a.max_marks, a.subject
            FROM submissions s JOIN assignments a ON a.id=s.assignment_id
            WHERE s.id=? AND s.student_id=?""", (submission_id,session["user_id"])).fetchone()
    if not row:
        flash("Submission not found.", "error")
        return redirect(url_for("student_dashboard"))
    with db() as con:
        attachments = con.execute("SELECT * FROM file_attachments WHERE submission_id=? ORDER BY id", (submission_id,)).fetchall()
        history = con.execute("""SELECT id,created_at,status,score,grade_published FROM submissions
            WHERE assignment_id=? AND student_id=? ORDER BY id DESC""", (row["assignment_id"], session["user_id"])).fetchall()
        assignment_files = con.execute("SELECT * FROM file_attachments WHERE assignment_id=? AND kind='assignment' ORDER BY id", (row["assignment_id"],)).fetchall()
    return render_template("student_submission_detail.html", submission=row, attachments=attachments, history=history, assignment_files=assignment_files)

# Event-driven hooks: submission creation triggers an audit/notification-style event.
def log_submission_created(payload):
    with open(os.path.join(os.path.dirname(__file__), "events.log"), "a", encoding="utf-8") as f:
        f.write(json.dumps({"event":"submission.created", **payload}) + "\n")

event_bus.subscribe("submission.created", log_submission_created)

# Workflow agents (see services/agents.py): event-driven and scheduled helpers with an admin control page.
llm_client = LLMClient(db)
agent_runner = AgentRunner(AgentContext(db, check_submission_plagiarism, llm=llm_client, high_similarity=PLAGIARISM_HIGH), build_agents())
for _event in ("submission.created", "grade.published"):
    event_bus.subscribe(_event, lambda payload, _name=_event: agent_runner.handle_event(_name, payload))

@app.route("/teacher")
def dashboard():
    teacher_id = session["user_id"]
    with db() as con:
        assignments = con.execute("SELECT * FROM assignments WHERE teacher_id=? ORDER BY id DESC", (teacher_id,)).fetchall()
        submissions = con.execute("""SELECT s.*, a.title AS assignment_title, a.max_marks FROM submissions s
            JOIN assignments a ON a.id=s.assignment_id WHERE a.teacher_id=? ORDER BY s.id DESC LIMIT 6""", (teacher_id,)).fetchall()
        totals = con.execute("""SELECT COUNT(*) AS n,
                ROUND(AVG(CASE WHEN a.max_marks>0 THEN s.score*100.0/a.max_marks END),1) AS avg_pct,
                SUM(CASE WHEN a.max_marks>0 AND s.score*100.0/a.max_marks>=50 THEN 1 ELSE 0 END) AS passed
            FROM submissions s JOIN assignments a ON a.id=s.assignment_id WHERE a.teacher_id=?""", (teacher_id,)).fetchone()
        awaiting = con.execute("""SELECT s.id, s.student_name, s.score, s.created_at, a.title AS assignment_title, a.max_marks
            FROM submissions s JOIN assignments a ON a.id=s.assignment_id
            WHERE a.teacher_id=? AND s.status='Evaluated' ORDER BY s.created_at LIMIT 6""", (teacher_id,)).fetchall()
        awaiting_count = con.execute("""SELECT COUNT(*) FROM submissions s JOIN assignments a ON a.id=s.assignment_id
            WHERE a.teacher_id=? AND s.status='Evaluated'""", (teacher_id,)).fetchone()[0]
        unpublished = con.execute("""SELECT COUNT(*) FROM submissions s JOIN assignments a ON a.id=s.assignment_id
            WHERE a.teacher_id=? AND s.status='Reviewed' AND s.grade_published=0""", (teacher_id,)).fetchone()[0]
        open_flags = con.execute("""SELECT COUNT(*) FROM plagiarism_matches p JOIN assignments a ON a.id=p.assignment_id
            WHERE a.teacher_id=? AND p.status='open' AND p.similarity>=?""", (teacher_id, PLAGIARISM_MEDIUM)).fetchone()[0]
    total = totals["n"] or 0
    return render_template("dashboard.html", assignments=assignments, submissions=submissions, total=total,
                           avg_pct=totals["avg_pct"], pass_rate=round((totals["passed"] or 0) * 100 / total) if total else 0,
                           awaiting=awaiting, awaiting_count=awaiting_count, unpublished=unpublished, open_flags=open_flags)

@app.route("/assignments")
def assignments():
    with db() as con:
        rows = con.execute("SELECT a.*, (SELECT COUNT(*) FROM submissions s WHERE s.assignment_id=a.id) AS submissions_count FROM assignments a WHERE a.teacher_id=? ORDER BY a.id DESC", (session["user_id"],)).fetchall()
    return render_template("assignments.html", assignments=rows)

@app.route("/assignments/new", methods=["GET","POST"])
def new_assignment():
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        subject = request.form.get("subject", "").strip()
        rubric = request.form.get("rubric", "").strip()
        due_raw = request.form.get("due_at", "").strip()
        status = request.form.get("status", "published").strip()
        class_raw = request.form.get("class_id", "").strip()
        try:
            marks = int(request.form.get("max_marks", "100"))
        except ValueError:
            marks = 0
        due_at = None
        if due_raw:
            try:
                due_at = datetime.fromisoformat(due_raw).isoformat(timespec="minutes")
            except ValueError:
                flash("Enter a valid due date and time.", "error")
                return redirect(url_for("new_assignment"))
        if not title or len(title) > 200 or not subject or len(subject) > 100 or not rubric or len(rubric) > 20000:
            flash("Complete all required fields and keep the rubric under 20,000 characters.", "error")
        elif not 1 <= marks <= 1000:
            flash("Maximum marks must be between 1 and 1,000.", "error")
        elif status not in ("draft", "published"):
            flash("Choose draft or published status.", "error")
        elif due_at and datetime.fromisoformat(due_at) <= datetime.now():
            flash("The due date must be in the future.", "error")
        else:
            class_id = None
            with db() as con:
                if class_raw:
                    owned = con.execute("SELECT id FROM classes WHERE id=? AND teacher_id=?", (class_raw, session["user_id"])).fetchone()
                    if not owned:
                        flash("Choose one of your own classes.", "error")
                        return redirect(url_for("new_assignment"))
                    class_id = int(class_raw)
                cur = con.execute("INSERT INTO assignments(title,subject,rubric,max_marks,created_at,teacher_id,class_id,due_at,status) VALUES(?,?,?,?,?,?,?,?,?)",
                    (title, subject, rubric, marks, datetime.now().isoformat(timespec="minutes"), session["user_id"], class_id, due_at, status))
                new_assignment_id = cur.lastrowid
            upload = request.files.get("attachment")
            upload_info, upload_error = _validate_upload(upload)
            if upload_error:
                flash("Assignment created, but attachment was not saved: " + upload_error, "error")
            elif upload_info:
                _store_upload(upload, upload_info, "assignment", session["user_id"], new_assignment_id)
            flash("Assignment saved as " + status + "." if status == "draft" else "Assignment published successfully.", "success")
            return redirect(url_for("assignments"))
    with db() as con:
        classes = con.execute("SELECT id,name,subject FROM classes WHERE teacher_id=? ORDER BY name", (session["user_id"],)).fetchall()
    return render_template("new_assignment.html", classes=classes)

@app.route("/assignments/<int:assignment_id>/edit", methods=["GET", "POST"])
def edit_assignment(assignment_id):
    with db() as con:
        assignment = con.execute("SELECT * FROM assignments WHERE id=? AND teacher_id=?", (assignment_id, session["user_id"])).fetchone()
        if not assignment:
            flash("Assignment not found.", "error")
            return redirect(url_for("assignments"))
        has_submissions = con.execute("SELECT 1 FROM submissions WHERE assignment_id=? LIMIT 1", (assignment_id,)).fetchone() is not None
        if request.method == "POST":
            title = request.form.get("title", "").strip()
            subject = request.form.get("subject", "").strip()
            rubric = request.form.get("rubric", "").strip()
            due_raw = request.form.get("due_at", "").strip()
            status = request.form.get("status", "draft").strip()
            allow_resubmissions = 1 if request.form.get("allow_resubmissions") == "on" else 0
            try:
                marks = int(request.form.get("max_marks", "100"))
                class_raw = request.form.get("class_id", "").strip()
                class_id = int(class_raw) if class_raw else None
                due_at = datetime.fromisoformat(due_raw).isoformat(timespec="minutes") if due_raw else None
            except (ValueError, TypeError):
                flash("Check the marks, class, and due date fields.", "error")
                return redirect(url_for("edit_assignment", assignment_id=assignment_id))
            if not title or len(title)>200 or not subject or len(subject)>100 or not rubric or len(rubric)>20000:
                flash("Complete required fields and keep the rubric under 20,000 characters.", "error")
                return redirect(url_for("edit_assignment", assignment_id=assignment_id))
            if not 1 <= marks <= 1000 or status not in ("draft", "published"):
                flash("Check maximum marks and publication status.", "error")
                return redirect(url_for("edit_assignment", assignment_id=assignment_id))
            if due_at and due_at != (assignment["due_at"] or "") and datetime.fromisoformat(due_at) <= datetime.now():
                flash("The due date must be in the future.", "error")
                return redirect(url_for("edit_assignment", assignment_id=assignment_id))
            if class_id is not None and not con.execute("SELECT 1 FROM classes WHERE id=? AND teacher_id=?", (class_id, session["user_id"])).fetchone():
                flash("Choose one of your own classes.", "error")
                return redirect(url_for("edit_assignment", assignment_id=assignment_id))
            if has_submissions and class_id != assignment["class_id"]:
                flash("The class cannot be changed after submissions exist.", "error")
                return redirect(url_for("edit_assignment", assignment_id=assignment_id))
            con.execute("UPDATE assignments SET title=?,subject=?,rubric=?,max_marks=?,class_id=?,due_at=?,status=?,allow_resubmissions=? WHERE id=? AND teacher_id=?",
                (title,subject,rubric,marks,class_id,due_at,status,allow_resubmissions,assignment_id,session["user_id"]))
            upload = request.files.get("attachment")
            upload_info, upload_error = _validate_upload(upload)
            if upload_error:
                flash("Assignment updated, but attachment was not saved: " + upload_error, "error")
            elif upload_info:
                _store_upload(upload, upload_info, "assignment", session["user_id"], assignment_id)
            flash("Assignment updated.", "success")
            return redirect(url_for("assignments"))
        classes = con.execute("SELECT id,name,subject FROM classes WHERE teacher_id=? ORDER BY name", (session["user_id"],)).fetchall()
    with db() as con:
        assignment_files = con.execute("SELECT * FROM file_attachments WHERE assignment_id=? AND kind='assignment' ORDER BY id", (assignment_id,)).fetchall()
    return render_template("edit_assignment.html", assignment=assignment, classes=classes, has_submissions=has_submissions, assignment_files=assignment_files)

def _create_class_announcement_notifications(con, class_id, announcement_id, title, body, created_at):
    """Create one in-app notification per current member, idempotently."""
    students = con.execute("SELECT student_id FROM class_members WHERE class_id=?", (class_id,)).fetchall()
    preview = body if len(body) <= 220 else body[:217] + "..."
    for student in students:
        con.execute("""INSERT OR IGNORE INTO notifications
            (user_id,class_id,announcement_id,kind,title,body,target_url,created_at)
            VALUES(?,?,?,?,?,?,?,?)""",
            (student["student_id"], class_id, announcement_id, "announcement", title,
             preview, url_for("student_dashboard"), created_at))


@app.route("/notifications")
def notifications_center():
    if session.get("role") not in {"student", "teacher"} or not session.get("user_id"):
        return redirect(url_for("portal_home"))
    with db() as con:
        items = con.execute("""SELECT n.*, c.name AS class_name
            FROM notifications n LEFT JOIN classes c ON c.id=n.class_id
            WHERE n.user_id=? ORDER BY n.id DESC LIMIT 100""",
            (session["user_id"],)).fetchall()
        unread_count = con.execute("SELECT COUNT(*) FROM notifications WHERE user_id=? AND read_at IS NULL",
                                   (session["user_id"],)).fetchone()[0]
    return render_template("notifications.html", notifications=items, unread_count=unread_count)


@app.route("/notifications/<int:notification_id>/read", methods=["POST"])
def mark_notification_read(notification_id):
    if session.get("role") not in {"student", "teacher"} or not session.get("user_id"):
        return redirect(url_for("portal_home"))
    with db() as con:
        row = con.execute("SELECT id,target_url FROM notifications WHERE id=? AND user_id=?",
                          (notification_id, session["user_id"])).fetchone()
        if not row:
            abort(404)
        con.execute("UPDATE notifications SET read_at=? WHERE id=? AND user_id=?",
                    (datetime.now().isoformat(timespec="seconds"), notification_id, session["user_id"]))
        target = row["target_url"] or url_for("notifications_center")
    if not target.startswith("/") or target.startswith("//"):
        target = url_for("notifications_center")
    return redirect(target)


@app.route("/notifications/read-all", methods=["POST"])
def mark_all_notifications_read():
    if session.get("role") not in {"student", "teacher"} or not session.get("user_id"):
        return redirect(url_for("portal_home"))
    with db() as con:
        con.execute("UPDATE notifications SET read_at=? WHERE user_id=? AND read_at IS NULL",
                    (datetime.now().isoformat(timespec="seconds"), session["user_id"]))
    flash("All notifications marked as read.", "success")
    return redirect(url_for("notifications_center"))


@app.route("/teacher/classes/<int:class_id>/announcements", methods=["POST"])
def create_class_announcement(class_id):
    title = request.form.get("title", "").strip()
    body = request.form.get("body", "").strip()
    if not title or len(title) > 120:
        flash("Announcement title is required and must be 120 characters or fewer.", "error")
        return redirect(url_for("class_roster", class_id=class_id))
    if not body or len(body) > 5000:
        flash("Announcement message is required and must be 5,000 characters or fewer.", "error")
        return redirect(url_for("class_roster", class_id=class_id))
    with db() as con:
        cls = con.execute("SELECT id FROM classes WHERE id=? AND teacher_id=?",
                          (class_id, session["user_id"])).fetchone()
        if not cls:
            abort(404)
        created_at = datetime.now().isoformat(timespec="seconds")
        cursor = con.execute("""INSERT INTO class_announcements(class_id,teacher_id,title,body,created_at)
                       VALUES(?,?,?,?,?)""",
                    (class_id, session["user_id"], title, body, created_at))
        _create_class_announcement_notifications(con, class_id, cursor.lastrowid, title, body, created_at)
    flash("Announcement posted to this class.", "success")
    return redirect(url_for("class_roster", class_id=class_id))


@app.route("/teacher/classes/<int:class_id>")
def class_roster(class_id):
    with db() as con:
        cls = con.execute("SELECT * FROM classes WHERE id=? AND teacher_id=?", (class_id, session["user_id"])).fetchone()
        if not cls:
            flash("Class not found.", "error")
            return redirect(url_for("teacher_classes"))
        students = con.execute("SELECT u.id,u.name,u.email,m.joined_at FROM class_members m JOIN users u ON u.id=m.student_id WHERE m.class_id=? ORDER BY u.name", (class_id,)).fetchall()
        assignments = con.execute("SELECT id,title,status,due_at FROM assignments WHERE class_id=? AND teacher_id=? ORDER BY id DESC", (class_id,session["user_id"])).fetchall()
        announcements = con.execute("SELECT * FROM class_announcements WHERE class_id=? AND teacher_id=? ORDER BY id DESC LIMIT 20",
                                    (class_id, session["user_id"])).fetchall()
    return render_template("class_roster.html", class_info=cls, students=students, assignments=assignments,
                           announcements=announcements)

@app.route("/teacher/classes/<int:class_id>/students/<int:student_id>/remove", methods=["POST"])
def remove_class_student(class_id, student_id):
    with db() as con:
        cls = con.execute("SELECT id FROM classes WHERE id=? AND teacher_id=?", (class_id,session["user_id"])).fetchone()
        if not cls:
            flash("Class not found.", "error")
            return redirect(url_for("teacher_classes"))
        con.execute("DELETE FROM class_members WHERE class_id=? AND student_id=?", (class_id,student_id))
    flash("Student removed from this class. Existing submission records are retained.", "success")
    return redirect(url_for("class_roster", class_id=class_id))

@app.route("/assignments/<int:assignment_id>/publish", methods=["POST"])
def assignment_publish_toggle(assignment_id):
    with db() as con:
        assignment = con.execute("SELECT id,status,due_at FROM assignments WHERE id=? AND teacher_id=?", (assignment_id, session["user_id"])).fetchone()
        if not assignment:
            flash("Assignment not found.", "error")
            return redirect(url_for("assignments"))
        new_status = "draft" if assignment["status"] == "published" else "published"
        con.execute("UPDATE assignments SET status=? WHERE id=? AND teacher_id=?", (new_status, assignment_id, session["user_id"]))
    flash("Assignment is now " + new_status + ".", "success")
    return redirect(url_for("assignments"))

@app.route("/submissions")
def submissions():
    query = request.args.get("q", "").strip()
    status = request.args.get("status", "").strip()
    sql = """SELECT s.*, a.title AS assignment_title, a.max_marks,
             (SELECT MAX(p.similarity) FROM plagiarism_matches p
               WHERE (p.submission_id=s.id OR p.other_submission_id=s.id) AND p.status!='dismissed') AS max_similarity
             FROM submissions s JOIN assignments a ON a.id=s.assignment_id WHERE a.teacher_id=?"""
    params = [session["user_id"]]
    if query:
        sql += " AND (s.student_name LIKE ? OR a.title LIKE ?)"
        params.extend([f"%{query}%", f"%{query}%"])
    if status in ("Evaluated", "Reviewed"):
        sql += " AND s.status=?"
        params.append(status)
    sql += " ORDER BY s.id DESC"
    with db() as con:
        rows = con.execute(sql, params).fetchall()
    return render_template("submissions.html", submissions=rows, q=query, status=status)

@app.route("/submissions/export.csv")
def export_submissions():
    with db() as con:
        rows = con.execute("""SELECT s.id, s.student_name, a.title AS assignment_title,
            a.subject, s.score, a.max_marks, s.status, s.created_at, s.feedback
            FROM submissions s JOIN assignments a ON a.id=s.assignment_id
            WHERE a.teacher_id=? ORDER BY s.id DESC""", (session["user_id"],)).fetchall()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Submission ID", "Student", "Assignment", "Subject", "Score", "Maximum marks", "Status", "Submitted at", "Feedback"])
    writer.writerows([tuple(_csv_safe(v) for v in row) for row in rows])
    return Response("\ufeff" + output.getvalue(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=intelligrade-gradebook.csv"})

@app.route("/submissions/<int:submission_id>/review", methods=["POST"])
def review_submission(submission_id):
    try:
        score = float(request.form.get("score", ""))
        if not math.isfinite(score):
            raise ValueError("score must be finite")
    except ValueError:
        flash("Enter a valid score.", "error")
        return redirect(url_for("submission_detail", submission_id=submission_id))
    note = request.form.get("review_note", "").strip()
    with db() as con:
        row = con.execute("""SELECT s.id, a.max_marks, s.feedback FROM submissions s
            JOIN assignments a ON a.id=s.assignment_id WHERE s.id=? AND a.teacher_id=?""", (submission_id, session["user_id"])).fetchone()
        if not row:
            flash("Submission not found.", "error")
            return redirect(url_for("submissions"))
        if score < 0 or score > row["max_marks"]:
            flash(f"Score must be between 0 and {row['max_marks']}.", "error")
            return redirect(url_for("submission_detail", submission_id=submission_id))
        feedback = row["feedback"]
        if note:
            feedback += "\n\nInstructor review note:\n" + note
        con.execute("UPDATE submissions SET score=?, feedback=?, status='Reviewed', reviewed_by=?, published_at=NULL, grade_published=0 WHERE id=?",
                    (round(score, 2), feedback, session['user_id'], submission_id))
    flash("Instructor review saved. The gradebook now reflects your reviewed score.", "success")
    return redirect(url_for("submission_detail", submission_id=submission_id))

@app.route("/submissions/<int:submission_id>/ai-suggest", methods=["POST"])
def generate_ai_suggestion(submission_id):
    """Generate and persist a draft suggestion without changing or publishing the grade."""
    with db() as con:
        row = con.execute("""SELECT s.id, s.answer, s.status, a.title, a.rubric, a.max_marks
            FROM submissions s JOIN assignments a ON a.id=s.assignment_id
            WHERE s.id=? AND a.teacher_id=?""", (submission_id, session["user_id"])).fetchone()
    if not row:
        abort(404)
    try:
        suggestion = evaluate_submission(row["title"], row["rubric"], row["answer"], row["max_marks"])
        score = float(suggestion.get("score"))
        if not math.isfinite(score) or not (0 <= score <= row["max_marks"]):
            raise ValueError("Suggested score is outside the allowed range.")
        feedback = str(suggestion.get("feedback", "")).strip()
        engine = str(suggestion.get("engine", "Unknown engine"))[:120]
        if not feedback:
            raise ValueError("The evaluator returned empty feedback.")
    except Exception:
        logger.exception("AI grading suggestion failed for submission %s", submission_id)
        flash("AI suggestion could not be generated. Your existing grade and feedback were not changed.", "error")
        return redirect(url_for("submission_detail", submission_id=submission_id))
    with db() as con:
        con.execute("""UPDATE submissions SET ai_suggestion_score=?, ai_suggestion_feedback=?,
            ai_suggestion_engine=?, ai_suggestion_at=? WHERE id=?""",
            (round(score, 2), feedback, engine, datetime.now().isoformat(timespec="seconds"), submission_id))
    flash("AI grading suggestion saved separately. Review it and enter any accepted changes in the instructor review form.", "success")
    return redirect(url_for("submission_detail", submission_id=submission_id))


@app.route("/submissions/<int:submission_id>/publish-grade", methods=["POST"])
def publish_grade(submission_id):
    with db() as con:
        row = con.execute("""SELECT s.id, s.status, s.grade_published, s.student_id,
                    a.title AS assignment_title
            FROM submissions s JOIN assignments a ON a.id=s.assignment_id
            WHERE s.id=? AND a.teacher_id=?""", (submission_id, session["user_id"])).fetchone()
        if not row:
            abort(404)
        if row["status"] != "Reviewed":
            flash("Review the submission before publishing its grade.", "error")
            return redirect(url_for("submission_detail", submission_id=submission_id))
        published_at = datetime.now().isoformat(timespec="seconds")
        newly_published = not row["grade_published"]
        con.execute("UPDATE submissions SET grade_published=1, published_at=? WHERE id=?",
                    (published_at, submission_id))
        if not row["grade_published"] and row["student_id"]:
            con.execute("""INSERT INTO notifications
                (user_id,submission_id,kind,title,body,target_url,created_at)
                VALUES(?,?,?,?,?,?,?)""",
                (row["student_id"], submission_id, "grade_published", "Grade published",
                 "Your teacher published a grade for: " + row["assignment_title"],
                 url_for("student_progress"), published_at))
    if newly_published:
        event_bus.publish("grade.published", {"submission_id": submission_id})
    flash("Grade published to the student.", "success")
    return redirect(url_for("submission_detail", submission_id=submission_id))


@app.route("/student/progress")
def student_progress():
    with db() as con:
        rows = con.execute("""SELECT a.id, a.title, a.subject, a.max_marks,
            (SELECT COUNT(*) FROM submissions s WHERE s.assignment_id=a.id AND s.student_id=?) AS attempts,
            (SELECT s.score FROM submissions s WHERE s.assignment_id=a.id AND s.student_id=?
                AND s.grade_published=1 ORDER BY s.id DESC LIMIT 1) AS published_score,
            (SELECT s.published_at FROM submissions s WHERE s.assignment_id=a.id AND s.student_id=?
                AND s.grade_published=1 ORDER BY s.id DESC LIMIT 1) AS grade_date
            FROM assignments a
            JOIN class_members m ON m.class_id=a.class_id AND m.student_id=?
            WHERE a.status='published' ORDER BY a.id DESC""",
            (session["user_id"], session["user_id"], session["user_id"], session["user_id"])).fetchall()
    graded = [r for r in rows if r["published_score"] is not None and r["max_marks"]]
    average_pct = round(sum((r["published_score"] / r["max_marks"] * 100) for r in graded) / len(graded), 1) if graded else None
    return render_template("student_progress.html", progress=rows, graded_count=len(graded), average_pct=average_pct)



@app.route("/student/progress.csv")
def export_student_progress_csv():
    if session.get("role") != "student":
        abort(403)
    with db() as con:
        rows = con.execute("""SELECT a.title, a.subject, a.max_marks,
            (SELECT COUNT(*) FROM submissions s WHERE s.assignment_id=a.id AND s.student_id=?) AS attempts,
            (SELECT s.score FROM submissions s WHERE s.assignment_id=a.id AND s.student_id=? AND s.grade_published=1 ORDER BY s.id DESC LIMIT 1) AS published_score,
            (SELECT s.published_at FROM submissions s WHERE s.assignment_id=a.id AND s.student_id=? AND s.grade_published=1 ORDER BY s.id DESC LIMIT 1) AS grade_date
            FROM assignments a JOIN class_members m ON m.class_id=a.class_id AND m.student_id=?
            WHERE a.status='published' ORDER BY a.id DESC""",
            (session["user_id"], session["user_id"], session["user_id"], session["user_id"])).fetchall()
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["Assignment", "Subject", "Maximum Marks", "Attempts", "Published Score", "Published Percentage", "Grade Published At", "Status"])
    for row in rows:
        score, maximum = row["published_score"], row["max_marks"]
        percentage = round(score / maximum * 100, 1) if score is not None and maximum else ""
        status = "Graded" if score is not None else ("In review" if row["attempts"] else "Not submitted")
        writer.writerow([row["title"], row["subject"], maximum, row["attempts"], score if score is not None else "", percentage, row["grade_date"] or "", status])
    response = Response("\ufeff" + output.getvalue(), mimetype="text/csv; charset=utf-8")
    response.headers["Content-Disposition"] = 'attachment; filename="intelligrade-progress.csv"'
    response.headers["Cache-Control"] = "no-store"
    return response

@app.route("/evaluate", methods=["GET","POST"])
def evaluate():
    with db() as con:
        assignments = con.execute("SELECT * FROM assignments WHERE teacher_id=? ORDER BY title", (session["user_id"],)).fetchall()
    if request.method == "POST":
        assignment_id=request.form.get("assignment_id","")
        student=request.form.get("student_name","").strip()
        answer=request.form.get("answer","").strip()
        with db() as con:
            assignment=con.execute("SELECT * FROM assignments WHERE id=? AND teacher_id=?", (assignment_id, session["user_id"])).fetchone()
        if not assignment or not student or len(answer) < 10:
            flash("Choose an assignment, enter the student's name, and provide an answer of at least 10 characters.", "error")
            return render_template("evaluate.html", assignments=assignments)
        upload = request.files.get("attachment")
        upload_info, upload_error = _validate_upload(upload)
        if upload_error:
            flash(upload_error, "error")
            return render_template("evaluate.html", assignments=assignments)
        result=evaluate_submission(assignment["title"], assignment["rubric"], answer, assignment["max_marks"])
        with db() as con:
            cur=con.execute("""INSERT INTO submissions(assignment_id,student_name,answer,score,feedback,status,created_at,grade_published)
                VALUES(?,?,?,?,?,?,?,0)""", (assignment["id"],student,answer,result["score"],result["feedback"],"Evaluated",datetime.now().isoformat(timespec="minutes")))
            submission_id=cur.lastrowid
        if upload_info:
            _store_upload(upload, upload_info, "submission", session["user_id"], assignment["id"], submission_id)
        event_bus.publish("submission.created", {"submission_id":submission_id,"assignment_id":assignment["id"],"student":student})
        flash("Submission evaluated. Review the AI-assisted score before final grading.", "success")
        return redirect(url_for("submission_detail", submission_id=submission_id))
    return render_template("evaluate.html", assignments=assignments)

@app.route("/submissions/<int:submission_id>")
def submission_detail(submission_id):
    with db() as con:
        row=con.execute("""SELECT s.*, a.id AS assignment_id_ref, a.title AS assignment_title, a.rubric, a.max_marks, a.subject
            FROM submissions s JOIN assignments a ON a.id=s.assignment_id WHERE s.id=? AND a.teacher_id=?""",(submission_id,session["user_id"])).fetchone()
    if not row:
        flash("Submission not found.", "error")
        return redirect(url_for("submissions"))
    with db() as con:
        attachments = con.execute("SELECT * FROM file_attachments WHERE submission_id=? ORDER BY id", (submission_id,)).fetchall()
        history = con.execute("""SELECT id,created_at,status,score,grade_published FROM submissions
            WHERE assignment_id=(SELECT assignment_id FROM submissions WHERE id=?) AND
            (student_id=(SELECT student_id FROM submissions WHERE id=?) OR
             (student_id IS NULL AND student_name=(SELECT student_name FROM submissions WHERE id=?)))
            ORDER BY id DESC""", (submission_id, submission_id, submission_id)).fetchall()
        assignment_files = con.execute("SELECT * FROM file_attachments WHERE assignment_id=? AND kind='assignment' ORDER BY id", (row["assignment_id_ref"],)).fetchall()
        plag_matches = con.execute("""SELECT p.id, p.similarity, p.status, p.matched_words,
                CASE WHEN p.submission_id=? THEN s2.student_name ELSE s1.student_name END AS other_name
            FROM plagiarism_matches p
            JOIN submissions s1 ON s1.id=p.submission_id JOIN submissions s2 ON s2.id=p.other_submission_id
            WHERE p.submission_id=? OR p.other_submission_id=? ORDER BY p.similarity DESC""",
            (submission_id, submission_id, submission_id)).fetchall()
    return render_template("submission_detail.html", submission=row, attachments=attachments, history=history,
                           assignment_files=assignment_files, plag_matches=plag_matches)

@app.route("/files/<int:file_id>")
def download_attachment(file_id):
    with db() as con:
        file_row = con.execute("SELECT * FROM file_attachments WHERE id=?", (file_id,)).fetchone()
        if not file_row:
            abort(404)
        role = session.get("role")
        if role == "teacher":
            allowed = con.execute("SELECT 1 FROM assignments WHERE id=? AND teacher_id=?",
                                  (file_row["assignment_id"], session["user_id"])).fetchone()
        elif role == "student":
            allowed = con.execute("""SELECT 1 FROM assignments a JOIN class_members m ON m.class_id=a.class_id
                WHERE a.id=? AND a.status='published' AND m.student_id=?""",
                (file_row["assignment_id"], session["user_id"])).fetchone()
            if allowed and file_row["kind"] == "submission":
                allowed = con.execute("SELECT 1 FROM submissions WHERE id=? AND student_id=?",
                                      (file_row["submission_id"], session["user_id"])).fetchone()
        else:
            allowed = None
        if not allowed:
            abort(404)
        disk_path = os.path.join(UPLOAD_DIR, file_row["stored_name"])
        if not os.path.isfile(disk_path):
            abort(404)
        return send_file(disk_path, as_attachment=True, download_name=file_row["original_name"],
                         mimetype="application/octet-stream", max_age=0)


@app.route("/reports")
def reports():
    """Teacher-scoped analytics: assignment completion, class performance, trends and score bands."""
    teacher_id = session["user_id"]
    with db() as con:
        by_assignment = con.execute("""SELECT a.id, a.title, a.max_marks, a.class_id, a.status,
                COUNT(s.id) AS count, ROUND(AVG(CASE WHEN a.max_marks>0 THEN s.score*100.0/a.max_marks END),1) AS average,
                COUNT(DISTINCT s.student_id) AS students_submitted
            FROM assignments a LEFT JOIN submissions s ON s.assignment_id=a.id
            WHERE a.teacher_id=? GROUP BY a.id ORDER BY a.id DESC""", (teacher_id,)).fetchall()
        class_rows = con.execute("""SELECT c.id, c.name, c.subject,
                COUNT(DISTINCT m.student_id) AS student_count,
                COUNT(DISTINCT a.id) AS assignment_count,
                COUNT(DISTINCT CASE WHEN a.status='published' THEN a.id END) AS published_assignments,
                COUNT(DISTINCT CASE WHEN a.status='published' THEN m.student_id END) AS possible_student_assignments,
                COUNT(DISTINCT CASE WHEN a.status='published' AND s.student_id=m.student_id THEN CAST(a.id AS TEXT)||':'||CAST(m.student_id AS TEXT) END) AS completed_student_assignments,
                ROUND(AVG(CASE WHEN a.max_marks>0 THEN s.score*100.0/a.max_marks END),1) AS average_score
            FROM classes c
            LEFT JOIN class_members m ON m.class_id=c.id
            LEFT JOIN assignments a ON a.class_id=c.id AND a.teacher_id=c.teacher_id
            LEFT JOIN submissions s ON s.assignment_id=a.id AND s.student_id=m.student_id
            WHERE c.teacher_id=? GROUP BY c.id ORDER BY c.id DESC""", (teacher_id,)).fetchall()
        monthly = con.execute("""SELECT strftime('%Y-%m', s.created_at) AS month,
                COUNT(*) AS submissions, ROUND(AVG(CASE WHEN a.max_marks>0 THEN s.score*100.0/a.max_marks END),1) AS average
            FROM submissions s JOIN assignments a ON a.id=s.assignment_id
            WHERE a.teacher_id=? GROUP BY strftime('%Y-%m', s.created_at)
            ORDER BY month DESC LIMIT 6""", (teacher_id,)).fetchall()
        grade_bands = con.execute("""SELECT CASE
                WHEN (s.score*100.0/a.max_marks) < 50 THEN 'Below 50%'
                WHEN (s.score*100.0/a.max_marks) < 60 THEN '50–59%'
                WHEN (s.score*100.0/a.max_marks) < 70 THEN '60–69%'
                WHEN (s.score*100.0/a.max_marks) < 80 THEN '70–79%'
                WHEN (s.score*100.0/a.max_marks) < 90 THEN '80–89%'
                ELSE '90–100%' END AS band,
                CASE WHEN (s.score*100.0/a.max_marks) < 50 THEN 1 WHEN (s.score*100.0/a.max_marks) < 60 THEN 2 WHEN (s.score*100.0/a.max_marks) < 70 THEN 3
                     WHEN (s.score*100.0/a.max_marks) < 80 THEN 4 WHEN (s.score*100.0/a.max_marks) < 90 THEN 5 ELSE 6 END AS band_order,
                COUNT(*) AS count
            FROM submissions s JOIN assignments a ON a.id=s.assignment_id
            WHERE a.teacher_id=? AND a.max_marks>0 GROUP BY band, band_order ORDER BY band_order""", (teacher_id,)).fetchall()
        totals = con.execute("""SELECT COUNT(*) AS submissions, ROUND(AVG(CASE WHEN a.max_marks>0 THEN s.score*100.0/a.max_marks END),1) AS average,
                SUM(CASE WHEN a.max_marks>0 AND s.score*100.0/a.max_marks >= 50 THEN 1 ELSE 0 END) AS passing
            FROM submissions s JOIN assignments a ON a.id=s.assignment_id WHERE a.teacher_id=?""", (teacher_id,)).fetchone()
    class_analytics = []
    for row in class_rows:
        item = dict(row)
        denominator = item["student_count"] * item["published_assignments"]
        item["completion_rate"] = round(100 * item["completed_student_assignments"] / denominator) if denominator else None
        class_analytics.append(item)
    monthly = list(reversed(monthly))
    submission_total = totals["submissions"] or 0
    return render_template("reports.html", by_assignment=by_assignment, classes=class_analytics,
        monthly=monthly, grade_bands=grade_bands, totals=totals,
        pass_rate=round((totals["passing"] or 0) * 100 / submission_total) if submission_total else 0)

# ---------------------------------------------------------------- plagiarism (teacher)
def _teacher_match(con, match_id):
    return con.execute("""SELECT p.*, a.title AS assignment_title,
            s1.student_name AS name_a, s1.answer AS answer_a, s1.created_at AS created_a,
            s2.student_name AS name_b, s2.answer AS answer_b, s2.created_at AS created_b
        FROM plagiarism_matches p JOIN assignments a ON a.id=p.assignment_id
        JOIN submissions s1 ON s1.id=p.submission_id JOIN submissions s2 ON s2.id=p.other_submission_id
        WHERE p.id=? AND a.teacher_id=?""", (match_id, session["user_id"])).fetchone()


@app.route("/plagiarism")
def plagiarism_report():
    """Teacher-scoped list of similar-answer pairs across their assignments."""
    status = request.args.get("status", "open")
    if status not in ("open", "dismissed", "confirmed", "all"):
        status = "open"
    try:
        min_pct = max(0, min(100, int(request.args.get("min", round(PLAGIARISM_MEDIUM * 100)))))
    except ValueError:
        min_pct = round(PLAGIARISM_MEDIUM * 100)
    sql = """SELECT p.id, p.similarity, p.matched_words, p.status, p.ai_verdict, a.title AS assignment_title,
            s1.student_name AS name_a, s2.student_name AS name_b
        FROM plagiarism_matches p JOIN assignments a ON a.id=p.assignment_id
        JOIN submissions s1 ON s1.id=p.submission_id JOIN submissions s2 ON s2.id=p.other_submission_id
        WHERE a.teacher_id=? AND p.similarity>=?"""
    params = [session["user_id"], min_pct / 100]
    if status != "all":
        sql += " AND p.status=?"
        params.append(status)
    sql += " ORDER BY p.similarity DESC, p.id DESC LIMIT 300"
    with db() as con:
        matches = con.execute(sql, params).fetchall()
    return render_template("plagiarism_report.html", matches=matches, status=status, min_pct=min_pct)


@app.route("/plagiarism/<int:match_id>")
def plagiarism_compare(match_id):
    with db() as con:
        match = _teacher_match(con, match_id)
    if not match:
        flash("Comparison not found.", "error")
        return redirect(url_for("plagiarism_report"))
    result = plagiarism_analyze(match["answer_a"], match["answer_b"], with_segments=True)
    return render_template("plagiarism_compare.html", match=match, result=result)


@app.route("/plagiarism/<int:match_id>/review", methods=["POST"])
def plagiarism_review(match_id):
    action = request.form.get("action", "")
    new_status = {"dismiss": "dismissed", "confirm": "confirmed", "reopen": "open"}.get(action)
    if not new_status:
        abort(400, description="Unknown review action.")
    with db() as con:
        if not _teacher_match(con, match_id):
            abort(404)
        con.execute("UPDATE plagiarism_matches SET status=?, reviewed_by=?, reviewed_at=? WHERE id=?",
                    (new_status, session["user_id"], datetime.now().isoformat(timespec="seconds"), match_id))
    flash("Marked as " + new_status + ". This is your record only; students are not notified.", "success")
    return redirect(url_for("plagiarism_compare", match_id=match_id))


@app.route("/submissions/<int:submission_id>/plagiarism-check", methods=["POST"])
def submission_plagiarism_check(submission_id):
    with db() as con:
        owned = con.execute("""SELECT 1 FROM submissions s JOIN assignments a ON a.id=s.assignment_id
            WHERE s.id=? AND a.teacher_id=?""", (submission_id, session["user_id"])).fetchone()
        if not owned:
            abort(404)
        found = check_submission_plagiarism(con, submission_id)
    flash(f"Similarity check complete: {found} comparable answer(s) found." if found
          else "Similarity check complete: no similar answers found.", "success")
    return redirect(url_for("submission_detail", submission_id=submission_id))


# ---------------------------------------------------------------- administration
def _user_status_label(row):
    if not row["is_active"]:
        return "suspended"
    if row["role"] == "teacher":
        return row["teacher_status"]
    return "active"


@app.route("/admin/users")
def admin_users():
    q = request.args.get("q", "").strip()
    role = request.args.get("role", "")
    status = request.args.get("status", "")
    sql = "SELECT id,name,email,role,teacher_status,is_active,created_at,firebase_uid FROM users WHERE is_admin=0"
    params = []
    if q:
        sql += " AND (name LIKE ? OR email LIKE ?)"
        params += [f"%{q}%", f"%{q}%"]
    if role in ("teacher", "student"):
        sql += " AND role=?"
        params.append(role)
    if status == "suspended":
        sql += " AND is_active=0"
    elif status == "active":
        sql += " AND is_active=1 AND (role='student' OR teacher_status='approved')"
    elif status in ("pending", "rejected"):
        sql += " AND role='teacher' AND teacher_status=?"
        params.append(status)
    sql += " ORDER BY id DESC LIMIT 500"
    with db() as con:
        users = [dict(r, status_label=_user_status_label(r)) for r in con.execute(sql, params).fetchall()]
    return render_template("admin_users.html", users=users, q=q, role=role, status=status)


@app.route("/admin/users.csv")
def admin_users_csv():
    with db() as con:
        rows = con.execute("SELECT id,name,email,role,teacher_status,is_active,created_at FROM users WHERE is_admin=0 ORDER BY id").fetchall()
        _audit(con, "users_exported", "users", None, f"{len(rows)} users")
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["ID", "Name", "Email", "Role", "Status", "Created at"])
    for r in rows:
        writer.writerow([r["id"], _csv_safe(r["name"]), _csv_safe(r["email"]), r["role"], _user_status_label(r), r["created_at"]])
    response = Response("\ufeff" + output.getvalue(), mimetype="text/csv; charset=utf-8")
    response.headers["Content-Disposition"] = 'attachment; filename="intelligrade-users.csv"'
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/admin/users/<int:user_id>/status", methods=["POST"])
def admin_user_status(user_id):
    action = request.form.get("action", "")
    if action not in ("suspend", "reactivate"):
        abort(400, description="Unknown account action.")
    with db() as con:
        user = con.execute("SELECT id,name,is_admin FROM users WHERE id=?", (user_id,)).fetchone()
        if not user or user["is_admin"]:
            abort(404)
        con.execute("UPDATE users SET is_active=? WHERE id=?", (1 if action == "reactivate" else 0, user_id))
        _audit(con, "user_suspended" if action == "suspend" else "user_reactivated", "user", user_id, user["name"])
    flash(f"Account {'suspended' if action == 'suspend' else 'reactivated'}: {user['name']}.", "success")
    return redirect(request.referrer if (request.referrer or "").startswith(request.host_url) else url_for("admin_users"))


@app.route("/admin/users/<int:user_id>/reset-password", methods=["POST"])
def admin_user_reset_password(user_id):
    with db() as con:
        user = con.execute("SELECT id,name,is_admin,firebase_uid FROM users WHERE id=?", (user_id,)).fetchone()
        if not user or user["is_admin"]:
            abort(404)
        if user["firebase_uid"]:
            flash("This account signs in with Firebase. Reset its password from the Firebase console or the sign-in page.", "error")
            return redirect(url_for("admin_users"))
        temporary = secrets.token_urlsafe(9)
        con.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(temporary), user_id))
        _audit(con, "password_reset", "user", user_id, user["name"])
    flash(f"Temporary password for {user['name']}: {temporary}  - share it securely; they should change it under Account.", "success")
    return redirect(url_for("admin_users"))


@app.route("/admin/classes")
def admin_classes():
    with db() as con:
        classes = con.execute("""SELECT c.id, c.name, c.subject, c.join_code, c.created_at, u.name AS teacher_name,
                (SELECT COUNT(*) FROM class_members m WHERE m.class_id=c.id) AS student_count,
                (SELECT COUNT(*) FROM assignments a WHERE a.class_id=c.id) AS assignment_count,
                (SELECT COUNT(*) FROM submissions s JOIN assignments a ON a.id=s.assignment_id WHERE a.class_id=c.id) AS submission_count
            FROM classes c JOIN users u ON u.id=c.teacher_id ORDER BY c.id DESC""").fetchall()
    return render_template("admin_classes.html", classes=classes)


@app.route("/admin/classes/<int:class_id>/regenerate-code", methods=["POST"])
def admin_class_regenerate_code(class_id):
    with db() as con:
        cls = con.execute("SELECT id,name FROM classes WHERE id=?", (class_id,)).fetchone()
        if not cls:
            abort(404)
        code = "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(7))
        while con.execute("SELECT 1 FROM classes WHERE join_code=?", (code,)).fetchone():
            code = "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(7))
        con.execute("UPDATE classes SET join_code=? WHERE id=?", (code, class_id))
        _audit(con, "join_code_regenerated", "class", class_id, cls["name"])
    flash(f"New join code for {cls['name']}: {code}", "success")
    return redirect(url_for("admin_classes"))


@app.route("/admin/audit")
def admin_audit():
    with db() as con:
        entries = con.execute("""SELECT l.*, u.name AS admin_name FROM admin_audit_log l
            LEFT JOIN users u ON u.id=l.admin_id ORDER BY l.id DESC LIMIT 200""").fetchall()
    return render_template("admin_audit.html", entries=entries)


_assistant_hits = {}
_coach_hits = {}


@app.route("/student/coach")
def student_coach():
    with db() as con:
        enabled = agent_runner.is_enabled(con, "study_coach")
    return render_template("student_coach.html", enabled=enabled, ai_ready=llm_client.available())


@app.route("/student/coach/ask", methods=["POST"])
def student_coach_ask():
    with db() as con:
        if not agent_runner.is_enabled(con, "study_coach"):
            return jsonify(error="The study coach is not switched on for your school yet."), 403
    if not llm_client.available():
        return jsonify(error="The study coach is unavailable right now."), 503
    message = request.form.get("message", "").strip()
    if not message:
        return jsonify(error="Type a question first."), 400
    now = datetime.now().timestamp()
    hits = [t for t in _coach_hits.get(session["user_id"], []) if now - t < 600]
    if len(hits) >= 15:
        return jsonify(error="You are asking quickly. Take a short break and try again in a few minutes."), 429
    _coach_hits[session["user_id"]] = hits + [now]
    try:
        history = json.loads(request.form.get("history", "[]"))
    except ValueError:
        history = []
    try:
        answer, tool_calls = study_coach.ask(llm_client, db, session["user_id"], history, message)
    except LLMError as exc:
        logger.warning("Study coach failed: %s", exc)
        return jsonify(error="The study coach could not answer right now. Please try again later."), 502
    stamp = datetime.now().isoformat(timespec="seconds")
    with db() as con:  # usage log only; the conversation text is never stored
        con.execute("INSERT INTO agent_runs(agent_key,trigger,status,summary,details,items,started_at,finished_at) VALUES(?,?,?,?,?,?,?,?)",
                    ("study_coach", "chat", "ok", f"Answered a question using {tool_calls} data lookup(s).", "[]", 0, stamp, stamp))
    return jsonify(answer=answer, tool_calls=tool_calls)


@app.route("/assistant")
def assistant_page():
    with db() as con:
        enabled = agent_runner.is_enabled(con, "teacher_assistant")
    return render_template("assistant.html", ai_ready=llm_client.available() and enabled, enabled=enabled)


@app.route("/assistant/ask", methods=["POST"])
def assistant_ask():
    with db() as con:
        if not agent_runner.is_enabled(con, "teacher_assistant"):
            return jsonify(error="The Teacher Assistant has been switched off by an administrator."), 403
    if not llm_client.available():
        return jsonify(error="No AI provider is configured. Ask your administrator to add an API key."), 503
    message = request.form.get("message", "").strip()
    if not message:
        return jsonify(error="Type a question first."), 400
    now = datetime.now().timestamp()
    hits = [t for t in _assistant_hits.get(session["user_id"], []) if now - t < 600]
    if len(hits) >= 20:
        return jsonify(error="You are asking quickly. Please wait a few minutes and try again."), 429
    _assistant_hits[session["user_id"]] = hits + [now]
    try:
        history = json.loads(request.form.get("history", "[]"))
    except ValueError:
        history = []
    try:
        answer, tool_calls = teacher_assistant.ask(llm_client, db, session["user_id"], session.get("name"), history, message)
    except LLMError as exc:
        logger.warning("Assistant failed: %s", exc)
        return jsonify(error=str(exc)), 502
    with db() as con:  # usage log only: the question and answer text are not stored
        con.execute("INSERT INTO agent_runs(agent_key,trigger,status,summary,details,items,started_at,finished_at) VALUES(?,?,?,?,?,?,?,?)",
                    ("teacher_assistant", "chat", "ok", f"Answered a question using {tool_calls} data lookup(s).", "[]", 0,
                     datetime.now().isoformat(timespec="seconds"), datetime.now().isoformat(timespec="seconds")))
    return jsonify(answer=answer, tool_calls=tool_calls)


@app.route("/admin/agents")
def admin_agents():
    with db() as con:
        overview = agent_runner.overview(con)
        history = con.execute("SELECT * FROM agent_runs ORDER BY id DESC LIMIT 40").fetchall()
    ai = {"provider": llm_client.provider, "model": llm_client.model,
          "calls_today": llm_client.calls_today(), "limit": llm_client.daily_limit}
    return render_template("admin_agents.html", overview=overview, history=history, ai=ai,
                           scheduler_on=bool(agent_runner._scheduler and agent_runner._scheduler.is_alive()))


@app.route("/admin/agents/test-ai", methods=["POST"])
def admin_ai_test():
    """Admin connectivity check for the configured AI provider (sends a harmless fixed prompt)."""
    if not llm_client.available():
        flash("No AI provider is configured. Set GEMINI_API_KEY in .env and restart.", "error")
    else:
        try:
            started = time.perf_counter()
            reply = llm_client.complete("Reply with the single word OK.", "Connectivity test.", max_tokens=10, agent="admin_test")
            flash(f"AI provider reachable ({llm_client.provider}, {llm_client.model}). Model replied \"{reply[:40]}\" in {time.perf_counter() - started:.1f}s.", "success")
        except LLMError as exc:
            flash(f"AI provider test failed: {exc}", "error")
        with db() as con:
            _audit(con, "ai_provider_tested", "agent", None, llm_client.provider)
    return redirect(url_for("admin_agents"))


@app.route("/admin/agents/<key>/toggle", methods=["POST"])
def admin_agent_toggle(key):
    if key not in agent_runner.agents:
        abort(404)
    enable = request.form.get("enabled") == "1"
    with db() as con:
        agent_runner.set_enabled(con, key, enable)
        _audit(con, "agent_enabled" if enable else "agent_disabled", "agent", None, agent_runner.agents[key].name)
    flash(f"{agent_runner.agents[key].name} {'enabled' if enable else 'disabled'}.", "success")
    return redirect(url_for("admin_agents"))


@app.route("/admin/agents/<key>/run", methods=["POST"])
def admin_agent_run(key):
    if key not in agent_runner.agents:
        abort(404)
    result = agent_runner.run(key, trigger="manual:admin", force=True)
    with db() as con:
        _audit(con, "agent_run", "agent", None, agent_runner.agents[key].name)
    flash(f"{agent_runner.agents[key].name}: {result['summary']}", "success" if result["status"] == "ok" else "error")
    return redirect(url_for("admin_agents"))


# ---------------------------------------------------------------- account security
@app.route("/account/password", methods=["GET", "POST"])
def account_password():
    role = session.get("role")
    with db() as con:
        user = con.execute("SELECT id,password_hash,firebase_uid FROM users WHERE id=?", (session.get("user_id"),)).fetchone()
    if not user:
        session.clear()
        return redirect(url_for("portal_home"))
    managed = bool(user["firebase_uid"])
    if request.method == "POST" and not managed:
        current = request.form.get("current_password", "")
        new = request.form.get("new_password", "")
        confirm = request.form.get("confirm_password", "")
        minimum = 12 if role == "admin" else 8
        if not password_matches(user["password_hash"], current):
            flash("Your current password is incorrect.", "error")
        elif len(new) < minimum:
            flash(f"Use a new password of at least {minimum} characters.", "error")
        elif new != confirm:
            flash("The new passwords do not match.", "error")
        elif new == current:
            flash("Choose a password different from your current one.", "error")
        else:
            with db() as con:
                con.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(new), user["id"]))
                if role == "admin":
                    _audit(con, "admin_password_changed", "user", user["id"])
            flash("Password updated.", "success")
            return redirect(url_for("account_password"))
    back = {"teacher": "dashboard", "student": "student_dashboard", "admin": "admin_dashboard"}.get(role, "portal_home")
    shell = {"teacher": "base.html", "student": "student_base.html", "admin": "admin_base.html"}.get(role, "base.html")
    return render_template("account_password.html", managed=managed, back_url=url_for(back), min_length=12 if role == "admin" else 8, shell=shell)


init_db()

logger.info("Firebase Authentication is %s.", "ON" if FIREBASE_ENABLED else "OFF")
if DEMO_MODE:
    logger.info("Demo mode is ON - demo accounts are available (see the home page).")
else:
    logger.warning("Demo mode is OFF - demo accounts are not created. Copy .env.example to .env (INTELLIGRADE_DEMO_MODE=true) to enable them.")

def _start_agent_scheduler():
    """Start the background timer once (skips the Flask reloader's parent process)."""
    if os.getenv("AGENTS_ENABLED", "true").lower() != "true":
        logger.info("Agent scheduler disabled (AGENTS_ENABLED=false). Event-driven agents still run.")
        return
    if os.getenv("FLASK_DEBUG", "false").lower() == "true" and os.environ.get("WERKZEUG_RUN_MAIN") != "true":
        return
    agent_runner.start_scheduler(_float_env("AGENTS_INTERVAL_MINUTES", 15))


if __name__ == "__main__":
    _start_agent_scheduler()
    app.run(debug=os.getenv("FLASK_DEBUG", "false").lower() == "true")
