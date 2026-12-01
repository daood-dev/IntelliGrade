"""Teacher Assistant: a tool-using AI agent that answers questions about the teacher's own classes.

Safety design
- Tools are READ-ONLY. The assistant cannot grade, publish, edit or delete anything.
- Every query is scoped to ``teacher_id`` from the server-side session. The model never supplies it,
  so it cannot reach another teacher's data even if prompted to.
- Tools return statistics and names only (no student answer text), which limits prompt-injection exposure.
"""
from datetime import datetime

SYSTEM_PROMPT = (
    "You are the IntelliGrade teaching assistant for the teacher {name}. Answer questions about THEIR classes, "
    "assignments, students, review queue and similarity flags using the provided tools. Rules: never invent "
    "numbers - call a tool and use its result; if a tool returns an error or nothing, say so; you have read-only "
    "access and cannot change grades, publish marks or edit data (explain which page of the app to use instead); "
    "similarity flags are signals for human review, never proof of cheating - say so when discussing them; "
    "be concise and practical; plain text only. Today is {today}."
)


def _int(value, name):
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a whole number")


TOOLS = [
    {"name": "list_classes", "description": "List the teacher's classes with student and assignment counts.",
     "parameters": {"type": "object", "properties": {}}},
    {"name": "class_overview", "description": "Per-assignment submission and grading statistics for one class.",
     "parameters": {"type": "object", "properties": {"class_id": {"type": "integer"}}, "required": ["class_id"]}},
    {"name": "list_students", "description": "Students in a class with submitted counts, published average % and overdue missing tasks.",
     "parameters": {"type": "object", "properties": {"class_id": {"type": "integer"}}, "required": ["class_id"]}},
    {"name": "assignment_stats", "description": "Detailed statistics for one assignment: counts, average, score distribution, awaiting review.",
     "parameters": {"type": "object", "properties": {"assignment_id": {"type": "integer"}}, "required": ["assignment_id"]}},
    {"name": "review_queue", "description": "Submissions still waiting for instructor review, oldest first.",
     "parameters": {"type": "object", "properties": {"limit": {"type": "integer", "description": "max 20"}}}},
    {"name": "similarity_flags", "description": "Pairs of similar answers flagged by the integrity checker.",
     "parameters": {"type": "object", "properties": {"status": {"type": "string", "enum": ["open", "confirmed", "dismissed", "all"]}}}},
]


def make_executor(db, teacher_id):
    """Return execute(name, args) bound to one teacher. All SQL is filtered by that teacher."""

    def owned_class(con, class_id):
        row = con.execute("SELECT id,name,subject FROM classes WHERE id=? AND teacher_id=?", (class_id, teacher_id)).fetchone()
        if not row:
            raise ValueError("Class not found for this teacher")
        return row

    def execute(name, args):
        args = args or {}
        with db() as con:
            if name == "list_classes":
                rows = con.execute("""SELECT c.id, c.name, c.subject,
                    (SELECT COUNT(*) FROM class_members m WHERE m.class_id=c.id) AS students,
                    (SELECT COUNT(*) FROM assignments a WHERE a.class_id=c.id) AS assignments
                    FROM classes c WHERE c.teacher_id=? ORDER BY c.id""", (teacher_id,)).fetchall()
                return [dict(r) for r in rows]

            if name == "class_overview":
                cls = owned_class(con, _int(args.get("class_id"), "class_id"))
                rows = con.execute("""SELECT a.id, a.title, a.status, a.due_at, a.max_marks,
                    (SELECT COUNT(*) FROM class_members m WHERE m.class_id=a.class_id) AS enrolled,
                    (SELECT COUNT(DISTINCT s.student_id) FROM submissions s WHERE s.assignment_id=a.id AND s.student_id IS NOT NULL) AS students_submitted,
                    (SELECT COUNT(*) FROM submissions s WHERE s.assignment_id=a.id AND s.status='Evaluated') AS awaiting_review,
                    (SELECT ROUND(AVG(s.score*100.0/a.max_marks),1) FROM submissions s WHERE s.assignment_id=a.id AND s.grade_published=1) AS published_avg_pct
                    FROM assignments a WHERE a.class_id=? AND a.teacher_id=? ORDER BY a.id""", (cls["id"], teacher_id)).fetchall()
                return {"class": cls["name"], "assignments": [dict(r) for r in rows]}

            if name == "list_students":
                cls = owned_class(con, _int(args.get("class_id"), "class_id"))
                now = datetime.now().strftime("%Y-%m-%dT%H:%M")
                rows = con.execute("""SELECT u.id, u.name,
                    (SELECT COUNT(DISTINCT s.assignment_id) FROM submissions s JOIN assignments a ON a.id=s.assignment_id
                       WHERE s.student_id=u.id AND a.class_id=m.class_id) AS assignments_submitted,
                    (SELECT ROUND(AVG(s.score*100.0/a.max_marks),1) FROM submissions s JOIN assignments a ON a.id=s.assignment_id
                       WHERE s.student_id=u.id AND a.class_id=m.class_id AND s.grade_published=1 AND a.max_marks>0) AS published_avg_pct,
                    (SELECT COUNT(*) FROM assignments a WHERE a.class_id=m.class_id AND a.status='published'
                       AND a.due_at IS NOT NULL AND a.due_at<? AND NOT EXISTS
                       (SELECT 1 FROM submissions s WHERE s.assignment_id=a.id AND s.student_id=u.id)) AS overdue_missing
                    FROM class_members m JOIN users u ON u.id=m.student_id WHERE m.class_id=? ORDER BY u.name""",
                    (now, cls["id"])).fetchall()
                return {"class": cls["name"], "students": [dict(r) for r in rows]}

            if name == "assignment_stats":
                aid = _int(args.get("assignment_id"), "assignment_id")
                a = con.execute("SELECT id,title,max_marks,due_at,status FROM assignments WHERE id=? AND teacher_id=?", (aid, teacher_id)).fetchone()
                if not a:
                    raise ValueError("Assignment not found for this teacher")
                subs = con.execute("SELECT score,status,grade_published FROM submissions WHERE assignment_id=?", (aid,)).fetchall()
                pcts = [s["score"] * 100.0 / a["max_marks"] for s in subs if a["max_marks"]]
                buckets = {"under_50": 0, "50_to_69": 0, "70_to_84": 0, "85_plus": 0}
                for p in pcts:
                    buckets["under_50" if p < 50 else "50_to_69" if p < 70 else "70_to_84" if p < 85 else "85_plus"] += 1
                return {"title": a["title"], "status": a["status"], "due_at": a["due_at"], "max_marks": a["max_marks"],
                        "submissions": len(subs), "awaiting_review": sum(1 for s in subs if s["status"] == "Evaluated"),
                        "published": sum(1 for s in subs if s["grade_published"]),
                        "average_pct_incl_provisional": round(sum(pcts) / len(pcts), 1) if pcts else None,
                        "score_distribution_pct": buckets}

            if name == "review_queue":
                limit = max(1, min(20, _int(args.get("limit", 10), "limit")))
                rows = con.execute("""SELECT s.id AS submission_id, s.student_name, a.title AS assignment, s.created_at
                    FROM submissions s JOIN assignments a ON a.id=s.assignment_id
                    WHERE a.teacher_id=? AND s.status='Evaluated' ORDER BY s.created_at LIMIT ?""", (teacher_id, limit)).fetchall()
                now = datetime.now()
                out = []
                for r in rows:
                    item = dict(r)
                    try:
                        item["hours_waiting"] = round((now - datetime.fromisoformat(r["created_at"])).total_seconds() / 3600, 1)
                    except ValueError:
                        item["hours_waiting"] = None
                    out.append(item)
                return out

            if name == "similarity_flags":
                status = args.get("status", "open")
                if status not in ("open", "confirmed", "dismissed", "all"):
                    status = "open"
                sql = """SELECT p.id AS match_id, s1.student_name AS student_a, s2.student_name AS student_b,
                    a.title AS assignment, ROUND(p.similarity*100) AS similarity_pct, p.status, p.ai_verdict
                    FROM plagiarism_matches p JOIN assignments a ON a.id=p.assignment_id
                    JOIN submissions s1 ON s1.id=p.submission_id JOIN submissions s2 ON s2.id=p.other_submission_id
                    WHERE a.teacher_id=?"""
                params = [teacher_id]
                if status != "all":
                    sql += " AND p.status=?"
                    params.append(status)
                sql += " ORDER BY p.similarity DESC LIMIT 20"
                return [dict(r) for r in con.execute(sql, params).fetchall()]
        raise ValueError(f"Unknown tool: {name}")

    return execute


def ask(llm, db, teacher_id, teacher_name, history, message):
    """Run one assistant turn. `history` is a list of {"role","content"} from the browser (validated here)."""
    messages = []
    for item in (history or [])[-8:]:
        if isinstance(item, dict) and item.get("role") in ("user", "assistant") and isinstance(item.get("content"), str):
            messages.append({"role": item["role"], "content": item["content"][:2000]})
    while messages and messages[0]["role"] != "user":   # providers require the conversation to start with the user
        messages.pop(0)
    messages.append({"role": "user", "content": message[:1500]})
    system = SYSTEM_PROMPT.format(name=teacher_name or "the teacher", today=datetime.now().strftime("%A %d %B %Y"))
    return llm.run_tools(system, messages, TOOLS, make_executor(db, teacher_id), agent="teacher_assistant")
