"""Integration tests for the first security/data-integrity milestone.

Run after installing requirements.txt with: python -m unittest discover -s tests -v
All tests use temporary SQLite databases, not the normal application database.
"""
import os
import tempfile
from datetime import datetime, timedelta
import unittest
from pathlib import Path

_TEST_ROOT = tempfile.mkdtemp(prefix="intelligrade-test-import-")
os.environ["INTELLIGRADE_DB_PATH"] = str(Path(_TEST_ROOT) / "import.db")
os.environ["FLASK_SECRET_KEY"] = "test-secret-key-not-for-production"
os.environ["ADMIN_NAME"] = "Test Administrator"
os.environ["ADMIN_EMAIL"] = "admin@test.invalid"
os.environ["ADMIN_PASSWORD"] = "a-long-test-password-123"
os.environ["INTELLIGRADE_DEMO_MODE"] = "false"

import app as application  # noqa: E402


class IntelliGradeSecurityTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="intelligrade-test-")
        application.DB_PATH = str(Path(self.temp_dir.name) / "test.db")
        application.init_db()
        application.app.config.update(TESTING=True)
        self.client = application.app.test_client()

    def tearDown(self):
        self.temp_dir.cleanup()

    def token(self):
        with self.client.session_transaction() as sess:
            token = sess.get("csrf_token")
        if not token:
            self.client.get("/")
            with self.client.session_transaction() as sess:
                token = sess.get("csrf_token")
        return token

    def post_data(self, url, data):
        payload = dict(data)
        payload["csrf_token"] = self.token()
        return self.client.post(url, data=payload, follow_redirects=False)

    def test_new_teacher_is_pending_until_admin_approves(self):
        response = self.post_data("/register/teacher", {
            "name": "Pending Teacher", "email": "pending@test.invalid", "password": "teacher-password-1"
        })
        self.assertEqual(response.status_code, 302)
        with application.db() as con:
            row = con.execute("SELECT teacher_status,is_admin FROM users WHERE email=?", ("pending@test.invalid",)).fetchone()
        self.assertEqual(row["teacher_status"], "pending")
        self.assertEqual(row["is_admin"], 0)

        login = self.post_data("/teacher/login", {"email": "pending@test.invalid", "password": "teacher-password-1"})
        self.assertEqual(login.status_code, 200)
        self.assertIn(b"pending administrator approval", login.data.lower())

        admin_login = self.post_data("/admin/login", {"email": "admin@test.invalid", "password": "a-long-test-password-123"})
        self.assertEqual(admin_login.status_code, 302)
        with application.db() as con:
            pending_id = con.execute("SELECT id FROM users WHERE email=?", ("pending@test.invalid",)).fetchone()["id"]
        approval = self.post_data(f"/admin/teachers/{pending_id}/review", {"action": "approve"})
        self.assertEqual(approval.status_code, 302)
        with application.db() as con:
            row = con.execute("SELECT teacher_status FROM users WHERE email=?", ("pending@test.invalid",)).fetchone()
        self.assertEqual(row["teacher_status"], "approved")
        self.client.post("/logout", data={"csrf_token": self.token()})
        teacher_login = self.post_data("/teacher/login", {"email": "pending@test.invalid", "password": "teacher-password-1"})
        self.assertEqual(teacher_login.status_code, 302)
        self.assertIn("/teacher", teacher_login.headers["Location"])

    def test_csrf_required_for_post_requests(self):
        response = self.client.post("/register/student", data={
            "name": "Student", "email": "student@test.invalid", "password": "student-password"
        })
        self.assertEqual(response.status_code, 400)

    def test_student_registration_and_role_boundary(self):
        response = self.post_data("/register/student", {
            "name": "Student One", "email": "student@test.invalid", "password": "student-password"
        })
        self.assertEqual(response.status_code, 302)
        login = self.post_data("/student/login", {"email": "student@test.invalid", "password": "student-password"})
        self.assertEqual(login.status_code, 302)
        protected = self.client.get("/teacher/classes")
        self.assertEqual(protected.status_code, 302)
        self.assertIn("/student", protected.headers["Location"])

    def test_legacy_submission_migration_only_maps_unique_student_name(self):
        with application.db() as con:
            student_id = con.execute("INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                ("Same Name", "one@test.invalid", application.hash_password("password-one"), "student", "2026-01-01")).lastrowid
            assignment_id = con.execute("INSERT INTO assignments(title,subject,rubric,max_marks,created_at) VALUES(?,?,?,?,?)",
                ("Test", "Test", "criteria", 10, "2026-01-01")).lastrowid
            submission_id = con.execute("INSERT INTO submissions(assignment_id,student_name,answer,score,feedback,status,created_at) VALUES(?,?,?,?,?,?,?)",
                (assignment_id, "Same Name", "answer text", 5, "feedback", "Evaluated", "2026-01-01")).lastrowid
        application.init_db()
        with application.db() as con:
            row = con.execute("SELECT student_id FROM submissions WHERE id=?", (submission_id,)).fetchone()
        self.assertEqual(row["student_id"], student_id)

        with application.db() as con:
            con.execute("INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                ("Same Name", "two@test.invalid", application.hash_password("password-two"), "student", "2026-01-01"))
            submission_id2 = con.execute("INSERT INTO submissions(assignment_id,student_name,answer,score,feedback,status,created_at) VALUES(?,?,?,?,?,?,?)",
                (assignment_id, "Same Name", "another answer", 5, "feedback", "Evaluated", "2026-01-01")).lastrowid
        application.init_db()
        with application.db() as con:
            row = con.execute("SELECT student_id FROM submissions WHERE id=?", (submission_id2,)).fetchone()
        self.assertIsNone(row["student_id"])



    def _seed_grade_workflow(self):
        with application.db() as con:
            teacher_id = con.execute(
                "INSERT INTO users(name,email,password_hash,role,created_at,teacher_status) VALUES(?,?,?,?,?,?)",
                ("Grade Teacher", "grade-teacher@test.invalid", application.hash_password("teacher-password"), "teacher", "2026-01-01", "approved")
            ).lastrowid
            student_id = con.execute(
                "INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                ("Grade Student", "grade-student@test.invalid", application.hash_password("student-password"), "student", "2026-01-01")
            ).lastrowid
            class_id = con.execute(
                "INSERT INTO classes(teacher_id,name,subject,join_code,created_at) VALUES(?,?,?,?,?)",
                (teacher_id, "Biology", "Science", "GRADE4U", "2026-01-01")
            ).lastrowid
            con.execute("INSERT INTO class_members(class_id,student_id,joined_at) VALUES(?,?,?)",
                        (class_id, student_id, "2026-01-01"))
            assignment_id = con.execute(
                """INSERT INTO assignments(title,subject,rubric,max_marks,created_at,teacher_id,class_id,status)
                   VALUES(?,?,?,?,?,?,?,?)""",
                ("Cell structure", "Science", "Accuracy and clarity", 20, "2026-01-01", teacher_id, class_id, "published")
            ).lastrowid
            submission_id = con.execute(
                """INSERT INTO submissions(assignment_id,student_name,student_id,answer,score,feedback,status,created_at,grade_published)
                   VALUES(?,?,?,?,?,?,?,?,0)""",
                (assignment_id, "Grade Student", student_id, "A sufficiently detailed student answer.", 16, "Private teacher feedback", "Reviewed", "2026-01-02")
            ).lastrowid
        return teacher_id, student_id, assignment_id, submission_id

    def test_unpublished_grade_is_hidden_from_student(self):
        _, student_id, _, submission_id = self._seed_grade_workflow()
        with self.client.session_transaction() as sess:
            sess["role"] = "student"
            sess["user_id"] = student_id
            sess["name"] = "Grade Student"
        response = self.client.get(f"/student/submissions/{submission_id}")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Submission received", response.data)
        self.assertNotIn(b"Private teacher feedback", response.data)
        self.assertNotIn(b"Published score", response.data)

    def test_teacher_can_publish_only_reviewed_grade(self):
        teacher_id, _, _, submission_id = self._seed_grade_workflow()
        with self.client.session_transaction() as sess:
            sess["role"] = "teacher"
            sess["user_id"] = teacher_id
            sess["name"] = "Grade Teacher"
            sess["csrf_token"] = "test-csrf-token"
        response = self.client.post(
            f"/submissions/{submission_id}/publish-grade",
            data={"csrf_token": "test-csrf-token"},
            follow_redirects=False
        )
        self.assertEqual(response.status_code, 302)
        with application.db() as con:
            row = con.execute("SELECT grade_published,published_at FROM submissions WHERE id=?", (submission_id,)).fetchone()
        self.assertEqual(row["grade_published"], 1)
        self.assertTrue(row["published_at"])


    def test_ai_suggestion_is_saved_separately_without_changing_grade(self):
        teacher_id, _, _, submission_id = self._seed_grade_workflow()
        with self.client.session_transaction() as sess:
            sess["role"] = "teacher"
            sess["user_id"] = teacher_id
            sess["name"] = "Grade Teacher"
            sess["csrf_token"] = "test-csrf-token"
        original = application.evaluate_submission
        application.evaluate_submission = lambda title, rubric, answer, max_marks: {
            "score": 18, "feedback": "Suggested feedback", "engine": "Test engine"
        }
        try:
            response = self.client.post(
                f"/submissions/{submission_id}/ai-suggest",
                data={"csrf_token": "test-csrf-token"},
                follow_redirects=False
            )
        finally:
            application.evaluate_submission = original
        self.assertEqual(response.status_code, 302)
        with application.db() as con:
            row = con.execute("""SELECT score,feedback,status,grade_published,ai_suggestion_score,
                ai_suggestion_feedback,ai_suggestion_engine FROM submissions WHERE id=?""",
                (submission_id,)).fetchone()
        self.assertEqual(row["score"], 16)
        self.assertEqual(row["feedback"], "Private teacher feedback")
        self.assertEqual(row["status"], "Reviewed")
        self.assertEqual(row["grade_published"], 0)
        self.assertEqual(row["ai_suggestion_score"], 18)
        self.assertEqual(row["ai_suggestion_feedback"], "Suggested feedback")
        self.assertEqual(row["ai_suggestion_engine"], "Test engine")


    def test_teacher_can_post_class_announcement_and_enrolled_student_sees_it(self):
        teacher_id, student_id, _, _ = self._seed_grade_workflow()
        with application.db() as con:
            class_id = con.execute("SELECT id FROM classes WHERE teacher_id=?", (teacher_id,)).fetchone()["id"]
        with self.client.session_transaction() as sess:
            sess["role"] = "teacher"
            sess["user_id"] = teacher_id
            sess["name"] = "Grade Teacher"
            sess["csrf_token"] = "announce-csrf"
        response = self.client.post(
            f"/teacher/classes/{class_id}/announcements",
            data={"csrf_token": "announce-csrf", "title": "Room change", "body": "Class meets in room 204."},
            follow_redirects=False
        )
        self.assertEqual(response.status_code, 302)
        with application.db() as con:
            row = con.execute("SELECT title,body,class_id,teacher_id FROM class_announcements").fetchone()
        self.assertEqual(row["title"], "Room change")
        self.assertEqual(row["body"], "Class meets in room 204.")
        self.assertEqual(row["class_id"], class_id)
        self.assertEqual(row["teacher_id"], teacher_id)

        with self.client.session_transaction() as sess:
            sess["role"] = "student"
            sess["user_id"] = student_id
            sess["name"] = "Grade Student"
        response = self.client.get("/student")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Room change", response.data)
        self.assertIn(b"Class meets in room 204.", response.data)

    def test_teacher_cannot_post_announcement_to_another_teachers_class(self):
        teacher_id, _, _, _ = self._seed_grade_workflow()
        with application.db() as con:
            other_teacher = con.execute(
                "INSERT INTO users(name,email,password_hash,role,created_at,teacher_status) VALUES(?,?,?,?,?,?)",
                ("Other Teacher", "other-teacher@test.invalid", application.hash_password("teacher-password"),
                 "teacher", "2026-01-01", "approved")
            ).lastrowid
            other_class = con.execute(
                "INSERT INTO classes(teacher_id,name,subject,join_code,created_at) VALUES(?,?,?,?,?)",
                (other_teacher, "Other class", "Math", "OTHER4U", "2026-01-01")
            ).lastrowid
        with self.client.session_transaction() as sess:
            sess["role"] = "teacher"
            sess["user_id"] = teacher_id
            sess["name"] = "Grade Teacher"
            sess["csrf_token"] = "announce-csrf"
        response = self.client.post(
            f"/teacher/classes/{other_class}/announcements",
            data={"csrf_token": "announce-csrf", "title": "Unauthorized", "body": "Not allowed."},
            follow_redirects=False
        )
        self.assertEqual(response.status_code, 404)
        with application.db() as con:
            count = con.execute("SELECT COUNT(*) FROM class_announcements").fetchone()[0]
        self.assertEqual(count, 0)


    def test_announcement_creates_notification_for_enrolled_student(self):
        teacher_id, student_id, _, _ = self._seed_grade_workflow()
        with application.db() as con:
            class_id = con.execute("SELECT id FROM classes WHERE teacher_id=?", (teacher_id,)).fetchone()["id"]
        with self.client.session_transaction() as sess:
            sess.update({"role": "teacher", "user_id": teacher_id, "name": "Grade Teacher", "csrf_token": "notify-csrf"})
        response = self.client.post(
            f"/teacher/classes/{class_id}/announcements",
            data={"csrf_token": "notify-csrf", "title": "Exam reminder", "body": "Bring your notes."},
            follow_redirects=False
        )
        self.assertEqual(response.status_code, 302)
        with application.db() as con:
            row = con.execute("SELECT user_id,kind,title,read_at FROM notifications WHERE user_id=?", (student_id,)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["kind"], "announcement")
        self.assertEqual(row["title"], "Exam reminder")
        self.assertIsNone(row["read_at"])
        with self.client.session_transaction() as sess:
            sess.update({"role": "student", "user_id": student_id, "name": "Grade Student"})
        page = self.client.get("/notifications")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Exam reminder", page.data)
        with application.db() as con:
            notification_id = con.execute("SELECT id FROM notifications WHERE user_id=?", (student_id,)).fetchone()["id"]
        response = self.client.post(f"/notifications/{notification_id}/read",
            data={"csrf_token": "notify-csrf"}, follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        with application.db() as con:
            row = con.execute("SELECT read_at FROM notifications WHERE id=?", (notification_id,)).fetchone()
        self.assertIsNotNone(row["read_at"])

    def test_grade_publication_creates_student_notification_once(self):
        teacher_id, student_id, _, submission_id = self._seed_grade_workflow()
        with application.db() as con:
            con.execute("UPDATE submissions SET grade_published=0,status='Reviewed' WHERE id=?", (submission_id,))
        with self.client.session_transaction() as sess:
            sess.update({"role": "teacher", "user_id": teacher_id, "name": "Grade Teacher", "csrf_token": "grade-notify-csrf"})
        for _ in range(2):
            response = self.client.post(f"/submissions/{submission_id}/publish-grade",
                data={"csrf_token": "grade-notify-csrf"}, follow_redirects=False)
            self.assertEqual(response.status_code, 302)
        with application.db() as con:
            count = con.execute("SELECT COUNT(*) FROM notifications WHERE user_id=? AND kind='grade_published'",
                                (student_id,)).fetchone()[0]
        self.assertEqual(count, 1)


    def test_analytics_reports_class_completion_trends_and_grade_bands(self):
        with application.db() as con:
            teacher_id = con.execute("INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                ("Analytics Teacher", "analytics-teacher@test.invalid", "x", "teacher", "2026-01-01")).lastrowid
            student_id = con.execute("INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                ("Analytics Student", "analytics-student@test.invalid", "x", "student", "2026-01-01")).lastrowid
            class_id = con.execute("INSERT INTO classes(teacher_id,name,subject,join_code,created_at) VALUES(?,?,?,?,?)",
                (teacher_id, "Science 7", "Science", "ANALYTICS7", "2026-01-01")).lastrowid
            con.execute("INSERT INTO class_members(class_id,student_id,joined_at) VALUES(?,?,?)",
                (class_id, student_id, "2026-01-01"))
            assignment_id = con.execute("INSERT INTO assignments(title,subject,rubric,max_marks,created_at,teacher_id,class_id,status) VALUES(?,?,?,?,?,?,?,?)",
                ("Lab report", "Science", "Clear reasoning", 100, "2026-01-01", teacher_id, class_id, "published")).lastrowid
            con.execute("INSERT INTO submissions(assignment_id,student_name,answer,score,feedback,status,created_at,student_id,grade_published) VALUES(?,?,?,?,?,?,?,?,?)",
                (assignment_id, "Analytics Student", "Answer", 85, "Good", "Reviewed", "2026-02-15T10:00:00", student_id, 1))
            # An unrelated teacher's data must not leak into the report.
            other_teacher = con.execute("INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                ("Other Teacher", "other-analytics@test.invalid", "x", "teacher", "2026-01-01")).lastrowid
            con.execute("INSERT INTO assignments(title,subject,rubric,max_marks,created_at,teacher_id) VALUES(?,?,?,?,?,?)",
                ("Private assignment", "Math", "Show work", 100, "2026-01-01", other_teacher))
        with self.client.session_transaction() as sess:
            sess.update({"role": "teacher", "user_id": teacher_id, "name": "Analytics Teacher"})
        response = self.client.get("/reports")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Science 7", response.data)
        self.assertIn(b"100%", response.data)
        self.assertIn(b"Lab report", response.data)
        self.assertIn("80–89".encode(), response.data)
        self.assertNotIn(b"Private assignment", response.data)


class StudentProgressExportStaticTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="intelligrade-test-")
        application.DB_PATH = str(Path(self.temp_dir.name) / "test.db")
        application.init_db()
        application.app.config.update(TESTING=True)
        self.client = application.app.test_client()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_export_route_is_student_scoped(self):
        source = Path(__file__).resolve().parents[1].joinpath("app.py").read_text(encoding="utf-8")
        self.assertIn('@app.route("/student/progress.csv")', source)
        self.assertIn('if session.get("role") != "student":', source)
        self.assertIn('s.grade_published=1', source)

    def test_student_pdf_and_csv_require_student_login(self):
        response = self.client.get("/student/progress.pdf")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/student/login", response.headers["Location"])
        response = self.client.get("/student/progress.csv")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/student/login", response.headers["Location"])

    def test_teacher_class_pdf_requires_teacher_login(self):
        response = self.client.get("/teacher/reports/class/1.pdf")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/teacher/login", response.headers["Location"])


class FirebaseAuthTests(unittest.TestCase):
    """Firebase verification is mocked, so these run offline."""
    def setUp(self):
        from unittest import mock
        self.mock = mock
        self.temp_dir = tempfile.TemporaryDirectory(prefix="intelligrade-fb-")
        application.DB_PATH = str(Path(self.temp_dir.name) / "test.db")
        application.init_db()
        application.app.config.update(TESTING=True, FIREBASE_ENABLED=True,
            FIREBASE_WEB_CONFIG={"apiKey": "k", "authDomain": "d", "projectId": "p", "appId": "a"})
        self._old = application.FIREBASE_ENABLED
        application.FIREBASE_ENABLED = True
        self.client = application.app.test_client()

    def tearDown(self):
        application.FIREBASE_ENABLED = self._old
        application.app.config["FIREBASE_ENABLED"] = False
        self.temp_dir.cleanup()

    def exchange(self, claims, role="student", **extra):
        self.client.get("/")
        with self.client.session_transaction() as sess:
            token = sess["csrf_token"]
        data = {"csrf_token": token, "role": role, "id_token": "fake", **extra}
        with self.mock.patch.object(application, "_verify_firebase_token", return_value=claims):
            return self.client.post("/auth/firebase/session", data=data)

    def test_login_pages_show_firebase_form_when_enabled(self):
        self.assertIn(b"fb-form", self.client.get("/student/login").data)
        self.assertIn(b"fb-form", self.client.get("/register/teacher").data)

    def test_new_verified_student_is_created_and_logged_in(self):
        r = self.exchange({"uid": "u1", "email": "New@Test.invalid", "email_verified": True, "name": "New Student"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["redirect"], "/student")
        with application.db() as con:
            row = con.execute("SELECT role,firebase_uid,teacher_status FROM users WHERE email='new@test.invalid'").fetchone()
        self.assertEqual((row["role"], row["firebase_uid"]), ("student", "u1"))
        self.assertEqual(self.client.get("/student").status_code, 200)

    def test_unverified_email_is_rejected(self):
        r = self.exchange({"uid": "u2", "email": "x@test.invalid", "email_verified": False})
        self.assertEqual(r.status_code, 401)
        with application.db() as con:
            self.assertIsNone(con.execute("SELECT 1 FROM users WHERE email='x@test.invalid'").fetchone())

    def test_new_teacher_is_pending_and_gets_no_session(self):
        r = self.exchange({"uid": "u3", "email": "t@test.invalid", "email_verified": True, "name": "T"}, role="teacher")
        self.assertTrue(r.get_json()["pending"])
        self.assertEqual(self.client.get("/teacher").status_code, 302)

    def test_admin_cannot_use_firebase(self):
        r = self.exchange({"uid": "u4", "email": "admin@test.invalid", "email_verified": True}, role="teacher")
        self.assertEqual(r.status_code, 403)

    def test_wrong_portal_and_uid_mismatch_are_rejected(self):
        self.exchange({"uid": "u5", "email": "s@test.invalid", "email_verified": True})
        self.assertEqual(self.exchange({"uid": "u5", "email": "s@test.invalid", "email_verified": True}, role="teacher").status_code, 403)
        self.assertEqual(self.exchange({"uid": "other", "email": "s@test.invalid", "email_verified": True}).status_code, 403)

    def test_invalid_token_and_missing_csrf(self):
        self.client.get("/")
        with self.client.session_transaction() as sess:
            token = sess["csrf_token"]
        with self.mock.patch.object(application, "_verify_firebase_token", side_effect=ValueError("bad")):
            r = self.client.post("/auth/firebase/session", data={"csrf_token": token, "role": "student", "id_token": "x"})
        self.assertEqual(r.status_code, 401)
        self.assertEqual(self.client.post("/auth/firebase/session", data={"role": "student", "id_token": "x"}).status_code, 400)

    def test_disabled_returns_404(self):
        application.FIREBASE_ENABLED = False
        r = self.exchange({"uid": "u", "email": "a@test.invalid", "email_verified": True})
        self.assertEqual(r.status_code, 404)


class PlagiarismAndAdminTests(unittest.TestCase):
    COPY_A = ("Machine learning lets systems learn patterns from data and supervised learning trains models "
              "on labelled examples such as spam filtering in email inboxes every day.")
    COPY_B = ("Machine learning lets systems learn patterns from data and supervised learning trains models "
              "on labelled examples such as spam filtering in email inboxes today.")
    OTHER = ("A hybrid architecture combines MVC for structure with an event bus so components react "
             "to events without tight coupling between them at all.")

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="intelligrade-pa-")
        application.DB_PATH = str(Path(self.temp_dir.name) / "test.db")
        application.init_db()
        application.app.config.update(TESTING=True)
        self.client = application.app.test_client()
        h = application.hash_password
        with application.db() as con:
            def user(name, email, role, admin=0, pw="password-123"):
                return con.execute("INSERT INTO users(name,email,password_hash,role,created_at,is_admin,teacher_status) VALUES(?,?,?,?,?,?,?)",
                                   (name, email, h(pw), role, "2026-01-01", admin, "approved")).lastrowid
            self.teacher = user("Teacher One", "t1@test.invalid", "teacher")
            self.teacher2 = user("Teacher Two", "t2@test.invalid", "teacher")
            self.s1 = user("Student One", "s1@test.invalid", "student")
            self.s2 = user("Student Two", "s2@test.invalid", "student")
            self.s3 = user("Student Three", "s3@test.invalid", "student")
            self.admin = user("Admin Two", "admin2@test.invalid", "teacher", admin=1, pw="admin-password-123")
            cls = con.execute("INSERT INTO classes(teacher_id,name,subject,join_code,created_at) VALUES(?,?,?,?,?)",
                              (self.teacher, "C", "S", "PLAG123", "2026-01-01")).lastrowid
            self.assignment = con.execute("INSERT INTO assignments(title,subject,rubric,max_marks,created_at,teacher_id,class_id) VALUES(?,?,?,?,?,?,?)",
                                          ("A", "S", "machine learning data", 20, "2026-01-01", self.teacher, cls)).lastrowid
            self.sub = {}
            for key, uid, name, text in [("a", self.s1, "Student One", self.COPY_A), ("b", self.s2, "Student Two", self.COPY_B),
                                         ("c", self.s3, "Student Three", self.OTHER), ("a2", self.s1, "Student One", self.COPY_A)]:
                self.sub[key] = con.execute("""INSERT INTO submissions(assignment_id,student_name,student_id,answer,score,feedback,status,created_at,grade_published)
                    VALUES(?,?,?,?,?,?,?,?,0)""", (self.assignment, name, uid, text, 10, "f", "Evaluated", "2026-01-02")).lastrowid
            for key in ("a", "b", "c", "a2"):
                application.check_submission_plagiarism(con, self.sub[key])

    def tearDown(self):
        self.temp_dir.cleanup()

    def login_as(self, uid, role):
        self.client.get("/")
        with self.client.session_transaction() as sess:
            sess.update({"user_id": uid, "role": role, "name": "x"})

    def post(self, url, data=None):
        with self.client.session_transaction() as sess:
            token = sess.get("csrf_token")
        return self.client.post(url, data={**(data or {}), "csrf_token": token})

    def test_copied_answers_are_flagged_but_not_own_resubmissions_or_unrelated(self):
        with application.db() as con:
            pairs = {tuple(sorted((r["submission_id"], r["other_submission_id"])))
                     for r in con.execute("SELECT * FROM plagiarism_matches").fetchall()}
        self.assertIn(tuple(sorted((self.sub["a"], self.sub["b"]))), pairs)
        self.assertNotIn(tuple(sorted((self.sub["a"], self.sub["a2"]))), pairs)
        self.assertFalse(any(self.sub["c"] in pair for pair in pairs))

    def test_high_similarity_notifies_teacher_once(self):
        with application.db() as con:
            n = con.execute("SELECT COUNT(*) FROM notifications WHERE user_id=? AND kind='plagiarism'", (self.teacher,)).fetchone()[0]
        self.assertGreaterEqual(n, 1)
        with application.db() as con:
            application.check_submission_plagiarism(con, self.sub["a"])
            n2 = con.execute("SELECT COUNT(*) FROM notifications WHERE user_id=? AND kind='plagiarism'", (self.teacher,)).fetchone()[0]
        self.assertEqual(n, n2)

    def test_teacher_can_view_and_review_but_other_teacher_cannot(self):
        with application.db() as con:
            match_id = con.execute("SELECT id FROM plagiarism_matches ORDER BY similarity DESC").fetchone()["id"]
        self.login_as(self.teacher, "teacher")
        self.assertEqual(self.client.get("/plagiarism").status_code, 200)
        page = self.client.get(f"/plagiarism/{match_id}")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"<mark>", page.data)
        self.assertEqual(self.post(f"/plagiarism/{match_id}/review", {"action": "confirm"}).status_code, 302)
        with application.db() as con:
            self.assertEqual(con.execute("SELECT status FROM plagiarism_matches WHERE id=?", (match_id,)).fetchone()[0], "confirmed")
        self.login_as(self.teacher2, "teacher")
        self.assertEqual(self.client.get(f"/plagiarism/{match_id}").status_code, 302)
        self.assertEqual(self.post(f"/plagiarism/{match_id}/review", {"action": "dismiss"}).status_code, 404)

    def test_students_cannot_see_plagiarism_pages(self):
        self.login_as(self.s1, "student")
        self.assertEqual(self.client.get("/plagiarism").status_code, 302)

    def test_admin_pages_require_admin(self):
        self.login_as(self.teacher, "teacher")
        for url in ("/admin/users", "/admin/classes", "/admin/audit", "/admin/users.csv"):
            self.assertEqual(self.client.get(url).status_code, 403, url)
        self.login_as(self.admin, "admin")
        for url in ("/admin", "/admin/users", "/admin/classes", "/admin/audit", "/admin/users.csv", "/admin/users?role=student&status=active"):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_suspend_blocks_existing_session_and_login_until_reactivated(self):
        self.login_as(self.admin, "admin")
        self.assertEqual(self.post(f"/admin/users/{self.s1}/status", {"action": "suspend"}).status_code, 302)
        self.client.get("/logout")
        self.login_as(self.s1, "student")
        r = self.client.get("/student")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/student/login", r.headers["Location"])
        login = self.client.post("/student/login", data={"email": "s1@test.invalid", "password": "password-123",
                                                          "csrf_token": self.token()})
        self.assertIn(b"suspended", login.data.lower())
        self.login_as(self.admin, "admin")
        self.post(f"/admin/users/{self.s1}/status", {"action": "reactivate"})
        self.login_as(self.s1, "student")
        self.assertEqual(self.client.get("/student").status_code, 200)

    def token(self):
        self.client.get("/")
        with self.client.session_transaction() as sess:
            return sess["csrf_token"]

    def test_admin_cannot_suspend_admin_and_actions_are_audited(self):
        self.login_as(self.admin, "admin")
        self.assertEqual(self.post(f"/admin/users/{self.admin}/status", {"action": "suspend"}).status_code, 404)
        self.post(f"/admin/users/{self.s2}/status", {"action": "suspend"})
        with application.db() as con:
            row = con.execute("SELECT action,admin_id FROM admin_audit_log ORDER BY id DESC").fetchone()
        self.assertEqual((row["action"], row["admin_id"]), ("user_suspended", self.admin))

    def test_password_reset_gives_working_temporary_password_without_logging_it(self):
        self.login_as(self.admin, "admin")
        r = self.client.post(f"/admin/users/{self.s2}/reset-password", data={"csrf_token": self.token()}, follow_redirects=True)
        self.assertIn(b"Temporary password for Student Two", r.data)
        import re
        temp = re.search(rb"Temporary password for Student Two: (\S+)", r.data).group(1).decode()
        with application.db() as con:
            h = con.execute("SELECT password_hash FROM users WHERE id=?", (self.s2,)).fetchone()[0]
            logged = " ".join(str(x["detail"]) for x in con.execute("SELECT detail FROM admin_audit_log").fetchall())
        self.assertTrue(application.password_matches(h, temp))
        self.assertNotIn(temp, logged)

    def test_user_can_change_own_password(self):
        self.login_as(self.s3, "student")
        bad = self.post("/account/password", {"current_password": "wrong", "new_password": "new-password-1", "confirm_password": "new-password-1"})
        self.assertEqual(bad.status_code, 200)
        self.assertIn(b"incorrect", bad.data)
        ok = self.post("/account/password", {"current_password": "password-123", "new_password": "new-password-1", "confirm_password": "new-password-1"})
        self.assertEqual(ok.status_code, 302)
        with application.db() as con:
            h = con.execute("SELECT password_hash FROM users WHERE id=?", (self.s3,)).fetchone()[0]
        self.assertTrue(application.password_matches(h, "new-password-1"))

    def test_users_csv_neutralises_formulas(self):
        with application.db() as con:
            con.execute("UPDATE users SET name='=HYPERLINK(\"x\")' WHERE id=?", (self.s3,))
        self.login_as(self.admin, "admin")
        body = self.client.get("/admin/users.csv").data.decode("utf-8")
        self.assertIn("'=HYPERLINK", body)
        self.assertNotIn(",=HYPERLINK", body)


class AgentTestBase(unittest.TestCase):
    TEXT = ("Machine learning lets systems learn patterns from data and supervised learning trains models "
            "on labelled examples such as spam filtering in email inboxes every day.")

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="intelligrade-ag-")
        application.DB_PATH = str(Path(self.temp_dir.name) / "test.db")
        application.UPLOAD_DIR = str(Path(self.temp_dir.name) / "uploads")
        application.init_db()
        application.app.config.update(TESTING=True)
        self.client = application.app.test_client()
        h = application.hash_password
        now = datetime.now()
        with application.db() as con:
            def user(name, email, role, status="approved", admin=0, created="2026-01-01"):
                return con.execute("INSERT INTO users(name,email,password_hash,role,created_at,is_admin,teacher_status) VALUES(?,?,?,?,?,?,?)",
                                   (name, email, h("password-123"), role, created, admin, status)).lastrowid
            self.teacher = user("Teacher", "t@ag.invalid", "teacher")
            self.s1 = user("Stu One", "s1@ag.invalid", "student")
            self.s2 = user("Stu Two", "s2@ag.invalid", "student")
            self.admin = user("Admin", "adm@ag.invalid", "teacher", admin=1)
            self.cls = con.execute("INSERT INTO classes(teacher_id,name,subject,join_code,created_at) VALUES(?,?,?,?,?)",
                                   (self.teacher, "Class", "Sub", "AGENT01", "2026-01-01")).lastrowid
            for sid in (self.s1, self.s2):
                con.execute("INSERT INTO class_members(class_id,student_id,joined_at) VALUES(?,?,?)", (self.cls, sid, "2026-01-01"))
            self.assignment = self.make_assignment(con, "Essay", "machine learning supervised labelled spam", None)

    def tearDown(self):
        self.temp_dir.cleanup()

    def make_assignment(self, con, title, rubric, due):
        aid = con.execute("INSERT INTO assignments(title,subject,rubric,max_marks,created_at,teacher_id,class_id) VALUES(?,?,?,?,?,?,?)",
                          (title, "Sub", rubric, 20, "2026-01-01", self.teacher, self.cls)).lastrowid
        con.execute("UPDATE assignments SET status='published', due_at=? WHERE id=?", (due, aid))
        return aid

    def add_submission(self, student, text, created=None, status="Evaluated", score=10, published=0, aid=None):
        with application.db() as con:
            return con.execute("""INSERT INTO submissions(assignment_id,student_name,student_id,answer,score,feedback,status,created_at,grade_published,published_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""", (aid or self.assignment, "n", student, text, score, "f", status,
                created or datetime.now().isoformat(timespec="seconds"), published, created if published else None)).lastrowid

    def login_as(self, uid, role):
        self.client.get("/")
        with self.client.session_transaction() as sess:
            sess.update({"user_id": uid, "role": role, "name": "x"})

    def post(self, url, data=None):
        with self.client.session_transaction() as sess:
            token = sess.get("csrf_token")
        return self.client.post(url, data={**(data or {}), "csrf_token": token})

    def notes(self, uid, kind):
        with application.db() as con:
            return con.execute("SELECT * FROM notifications WHERE user_id=? AND kind=?", (uid, kind)).fetchall()

    def run_agent(self, key, **kw):
        return application.agent_runner.run(key, **kw)


class AgentTests(AgentTestBase):
    def test_integrity_agent_runs_on_real_student_submission(self):
        self.login_as(self.s1, "student")
        self.post(f"/student/submit/{self.assignment}", {"answer": self.TEXT})
        self.login_as(self.s2, "student")
        self.post(f"/student/submit/{self.assignment}", {"answer": self.TEXT + " Thanks."})
        with application.db() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM plagiarism_matches").fetchone()[0], 1)
            runs = con.execute("SELECT * FROM agent_runs WHERE agent_key='integrity'").fetchall()
        self.assertEqual(len(runs), 2)
        self.assertTrue(all(r["status"] == "ok" and r["trigger"] == "event:submission.created" for r in runs))
        self.assertEqual(len(self.notes(self.teacher, "plagiarism")), 1)

    def test_disabled_agent_does_not_run(self):
        with application.db() as con:
            application.agent_runner.set_enabled(con, "integrity", False)
        self.add_submission(self.s1, self.TEXT)
        sid = self.add_submission(self.s2, self.TEXT)
        application.event_bus.publish("submission.created", {"submission_id": sid})
        with application.db() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM plagiarism_matches").fetchone()[0], 0)
            application.agent_runner.set_enabled(con, "integrity", True)

    def test_feedback_coach_sends_tips_once_when_grade_published(self):
        sid = self.add_submission(self.s1, "Machine learning is great.", status="Reviewed", score=8)
        self.login_as(self.teacher, "teacher")
        self.assertEqual(self.post(f"/submissions/{sid}/publish-grade").status_code, 302)
        tips = self.notes(self.s1, "study_tips")
        self.assertEqual(len(tips), 1)
        self.assertIn("labelled", tips[0]["body"])
        self.post(f"/submissions/{sid}/publish-grade")
        self.assertEqual(len(self.notes(self.s1, "study_tips")), 1)

    def test_deadline_reminder_targets_only_students_who_have_not_submitted(self):
        due = (datetime.now() + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M")
        with application.db() as con:
            aid = self.make_assignment(con, "Soon", "x", due)
        self.add_submission(self.s2, self.TEXT, aid=aid)
        self.run_agent("deadline_reminder")
        self.assertEqual(len(self.notes(self.s1, "deadline_reminder")), 1)
        self.assertEqual(len(self.notes(self.s2, "deadline_reminder")), 0)
        self.run_agent("deadline_reminder")
        self.assertEqual(len(self.notes(self.s1, "deadline_reminder")), 1)

    def test_review_queue_nudges_teacher_once_per_day(self):
        old = (datetime.now() - timedelta(hours=30)).isoformat(timespec="seconds")
        self.add_submission(self.s1, self.TEXT, created=old)
        self.run_agent("review_queue"); self.run_agent("review_queue")
        self.assertEqual(len(self.notes(self.teacher, "review_queue")), 1)

    def test_support_agent_flags_low_averages(self):
        old = (datetime.now() - timedelta(days=2)).isoformat(timespec="seconds")
        with application.db() as con:
            second = self.make_assignment(con, "Second", "x", None)
        self.add_submission(self.s1, "aaa bbb", created=old, status="Reviewed", score=4, published=1)
        self.add_submission(self.s1, "ccc ddd", created=old, status="Reviewed", score=6, published=1, aid=second)
        self.run_agent("at_risk")
        alerts = self.notes(self.teacher, "at_risk")
        self.assertEqual(len(alerts), 1)
        self.assertIn("Stu One", alerts[0]["body"])

    def test_account_guardian_reports_stale_pending_teacher(self):
        with application.db() as con:
            con.execute("INSERT INTO users(name,email,password_hash,role,created_at,is_admin,teacher_status) VALUES(?,?,?,?,?,0,'pending')",
                        ("Old Request", "old@ag.invalid", "x", "teacher", (datetime.now() - timedelta(days=5)).isoformat(timespec="seconds")))
        result = self.run_agent("account_guardian")
        self.assertTrue(any("Old Request" in d for d in result["details"]))

    def test_data_hygiene_removes_only_old_read_notifications(self):
        with application.db() as con:
            for read, created in [("2026-01-02", "2026-01-01T00:00:00"), (None, "2026-01-01T00:00:00"),
                                  ("x", datetime.now().isoformat(timespec="seconds"))]:
                con.execute("INSERT INTO notifications(user_id,kind,title,body,created_at,read_at) VALUES(?,?,?,?,?,?)",
                            (self.s1, "t", "t", "b", created, read))
        self.run_agent("data_hygiene")
        with application.db() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM notifications WHERE user_id=?", (self.s1,)).fetchone()[0], 2)

    def test_agent_failure_is_logged_and_does_not_raise(self):
        def boom(ctx, con, payload):
            raise RuntimeError("kaboom")
        agent = application.agent_runner.agents["data_hygiene"]
        original = agent.run
        agent.run = boom
        try:
            result = self.run_agent("data_hygiene")
        finally:
            agent.run = original
        self.assertEqual(result["status"], "error")
        with application.db() as con:
            self.assertEqual(con.execute("SELECT status FROM agent_runs ORDER BY id DESC").fetchone()[0], "error")

    def test_admin_agent_page_toggle_and_run(self):
        self.login_as(self.teacher, "teacher")
        self.assertEqual(self.client.get("/admin/agents").status_code, 403)
        self.login_as(self.admin, "admin")
        self.assertEqual(self.client.get("/admin/agents").status_code, 200)
        self.assertEqual(self.post("/admin/agents/at_risk/toggle", {"enabled": "0"}).status_code, 302)
        with application.db() as con:
            self.assertFalse(application.agent_runner.is_enabled(con, "at_risk"))
        self.assertEqual(self.post("/admin/agents/data_hygiene/run").status_code, 302)
        self.assertEqual(self.post("/admin/agents/nope/run").status_code, 404)
        page = self.client.get("/admin/agents")
        self.assertIn(b"Data Hygiene Agent", page.data)
        self.assertIn(b"Disabled", page.data)


import json as _json
from unittest import mock as _mock

import requests as _requests


class FakeResponse:
    def __init__(self, data, status=200):
        self.data, self.status_code = data, status

    def json(self):
        return self.data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise _requests.HTTPError(response=self)


def a_text(text, tin=11, tout=7):
    return FakeResponse({"content": [{"type": "text", "text": text}], "usage": {"input_tokens": tin, "output_tokens": tout}})


def a_tool(name, args, call_id="tu_1"):
    return FakeResponse({"content": [{"type": "tool_use", "id": call_id, "name": name, "input": args}], "usage": {}})


def o_text(text):
    return FakeResponse({"choices": [{"message": {"role": "assistant", "content": text}}], "usage": {"prompt_tokens": 5, "completion_tokens": 3}})


def o_tool(name, args, call_id="call_1"):
    return FakeResponse({"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
        {"id": call_id, "type": "function", "function": {"name": name, "arguments": _json.dumps(args)}}]}}], "usage": {}})


def g_text(text, tin=9, tout=4):
    return FakeResponse({"candidates": [{"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": "STOP"}],
                         "usageMetadata": {"promptTokenCount": tin, "candidatesTokenCount": tout, "thoughtsTokenCount": 2}})


def g_tool(name, args, signature="SIG-123"):
    part = {"functionCall": {"name": name, "args": args}, "thoughtSignature": signature}
    return FakeResponse({"candidates": [{"content": {"role": "model", "parts": [part]}}], "usageMetadata": {}})


ANTHROPIC_ENV = {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": "", "ANTHROPIC_API_KEY": "sk-ant-test-secret", "OPENAI_API_KEY": "", "LLM_PROVIDER": "", "AI_AGENTS_ENABLED": "true"}
OPENAI_ENV = {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": "", "ANTHROPIC_API_KEY": "", "OPENAI_API_KEY": "sk-openai-test-secret", "LLM_PROVIDER": "", "AI_AGENTS_ENABLED": "true"}
GEMINI_ENV = {"GEMINI_API_KEY": "AIza-test-secret", "GOOGLE_API_KEY": "", "ANTHROPIC_API_KEY": "", "OPENAI_API_KEY": "", "LLM_PROVIDER": "", "AI_AGENTS_ENABLED": "true", "GEMINI_MODEL": "", "GEMINI_THINKING_BUDGET": "", "GEMINI_THINKING_LEVEL": "", "AI_RETRY_DELAY_SECONDS": "0"}
NO_AI_ENV = {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": "", "ANTHROPIC_API_KEY": "", "OPENAI_API_KEY": "", "LLM_PROVIDER": "", "AI_AGENTS_ENABLED": "true"}


class AIAgentTests(AgentTestBase):
    def setUp(self):
        super().setUp()
        application._assistant_hits.clear()

    def env(self, values, **extra):
        return _mock.patch.dict(os.environ, {**values, **extra})

    def sent_payloads(self, post):
        return [c.kwargs["json"] for c in post.call_args_list]

    # ---- provider layer
    def test_provider_selection(self):
        from services.llm import LLMClient
        c = LLMClient()
        with self.env(NO_AI_ENV):
            self.assertEqual(c.provider, "")
        with self.env(OPENAI_ENV):
            self.assertEqual((c.provider, c.model), ("openai", "gpt-4o-mini"))
        with self.env(ANTHROPIC_ENV):
            self.assertEqual(c.provider, "anthropic")
        with self.env({**ANTHROPIC_ENV, "OPENAI_API_KEY": "x"}):
            self.assertEqual(c.provider, "anthropic")
        with self.env({**ANTHROPIC_ENV, "OPENAI_API_KEY": "x", "LLM_PROVIDER": "openai"}):
            self.assertEqual(c.provider, "openai")
        with self.env({**ANTHROPIC_ENV, "AI_AGENTS_ENABLED": "false"}):
            self.assertEqual(c.provider, "")

    def test_anthropic_complete_records_usage_but_never_the_key_or_prompt(self):
        with self.env(ANTHROPIC_ENV), _mock.patch("services.llm.requests.post", return_value=a_text("OK")) as post:
            self.assertEqual(application.llm_client.complete("sys", "user text", agent="t"), "OK")
        self.assertEqual(post.call_args.kwargs["headers"]["x-api-key"], "sk-ant-test-secret")
        self.assertEqual(post.call_args.kwargs["json"]["system"], "sys")
        with application.db() as con:
            row = con.execute("SELECT * FROM llm_calls").fetchone()
            dump = " ".join(str(v) for v in tuple(row))
        self.assertEqual((row["ok"], row["input_tokens"], row["output_tokens"]), (1, 11, 7))
        self.assertNotIn("sk-ant", dump)
        self.assertNotIn("user text", dump)

    def test_openai_complete_and_http_errors_do_not_leak_secrets(self):
        with self.env(OPENAI_ENV), _mock.patch("services.llm.requests.post", return_value=o_text("hello")):
            self.assertEqual(application.llm_client.complete("s", "u"), "hello")
        with self.env(OPENAI_ENV), _mock.patch("services.llm.requests.post", return_value=FakeResponse({}, 401)):
            with self.assertRaises(application.LLMError) as ctx:
                application.llm_client.complete("s", "u")
        self.assertIn("401", str(ctx.exception))
        self.assertNotIn("sk-openai", str(ctx.exception))

    def test_daily_call_cap_blocks_further_calls(self):
        with self.env(ANTHROPIC_ENV, AI_DAILY_CALL_LIMIT="1"), _mock.patch("services.llm.requests.post", return_value=a_text("x")) as post:
            application.llm_client.complete("s", "u")
            with self.assertRaises(application.LLMError):
                application.llm_client.complete("s", "u")
        self.assertEqual(post.call_count, 1)

    def test_tool_loop_works_for_both_providers(self):
        seen = []

        def execute(name, args):
            seen.append((name, args))
            return {"classes": 2}
        tools = [{"name": "list_classes", "description": "d", "parameters": {"type": "object", "properties": {}}}]
        with self.env(ANTHROPIC_ENV), _mock.patch("services.llm.requests.post",
                                                  side_effect=[a_tool("list_classes", {}), a_text("You have 2 classes.")]) as post:
            answer, used = application.llm_client.run_tools("sys", [{"role": "user", "content": "q"}], tools, execute)
            second = post.call_args_list[1].kwargs["json"]["messages"]
        self.assertEqual((answer, used), ("You have 2 classes.", 1))
        self.assertEqual(second[-1]["content"][0]["type"], "tool_result")
        with self.env(OPENAI_ENV), _mock.patch("services.llm.requests.post",
                                              side_effect=[o_tool("list_classes", {}), o_text("Two classes.")]) as post:
            answer, used = application.llm_client.run_tools("sys", [{"role": "user", "content": "q"}], tools, execute)
            second = post.call_args_list[1].kwargs["json"]["messages"]
        self.assertEqual((answer, used), ("Two classes.", 1))
        self.assertEqual(second[-1]["role"], "tool")
        self.assertEqual(len(seen), 2)

    def test_tool_errors_are_returned_to_the_model_not_raised(self):
        def execute(name, args):
            raise ValueError("nope")
        tools = [{"name": "x", "description": "d", "parameters": {"type": "object", "properties": {}}}]
        with self.env(OPENAI_ENV), _mock.patch("services.llm.requests.post", side_effect=[o_tool("x", {}), o_text("done")]) as post:
            answer, _ = application.llm_client.run_tools("s", [{"role": "user", "content": "q"}], tools, execute)
            tool_msg = post.call_args_list[1].kwargs["json"]["messages"][-1]["content"]
        self.assertEqual(answer, "done")
        self.assertIn("error", tool_msg)

    # ---- agents
    def test_feedback_coach_uses_ai_and_sends_no_identity(self):
        sid = self.add_submission(self.s1, "Machine learning is great.", status="Reviewed", score=8)
        reply = a_text(_json.dumps({"encouragement": "Good start!", "tips": ["Define supervised learning.", "Add an example.", "Use labelled data."]}))
        self.login_as(self.teacher, "teacher")
        with self.env(ANTHROPIC_ENV), _mock.patch("services.llm.requests.post", return_value=reply) as post:
            self.post(f"/submissions/{sid}/publish-grade")
        note = self.notes(self.s1, "study_tips")[0]
        self.assertIn("Define supervised learning.", note["body"])
        self.assertNotIn("Stu One", _json.dumps(self.sent_payloads(post)))
        self.assertNotIn("s1@ag.invalid", _json.dumps(self.sent_payloads(post)))

    def test_feedback_coach_falls_back_to_rules_when_ai_fails(self):
        sid = self.add_submission(self.s1, "Machine learning is great.", status="Reviewed", score=8)
        self.login_as(self.teacher, "teacher")
        with self.env(ANTHROPIC_ENV), _mock.patch("services.llm.requests.post", side_effect=_requests.ConnectionError("down")):
            self.post(f"/submissions/{sid}/publish-grade")
        tips = self.notes(self.s1, "study_tips")
        self.assertEqual(len(tips), 1)
        self.assertIn("labelled", tips[0]["body"])

    def test_integrity_ai_review_is_stored_and_anonymous(self):
        with application.db() as con:
            ids = []
            for uid, name in [(self.s1, "Alice Anderson"), (self.s2, "Bob Brown")]:
                ids.append(con.execute("""INSERT INTO submissions(assignment_id,student_name,student_id,answer,score,feedback,status,created_at,grade_published)
                    VALUES(?,?,?,?,?,?,?,?,0)""", (self.assignment, name, uid, AgentTests.TEXT, 10, "f", "Evaluated", "2026-01-02")).lastrowid)
        reply = a_text(_json.dumps({"verdict": "likely_copy", "reasoning": "Identical wording and order."}))
        with self.env(ANTHROPIC_ENV), _mock.patch("services.llm.requests.post", return_value=reply) as post:
            application.event_bus.publish("submission.created", {"submission_id": ids[1]})
        with application.db() as con:
            row = con.execute("SELECT * FROM plagiarism_matches").fetchone()
        self.assertEqual((row["ai_verdict"], row["ai_assessment"]), ("likely_copy", "Identical wording and order."))
        sent = _json.dumps(self.sent_payloads(post))
        self.assertNotIn("Alice", sent)
        self.assertNotIn("Bob", sent)
        with application.db() as con:   # usage logged even though the call happened inside the agent's transaction
            self.assertEqual(con.execute("SELECT COUNT(*) FROM llm_calls WHERE agent_key='integrity' AND ok=1").fetchone()[0], 1)
        self.login_as(self.teacher, "teacher")
        self.assertIn(b"AI second opinion", self.client.get(f"/plagiarism/{row['id']}").data)

    def test_integrity_invalid_ai_verdict_becomes_inconclusive_and_no_key_means_no_review(self):
        a = self.add_submission(self.s1, AgentTests.TEXT)
        b = self.add_submission(self.s2, AgentTests.TEXT)
        with self.env(NO_AI_ENV):
            application.event_bus.publish("submission.created", {"submission_id": b})
        with application.db() as con:
            self.assertIsNone(con.execute("SELECT ai_verdict FROM plagiarism_matches").fetchone()["ai_verdict"])
        reply = a_text(_json.dumps({"verdict": "GUILTY!!", "reasoning": "x"}))
        with self.env(ANTHROPIC_ENV), _mock.patch("services.llm.requests.post", return_value=reply):
            application.event_bus.publish("submission.created", {"submission_id": b})
        with application.db() as con:
            self.assertEqual(con.execute("SELECT ai_verdict FROM plagiarism_matches").fetchone()["ai_verdict"], "inconclusive")

    def test_support_agent_adds_ai_advice_without_names(self):
        old = (datetime.now() - timedelta(days=2)).isoformat(timespec="seconds")
        with application.db() as con:
            second = self.make_assignment(con, "Second", "x", None)
        self.add_submission(self.s1, "aaa bbb", created=old, status="Reviewed", score=4, published=1)
        self.add_submission(self.s1, "ccc ddd", created=old, status="Reviewed", score=6, published=1, aid=second)
        with self.env(ANTHROPIC_ENV), _mock.patch("services.llm.requests.post", return_value=a_text("Schedule a short check-in this week.")) as post:
            self.run_agent("at_risk")
        body = self.notes(self.teacher, "at_risk")[0]["body"]
        self.assertIn("Stu One", body)
        self.assertIn("Suggested: Schedule a short check-in", body)
        self.assertNotIn("Stu One", _json.dumps(self.sent_payloads(post)))

    # ---- teacher assistant
    def test_assistant_tools_are_scoped_to_the_teacher(self):
        from services import assistant
        with application.db() as con:
            other = con.execute("INSERT INTO users(name,email,password_hash,role,created_at,is_admin,teacher_status) VALUES('T2','t2@ag.invalid','x','teacher','2026-01-01',0,'approved')").lastrowid
        mine, theirs = assistant.make_executor(application.db, self.teacher), assistant.make_executor(application.db, other)
        self.assertEqual(len(mine("list_classes", {})), 1)
        self.assertEqual(theirs("list_classes", {}), [])
        for call in (("class_overview", {"class_id": self.cls}), ("list_students", {"class_id": self.cls}),
                     ("assignment_stats", {"assignment_id": self.assignment})):
            self.assertTrue(mine(*call))
            with self.assertRaises(ValueError):
                theirs(*call)
        self.assertEqual(theirs("review_queue", {}), [])
        with self.assertRaises(ValueError):
            mine("delete_everything", {})
        with self.assertRaises(ValueError):
            mine("class_overview", {"class_id": "1; DROP TABLE users"})

    def test_assistant_tool_results_contain_real_numbers(self):
        from services import assistant
        self.add_submission(self.s1, "x y z", status="Reviewed", score=10, published=1, created="2026-01-02T00:00:00")
        self.add_submission(self.s2, "x y z", score=5)
        run = assistant.make_executor(application.db, self.teacher)
        stats = run("assignment_stats", {"assignment_id": self.assignment})
        self.assertEqual((stats["submissions"], stats["awaiting_review"], stats["published"]), (2, 1, 1))
        self.assertEqual(stats["average_pct_incl_provisional"], 37.5)
        students = {r["name"]: r for r in run("list_students", {"class_id": self.cls})["students"]}
        self.assertEqual(students["Stu One"]["published_avg_pct"], 50.0)

    def test_assistant_route_runs_the_agent_loop_end_to_end(self):
        self.login_as(self.teacher, "teacher")
        with self.env(ANTHROPIC_ENV), _mock.patch("services.llm.requests.post",
                                                  side_effect=[a_tool("list_classes", {}), a_text("You teach 1 class: Class.")]) as post:
            r = self.post("/assistant/ask", {"message": "How many classes do I have?",
                                             "history": _json.dumps([{"role": "assistant", "content": "stale"}, {"role": "user", "content": "hi"}])})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json(), {"answer": "You teach 1 class: Class.", "tool_calls": 1})
        first_messages = self.sent_payloads(post)[0]["messages"]
        self.assertEqual(first_messages[0]["role"], "user")
        with application.db() as con:
            logged = con.execute("SELECT summary FROM agent_runs WHERE agent_key='teacher_assistant'").fetchone()[0]
        self.assertNotIn("classes do I have", logged)

    def test_assistant_route_guards(self):
        self.login_as(self.s1, "student")
        self.assertEqual(self.client.get("/assistant").status_code, 302)
        self.login_as(self.teacher, "teacher")
        with self.env(NO_AI_ENV):
            self.assertEqual(self.post("/assistant/ask", {"message": "hi"}).status_code, 503)
            self.assertIn(b"No AI provider is configured", self.client.get("/assistant").data)
        with self.env(ANTHROPIC_ENV), _mock.patch("services.llm.requests.post", return_value=a_text("ok")):
            self.assertEqual(self.post("/assistant/ask", {"message": ""}).status_code, 400)
            codes = [self.post("/assistant/ask", {"message": "q"}).status_code for _ in range(21)]
        self.assertEqual(codes[:20], [200] * 20)
        self.assertEqual(codes[20], 429)
        with application.db() as con:
            application.agent_runner.set_enabled(con, "teacher_assistant", False)
        with self.env(ANTHROPIC_ENV):
            self.assertEqual(self.post("/assistant/ask", {"message": "q"}).status_code, 403)

    def test_assistant_provider_failure_is_reported_cleanly(self):
        self.login_as(self.teacher, "teacher")
        with self.env(ANTHROPIC_ENV), _mock.patch("services.llm.requests.post", return_value=FakeResponse({}, 500)):
            r = self.post("/assistant/ask", {"message": "q"})
        self.assertEqual(r.status_code, 502)
        self.assertNotIn("sk-ant", r.get_data(as_text=True))

    # ---- admin + grader
    def test_admin_ai_status_and_connection_test(self):
        self.login_as(self.admin, "admin")
        with self.env(NO_AI_ENV):
            self.assertIn(b"Not configured", self.client.get("/admin/agents").data)
            self.assertEqual(self.post("/admin/agents/test-ai").status_code, 302)
            self.assertIn(b"No AI provider is configured", self.client.get("/admin/agents").data)
        with self.env(ANTHROPIC_ENV), _mock.patch("services.llm.requests.post", return_value=a_text("OK")):
            page = self.client.get("/admin/agents").data
            self.assertIn(b"Connected", page)
            self.assertEqual(self.post("/admin/agents/test-ai").status_code, 302)
            self.assertIn(b"AI provider reachable", self.client.get("/admin/agents").data)
        self.login_as(self.teacher, "teacher")
        self.assertEqual(self.post("/admin/agents/test-ai").status_code, 403)

    def test_grader_uses_anthropic_when_configured_and_falls_back_on_failure(self):
        from services.evaluator import evaluate_submission
        good = a_text(_json.dumps({"score": 99, "feedback": "Nice.", "strengths": ["clear"], "improvements": ["more detail"]}))
        with self.env(ANTHROPIC_ENV), _mock.patch("services.llm.requests.post", return_value=good):
            result = evaluate_submission("T", "rubric", "an answer", 20)
        self.assertEqual((result["score"], result["engine"]), (20.0, "claude-haiku-5-5"))
        with self.env(ANTHROPIC_ENV), _mock.patch("services.llm.requests.post", side_effect=_requests.ConnectionError("x")):
            result = evaluate_submission("T", "rubric", "an answer", 20)
        self.assertEqual(result["engine"], "Local fallback")
        with self.env(NO_AI_ENV):
            self.assertEqual(evaluate_submission("T", "rubric words", "an answer", 20)["engine"], "Local fallback")



class GeminiProviderTests(AgentTestBase):
    def env(self, values, **extra):
        return _mock.patch.dict(os.environ, {**values, **extra})

    def test_gemini_is_selected_and_preferred(self):
        from services.llm import LLMClient
        c = LLMClient()
        with self.env(GEMINI_ENV):
            self.assertEqual((c.provider, c.model), ("gemini", "gemini-flash-latest"))
        with self.env({**GEMINI_ENV, "ANTHROPIC_API_KEY": "a", "OPENAI_API_KEY": "o"}):
            self.assertEqual(c.provider, "gemini")                      # preferred when several keys exist
        with self.env({**GEMINI_ENV, "LLM_PROVIDER": "openai", "OPENAI_API_KEY": "o"}):
            self.assertEqual(c.provider, "openai")                      # can still be forced elsewhere
        with self.env({**GEMINI_ENV, "GEMINI_API_KEY": "", "GOOGLE_API_KEY": "g"}):
            self.assertEqual(c.provider, "gemini")                      # GOOGLE_API_KEY accepted as an alias
        with self.env({**GEMINI_ENV, "LLM_PROVIDER": "gemini", "GEMINI_API_KEY": ""}):
            self.assertEqual(c.provider, "")                            # forced but no key
        with self.env(GEMINI_ENV, GEMINI_MODEL="models/gemini-pro-latest"):
            self.assertEqual(c.model, "models/gemini-pro-latest")

    def test_request_shape_key_in_header_not_url_and_usage_logged(self):
        with self.env(GEMINI_ENV), _mock.patch("services.llm.requests.post", return_value=g_text("OK")) as post:
            self.assertEqual(application.llm_client.complete("be brief", "hello", max_tokens=20, agent="t"), "OK")
        call = post.call_args
        self.assertTrue(call.args[0].endswith("/models/gemini-flash-latest:generateContent"))
        self.assertNotIn("AIza", call.args[0])
        self.assertEqual(call.kwargs["headers"]["x-goog-api-key"], "AIza-test-secret")
        body = call.kwargs["json"]
        self.assertEqual(body["systemInstruction"]["parts"][0]["text"], "be brief")
        self.assertEqual(body["contents"], [{"role": "user", "parts": [{"text": "hello"}]}])
        self.assertGreaterEqual(body["generationConfig"]["maxOutputTokens"], 1024)     # room for thinking tokens
        with application.db() as con:
            row = con.execute("SELECT * FROM llm_calls").fetchone()
        self.assertEqual((row["provider"], row["input_tokens"], row["output_tokens"]), ("gemini", 9, 6))
        self.assertNotIn("AIza", " ".join(str(v) for v in tuple(row)))

    def test_json_mode_and_optional_thinking_budget(self):
        with self.env(GEMINI_ENV, GEMINI_THINKING_BUDGET="0"), _mock.patch("services.llm.requests.post", return_value=g_text('{"a": 1}')) as post:
            self.assertEqual(application.llm_client.complete_json("s", "u"), {"a": 1})
        config = post.call_args.kwargs["json"]["generationConfig"]
        self.assertEqual(config["responseMimeType"], "application/json")
        self.assertEqual(config["thinkingConfig"], {"thinkingBudget": 0})

    def test_tool_loop_returns_thought_signatures_and_omits_empty_parameters(self):
        seen = []

        def execute(name, args):
            seen.append((name, args))
            return {"classes": 2}
        tools = [{"name": "list_classes", "description": "d", "parameters": {"type": "object", "properties": {}}},
                 {"name": "class_overview", "description": "d", "parameters": {"type": "object", "properties": {"class_id": {"type": "integer"}}, "required": ["class_id"]}}]
        with self.env(GEMINI_ENV), _mock.patch("services.llm.requests.post",
                side_effect=[g_tool("list_classes", {}), g_text("You have 2 classes.")]) as post:
            answer, used = application.llm_client.run_tools("sys", [{"role": "user", "content": "q"}], tools, execute)
        self.assertEqual((answer, used), ("You have 2 classes.", 1))
        first, second = [c.kwargs["json"] for c in post.call_args_list]
        declarations = {d["name"]: d for d in first["tools"][0]["functionDeclarations"]}
        self.assertNotIn("parameters", declarations["list_classes"])          # Gemini rejects empty parameter objects
        self.assertIn("parameters", declarations["class_overview"])
        model_turn, tool_turn = second["contents"][-2], second["contents"][-1]
        self.assertEqual(model_turn["role"], "model")
        self.assertEqual(model_turn["parts"][0]["thoughtSignature"], "SIG-123")  # returned exactly as received
        self.assertEqual(tool_turn["role"], "user")
        self.assertEqual(tool_turn["parts"][0]["functionResponse"], {"name": "list_classes", "response": {"result": {"classes": 2}}})

    def test_history_roles_are_converted(self):
        with self.env(GEMINI_ENV), _mock.patch("services.llm.requests.post", return_value=g_text("ok")) as post:
            application.llm_client.run_tools("s", [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"},
                                                  {"role": "user", "content": "c"}], [], lambda n, a: {})
        roles = [c["role"] for c in post.call_args.kwargs["json"]["contents"]]
        self.assertEqual(roles, ["user", "model", "user"])

    def test_blocked_or_empty_responses_become_clean_errors(self):
        blocked = FakeResponse({"candidates": [{"finishReason": "SAFETY"}]})
        with self.env(GEMINI_ENV), _mock.patch("services.llm.requests.post", return_value=blocked):
            with self.assertRaises(application.LLMError) as ctx:
                application.llm_client.complete("s", "u")
        self.assertIn("SAFETY", str(ctx.exception))
        prompt_blocked = FakeResponse({"promptFeedback": {"blockReason": "OTHER"}})
        with self.env(GEMINI_ENV), _mock.patch("services.llm.requests.post", return_value=prompt_blocked):
            with self.assertRaises(application.LLMError):
                application.llm_client.complete("s", "u")
        with self.env(GEMINI_ENV), _mock.patch("services.llm.requests.post", return_value=FakeResponse({}, 403)):
            with self.assertRaises(application.LLMError) as ctx:
                application.llm_client.complete("s", "u")
        self.assertIn("403", str(ctx.exception))
        self.assertNotIn("AIza", str(ctx.exception))

    def test_thinking_parts_are_not_shown_as_answer_text(self):
        reply = FakeResponse({"candidates": [{"content": {"role": "model", "parts": [
            {"text": "internal reasoning", "thought": True}, {"text": "Final answer"}]}}], "usageMetadata": {}})
        with self.env(GEMINI_ENV), _mock.patch("services.llm.requests.post", return_value=reply):
            self.assertEqual(application.llm_client.complete("s", "u"), "Final answer")

    def test_grader_agents_and_admin_page_work_with_gemini(self):
        from services.evaluator import evaluate_submission
        good = g_text(_json.dumps({"score": 15, "feedback": "Good.", "strengths": ["clear"], "improvements": []}))
        with self.env(GEMINI_ENV), _mock.patch("services.llm.requests.post", return_value=good):
            result = evaluate_submission("T", "rubric", "answer", 20)
        self.assertEqual((result["score"], result["engine"]), (15.0, "gemini-flash-latest"))
        with self.env(GEMINI_ENV), _mock.patch("services.llm.requests.post", side_effect=_requests.ConnectionError("x")):
            self.assertEqual(evaluate_submission("T", "rubric", "answer", 20)["engine"], "Local fallback")
        self.login_as(self.admin, "admin")
        with self.env(GEMINI_ENV), _mock.patch("services.llm.requests.post", return_value=g_text("OK")):
            page = self.client.get("/admin/agents").data
            self.assertIn(b"Connected", page)
            self.assertIn(b"Gemini", page)
            self.post("/admin/agents/test-ai")
            self.assertIn(b"AI provider reachable (gemini", self.client.get("/admin/agents").data)
        with self.env(NO_AI_ENV):
            self.assertIn(b"GEMINI_API_KEY", self.client.get("/admin/agents").data)

    def test_teacher_assistant_runs_end_to_end_on_gemini(self):
        self.login_as(self.teacher, "teacher")
        with self.env(GEMINI_ENV), _mock.patch("services.llm.requests.post",
                side_effect=[g_tool("list_classes", {}), g_text("You teach 1 class.")]):
            r = self.post("/assistant/ask", {"message": "How many classes?"})
        self.assertEqual(r.get_json(), {"answer": "You teach 1 class.", "tool_calls": 1})



class GeminiSpeedAndResilienceTests(AgentTestBase):
    def env(self, **extra):
        return _mock.patch.dict(os.environ, {**GEMINI_ENV, **extra})

    def config_sent(self, post):
        return post.call_args.kwargs["json"]["generationConfig"]

    def test_default_latest_model_asks_for_low_thinking(self):
        with self.env(), _mock.patch("services.llm.requests.post", return_value=g_text("OK")) as post:
            application.llm_client.complete("s", "u")
        self.assertEqual(self.config_sent(post)["thinkingConfig"], {"thinkingLevel": "low"})
        self.assertNotIn("thinkingBudget", self.config_sent(post)["thinkingConfig"])

    def test_older_gemini_2_models_get_no_automatic_thinking_hint(self):
        with self.env(GEMINI_MODEL="gemini-2.5-flash"), _mock.patch("services.llm.requests.post", return_value=g_text("OK")) as post:
            application.llm_client.complete("s", "u")
        self.assertNotIn("thinkingConfig", self.config_sent(post))

    def test_explicit_level_or_budget_wins_and_they_are_never_combined(self):
        with self.env(GEMINI_THINKING_LEVEL="medium"), _mock.patch("services.llm.requests.post", return_value=g_text("OK")) as post:
            application.llm_client.complete("s", "u")
        self.assertEqual(self.config_sent(post)["thinkingConfig"], {"thinkingLevel": "medium"})
        with self.env(GEMINI_MODEL="gemini-2.5-flash", GEMINI_THINKING_BUDGET="0"), _mock.patch("services.llm.requests.post", return_value=g_text("OK")) as post:
            application.llm_client.complete("s", "u")
        self.assertEqual(self.config_sent(post)["thinkingConfig"], {"thinkingBudget": 0})
        with self.env(GEMINI_THINKING_LEVEL="high", GEMINI_THINKING_BUDGET="100"), _mock.patch("services.llm.requests.post", return_value=g_text("OK")) as post:
            application.llm_client.complete("s", "u")
        self.assertEqual(list(self.config_sent(post)["thinkingConfig"]), ["thinkingLevel"])

    def test_automatic_thinking_hint_is_dropped_if_the_model_rejects_it(self):
        bad = FakeResponse({"error": {"message": "Thinking level is not supported for this model"}}, 400)
        with self.env(), _mock.patch("services.llm.requests.post", side_effect=[bad, g_text("fine")]) as post:
            self.assertEqual(application.llm_client.complete("s", "u"), "fine")
        self.assertNotIn("thinkingConfig", post.call_args_list[1].kwargs["json"]["generationConfig"])

    def test_explicit_thinking_setting_is_not_silently_dropped(self):
        bad = FakeResponse({"error": {"message": "nope"}}, 400)
        with self.env(GEMINI_THINKING_LEVEL="high"), _mock.patch("services.llm.requests.post", return_value=bad) as post:
            with self.assertRaises(application.LLMError):
                application.llm_client.complete("s", "u")
        self.assertEqual(post.call_count, 1)

    def test_transient_failures_are_retried_once(self):
        with self.env(), _mock.patch("services.llm.requests.post",
                                     side_effect=[_requests.ReadTimeout("slow"), g_text("recovered")]) as post:
            self.assertEqual(application.llm_client.complete("s", "u"), "recovered")
        self.assertEqual(post.call_count, 2)
        with self.env(), _mock.patch("services.llm.requests.post", side_effect=[FakeResponse({}, 503), g_text("ok")]) as post:
            self.assertEqual(application.llm_client.complete("s", "u"), "ok")
        with self.env(), _mock.patch("services.llm.requests.post", return_value=FakeResponse({}, 401)) as post:
            with self.assertRaises(application.LLMError):
                application.llm_client.complete("s", "u")
        self.assertEqual(post.call_count, 1)             # auth errors are not retried

    def test_timeout_and_connection_errors_have_clear_messages(self):
        with self.env(AI_TIMEOUT_SECONDS="45"), _mock.patch("services.llm.requests.post", side_effect=_requests.ReadTimeout("slow")):
            with self.assertRaises(application.LLMError) as ctx:
                application.llm_client.complete("s", "u")
        self.assertIn("took too long", str(ctx.exception))
        self.assertIn("45 seconds", str(ctx.exception))
        self.assertNotIn("ReadTimeout", str(ctx.exception))
        with self.env(), _mock.patch("services.llm.requests.post", side_effect=_requests.ConnectTimeout("blocked")):
            with self.assertRaises(application.LLMError) as ctx:
                application.llm_client.complete("s", "u")
        self.assertIn("Could not connect", str(ctx.exception))

    def test_provider_error_detail_is_shown_but_the_key_is_scrubbed(self):
        leaky = FakeResponse({"error": {"message": "API key not valid: AIza-test-secret. Please pass a valid API key."}}, 400)
        with self.env(GEMINI_THINKING_LEVEL="low"), _mock.patch("services.llm.requests.post", return_value=leaky):
            with self.assertRaises(application.LLMError) as ctx:
                application.llm_client.complete("s", "u")
        self.assertIn("API key not valid", str(ctx.exception))
        self.assertNotIn("AIza-test-secret", str(ctx.exception))

    def test_every_call_sends_read_and_connect_timeouts(self):
        with self.env(AI_TIMEOUT_SECONDS="75"), _mock.patch("services.llm.requests.post", return_value=g_text("OK")) as post:
            application.llm_client.complete("s", "u")
        self.assertEqual(post.call_args.kwargs["timeout"], (10.0, 75.0))

    def test_admin_connection_test_reports_response_time(self):
        self.login_as(self.admin, "admin")
        with self.env(), _mock.patch("services.llm.requests.post", return_value=g_text("OK")):
            self.post("/admin/agents/test-ai")
            self.assertRegex(self.client.get("/admin/agents").get_data(as_text=True), r"in \d+\.\d+s")
        with self.env(), _mock.patch("services.llm.requests.post", side_effect=_requests.ReadTimeout("slow")):
            self.post("/admin/agents/test-ai")
            self.assertIn("took too long", self.client.get("/admin/agents").get_data(as_text=True))


class StudyCoachTests(AgentTestBase):
    def setUp(self):
        super().setUp()
        application._coach_hits.clear()
        with application.db() as con:
            self.other_class = con.execute("INSERT INTO classes(teacher_id,name,subject,join_code,created_at) VALUES(?,?,?,?,?)",
                                           (self.teacher, "Other Class", "X", "OTHER01", "2026-01-01")).lastrowid
            self.hidden = self.make_assignment(con, "Not My Class", "secret rubric", None)
            con.execute("UPDATE assignments SET class_id=? WHERE id=?", (self.other_class, self.hidden))

    def enable(self, on=True):
        with application.db() as con:
            application.agent_runner.set_enabled(con, "study_coach", on)

    def env(self, values):
        return _mock.patch.dict(os.environ, values)

    def test_coach_is_off_by_default_and_admin_can_enable_it(self):
        self.login_as(self.s1, "student")
        with self.env(ANTHROPIC_ENV):
            self.assertEqual(self.post("/student/coach/ask", {"message": "hi"}).status_code, 403)
            self.assertNotIn(b"Study coach</span>", self.client.get("/student").data)
            self.enable()
            self.assertIn(b"Study coach</span>", self.client.get("/student").data)

    def test_only_students_can_use_the_coach(self):
        self.enable()
        for uid, role in ((self.teacher, "teacher"), (self.admin, "admin")):
            self.login_as(uid, role)
            self.assertIn(self.client.get("/student/coach").status_code, (302, 403))
            self.assertIn(self.post("/student/coach/ask", {"message": "hi"}).status_code, (302, 403))

    def test_tools_expose_only_own_published_work(self):
        from services import coach
        mine = self.add_submission(self.s1, "x", status="Reviewed", score=15, published=1, created="2026-01-02T00:00:00")
        self.add_submission(self.s1, "y", score=3, aid=None)                    # unpublished AI score must never be visible
        self.add_submission(self.s2, "z", status="Reviewed", score=20, published=1, created="2026-01-03T00:00:00")
        run = coach.make_executor(application.db, self.s1)
        work = run("my_graded_work", {})
        self.assertEqual([(w["score"], w["max_marks"]) for w in work], [(15.0, 20.0)])
        progress = run("my_progress", {})
        self.assertEqual(progress[0]["average_pct"], 75.0)
        theirs = coach.make_executor(application.db, self.s2)("my_graded_work", {})
        self.assertEqual([w["score"] for w in theirs], [20.0])
        titles = [a["title"] for a in run("my_open_assignments", {})]
        self.assertNotIn("Not My Class", titles)
        with self.assertRaises(ValueError):
            run("my_graded_work", {"limit": "abc"})
        with self.assertRaises(ValueError):
            run("see_everyone", {})

    def test_open_assignment_tool_never_reveals_rubrics(self):
        from services import coach
        run = coach.make_executor(application.db, self.s1)
        for item in run("my_open_assignments", {}):
            self.assertNotIn("rubric", item)

    def test_coach_route_end_to_end_without_leaking_identity(self):
        self.enable()
        self.add_submission(self.s1, "x", status="Reviewed", score=15, published=1, created="2026-01-02T00:00:00")
        self.login_as(self.s1, "student")
        with self.env(ANTHROPIC_ENV), _mock.patch("services.llm.requests.post",
                side_effect=[a_tool("my_graded_work", {"limit": 3}), a_text("You scored 15/20. Revise supervised learning.")]) as post:
            r = self.post("/student/coach/ask", {"message": "Explain my feedback",
                          "history": _json.dumps([{"role": "assistant", "content": "stale"}])})
        self.assertEqual(r.get_json(), {"answer": "You scored 15/20. Revise supervised learning.", "tool_calls": 1})
        sent = _json.dumps([c.kwargs["json"] for c in post.call_args_list])
        for secret in ("Stu One", "s1@ag.invalid", "Stu Two"):
            self.assertNotIn(secret, sent)
        self.assertIn("NEVER write or complete the answer", sent)
        self.assertEqual(post.call_args_list[0].kwargs["json"]["messages"][0]["role"], "user")
        with application.db() as con:
            self.assertNotIn("feedback", con.execute("SELECT summary FROM agent_runs WHERE agent_key='study_coach'").fetchone()[0])

    def test_coach_limits_and_failures(self):
        self.enable()
        self.login_as(self.s1, "student")
        with self.env(NO_AI_ENV):
            self.assertEqual(self.post("/student/coach/ask", {"message": "hi"}).status_code, 503)
        with self.env(ANTHROPIC_ENV), _mock.patch("services.llm.requests.post", return_value=FakeResponse({}, 500)):
            r = self.post("/student/coach/ask", {"message": "hi"})
            self.assertEqual(r.status_code, 502)
            self.assertNotIn("HTTP 500", r.get_data(as_text=True))   # students get a friendly message, not provider details
        with self.env(ANTHROPIC_ENV), _mock.patch("services.llm.requests.post", return_value=a_text("ok")):
            self.assertEqual(self.post("/student/coach/ask", {"message": ""}).status_code, 400)
            codes = [self.post("/student/coach/ask", {"message": "q"}).status_code for _ in range(16)]
        self.assertEqual(codes[-1], 429)

    def test_suspended_student_cannot_use_coach(self):
        self.enable()
        with application.db() as con:
            con.execute("UPDATE users SET is_active=0 WHERE id=?", (self.s1,))
        self.login_as(self.s1, "student")
        with self.env(ANTHROPIC_ENV):
            self.assertEqual(self.post("/student/coach/ask", {"message": "hi"}).status_code, 302)


if __name__ == "__main__":
    unittest.main()
