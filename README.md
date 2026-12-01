# IntelliGrade AI Classroom

A Flask + SQLite classroom prototype with separate Teacher, Student, and Administrator portals. This release begins the approved hardening milestone: teacher account approval, CSRF protection, safer session defaults, stable student submission ownership, and additive database upgrades.

## Portals

- `/` — portal chooser.
- `/teacher/login` — teacher sign-in. Teacher accounts must be approved by an administrator.
- `/student/login` — student sign-in.
- `/admin/login` — administrator sign-in.
- `/admin` — approve/reject teacher registrations and view basic account/class totals.
- `/register/student` — student registration.
- `/register/teacher` — teacher registration; new accounts are pending until approved.
- `/teacher/classes` — create classes and share enrollment codes.
- `/student/classes/join` — join a class with a valid code.
- `/logout` — sign out using a CSRF-protected POST form.

## Setup

Python 3.10+ is recommended.

1. Extract the project and open a terminal in the `IntelliGradeAI` folder.
2. Create and activate a virtual environment:
   - Windows: `python -m venv .venv` then `.venv\\Scripts\\activate`
   - macOS/Linux: `python3 -m venv .venv` then `source .venv/bin/activate`
3. Install dependencies: `pip install -r requirements.txt`
4. Copy `.env.example` to `.env` and set a strong `FLASK_SECRET_KEY` and administrator credentials.
5. Run `python app.py` and open `http://127.0.0.1:5000`.

Generate a secret key with `python -c "import secrets; print(secrets.token_hex(32))"`.

## Administrator bootstrap

Set these values in `.env` before the first run:

```env
ADMIN_NAME=School Administrator
ADMIN_EMAIL=admin@your-school.example
ADMIN_PASSWORD=use-a-long-unique-password
```

The password must be at least 12 characters. No public administrator registration exists. If the configured email already belongs to an account, bootstrap only promotes it when the configured password matches that account's existing password; it does not silently elevate an unrelated account.

## Optional AI provider

Configure an OpenAI-compatible chat-completions endpoint using `OPENAI_API_KEY`, `OPENAI_BASE_URL`, and `OPENAI_MODEL`. If no key is configured or the provider fails, the current prototype uses a local keyword/completeness estimate. That estimate is not reliable academic grading and must not be treated as a final mark. The teacher-review workflow remains important; explicit AI error reporting and rubric validation are planned follow-up work.

## Demo mode for hackathon/testing

The included `.env.example` enables demo mode so a fresh local install is immediately testable. Demo mode seeds:

- Teacher: `teacher@example.com` / `teacher123`
- Student: `student@example.com` / `student123`
- Administrator: `admin@demo.local` / `AdminDemo123!`
- Second student: `student2@example.com` / `student123`
- Pending teacher (log in as admin and approve to test the workflow): `pending@example.com` / `teacher123`
- Demo class join code: `DEMO123`
- Sample submissions: one published grade (Demo Student) and one awaiting review (Demo Student Two, whose answer is a deliberately near-identical copy so the similarity flag can be tried at `/plagiarism`)

It also creates sample classroom content when the database is empty. **Demo mode is for local testing only. Disable `INTELLIGRADE_DEMO_MODE` before any real or public deployment.** Do not reuse demo credentials for real users.

## Interface design

The interface was redesigned around the idea of marked schoolwork, so it looks like a professional teaching tool rather than a generic dashboard.

- **Margin mark:** every score is shown as a ruled fraction (16 over 20), like a teacher's mark at the foot of an exercise. Student answers sit on faint ruled paper.
- **Work first:** the teacher overview leads with a "Waiting for your review" queue, not decorative statistics. Reviewing a submission is a two-column workspace: the answer on the left, mark, review and publish controls on the right.
- **One shell for all roles:** teacher, student and administrator share the same navigation, top bar and components (`templates/_shell.html`, `_ui.html`, `_auth.html`, `static/style.css`).
- **Type and colour:** IBM Plex Sans for the interface and Source Serif 4 for titles and marks (loaded from Google Fonts, with system fallbacks if offline). Navy ink, ballpoint blue, red-pen for flags, green for published.
- **Quality floor:** responsive down to phones with an off-canvas menu, visible keyboard focus, skip link, reduced-motion support, print styles, and text contrast of at least 4.5:1.
- Analytics and dashboards now report marks as a percentage of the marks available; earlier versions averaged raw scores and labelled them "/100" even when an assignment was out of a different total.

## Real AI agents (setup) - Google Gemini

The agents use **Google Gemini**. Without a key everything still works using the built-in rule-based fallbacks.

1. Create an API key at https://aistudio.google.com/apikey
2. Put it in `.env` and restart the app:

```
LLM_PROVIDER=gemini
GEMINI_API_KEY=your-key-here
GEMINI_MODEL=gemini-flash-latest      # follows Google's newest Flash model; or pin an id such as gemini-2.5-flash
# AI_DAILY_CALL_LIMIT=300             # hard daily cap on AI calls (cost control)
GEMINI_THINKING_LEVEL=low             # minimal | low | medium | high. Newer Gemini models (3+) think deeply by default, which is slow
# GEMINI_THINKING_BUDGET=0            # only for older Gemini 2.5 models; never combine with the level
# AI_TIMEOUT_SECONDS=60               # how long to wait for the AI before giving up (one automatic retry)
# AI_AGENTS_ENABLED=false             # master switch to turn all AI features off
```

3. Check it under **Admin > AI agents > Test connection**. That page also shows today's call count against the cap.

Notes
- **Slow or "took too long" errors:** newer Gemini models think for a long time unless told not to. The app asks for `low` thinking automatically; if answers are still slow, try `minimal`, a different `GEMINI_MODEL`, or a higher `AI_TIMEOUT_SECONDS`. **Test connection** shows how many seconds the model took. A message saying the app "could not connect" instead points to the internet, VPN, proxy or firewall.
- Model names change often. If a model is retired or your key cannot use it, the test fails with the provider's HTTP status; change `GEMINI_MODEL` to one listed in Google AI Studio.
- `GOOGLE_API_KEY` is accepted as an alias for `GEMINI_API_KEY`. Anthropic (`ANTHROPIC_API_KEY`) and OpenAI-compatible (`OPENAI_API_KEY`) providers are still supported as alternatives: set `LLM_PROVIDER` to `anthropic` or `openai`. Gemini is preferred automatically when several keys exist.
- The key is sent in a request header, never in the URL, and is never logged.

| Where AI is used | What it does | Fallback without AI |
|---|---|---|
| **Grading** (submission evaluation) | Scores against the rubric and writes feedback; a teacher still reviews and publishes | Keyword estimate |
| **Teacher Assistant** (`AI assistant` page) | Tool-using agent that looks up *your* classes, students, review queue and similarity flags to answer questions | Unavailable (needs AI) |
| **Integrity Agent** | AI second opinion on high-similarity pairs (likely copy / likely coincidence / inconclusive) | Similarity score only |
| **Feedback Coach Agent** | Personalised study tips when a grade is published | Rubric-keyword tips |
| **Student Support Agent** | Suggests a short intervention plan for struggling students | Names and figures only |
| **Study Coach Agent** (`Study coach` page, students) | Tool-using tutor that explains the student's own published feedback and helps them plan revision; gives hints but never writes answers for open work. **Off by default** - an admin enables it under Admin > Agents | Unavailable (needs AI) |

The deadline, review-queue, account-guardian and data-hygiene agents are deliberately rule-based: they need no AI, so they stay free, fast and predictable.

**Safety design**
- The student-facing Study Coach is **off by default**, rate-limited (15 questions / 10 min), read-only, and sees only that student's own *published* grades and feedback (never unpublished AI scores, rubrics of open work, or other students). Students get friendly errors, not provider details.
- AI output is advisory: nothing is graded, published, suspended or deleted by AI. Teachers decide.
- The Teacher Assistant is **read-only** and every database query is filtered by the logged-in teacher on the server, so it cannot see other teachers' data or change anything. It receives statistics and student names, never answer text.
- Integrity review and support advice send **anonymous** data (no names, emails or IDs). Grading and study tips send the student's answer text (not their identity).
- Student answers are treated as untrusted data in every prompt (prompt-injection hardening). Model output is validated (verdict allow-list, clamped scores).
- API keys live only in environment variables and are never logged or stored; prompts are not stored (only call counts and token usage).
- Using these features sends the data above to Google. Check your school's data-protection rules and Google's current Gemini API terms before using real student work. In particular, check whether your plan lets Google use prompts to improve its products (this has differed between free and paid tiers); use a paid, billing-enabled project if it does.

## Workflow agents

Each major workflow has an agent (`services/agents.py`). Agents react to events on the event bus or run on a background timer, use only local database logic (no external calls), and **never grade, publish marks or change accounts** - they notify, flag and tidy up.

| Agent | Helps | Trigger | What it does |
|---|---|---|---|
| Integrity Agent | Teachers | new submission | Runs the similarity check and alerts the teacher to high matches |
| Feedback Coach Agent | Students | grade published | Sends personalised study tips from rubric topics the answer missed |
| Deadline Reminder Agent | Students | schedule | Reminds students of unsubmitted work due within 48 hours |
| Review Queue Agent | Teachers | schedule | Nudges when evaluated work has waited over 24 hours (max once/day) |
| Student Support Agent | Teachers | schedule | Flags students averaging under 50% or with 2+ overdue tasks |
| Account Guardian Agent | Admins | schedule | Reports teacher requests pending over 3 days and idle teacher accounts |
| Data Hygiene Agent | System | schedule | Deletes old read notifications and old agent run records only |

**Admin > Agents** shows each agent's status, last run and findings, lets you enable/disable it, run it manually and view run history. Notifications are de-duplicated, so reruns never spam. Settings in `.env`: `AGENTS_ENABLED=true`, `AGENTS_INTERVAL_MINUTES=15` (the timer starts with `python app.py`; event-driven agents always run). With several server workers each would run its own timer; de-duplication keeps that harmless.

## Plagiarism / similarity detection

Every new submission is compared (offline, no external service) with other students' answers to the **same assignment**. It uses 3-word shingles (Jaccard + containment, so a short answer pasted inside a longer one is still caught) and difflib to find the exact shared passages. A student's own resubmissions are never compared with each other.

- **Integrity** (teacher sidebar): list of flagged pairs, filterable by status and minimum similarity.
- **Compare view**: both answers side by side with shared passages highlighted; mark a pair *Confirmed*, *Dismissed* or *Reopen*. Students are never notified automatically.
- **Submission page**: similarity panel plus *Re-run similarity check*; the submissions table shows a warning badge.
- A teacher gets an in-app notification when a new pair reaches the high threshold.
- Thresholds (optional, in `.env`): `PLAGIARISM_HIGH=0.70`, `PLAGIARISM_MEDIUM=0.45`, `PLAGIARISM_MIN_STORE=0.30`.

It is a similarity signal for human review, **not proof of misconduct**: shared source material, quotes or short generic answers can score highly. It does not (and cannot reliably) detect AI-written text or copying from the internet.

## Administrator tools

Sign in at `/admin/login`. Beyond teacher approval the admin can:

- **Users**: search/filter all teachers and students; approve, revoke, **suspend/reactivate** (suspension signs the person out immediately and blocks login), **reset a local password** (a one-time temporary password is shown once), export a users CSV.
- **Classes**: see every class with teacher, enrolment and activity; regenerate a class join code.
- **Audit log**: every admin action is recorded (passwords never are).
- **Dashboard**: totals, suspended accounts, open similarity flags and recent admin activity.
- **Account** (all roles): change your own password. Admin passwords need 12+ characters.

## Firebase Authentication (optional)

Firebase handles email/password and Google sign-in; IntelliGrade keeps roles, teacher approval and all data in its own database. Local login and the demo accounts keep working alongside it. Administrators can only sign in through `/admin/login`.

1. In the [Firebase console](https://console.firebase.google.com) create a project, then **Build > Authentication > Get started**.
2. Under **Sign-in method** enable **Email/Password** and (optionally) **Google**.
3. Under **Authentication > Settings > Authorized domains** make sure `localhost` is listed (add your real domain when deploying).
4. **Project settings > General > Your apps > Web (`</>`)**: register a web app and copy `apiKey`, `authDomain`, `projectId`, `appId`.
5. **Project settings > Service accounts > Generate new private key**: save the JSON next to `app.py` (it is git-ignored). Never commit or share it.
6. Edit `.env`:
   ```
   FIREBASE_ENABLED=true
   FIREBASE_API_KEY=...
   FIREBASE_AUTH_DOMAIN=your-project.firebaseapp.com
   FIREBASE_PROJECT_ID=your-project-id
   FIREBASE_APP_ID=...
   FIREBASE_SERVICE_ACCOUNT_FILE=firebase-service-account.json
   ```
7. `pip install -r requirements.txt` and restart `python app.py`.

How it works: the browser signs in with Firebase, sends the ID token to `/auth/firebase/session`, the server verifies it with the Admin SDK and then starts the normal session. Emails must be verified (a verification mail is sent on sign-up). New students are approved immediately; new teachers stay pending until the admin approves them. An existing local account with the same verified email is linked on first Firebase sign-in.

## Database and data preservation

- SQLite database path defaults to `intelligrade.db` beside `app.py`; override with `INTELLIGRADE_DB_PATH` if required.
- Startup applies additive schema upgrades for teacher approval, administrator flags, submission `student_id`, reviewer metadata, and indexes.
- Legacy submissions are associated with a student only when exactly one student account matches the legacy display name. Duplicate/ambiguous names remain unassigned and are logged; they are never guessed.
- Existing teacher accounts are preserved as approved for compatibility. Newly registered teacher accounts are pending until approved.
- Back up `intelligrade.db` before upgrading an existing installation. Test migrations on a copy first. Do not delete the original database until post-migration checks pass.

## Security notes

This is still a prototype, not a fully production-hardened school system. It now includes session-bound CSRF checks for POST requests, HTTP-only/SameSite cookies, configurable secure cookies, role checks, a teacher approval gate, basic security headers, and student-ID-based filtering for new/uniquely migrated submissions.

Before public deployment, also complete the remaining authorization review for legacy unowned assignments, add upload validation and private file storage, implement password reset/email verification and login rate limiting, add comprehensive audit logging, test backup restoration, configure HTTPS and `COOKIE_SECURE=true`, and review every data-access route. Do not expose debug mode or store real secrets in source control.

## Testing

Install dependencies, then run:

```bash
python -m unittest discover -s tests -v
python -m py_compile app.py services/*.py
```

The test suite uses temporary SQLite databases and should not modify a real school database. Some manual browser checks are still required for layout and end-to-end behavior.

## Assignment lifecycle (Milestone 2)

Teachers can create an assignment as **Published** or **Draft**, optionally set a due date/time, and publish or unpublish it from the assignment list. Students see only published assignments belonging to classes they joined. Deadline enforcement happens on the server as well as in the page UI. Assignments created before this migration remain published by default.

Due dates currently use the application server's local timezone. For production, configure the server timezone deliberately and consider storing UTC timestamps with a per-class or per-user display timezone.

### Milestone 3: assignment editing and rosters

Teachers can edit assignment details and rubric, adjust deadlines and publish status, configure whether students may submit multiple attempts, and inspect class rosters. Removing a student from a class prevents future access through class membership but retains historical submission records. Existing assignments default to allowing resubmissions to preserve prior behavior. Class assignment is locked for editing after submissions exist.


## Milestone 4: grade publication and student progress

Teacher-reviewed grades are now explicitly publishable. New submissions begin with unpublished grades; students can see that a submission was received, but scores and detailed feedback remain hidden until the teacher reviews and publishes them. Editing a review unpublishes the grade again so updated results are not silently disclosed. The student progress page summarizes attempts and the latest published grade for each published assignment.

Legacy submissions default to published during the additive migration to avoid unexpectedly hiding previously available results. To verify locally, install `requirements.txt`, then run `python -m unittest discover -s tests -v` and manually check teacher review → publish grade → student feedback/progress.


## Milestone 8: AI-assisted grading suggestions

The teacher submission detail page now has a **Generate AI suggestion** action. It uses the configured OpenAI-compatible endpoint when `OPENAI_API_KEY` is configured, or the existing transparent local keyword/completeness fallback when no provider is configured or a provider call fails. The result is saved in separate `ai_suggestion_*` fields and shown as a draft suggestion.

**Important:** generating a suggestion never changes the submission's current score, instructor feedback, review status, or grade-publication state. Teachers must review the suggestion and manually enter any accepted score and notes in the instructor review form, then publish the reviewed grade separately. The endpoint checks that the signed-in teacher owns the assignment and uses the app's existing CSRF protection.

For live provider-based grading, configure `OPENAI_API_KEY`, and optionally `OPENAI_BASE_URL` and `OPENAI_MODEL`. Student answer text is sent to that configured provider; do not enable this on real student data until your institution has approved the provider, retention terms, privacy notices, and applicable consent. The local fallback is heuristic, not a reliable measure of learning, and must not be treated as an authoritative grade.


## Milestone 5: private attachments and attempt history

Teachers can attach one optional resource when creating or editing an assignment. Students can attach one optional file to each submission attempt; the teacher's manual evaluation form also accepts an optional attachment. Supported extensions are PDF, TXT, DOCX, PNG, JPG, and JPEG; each file is limited to 5 MB. Files are stored outside the static web directory under `private_uploads` by default, with randomized storage names and database metadata. Configure `INTELLIGRADE_UPLOAD_DIR` to choose another private directory. The existing request-size cap is 10 MB.

Downloads use an authenticated route with teacher ownership or student class-membership/attempt ownership checks. The student and teacher submission pages display attempt history and relevant files. Historical attempts remain separate records; published scores are labelled as published, while unpublished scores are not shown in the student history.

**Operational note:** the app validates extensions and size, but extension checks alone are not malware scanning. For real deployments, add antivirus/content inspection, backup/retention policy, filesystem permission review, and test access controls. Do not expose the private upload directory through a web server static route.


## Milestone 6: class announcements

Teachers can post class-specific announcements from the class roster page. Students see the latest announcements for classes they are currently enrolled in on their classroom dashboard. Posting is CSRF-protected, scoped to the owning teacher, and uses an additive database table migration. This is an in-app feed only; it does not send email or push notifications.


## Milestone 7: notification center

The app tracks unread in-app notifications for class announcements and newly published grades. Students receive announcement notifications when teachers post to their current classes; publishing a reviewed grade creates an alert. Users can mark notifications individually or all at once. No email or push delivery is included.


### Milestone 8 analytics extension
The teacher Analytics page now includes class completion rates, monthly submission trends, grade distribution bands, and assignment summaries. See `MILESTONE_8_ANALYTICS_NOTES.md` for definitions and validation status. These are descriptive metrics and should be interpreted with classroom and rubric context.


## Milestone 9: Student progress export
Download a CSV report of assignment progress and published grades from the student progress page. Unpublished grades are excluded. See `MILESTONE_9_NOTES.md`.

## Milestone 10 correction: authenticated PDF reporting

The PDF reporting release requires authentication for all report downloads. Students must sign in at `/student/login` before accessing the student progress page, CSV export, or PDF report. Teacher class-performance PDFs require an authenticated teacher session and teacher ownership of the class.

The corrected package also fixes the PDF route startup error caused by an undefined `login_required` decorator and imports the Flask `make_response` helper used by the PDF response.
