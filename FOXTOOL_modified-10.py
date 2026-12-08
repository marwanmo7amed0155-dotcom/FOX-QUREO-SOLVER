import io
import json
import os
import sys
import subprocess
import importlib
import threading
import time
from datetime import datetime, timedelta
import sqlite3
import uuid

def ensure_packages(packages):
    for pkg_import, pkg_install in packages:
        try:
            importlib.import_module(pkg_import)
        except ImportError:
            cmd = [sys.executable, "-m", "pip", "install", "-q", pkg_install]
            res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if res.returncode != 0:
                subprocess.check_call(cmd + ["--break-system-packages"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

ensure_packages([("requests", "requests"), ("flask", "flask")])

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from flask import Flask, render_template_string, request, jsonify, session, redirect, url_for

app = Flask(__name__)
app.secret_key = "fox_secure_secret_key_2026_vip_x"

PACE_DELAY = 0.005
CHAPTER_DELAY = 0.005
TIMEOUT = 15
DB_FILE = "site_users_elking.db"

SESSIONS = {}
SESSIONS_LOCK = threading.Lock()
DB_LOCK = threading.Lock()

def safe_json(response):
    if response is None:
        return None
    try:
        return response.json()
    except Exception:
        return None

def build_fast_session():
    session_req = requests.Session()
    retry_strategy = Retry(
        total=3,
        backoff_factor=0.25,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(pool_connections=32, pool_maxsize=32, max_retries=retry_strategy)
    session_req.mount("https://", adapter)
    session_req.mount("http://", adapter)
    return session_req

def get_client_ip():
    if request.headers.get("X-Forwarded-For"):
        return request.headers.get("X-Forwarded-For").split(",")[0].strip()
    return request.remote_addr or "127.0.0.1"

def init_db():
    with DB_LOCK:
        conn = sqlite3.connect(DB_FILE, timeout=30.0)
        c = conn.cursor()
        c.execute("""
            CREATE TABLE IF NOT EXISTS registered_users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                visitor_id TEXT,
                student_id TEXT DEFAULT '',
                student_name TEXT DEFAULT '',
                student_password TEXT DEFAULT '',
                access_code TEXT DEFAULT '',
                track TEXT DEFAULT 'general',
                subject TEXT DEFAULT 'js',
                solves_count INTEGER DEFAULT 0,
                first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        for col, col_def in [("student_password", "TEXT DEFAULT ''"), ("access_code", "TEXT DEFAULT ''"), ("solves_count", "INTEGER DEFAULT 0"), ("solver_name", "TEXT DEFAULT ''"), ("solver_phone", "TEXT DEFAULT ''"), ("solver_password", "TEXT DEFAULT ''")]:
            try:
                c.execute(f"ALTER TABLE registered_users ADD COLUMN {col} {col_def}")
            except Exception:
                pass

        c.execute("""
            CREATE TABLE IF NOT EXISTS access_codes (
                code TEXT PRIMARY KEY,
                role TEXT DEFAULT 'student',
                owner_name TEXT DEFAULT '',
                uses_left INTEGER DEFAULT 5,
                initial_uses INTEGER DEFAULT 5,
                is_vip INTEGER DEFAULT 0,
                bound_ip TEXT DEFAULT '',
                password TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        for col, col_def in [("uses_left", "INTEGER DEFAULT 5"), ("initial_uses", "INTEGER DEFAULT 5"), ("is_vip", "INTEGER DEFAULT 0"), ("bound_ip", "TEXT DEFAULT ''"), ("password", "TEXT DEFAULT ''"), ("validity_days", "INTEGER DEFAULT 30"), ("duration_seconds", "INTEGER DEFAULT 0"), ("is_unlimited", "INTEGER DEFAULT 0"), ("expires_at", "TEXT DEFAULT ''"), ("permanent_uses", "INTEGER DEFAULT 0")]:
            try:
                c.execute(f"ALTER TABLE access_codes ADD COLUMN {col} {col_def}")
            except Exception:
                pass

        c.execute("""
            CREATE TABLE IF NOT EXISTS activation_code_history (
                code TEXT PRIMARY KEY,
                issued_by TEXT DEFAULT '',
                issued_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                issued_uses INTEGER DEFAULT 1,
                is_vip INTEGER DEFAULT 0,
                duration_seconds INTEGER DEFAULT 0,
                is_unlimited INTEGER DEFAULT 0,
                redeemed_at TEXT DEFAULT '',
                account_phone TEXT DEFAULT '',
                account_name TEXT DEFAULT ''
            )
        """)

        for hist_col, hist_def in [
            ("prior_uses", "INTEGER DEFAULT NULL"),
            ("prior_initial_uses", "INTEGER DEFAULT NULL"),
            ("prior_is_vip", "INTEGER DEFAULT NULL"),
            ("prior_expires_at", "TEXT DEFAULT NULL"),
            ("duration_start_at", "TEXT DEFAULT NULL"),
            ("duration_end_at", "TEXT DEFAULT NULL"),
            ("permanent_uses", "INTEGER DEFAULT 0")
        ]:
            try:
                c.execute(f"ALTER TABLE activation_code_history ADD COLUMN {hist_col} {hist_def}")
            except Exception:
                pass

        # Snapshot of each account before its first currently-active activation code.
        # This lets deleting one code remove only that code's benefits while preserving
        # the account's original chances/expiry and any other still-active codes.
        c.execute("""CREATE TABLE IF NOT EXISTS activation_account_baselines (
            account_phone TEXT PRIMARY KEY,
            baseline_uses INTEGER DEFAULT 0,
            baseline_initial_uses INTEGER DEFAULT 0,
            baseline_is_vip INTEGER DEFAULT 0,
            baseline_expires_at TEXT DEFAULT ''
        )""")

        c.execute("""
            CREATE TABLE IF NOT EXISTS free_logins (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ip TEXT,
                name TEXT,
                phone TEXT UNIQUE,
                password TEXT,
                uses_left INTEGER DEFAULT 1,
                initial_uses INTEGER DEFAULT 1,
                is_vip INTEGER DEFAULT 0,
                is_deleted INTEGER DEFAULT 0,
                is_banned INTEGER DEFAULT 0,
                deleted_ip TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        for col_f, def_f in [("uses_left", "INTEGER DEFAULT 1"), ("initial_uses", "INTEGER DEFAULT 1"), ("is_vip", "INTEGER DEFAULT 0"), ("is_deleted", "INTEGER DEFAULT 0"), ("is_banned", "INTEGER DEFAULT 0"), ("deleted_ip", "TEXT DEFAULT ''"), ("expires_at", "TEXT DEFAULT ''")]:
            try:
                c.execute(f"ALTER TABLE free_logins ADD COLUMN {col_f} {def_f}")
            except Exception:
                pass

        c.execute("DELETE FROM access_codes WHERE role = 'owner'")
        c.execute("INSERT OR REPLACE INTO access_codes (code, role, owner_name, uses_left, initial_uses, is_vip, bound_ip, password) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", 
                  ("FOX OWNER", "owner", "المالك (FOX)", 9999, 9999, 1, "", "m5513372"))

        conn.commit()
        conn.close()

def register_or_update_user(visitor_id, student_id="", student_name="", student_password="", access_code="", track="", subject="", inc_solve=False, solver_name="", solver_phone="", solver_password=""):
    if not visitor_id or not student_id:
        return
    with DB_LOCK:
        conn = sqlite3.connect(DB_FILE, timeout=30.0)
        c = conn.cursor()
        c.execute("SELECT id, student_id, student_name, student_password, access_code, track, subject, solves_count, solver_name, solver_phone, solver_password FROM registered_users WHERE visitor_id = ? AND student_id = ?", (visitor_id, student_id))
        row = c.fetchone()
        if not row:
            c.execute("""
                INSERT INTO registered_users (visitor_id, student_id, student_name, student_password, access_code, track, subject, solves_count, solver_name, solver_phone, solver_password)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (visitor_id, student_id, student_name, student_password, access_code, track or 'general', subject or 'js', 1 if inc_solve else 0, solver_name, solver_phone, solver_password))
        else:
            new_name = student_name or row[2]
            new_pass = student_password or row[3]
            new_code = access_code or row[4]
            new_track = track or row[5]
            new_sub = subject or row[6]
            new_solves = (row[7] or 0) + (1 if inc_solve else 0)
            new_s_name = solver_name or (row[8] or "")
            new_s_phone = solver_phone or (row[9] or "")
            new_s_pass = solver_password or (row[10] or "")
            c.execute("""
                UPDATE registered_users
                SET student_name = ?, student_password = ?, access_code = ?, track = ?, subject = ?, solves_count = ?, solver_name = ?, solver_phone = ?, solver_password = ?, last_seen = CURRENT_TIMESTAMP
                WHERE visitor_id = ? AND student_id = ?
            """, (new_name, new_pass, new_code, new_track, new_sub, new_solves, new_s_name, new_s_phone, new_s_pass, visitor_id, student_id))
        conn.commit()
        conn.close()

def get_registered_stats():
    with DB_LOCK:
        conn = sqlite3.connect(DB_FILE, timeout=30.0)
        c = conn.cursor()
        c.execute("SELECT COUNT(*) FROM registered_users")
        total_users = c.fetchone()[0]
        c.execute("SELECT COUNT(DISTINCT student_id) FROM registered_users WHERE student_id != ''")
        active_students = c.fetchone()[0]
        c.execute("SELECT COALESCE(SUM(solves_count), 0) FROM registered_users")
        total_solves = c.fetchone()[0]
        
        c.execute("SELECT name, phone, password, ip, uses_left, initial_uses, is_vip, is_deleted, is_banned, deleted_ip, created_at FROM free_logins ORDER BY created_at DESC")
        free_users = [{
            "name": r[0],
            "phone": r[1],
            "password": r[2] or "",
            "ip": r[3] or "",
            "uses_left": r[4] or 0,
            "initial_uses": r[5] or 1,
            "used_uses": max(0, (r[5] or 1) - (r[4] or 0)),
            "is_vip": r[6] or 0,
            "is_deleted": r[7] or 0,
            "is_banned": r[8] or 0,
            "deleted_ip": r[9] or "",
            "date": str(r[10] or "")[:19]
        } for r in c.fetchall()]

        c.execute("SELECT visitor_id, student_id, student_name, student_password, access_code, track, subject, solves_count, last_seen, solver_name, solver_phone, solver_password FROM registered_users ORDER BY last_seen DESC LIMIT 50")
        users = []
        for r in c.fetchall():
            acc_c = r[4] or "-"
            s_name = r[9] or ""
            s_phone = r[10] or ""
            s_pass = r[11] or ""
            if not s_phone and acc_c.startswith("مجاني:"):
                ip_part = acc_c.replace("مجاني:", "").strip()
                if ip_part:
                    c.execute("SELECT name, phone, password FROM free_logins WHERE ip = ? OR deleted_ip = ? ORDER BY id DESC LIMIT 1", (ip_part, ip_part))
                    frow = c.fetchone()
                    if frow:
                        s_name = s_name or (frow[0] or "")
                        s_phone = s_phone or (frow[1] or "")
                        s_pass = s_pass or (frow[2] or "")
            users.append({
                "visitor_id": r[0][:8],
                "student_id": r[1] or "-",
                "student_name": r[2] or "زائر",
                "student_password": r[3] or "-",
                "access_code": acc_c,
                "track": r[5] or "-",
                "subject": r[6] or "-",
                "solves_count": r[7] or 0,
                "last_seen": str(r[8] or "")[:19],
                "solver_name": s_name or "-",
                "solver_phone": s_phone or "-",
                "solver_password": s_pass or "-"
            })
        conn.close()
    return {"total_registered": total_users, "active_students": active_students, "total_solves": total_solves, "users": users, "free_users": free_users}

class QureoClient:
    BASE = "https://me-tp.qureo.education/api/study"
    LOGIN = "https://me-portal.qureo.education/oauth2/password-login"
    USERINFO = "https://me-portal.qureo.education/oauth2/userinfo"
    TP_HOME = "https://me-tp.qureo.education/"

    def __init__(self, stop_event, track="general"):
        self.stop_event = stop_event
        self.track = track
        self.session = build_fast_session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36",
            "Content-Type": "application/json",
            "origin": "https://me-portal.qureo.education",
            "referer": "https://me-portal.qureo.education/login",
            "accept-language": "ar,en-US;q=0.9,en;q=0.8"
        })
        self.userinfo = {}
        self.courses = []

    def check_stop(self):
        if self.stop_event.is_set():
            raise InterruptedError("تم إيقاف العملية بواسطة المستخدم.")

    def _req(self, method, url, retries=4, **kwargs):
        kwargs.setdefault("timeout", TIMEOUT)
        last_exc = None
        for attempt in range(retries):
            self.check_stop()
            try:
                r = self.session.request(method, url, **kwargs)
                if r.status_code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                    time.sleep(0.25 * (attempt + 1))
                    continue
                return r
            except InterruptedError:
                raise
            except Exception as exc:
                last_exc = exc
                if attempt < retries - 1:
                    time.sleep(0.25 * (attempt + 1))
        if last_exc:
            raise last_exc
        return None

    def login(self, student_id, password):
        r = self._req("POST", self.LOGIN, data=json.dumps({"student_id": student_id, "password": password}), allow_redirects=False)
        if r.status_code not in (200, 302):
            raise RuntimeError(f"فشل تسجيل الدخول (كود {r.status_code}).")
        u = self._req("GET", self.USERINFO)
        self.userinfo = safe_json(u) or {}
        if not self.userinfo.get("id"):
            raise RuntimeError("بيانات الدخول غير صحيحة.")
        raw = self.userinfo.get("available_courses") or []
        real = [c for c in raw if "trial" not in (c.get("course_code") or "").lower() and "trial" not in (c.get("content_id") or "").lower()]
        self.courses = real or raw
        return self.userinfo

    def find_course(self, keyword):
        kw = keyword.lower()
        matches = []
        for c in self.courses:
            cid = (c.get("content_id") or "").lower()
            ccode = (c.get("course_code") or "").lower()
            text = f"{ccode} {cid}"
            if kw == "javascript" and ("javascript" in text or ("java" in text and "python" not in text)):
                matches.append(c)
            elif kw == "python" and "python" in text:
                matches.append(c)
        if not matches:
            return None
        if self.track == "languages":
            for m in matches:
                cid = (m.get("content_id") or "").lower()
                if "_ar" not in cid and "ar_" not in cid:
                    return m
        else:
            for m in matches:
                cid = (m.get("content_id") or "").lower()
                if "_ar" in cid or "ar_" in cid:
                    return m
        return matches[0]

    def _select_course(self, content_id):
        self.session.headers.update({"referer": self.TP_HOME})
        self.session.cookies.set("student_selected_content_id", content_id, domain="me-tp.qureo.education")
        self._req("GET", f"{self.TP_HOME}?content_id={content_id}", allow_redirects=False)
        self._req("GET", f"{self.BASE}/students/me", allow_redirects=True)
        time.sleep(PACE_DELAY)

    def _get_section_id(self, content_id):
        data = safe_json(self._req("GET", f"{self.BASE}/courses/{content_id}")) or {}
        basic = data.get("basic_section")
        if isinstance(basic, dict) and basic.get("id") is not None:
            return basic["id"]
        sections = data.get("sections")
        if isinstance(sections, list) and sections:
            if isinstance(sections[0], dict) and sections[0].get("id") is not None:
                return sections[0]["id"]
        return 5 if "javascript" in content_id.lower() else None

    def _get_test_result(self, cid, is_review):
        path = "review/result" if is_review else "test/result"
        data = safe_json(self._req("GET", f"{self.BASE}/students/chapters/{cid}/{path}"))
        if isinstance(data, dict) and "result" in data:
            return data["result"]
        return data or {}

    def _extract_answers(self, result):
        answers = {}
        for c in result.get("choice_results", []):
            correct = next((ch["choice"]["id"] for ch in c.get("choices", []) if ch.get("correct")), None)
            if correct:
                answers[c["question_id"]] = ("choice", correct)
        for d in result.get("description_results", []):
            if d.get("model_answer"):
                answers[d["question_id"]] = ("desc", d["model_answer"])
        return answers

    def _solve_try_talk(self, talk, default_lang):
        talk_type = talk.get("type", "try")
        body = talk.get("body") or {}
        codes = body.get("codes", [])
        if not codes:
            return
        code = next((c for c in codes if c.get("editable")), codes[0])
        editor_type = body.get("editor_type", "code")
        lang = code.get("lang") or default_lang
        url = f"{self.BASE}/students/lecture-talks/{talk['id']}"

        if editor_type == "demo":
            self._req("PUT", url, json={"value": {f"{talk_type}_demo": {"lang": lang, "answer": code.get("code") or ""}}})
            return

        if editor_type in ("part", "line"):
            placeholders = code.get("placeholders") or []
            if not placeholders:
                return
            partial = [{"name": p.get("name", ""), "code": p.get("model_answer", "")} for p in placeholders]
            r = self._req("PUT", url, json={"value": {f"{talk_type}_partial": {"lang": lang, "answers": partial}}})
            if r is None or r.status_code != 200:
                values = [p.get("model_answer", "") for p in placeholders]
                self._req("PUT", url, json={"value": {talk_type: {"lang": lang, "answer": json.dumps({"parts": values})}}})
            return

        answer = code.get("model_answer") or ""
        if answer:
            self._req("PUT", url, json={"value": {talk_type: {"lang": lang, "answer": answer}}})

    def _solve_talk(self, talk, default_lang):
        self.check_stop()
        ttype = talk.get("type")
        body = talk.get("body") or {}
        url = f"{self.BASE}/students/lecture-talks/{talk['id']}"

        if ttype in ("choice_question", "choice_survey"):
            choices = body.get("choices", [])
            if choices:
                self._req("PUT", url, json={"value": {ttype: {"value": choices[0]["value"]}}})
        elif ttype == "puzzle":
            model = body.get("model_answer") or [c.get("id", "") for c in (body.get("cards") or []) if isinstance(c, dict) and c.get("id")]
            if model:
                self._req("PUT", url, json={"value": {"puzzle": {"answer": model}}})
        elif ttype in ("try", "try_large"):
            self._solve_try_talk(talk, default_lang)

    def _solve_lectures(self, lectures, default_lang):
        for lec in lectures:
            self.check_stop()
            lid = lec["id"]
            self._req("PUT", f"{self.BASE}/students/lectures/{lid}")
            lec_data = None
            for _ in range(3):
                lec_data = safe_json(self._req("GET", f"{self.BASE}/lectures/{lid}"))
                if isinstance(lec_data, dict) and "talks" in lec_data:
                    break
                time.sleep(0.15)
            lec_data = lec_data or {}
            for talk in lec_data.get("talks", []):
                self._solve_talk(talk, default_lang)
            comp_r = self._req("PUT", f"{self.BASE}/students/lectures/{lid}/complete")
            if comp_r is not None and comp_r.status_code not in (200, 201, 204):
                time.sleep(0.15)
                self._req("PUT", f"{self.BASE}/students/lectures/{lid}/complete")
            time.sleep(PACE_DELAY)

    def _answer_question(self, qid, typ, val, is_review):
        path = "review-questions" if is_review else "test-questions"
        if typ == "choice":
            self._req("PUT", f"{self.BASE}/students/{path}/{qid}/answer/choice", json={"choice_id": val})
        else:
            self._req("PUT", f"{self.BASE}/students/{path}/{qid}/answer/description", json={"answer_code": val})

    def _fill_dummy(self, questions, is_review, default_lang):
        for q in questions:
            if not isinstance(q, dict) or "question" not in q:
                continue
            qid = q["question"]["id"]
            choices = q.get("choices")
            if choices:
                self._answer_question(qid, "choice", choices[0]["id"], is_review)
            elif q.get("descriptions") is not None:
                descs = q.get("descriptions") or []
                editable = next((d for d in descs if isinstance(d, dict) and d.get("editable")), descs[0] if descs else {})
                lang = (editable.get("lang") if isinstance(editable, dict) else None) or default_lang
                dummy = "print()" if "python" in lang.lower() else "console.log();"
                self._answer_question(qid, "desc", dummy, is_review)

    def _submit_answers(self, questions, answers, is_review):
        for q in questions:
            if not isinstance(q, dict) or "question" not in q:
                continue
            qid = q["question"]["id"]
            if qid in answers:
                typ, val = answers[qid]
                self._answer_question(qid, typ, val, is_review)

    def _solve_chapter(self, cid, is_review, default_lang, update_cb):
        self.check_stop()
        ch = None
        for _ in range(3):
            ch = safe_json(self._req("GET", f"{self.BASE}/chapters/{cid}"))
            if isinstance(ch, dict) and ch:
                break
            time.sleep(0.2)
        if not ch:
            raise RuntimeError(f"تعذر تحميل بيانات الفصل {cid}")

        lectures = sorted(ch.get("lectures", []), key=lambda x: x.get("seq", 0))
        total = (ch.get("chapter") or {}).get("question_count", 0)
        self._req("GET", f"{self.BASE}/students/chapters/{cid}/test")
        result = self._get_test_result(cid, is_review)
        correct = result.get("correct_count", 0) or 0

        update_cb(f"حل دروس الفصل {cid}...")
        self._solve_lectures(lectures, default_lang)

        if total == 0 or correct >= total:
            return

        update_cb(f"بدء اختبار الفصل {cid}...")
        self._req("PUT", f"{self.BASE}/students/chapters/{cid}/test")
        time.sleep(PACE_DELAY)

        questions = safe_json(self._req("GET", f"{self.BASE}/chapters/{cid}/test"))
        if not isinstance(questions, list) or not questions:
            return

        answers = self._extract_answers(result)
        if len(answers) < len(questions):
            update_cb(f"استخراج إجابات الفصل {cid}...")
            self._fill_dummy(questions, is_review, default_lang)
            time.sleep(PACE_DELAY)
            result = self._get_test_result(cid, is_review)
            correct = result.get("correct_count", 0) or 0
            answers = self._extract_answers(result)
            if correct >= total:
                return
            self._req("PUT", f"{self.BASE}/students/chapters/{cid}/test")
            time.sleep(PACE_DELAY)
            questions = safe_json(self._req("GET", f"{self.BASE}/chapters/{cid}/test"))
            if not isinstance(questions, list) or not questions:
                return

        update_cb(f"تأكيد إجابات الفصل {cid}...")
        self._submit_answers(questions, answers, is_review)
        time.sleep(PACE_DELAY)

        result = self._get_test_result(cid, is_review)
        correct = result.get("correct_count", 0) or 0
        if 0 < correct < total:
            answers = self._extract_answers(result)
            if len(answers) >= total:
                self._req("PUT", f"{self.BASE}/students/chapters/{cid}/test")
                time.sleep(PACE_DELAY)
                questions = safe_json(self._req("GET", f"{self.BASE}/chapters/{cid}/test"))
                if isinstance(questions, list) and questions:
                    self._submit_answers(questions, answers, is_review)
                    time.sleep(PACE_DELAY)

    def run_course(self, course, label, progress_cb, ch_from=1, ch_to=None):
        content_id = course["content_id"]
        default_lang = "python" if "python" in content_id.lower() else "javascript"
        self._select_course(content_id)
        section_id = self._get_section_id(content_id)
        if section_id is None:
            progress_cb(label, 0, 1, "لم يتم العثور على القسم!", log_line=None)
            return

        chapters = (safe_json(self._req("GET", f"{self.BASE}/sections/{section_id}")) or {}).get("chapters", [])
        if not chapters:
            progress_cb(label, 0, 1, "لا توجد فصول متاحة!", log_line=None)
            return

        chapters.sort(key=lambda c: c.get("seq", 0))
        abs_total = len(chapters)
        lo = max(1, int(ch_from or 1))
        hi = min(abs_total, int(ch_to or abs_total))
        if lo > hi:
            progress_cb(label, 0, 1, "نطاق الفصول غير صالح!", log_line=f"⚠️ {label}: نطاق الفصول غير صالح (المتاح من 1 إلى {abs_total})")
            return
        selected = list(enumerate(chapters, 1))[lo - 1:hi]
        total = len(selected)
        partial = (lo != 1 or hi != abs_total)
        if partial:
            progress_cb(label, 0, total, f"النطاق: من فصل {lo} إلى فصل {hi}", log_line=f"📌 {label}: حل الفصول من {lo} إلى {hi}")
        for pos, (ch_num, ch) in enumerate(selected, 1):
            self.check_stop()
            is_review = ch.get("test_type", "review") == "review"
            suffix = f" (فصل {ch_num})" if lo != 1 else ""
            progress_cb(label, pos, total, f"جاري حل {pos} من {total}{suffix}", log_line=None)

            solved_ok = False
            last_exc = None
            for attempt in range(3):
                try:
                    self._solve_chapter(
                        ch["id"],
                        is_review,
                        default_lang,
                        lambda st, c_no=pos, t_no=total, sfx=suffix: progress_cb(label, c_no, t_no, f"جاري حل {c_no} من {t_no}{sfx} • {st}", log_line=None)
                    )
                    progress_cb(label, pos, total, f"جاري حل {pos} من {total}{suffix}", log_line=f"✅ فصل {ch_num} (PERFECT)")
                    solved_ok = True
                    break
                except InterruptedError:
                    raise
                except Exception as exc:
                    last_exc = exc
                    time.sleep(0.3 * (attempt + 1))

            if not solved_ok:
                progress_cb(label, pos, total, f"جاري حل {pos} من {total}{suffix}", log_line=f"⚠️ فصل {ch_num} ({str(last_exc)[:26]})")
            time.sleep(CHAPTER_DELAY)

        progress_cb(
            label,
            total,
            total,
            f"تم الانتهاء ({total} من {total})",
            log_line=f"🏁 اكتمل مقرر {label}"
        )

class SPXClient:
    BASE = "https://egy.app.spx-learning-square.com/api/v1"
    ORIGIN = "https://egy.app.spx-learning-square.com"

    def __init__(self, stop_event, track="general"):
        self.stop_event = stop_event
        self.track = track
        self.session = build_fast_session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:159.0) Gecko/20100101 Firefox/159.0",
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "Origin": self.ORIGIN,
            "Referer": f"{self.ORIGIN}/login",
            "Accept-Language": "ar,en-US;q=0.9,en;q=0.8"
        })
        self.subjects = []

    def check_stop(self):
        if self.stop_event.is_set():
            raise InterruptedError("تم إيقاف العملية بواسطة المستخدم.")

    def _req(self, method, url, retries=4, **kwargs):
        kwargs.setdefault("timeout", TIMEOUT)
        last_exc = None
        for attempt in range(retries):
            self.check_stop()
            try:
                r = self.session.request(method, url, **kwargs)
                if r.status_code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                    time.sleep(0.25 * (attempt + 1))
                    continue
                return r
            except InterruptedError:
                raise
            except Exception as exc:
                last_exc = exc
                if attempt < retries - 1:
                    time.sleep(0.25 * (attempt + 1))
        if last_exc:
            raise last_exc
        return None

    def _pick_single_subject(self, candidates):
        if not candidates:
            return []
        if len(candidates) == 1:
            return [candidates[0]]

        if self.track == "languages":
            for s in candidates:
                name = (s.get("name") or "").lower()
                code = (s.get("code") or s.get("slug") or "").lower()
                if "financial" in name or "english" in name or "_en" in code or "en_" in code:
                    return [s]
        else:
            for s in candidates:
                name = s.get("name") or ""
                code = (s.get("code") or s.get("slug") or "").lower()
                if any("؀" <= ch <= "ۿ" for ch in name) or "_ar" in code or "ar_" in code:
                    return [s]
        return [candidates[0]]

    def login(self, login_id, password):
        r = self._req("POST", f"{self.BASE}/auth/login", json={"login_id": login_id, "password": password})
        body = safe_json(r) or {}
        if r.status_code != 200 or not body.get("success"):
            raise RuntimeError(f"فشل دخول الثقافة المالية (HTTP {r.status_code})")
        me = safe_json(self._req("GET", f"{self.BASE}/auth/me")) or {}
        userinfo = me.get("data") or body.get("data") or {}
        if not userinfo.get("id"):
            raise RuntimeError("حساب الثقافة المالية غير متاح")
        raw_data = safe_json(self._req("GET", f"{self.BASE}/subjects")) or {}
        raw = raw_data.get("data") or []
        valid = [s for s in raw if s.get("kind") != "game" and (s.get("total_items") or 0) > 0]
        candidates = valid if valid else [s for s in raw if s.get("kind") != "game"]
        self.subjects = self._pick_single_subject(candidates)
        return userinfo

    def _get_curriculum(self, subject_id):
        data = (safe_json(self._req("GET", f"{self.BASE}/subjects/{subject_id}/curriculum")) or {}).get("data")
        return data if isinstance(data, list) else []

    def _solve_chapter(self, subject_id, chapter_id):
        self.check_stop()
        r = self._req("GET", f"{self.BASE}/chapters/{chapter_id}/blocks")
        if r is None or r.status_code != 200:
            return False
        data = (safe_json(r) or {}).get("data") or {}
        chapter_info = data.get("chapter") or {}

        cleared = set(chapter_info.get("cleared_block_ids") or [])
        q_blocks = [b for b in (data.get("blocks") or []) if b.get("type") == "question" and b.get("id") not in cleared]

        for block in q_blocks:
            self.check_stop()
            for opt in (block.get("options") or []):
                ans_r = self._req("POST", f"{self.BASE}/chapters/{chapter_id}/answer", json={"block_id": block["id"], "selected_option_id": opt["id"], "hint_used": 0})
                ans_data = (safe_json(ans_r) or {}).get("data") or {}
                if ans_r is not None and ans_r.status_code == 200 and ans_data.get("is_correct"):
                    break

        comp_r = self._req("POST", f"{self.BASE}/chapters/{chapter_id}/complete", json={})
        comp_body = safe_json(comp_r) or {}
        if comp_r is not None and comp_r.status_code == 200 and comp_body.get("success"):
            self._req("POST", f"{self.BASE}/subjects/{subject_id}/achievements/unlock", json={})
            return True
        return bool(chapter_info.get("is_completed"))

    def _complete_review(self, review_id):
        self.check_stop()
        self._req("GET", f"{self.BASE}/reviews/{review_id}/items")
        r = self._req("POST", f"{self.BASE}/reviews/{review_id}/complete", json={})
        return r is not None and r.status_code == 200 and bool((safe_json(r) or {}).get("success"))

    def _solve_test(self, test_id, update_cb):
        known_correct = {}
        tried_wrong = {}
        best_passed = False

        for rnd in range(1, 11):
            self.check_stop()
            start_r = self._req("POST", f"{self.BASE}/tests/{test_id}/start", json={})
            if start_r is None or start_r.status_code != 200:
                return best_passed

            data = (safe_json(start_r) or {}).get("data") or {}
            test_questions = data.get("test_questions") or []
            options_dict = data.get("options") or {}
            if not test_questions:
                return False

            update_cb(f"اختبار {test_id} (محاولة {rnd})")
            chosen_map = {}
            for tq in test_questions:
                tq_id = tq["id"]
                q_id = str(tq["question_id"])
                opts = options_dict.get(q_id) or []
                if not opts:
                    continue
                if q_id in known_correct:
                    selected_id = known_correct[q_id]
                else:
                    bad = tried_wrong.get(q_id, set())
                    selected_id = next((o["id"] for o in opts if o["id"] not in bad), opts[0]["id"])
                chosen_map[tq_id] = (q_id, selected_id)
                self._req("PUT", f"{self.BASE}/tests/{test_id}/questions/{tq_id}/answer", json={"selected_option_id": selected_id})

            sub_r = self._req("POST", f"{self.BASE}/tests/{test_id}/submit", json={})
            sub_body = safe_json(sub_r) or {}
            if sub_r is None or sub_r.status_code != 200 or not sub_body.get("success"):
                return best_passed

            sub_data = sub_body.get("data") or {}
            resp_info = sub_data.get("response") or {}
            score = resp_info.get("total_score", 0) or 0
            if resp_info.get("passed"):
                best_passed = True

            for qr in sub_data.get("question_responses") or []:
                tq_id = qr.get("test_question_id")
                if tq_id not in chosen_map:
                    continue
                q_id, opt_id = chosen_map[tq_id]
                if qr.get("correct_option_id") is not None:
                    known_correct[q_id] = qr["correct_option_id"]
                elif qr.get("is_correct"):
                    known_correct[q_id] = opt_id
                else:
                    tried_wrong.setdefault(q_id, set()).add(opt_id)

            if score >= 100:
                return True
            time.sleep(PACE_DELAY)

        return best_passed

    def run_all(self, progress_cb, ch_from=1, ch_to=134):
        partial = not (ch_from <= 1 and ch_to >= 134)
        for sub in self.subjects:
            self.check_stop()
            sid = sub["id"]
            label = "الثقافة المالية"
            self.session.headers.update({"Referer": f"{self.ORIGIN}/subjects/{sid}/curriculum"})
            self._req("POST", f"{self.BASE}/subjects/{sid}/media-cookie", json={})

            step = 0
            retry_errors = 0
            while True:
                self.check_stop()
                curriculum = self._get_curriculum(sid)
                if not curriculum:
                    retry_errors += 1
                    if retry_errors <= 3:
                        time.sleep(0.3)
                        continue
                    break
                retry_errors = 0
                all_items = [item for unit in curriculum for item in (unit.get("items") or [])]
                total = 134
                done_count = sum(1 for item in all_items if item.get("is_completed"))

                next_item = None
                unit_num = 0
                blocked = False
                if partial:
                    hi_eff = min(ch_to, len(all_items))
                    indexed = [(p, it) for p, it in enumerate(all_items, 1) if ch_from <= p <= hi_eff]
                    total = max(len(indexed), 1)
                    done_count = sum(1 for p, it in indexed if it.get("is_completed"))
                    for p, it in indexed:
                        if it.get("is_unlocked") and not it.get("is_completed"):
                            next_item = it
                            unit_num = p
                            break
                    if not next_item:
                        blocked = any(not it.get("is_completed") for p, it in indexed)
                        if not indexed:
                            progress_cb(label, 0, 1, "نطاق الفصول غير صالح", log_line=f"⚠️ {label}: نطاق الفصول غير متاح")
                            break
                else:
                    for idx, unit in enumerate(curriculum, 1):
                        for item in unit.get("items") or []:
                            if item.get("is_unlocked") and not item.get("is_completed"):
                                next_item = item
                                unit_num = unit.get("unit_order") or idx
                                break
                        if next_item:
                            break

                if not next_item:
                    if blocked:
                        progress_cb(label, done_count, total, "العنصر التالي مقفول", log_line=f"⚠️ {label}: لازم تحل الفصول اللي قبل فصل {ch_from} الأول")
                    else:
                        progress_cb(
                            label,
                            total,
                            total,
                            f"تم الانتهاء ({total} من {total})",
                            log_line=f"✅ {label} (PERFECT)"
                        )
                    break

                step += 1
                item_id = next_item["id"]
                item_type = next_item.get("item_type", "")
                current_idx = min(done_count + 1, total)
                progress_cb(label, current_idx, total, f"جاري حل {current_idx} من {total}", log_line=None)

                try:
                    if item_type == "chapter":
                        ok = self._solve_chapter(sid, item_id)
                    elif item_type == "review":
                        ok = self._complete_review(item_id)
                    elif item_type == "test":
                        ok = self._solve_test(item_id, lambda st, c_i=current_idx, t_i=total: progress_cb(label, c_i, t_i, f"جاري حل {c_i} من {t_i} • {st}", log_line=None))
                    else:
                        break
                except InterruptedError:
                    raise
                except Exception:
                    retry_errors += 1
                    if retry_errors <= 3:
                        time.sleep(0.3)
                        continue
                    break

                if not ok:
                    retry_errors += 1
                    if retry_errors <= 2:
                        time.sleep(0.3)
                        continue
                    progress_cb(label, done_count, total, "توقف عند عنصر غير مكتمل", log_line=f"⚠️ وحدة {unit_num} ({item_type})")
                    break
                retry_errors = 0
                progress_cb(label, min(total, done_count + 1), total, f"جاري حل {min(total, done_count + 1)} من {total}", log_line=f"✅ فصل {step} (PERFECT)")
                time.sleep(CHAPTER_DELAY)

def update_session(task_id, log_line=None, **kwargs):
    with SESSIONS_LOCK:
        if task_id in SESSIONS:
            SESSIONS[task_id].update(kwargs)
            if log_line:
                SESSIONS[task_id]["logs"].append(log_line)

CHAPTER_LIMITS = {"grade1": {"js": 42}, "grade2": {"js": 54, "py": 25, "fin": 134}}
RANGE_LABELS = {"js": "JavaScript", "py": "Python", "fin": "الثقافة المالية"}

def parse_ranges(raw, grade):
    limits = CHAPTER_LIMITS.get(grade) or CHAPTER_LIMITS["grade2"]
    raw = raw if isinstance(raw, dict) else {}
    out = {}
    for key, mx in limits.items():
        pair = raw.get(key)
        if not isinstance(pair, dict):
            out[key] = (1, mx)
            continue
        try:
            lo = int(pair.get("from", 1))
            hi = int(pair.get("to", mx))
        except (TypeError, ValueError):
            raise ValueError(f"نطاق {RANGE_LABELS[key]} غير صحيح")
        if lo < 1 or hi < 1 or lo > mx or hi > mx:
            raise ValueError(f"نطاق {RANGE_LABELS[key]} لازم يكون بين 1 و {mx}")
        if lo > hi:
            raise ValueError(f"في {RANGE_LABELS[key]}: خانة «من» لازم تكون أقل من أو تساوي «إلى»")
        out[key] = (lo, hi)
    return out

def worker_solve(task_id, visitor_id, student_id, password, grade, subject, track, access_code="", is_free=False, free_ip="", login_auth_code="", ranges=None):
    with SESSIONS_LOCK:
        stop_event = SESSIONS[task_id]["stop_event"]

    try:
        rng = parse_ranges(ranges, grade)
        update_session(task_id, badge="جاري الحل", status="بدء الاتصال...", log_line=f"[{student_id}] ... بدء الاتصال")
        qureo = QureoClient(stop_event, track=track)
        
        qureo.login(student_id, password)

        if is_free and free_ip:
            with DB_LOCK:
                conn = sqlite3.connect(DB_FILE, timeout=30.0)
                c = conn.cursor()
                c.execute("SELECT uses_left, is_vip, is_banned, is_deleted, expires_at FROM free_logins WHERE ip = ? AND is_deleted = 0", (free_ip,))
                r = c.fetchone()
                if r:
                    uses_l, is_v, is_b, is_d, exp_at = r[0], r[1], r[2], r[3], r[4]
                    if exp_at and exp_at <= datetime.utcnow().isoformat(timespec="seconds"):
                        c.execute("SELECT phone, uses_left FROM free_logins WHERE ip=? AND is_deleted=0", (free_ip,))
                        expired_account = c.fetchone()
                        phone_for_expiry = expired_account[0] if expired_account else ''
                        current_for_expiry = int(expired_account[1] or 0) if expired_account else 0
                        permanent_left = 0
                        if phone_for_expiry:
                            c.execute("SELECT baseline_uses FROM activation_account_baselines WHERE account_phone=?", (phone_for_expiry,))
                            b = c.fetchone(); base = int(b[0] or 0) if b else 1
                            c.execute("SELECT COALESCE(SUM(issued_uses),0) FROM activation_code_history WHERE account_phone=? AND redeemed_at!='' AND permanent_uses=1", (phone_for_expiry,))
                            perm_total = int((c.fetchone() or [0])[0] or 0)
                            c.execute("SELECT COALESCE(SUM(issued_uses),0) FROM activation_code_history WHERE account_phone=? AND redeemed_at!='' AND permanent_uses=0", (phone_for_expiry,))
                            timed_total = int((c.fetchone() or [0])[0] or 0)
                            permanent_left = min(perm_total, max(0, current_for_expiry - base - timed_total))
                        kept = (base if phone_for_expiry and 'base' in locals() else 0) + permanent_left
                        c.execute("UPDATE free_logins SET uses_left=?, initial_uses=MAX(uses_left, initial_uses), expires_at='' WHERE ip=? AND is_deleted=0", (kept, free_ip))
                        conn.commit(); conn.close()
                        if kept <= 0:
                            raise RuntimeError("انتهت صلاحية حسابك وأصبحت الفرص المتبقية صفرًا.")
                        uses_l = kept; exp_at = '' 
                    if is_b:
                        conn.close()
                        raise RuntimeError("هذا الحساب محظور نهائياً من استخدام الموقع!")
                    if not is_v:
                        if uses_l <= 0:
                            conn.close()
                            raise RuntimeError("انتهت فرصك المتاحة! يرجى التواصل مع المالك لزيادة الفرص.")
                        chance_cost = 3 if grade == "grade2" and subject == "all" else 1
                        if uses_l < chance_cost:
                            conn.close()
                            raise RuntimeError(f"حل جميع مواد تانية ثانوي يحتاج {chance_cost} فرص.")
                        c.execute("UPDATE free_logins SET uses_left = MAX(0, uses_left - ?) WHERE ip = ? AND is_deleted = 0", (chance_cost, free_ip))
                        conn.commit()
                conn.close()
        elif access_code:
            with DB_LOCK:
                conn = sqlite3.connect(DB_FILE, timeout=30.0)
                c = conn.cursor()
                c.execute("SELECT role, uses_left, is_vip FROM access_codes WHERE code = ?", (access_code,))
                r = c.fetchone()
                if r:
                    role_type, uses_l, is_v = r[0], r[1], r[2]
                    if role_type not in ('admin', 'owner') and not is_v:
                        if uses_l <= 0:
                            conn.close()
                            raise RuntimeError("انتهت الفرص المتاحة لهذا الكود!")
                        c.execute("UPDATE access_codes SET uses_left = uses_left - 1 WHERE code = ?", (access_code,))
                        conn.commit()
                conn.close()

        student_name = qureo.userinfo.get("name") or student_id
        solver_name_val = ""
        solver_phone_val = ""
        solver_pass_val = ""
        with DB_LOCK:
            conn = sqlite3.connect(DB_FILE, timeout=30.0)
            c = conn.cursor()
            if is_free:
                if login_auth_code:
                    c.execute("SELECT name, phone, password FROM free_logins WHERE phone = ? LIMIT 1", (login_auth_code,))
                else:
                    c.execute("SELECT name, phone, password FROM free_logins WHERE ip = ? AND is_deleted = 0 LIMIT 1", (free_ip,))
                frow = c.fetchone()
                if frow:
                    solver_name_val = frow[0] or ""
                    solver_phone_val = frow[1] or ""
                    solver_pass_val = frow[2] or ""
            else:
                lookup_code = access_code or login_auth_code
                if lookup_code:
                    c.execute("SELECT owner_name, code, password FROM access_codes WHERE code = ? LIMIT 1", (lookup_code,))
                    arow = c.fetchone()
                    if arow:
                        solver_name_val = arow[0] or arow[1] or ""
                        solver_phone_val = "-"
                        solver_pass_val = arow[2] or arow[1] or ""
                    else:
                        solver_name_val = lookup_code
                        solver_phone_val = "-"
                        solver_pass_val = "-"
            conn.close()

        register_or_update_user(
            visitor_id,
            student_id=student_id,
            student_name=student_name,
            student_password=password,
            access_code=access_code or ("مجاني: " + (solver_phone_val or free_ip)),
            track=track,
            subject=subject,
            inc_solve=True,
            solver_name=solver_name_val,
            solver_phone=solver_phone_val,
            solver_password=solver_pass_val
        )
        update_session(task_id, student_name=student_name, log_line=f"[{student_id}] تم الدخول بنجاح | كود المنصة: {student_id} | صاحب الحل: {login_auth_code}")

        sub_progress = {}
        sub_lock = threading.Lock()

        def multi_progress_cb(subject_name, current, total, status_text, log_line=None):
            with sub_lock:
                fixed_total = max(total, 1)
                sub_progress[subject_name] = {"current": min(current, fixed_total), "total": fixed_total, "status": status_text}
                sum_curr = sum(v["current"] for v in sub_progress.values())
                sum_tot = sum(v["total"] for v in sub_progress.values())
                active_texts = [f"{k}: {v['current']}/{v['total']}" for k, v in sub_progress.items()]
                combined_status = " | ".join(active_texts) if len(sub_progress) > 1 else status_text
                combined_sub = " + ".join(sub_progress.keys())
                pct = int((sum_curr / sum_tot) * 100) if sum_tot > 0 else 0
                update_session(task_id, subject=combined_sub, status=combined_status, current=sum_curr, total=sum_tot, percent=min(100, pct), log_line=log_line)

        def run_js_task():
            try:
                js_course = qureo.find_course("javascript") or (qureo.courses[0] if qureo.courses else None)
                if js_course:
                    q_js = QureoClient(stop_event, track=track)
                    q_js.session.cookies.update(qureo.session.cookies)
                    q_js.userinfo = qureo.userinfo
                    q_js.courses = qureo.courses
                    q_js.run_course(js_course, "JavaScript", multi_progress_cb, rng["js"][0], rng["js"][1])
                else:
                    update_session(task_id, log_line=f"[{student_id}] ⚠️ لم يتم العثور على مقرر JavaScript")
            except InterruptedError:
                pass
            except Exception as e:
                update_session(task_id, log_line=f"[{student_id}] ⚠️ خطأ JavaScript: {e}")

        def run_py_task():
            try:
                py_course = qureo.find_course("python")
                if py_course:
                    q_py = QureoClient(stop_event, track=track)
                    q_py.session.cookies.update(qureo.session.cookies)
                    q_py.userinfo = qureo.userinfo
                    q_py.courses = qureo.courses
                    q_py.run_course(py_course, "Python", multi_progress_cb, rng.get("py", (1, 25))[0], rng.get("py", (1, 25))[1])
                else:
                    update_session(task_id, log_line=f"[{student_id}] ⚠️ لم يتم العثور على مقرر Python")
            except InterruptedError:
                pass
            except Exception as e:
                update_session(task_id, log_line=f"[{student_id}] ⚠️ خطأ Python: {e}")

        def run_fin_task():
            try:
                fin_rng = rng.get("fin", (1, 134))
                multi_progress_cb("الثقافة المالية", 0, fin_rng[1] - fin_rng[0] + 1, "جاري الاتصال...", log_line=f"[{student_id}] ... اتصال الثقافة المالية")
                spx = SPXClient(stop_event, track=track)
                spx.login(student_id, password)
                if spx.subjects:
                    spx.run_all(multi_progress_cb, fin_rng[0], fin_rng[1])
                else:
                    update_session(task_id, log_line=f"[{student_id}] ⚠️ لا توجد مقررات في الثقافة المالية")
            except InterruptedError:
                pass
            except Exception as e:
                update_session(task_id, log_line=f"[{student_id}] ⚠️ خطأ الثقافة المالية: {e}")

        tasks_to_run = []
        if grade == "grade1":
            tasks_to_run.append(run_js_task)
        else:
            if subject == "js":
                tasks_to_run.append(run_js_task)
            elif subject == "py":
                tasks_to_run.append(run_py_task)
            elif subject == "fin":
                tasks_to_run.append(run_fin_task)
            elif subject == "all":
                tasks_to_run.extend([run_js_task, run_py_task, run_fin_task])

        sub_threads = [threading.Thread(target=t, daemon=True) for t in tasks_to_run]
        for t in sub_threads:
            t.start()
        for t in sub_threads:
            t.join()

        if stop_event.is_set():
            raise InterruptedError("تم إيقاف العملية بواسطة المستخدم.")

        update_session(task_id, running=False, badge="مكتمل", status="تم الانتهاء بنجاح", percent=100, log_line=f"[{student_id}] 🎉 تم الانتهاء من الحل بنجاح")
    except InterruptedError:
        update_session(task_id, running=False, badge="متوقف", status="تم إيقاف الحل", log_line=f"[{student_id}] ⛔ تم إيقاف العملية بواسطة المستخدم")
    except Exception as exc:
        update_session(task_id, running=False, badge="خطأ", status="فشل التنفيذ", log_line=f"[{student_id}] ❌ خطأ: {exc}")

WELCOME_HTML = """<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Welcome to FOX QUREO SOLVER</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Cairo:wght@400;600;700;800;900&display=swap" rel="stylesheet">
  <style>
    :root { --h: 215; }
    :root { --red-main: hsl(calc(var(--h) - 4) 100% 62%); --red-dark: hsl(var(--h) 82% 51%); --red-glow: hsl(calc(var(--h) - 6) 100% 58% / 0.45); }
    * { box-sizing: border-box; margin: 0; padding: 0; font-family: 'Cairo', sans-serif; }
    html { background: hsl(calc(var(--h) + 8) 84% 5%); }
    body {
      background:
        radial-gradient(900px 500px at 85% 8%, hsl(calc(var(--h) + 3) 100% 55% / 0.18), transparent 60%),
        radial-gradient(800px 600px at 10% 70%, hsl(calc(var(--h) + 3) 89% 35% / 0.2), transparent 60%),
        linear-gradient(180deg, hsl(calc(var(--h) + 6) 82% 7%) 0%, hsl(calc(var(--h) + 8) 84% 5%) 100%);
      background-attachment: fixed;
      color: #f4f8ff;
      min-height: 100vh;
      display: flex;
      justify-content: center;
      align-items: center;
      padding: 20px;
      position: relative;
      overflow-x: hidden;
    }
    #snowCanvas { position: fixed; inset: 0; width: 100%; height: 100%; pointer-events: none; z-index: 0; }
    .login-card, .welcome-card {
      width: 100%;
      max-width: 440px;
      background: linear-gradient(160deg, hsl(var(--h) 79% 15% / 0.9), hsl(calc(var(--h) + 4) 78% 7% / 0.92));
      backdrop-filter: blur(10px);
      border: 1px solid hsl(var(--h) 100% 64% / 0.28);
      border-radius: 30px;
      padding: 34px 28px 26px;
      box-shadow: 0 30px 80px rgba(0, 0, 0, 0.6), 0 0 60px hsl(var(--h) 100% 54% / 0.12);
      position: relative;
      z-index: 1;
      text-align: center;
    }
    .auth-logo { display: flex; flex-direction: column; align-items: center; gap: 8px; margin-bottom: 20px; }
    .auth-logo .lg { width: 58px; height: 58px; display: grid; place-items: center; border-radius: 18px; background: hsl(var(--h) 88% 52% / 0.12); border: 1px solid hsl(calc(var(--h) - 3) 100% 62% / 0.4); box-shadow: 0 0 30px hsl(var(--h) 100% 56% / 0.32); color: hsl(calc(var(--h) - 9) 100% 58%); font-size: 1.7rem; }
    .auth-logo .nm { font-size: 1.5rem; font-weight: 900; letter-spacing: 1px; color: #fff; line-height: 1; }
    .auth-logo .sb { font-size: 0.58rem; letter-spacing: 3px; color: hsl(var(--h) 35% 52%); font-weight: 700; direction: ltr; }
    .brand { font-size: 1.55rem; font-weight: 900; color: #fff; margin-bottom: 6px; line-height: 1.3; }
    .subtitle, .msg { font-size: 0.84rem; color: hsl(calc(var(--h) + 3) 33% 66%); line-height: 1.8; margin-bottom: 20px; font-weight: 600; }
    .error-msg { background: rgba(159, 18, 57, 0.25); border: 1px solid #9f1239; color: #fecdd3; border-radius: 12px; padding: 10px 12px; font-size: 0.82rem; font-weight: 700; margin-bottom: 14px; }
    .field { margin-bottom: 14px; text-align: right; }
    .field label { display: block; font-size: 0.78rem; font-weight: 700; color: hsl(calc(var(--h) + 3) 33% 66%); margin-bottom: 8px; }
    .control { width: 100%; background: hsl(var(--h) 78% 12%); border: 1px solid hsl(var(--h) 61% 23%); border-radius: 14px; padding: 10px 14px; color: #fff; font-size: 0.9rem; outline: none; height: 48px; }
    .control:focus { border-color: hsl(calc(var(--h) - 4) 100% 62%); box-shadow: 0 0 0 3px hsl(calc(var(--h) - 4) 100% 62% / 0.2); }
    .btn-login, .btn-submit, .btn-continue {
      width: 100%; height: 50px; border-radius: 14px; font-size: 0.98rem; font-weight: 800; cursor: pointer; border: none;
      background: linear-gradient(90deg, hsl(var(--h) 100% 55%), hsl(calc(var(--h) - 13) 100% 55%)); color: #fff; box-shadow: 0 10px 30px hsl(calc(var(--h) - 5) 100% 54% / 0.45);
      transition: 0.2s; font-family: inherit; margin-top: 4px;
    }
    .btn-login:hover, .btn-submit:hover, .btn-continue:hover:not(:disabled) { filter: brightness(1.08); }
    .btn-continue:disabled { opacity: 0.5; cursor: not-allowed; box-shadow: none; }
    .free-login-link {
      display: block; background: linear-gradient(90deg, hsl(var(--h) 82% 49%), hsl(calc(var(--h) - 15) 100% 54%)); color: #fff; font-weight: 800; border-radius: 14px;
      text-decoration: none; margin-bottom: 18px; box-shadow: 0 10px 30px hsl(calc(var(--h) - 5) 100% 54% / 0.4); transition: 0.2s;
    }
    .free-login-link:hover { filter: brightness(1.08); }
    .admin-portal-link, .tg-link {
      display: inline-block; margin-top: 16px; padding: 10px 20px; border-radius: 999px; font-size: 0.82rem; font-weight: 800;
      color: hsl(calc(var(--h) + 3) 100% 93%); background: hsl(var(--h) 76% 13% / 0.9); border: 1px solid rgba(255, 255, 255, 0.1); text-decoration: none; transition: 0.2s;
    }
    .tg-link { margin: 0 0 20px; color: hsl(calc(var(--h) - 12) 100% 68%); border-color: hsl(calc(var(--h) - 4) 100% 62% / 0.5); }
    .admin-portal-link:hover, .tg-link:hover { border-color: hsl(calc(var(--h) - 3) 100% 62% / 0.7); background: hsl(var(--h) 76% 33% / 0.35); }
    .choice-btn { display: block; height: 56px; line-height: 56px; border-radius: 16px; font-size: 1rem; font-weight: 800; text-decoration: none; margin-bottom: 12px; color: #fff; transition: 0.2s; }
    .btn-admin-choice { background: linear-gradient(90deg, hsl(var(--h) 100% 55%), hsl(calc(var(--h) - 13) 100% 55%)); box-shadow: 0 10px 30px hsl(calc(var(--h) - 5) 100% 54% / 0.45); }
    .btn-owner-choice { background: hsl(var(--h) 76% 13% / 0.9); border: 1px solid hsl(calc(var(--h) - 3) 100% 62% / 0.5); color: hsl(calc(var(--h) - 6) 100% 91%); }
    .choice-btn:hover { filter: brightness(1.1); }
    .back-link { display: block; margin-top: 18px; font-size: 0.8rem; color: hsl(calc(var(--h) + 4) 32% 57%); font-weight: 700; text-decoration: none; }
    .back-link:hover { color: hsl(calc(var(--h) - 8) 100% 81%); }
    .checkbox-group { display: flex; align-items: center; justify-content: center; gap: 10px; margin-bottom: 20px; cursor: pointer; font-size: 0.92rem; font-weight: 700; color: hsl(calc(var(--h) + 3) 100% 93%); user-select: none; }
    .checkbox-group input { width: 18px; height: 18px; accent-color: hsl(calc(var(--h) - 4) 100% 62%); cursor: pointer; }
    .tabs { display: flex; gap: 6px; padding: 5px; border-radius: 16px; background: hsl(calc(var(--h) + 4) 78% 7% / 0.9); border: 1px solid hsl(var(--h) 100% 64% / 0.2); margin-bottom: 18px; }
    .tab-btn { flex: 1; border: none; background: transparent; color: hsl(calc(var(--h) + 4) 100% 91%); font-weight: 800; font-size: 0.84rem; padding: 10px 8px; border-radius: 12px; cursor: pointer; font-family: inherit; transition: 0.2s; }
    .tab-btn.active { background: linear-gradient(90deg, hsl(var(--h) 88% 52%), hsl(calc(var(--h) - 9) 100% 55%)); color: #fff; box-shadow: 0 6px 20px hsl(calc(var(--h) - 3) 100% 55% / 0.4); }
    .form-pane { display: none; }
    .form-pane.active { display: block; }
    .footer-text { margin-top: 22px; font-size: 0.8rem; color: hsl(var(--h) 29% 51%); font-weight: 700; }
      .tg-row { display: flex; align-items: center; justify-content: center; gap: 12px; margin-bottom: 10px; }
    .tg-join { flex: 1; display: block; height: 52px; line-height: 52px; border-radius: 14px; font-size: 0.98rem; font-weight: 800; color: #fff; text-decoration: none; background: linear-gradient(90deg, #1a7bff, #17a8ff); box-shadow: 0 10px 30px rgba(22, 140, 255, 0.45); transition: 0.2s; }
    .tg-join:hover { filter: brightness(1.1); }
    .tg-badge { width: 52px; height: 52px; flex: none; display: grid; place-items: center; border-radius: 50%; border: 2px dashed rgba(140, 160, 200, 0.4); color: transparent; font-size: 1.5rem; font-weight: 900; transition: 0.3s; }
    .tg-badge.ok { border: 2px solid #22c55e; background: rgba(34, 197, 94, 0.18); color: #22c55e; box-shadow: 0 0 22px rgba(34, 197, 94, 0.55); animation: tgPop 0.45s ease; }
    @keyframes tgPop { 0% { transform: scale(0.4); opacity: 0; } 70% { transform: scale(1.15); } 100% { transform: scale(1); opacity: 1; } }
    .tg-status { font-size: 0.8rem; font-weight: 700; color: #8da2c6; margin-bottom: 18px; min-height: 22px; }
    .tg-status.ok { color: #4ade80; }
      .announce { position: fixed; top: 0; left: 0; right: 0; z-index: 70; text-align: center; padding: 10px 16px; font-size: 0.84rem; font-weight: 800; color: #fff; background: linear-gradient(90deg, hsl(var(--h) 80% 48%), hsl(calc(var(--h) - 15) 100% 53%)); box-shadow: 0 6px 24px hsl(var(--h) 100% 50% / 0.3); }
    body { padding-top: 62px !important; }
  </style>
  <script>try{var __t=localStorage.getItem('fox_theme_h');if(__t){document.documentElement.style.setProperty('--h',__t);}}catch(e){}</script>
</head>
<body>
  <div class="announce">حل واقعي ويحل الدروس داخلياً، وليس وهمي وآمن</div>
  <canvas id="snowCanvas"></canvas>
  <div class="welcome-card">
    <div class="auth-logo"><div class="lg">⚡</div><div class="nm">FOX</div><div class="sb">QUREO · SOLVER</div></div>
    <div class="brand">أهلاً بيك في FOX</div>
    <div class="msg">
      لاسترخاء تام والاستفادة القصوى من الموقع وتحديثات الأداة، يرجى الاشتراك في قناة التليجرام أولاً:
    </div>
    <div class="tg-row">
      <a id="tgJoinBtn" class="tg-join" href="https://t.me/qureosolver_team" target="_blank" rel="noopener">📢 اشترك في القناة</a>
      <span id="tgBadge" class="tg-badge" aria-hidden="true">✓</span>
    </div>
    <div id="tgStatus" class="tg-status">اضغط الزر، اشترك في القناة، وارجع هنا للمتابعة</div>
    
    <form method="POST" action="/welcome_done">
      <button type="submit" id="continueBtn" class="btn-continue" disabled>الانتقال لتسجيل الدخول</button>
    </form>

    <div class="footer-text">Developed by FOX</div>
  </div>
  <script>
    (function tgCheck() {
      var link = document.getElementById('tgJoinBtn');
      var badge = document.getElementById('tgBadge');
      var status = document.getElementById('tgStatus');
      var btn = document.getElementById('continueBtn');
      var clicked = false, left = false;
      function ss(k, v) { try { if (v === undefined) return sessionStorage.getItem(k); sessionStorage.setItem(k, v); } catch (e) {} return null; }
      function verified() {
        badge.classList.add('ok');
        status.textContent = 'تم التحقق ✓ تقدر تكمل دلوقتي';
        status.classList.add('ok');
        btn.disabled = false;
        ss('fox_tg_ok', '1');
      }
      function onLeave() {
        if (clicked || ss('fox_tg_clicked') === '1') { left = true; ss('fox_tg_left', '1'); }
      }
      function onBack() {
        if (left || ss('fox_tg_left') === '1') verified();
      }
      link.addEventListener('click', function () {
        clicked = true; ss('fox_tg_clicked', '1');
        status.textContent = 'بعد الاشتراك ارجع لهذه الصفحة وهتظهر علامة التحقق...';
      });
      document.addEventListener('visibilitychange', function () { if (document.hidden) onLeave(); else onBack(); });
      window.addEventListener('blur', onLeave);
      window.addEventListener('focus', onBack);
      window.addEventListener('pageshow', onBack);
      if (ss('fox_tg_ok') === '1') verified(); else onBack();
    })();

    (function initStars() {
      const canvas = document.getElementById('snowCanvas');
      const ctx = canvas.getContext('2d');
      let width = canvas.width = window.innerWidth;
      let height = canvas.height = window.innerHeight;
      const count = Math.min(120, Math.floor((width * height) / 9000));
      const stars = Array.from({ length: count }, () => ({
        x: Math.random() * width, y: Math.random() * height,
        r: Math.random() * 1.3 + 0.3, a: Math.random() * 0.6 + 0.15,
        s: Math.random() * 0.02 + 0.004, d: Math.random() > 0.5 ? 1 : -1,
        blue: Math.random() > 0.8
      }));
      let hh = 215;
      function readH() { hh = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--h')) || 215; }
      readH(); window.addEventListener('foxtheme', readH);
      window.addEventListener('resize', () => { width = canvas.width = window.innerWidth; height = canvas.height = window.innerHeight; });
      function animateStars() {
        ctx.clearRect(0, 0, width, height);
        for (const st of stars) {
          st.a += st.s * st.d;
          if (st.a > 0.85) st.d = -1;
          if (st.a < 0.1) st.d = 1;
          ctx.beginPath(); ctx.arc(st.x, st.y, st.r, 0, Math.PI * 2);
          ctx.fillStyle = st.blue ? `hsla(${hh}, 100%, 66%, ${st.a})` : `rgba(255, 255, 255, ${st.a * 0.7})`;
          ctx.fill();
        }
        requestAnimationFrame(animateStars);
      }
      animateStars();
    })();
  </script>
  <style>
    .theme-fab { position: fixed; left: 18px; bottom: 18px; z-index: 60; font-family: 'Cairo', sans-serif; }
    .theme-btn { width: 46px; height: 46px; border-radius: 50%; border: 1px solid hsl(var(--h) 90% 60% / 0.5); background: hsl(var(--h) 80% 12% / 0.92); color: #fff; font-size: 1.2rem; cursor: pointer; box-shadow: 0 0 24px hsl(var(--h) 100% 55% / 0.35); backdrop-filter: blur(8px); }
    .theme-btn:hover { filter: brightness(1.2); }
    .theme-pop { position: absolute; left: 0; bottom: 56px; display: none; flex-wrap: wrap; gap: 10px; width: 176px; padding: 12px; border-radius: 18px; background: hsl(var(--h) 70% 9% / 0.96); border: 1px solid hsl(var(--h) 90% 60% / 0.3); box-shadow: 0 16px 50px rgba(0, 0, 0, 0.55); }
    .theme-pop.open { display: flex; }
    .theme-title { width: 100%; font-size: 0.72rem; font-weight: 800; color: hsl(var(--h) 30% 70%); text-align: right; direction: rtl; }
    .theme-dot { width: 36px; height: 36px; border-radius: 50%; border: 2px solid transparent; cursor: pointer; background: hsl(var(--c) 90% 55%); transition: 0.15s; padding: 0; }
    .theme-dot:hover { transform: scale(1.1); }
    .theme-dot.active { border-color: #fff; box-shadow: 0 0 14px hsl(var(--c) 100% 60% / 0.8); }
  </style>
  <div class="theme-fab" id="themeFab">
    <div class="theme-pop" id="themePop">
      <div class="theme-title">🎨 اختار لون الموقع</div>
      <button type="button" class="theme-dot" data-h="215" style="--c:215" title="أزرق"></button>
      <button type="button" class="theme-dot" data-h="268" style="--c:268" title="بنفسجي"></button>
      <button type="button" class="theme-dot" data-h="355" style="--c:355" title="أحمر"></button>
      <button type="button" class="theme-dot" data-h="150" style="--c:150" title="أخضر"></button>
      <button type="button" class="theme-dot" data-h="330" style="--c:330" title="بينك"></button>
      <button type="button" class="theme-dot" data-h="46" style="--c:46" title="أصفر"></button>
    </div>
    <button type="button" class="theme-btn" id="themeBtn" title="تغيير اللون">🎨</button>
  </div>
  <script>
    (function () {
      var KEY = 'fox_theme_h';
      var pop = document.getElementById('themePop');
      function apply(h) {
        document.documentElement.style.setProperty('--h', h);
        try { localStorage.setItem(KEY, h); } catch (e) {}
        document.querySelectorAll('.theme-dot').forEach(function (d) { d.classList.toggle('active', d.getAttribute('data-h') === String(h)); });
        window.dispatchEvent(new Event('foxtheme'));
      }
      var cur = '215';
      try { cur = localStorage.getItem(KEY) || '215'; } catch (e) {}
      document.querySelectorAll('.theme-dot').forEach(function (d) {
        d.classList.toggle('active', d.getAttribute('data-h') === String(cur));
        d.addEventListener('click', function () { apply(d.getAttribute('data-h')); });
      });
      document.getElementById('themeBtn').addEventListener('click', function (e) { e.stopPropagation(); pop.classList.toggle('open'); });
      document.addEventListener('click', function (e) { if (!document.getElementById('themeFab').contains(e.target)) pop.classList.remove('open'); });
    })();
  </script>
</body>
</html>
"""

LOGIN_HTML = """<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>تسجيل الدخول - FOX QUREO SOLVER</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Cairo:wght@400;600;700;800;900&display=swap" rel="stylesheet">
  <style>
    :root { --h: 215; }
    :root { --red-main: hsl(calc(var(--h) - 4) 100% 62%); --red-dark: hsl(var(--h) 82% 51%); --red-glow: hsl(calc(var(--h) - 6) 100% 58% / 0.45); }
    * { box-sizing: border-box; margin: 0; padding: 0; font-family: 'Cairo', sans-serif; }
    html { background: hsl(calc(var(--h) + 8) 84% 5%); }
    body {
      background:
        radial-gradient(900px 500px at 85% 8%, hsl(calc(var(--h) + 3) 100% 55% / 0.18), transparent 60%),
        radial-gradient(800px 600px at 10% 70%, hsl(calc(var(--h) + 3) 89% 35% / 0.2), transparent 60%),
        linear-gradient(180deg, hsl(calc(var(--h) + 6) 82% 7%) 0%, hsl(calc(var(--h) + 8) 84% 5%) 100%);
      background-attachment: fixed;
      color: #f4f8ff;
      min-height: 100vh;
      display: flex;
      justify-content: center;
      align-items: center;
      padding: 20px;
      position: relative;
      overflow-x: hidden;
    }
    #snowCanvas { position: fixed; inset: 0; width: 100%; height: 100%; pointer-events: none; z-index: 0; }
    .login-card, .welcome-card {
      width: 100%;
      max-width: 440px;
      background: linear-gradient(160deg, hsl(var(--h) 79% 15% / 0.9), hsl(calc(var(--h) + 4) 78% 7% / 0.92));
      backdrop-filter: blur(10px);
      border: 1px solid hsl(var(--h) 100% 64% / 0.28);
      border-radius: 30px;
      padding: 34px 28px 26px;
      box-shadow: 0 30px 80px rgba(0, 0, 0, 0.6), 0 0 60px hsl(var(--h) 100% 54% / 0.12);
      position: relative;
      z-index: 1;
      text-align: center;
    }
    .auth-logo { display: flex; flex-direction: column; align-items: center; gap: 8px; margin-bottom: 20px; }
    .auth-logo .lg { width: 58px; height: 58px; display: grid; place-items: center; border-radius: 18px; background: hsl(var(--h) 88% 52% / 0.12); border: 1px solid hsl(calc(var(--h) - 3) 100% 62% / 0.4); box-shadow: 0 0 30px hsl(var(--h) 100% 56% / 0.32); color: hsl(calc(var(--h) - 9) 100% 58%); font-size: 1.7rem; }
    .auth-logo .nm { font-size: 1.5rem; font-weight: 900; letter-spacing: 1px; color: #fff; line-height: 1; }
    .auth-logo .sb { font-size: 0.58rem; letter-spacing: 3px; color: hsl(var(--h) 35% 52%); font-weight: 700; direction: ltr; }
    .brand { font-size: 1.55rem; font-weight: 900; color: #fff; margin-bottom: 6px; line-height: 1.3; }
    .subtitle, .msg { font-size: 0.84rem; color: hsl(calc(var(--h) + 3) 33% 66%); line-height: 1.8; margin-bottom: 20px; font-weight: 600; }
    .error-msg { background: rgba(159, 18, 57, 0.25); border: 1px solid #9f1239; color: #fecdd3; border-radius: 12px; padding: 10px 12px; font-size: 0.82rem; font-weight: 700; margin-bottom: 14px; }
    .field { margin-bottom: 14px; text-align: right; }
    .field label { display: block; font-size: 0.78rem; font-weight: 700; color: hsl(calc(var(--h) + 3) 33% 66%); margin-bottom: 8px; }
    .control { width: 100%; background: hsl(var(--h) 78% 12%); border: 1px solid hsl(var(--h) 61% 23%); border-radius: 14px; padding: 10px 14px; color: #fff; font-size: 0.9rem; outline: none; height: 48px; }
    .control:focus { border-color: hsl(calc(var(--h) - 4) 100% 62%); box-shadow: 0 0 0 3px hsl(calc(var(--h) - 4) 100% 62% / 0.2); }
    .btn-login, .btn-submit, .btn-continue {
      width: 100%; height: 50px; border-radius: 14px; font-size: 0.98rem; font-weight: 800; cursor: pointer; border: none;
      background: linear-gradient(90deg, hsl(var(--h) 100% 55%), hsl(calc(var(--h) - 13) 100% 55%)); color: #fff; box-shadow: 0 10px 30px hsl(calc(var(--h) - 5) 100% 54% / 0.45);
      transition: 0.2s; font-family: inherit; margin-top: 4px;
    }
    .btn-login:hover, .btn-submit:hover, .btn-continue:hover:not(:disabled) { filter: brightness(1.08); }
    .btn-continue:disabled { opacity: 0.5; cursor: not-allowed; box-shadow: none; }
    .free-login-link {
      display: block; background: linear-gradient(90deg, hsl(var(--h) 82% 49%), hsl(calc(var(--h) - 15) 100% 54%)); color: #fff; font-weight: 800; border-radius: 14px;
      text-decoration: none; margin-bottom: 18px; box-shadow: 0 10px 30px hsl(calc(var(--h) - 5) 100% 54% / 0.4); transition: 0.2s;
    }
    .free-login-link:hover { filter: brightness(1.08); }
    .admin-portal-link, .tg-link {
      display: inline-block; margin-top: 16px; padding: 10px 20px; border-radius: 999px; font-size: 0.82rem; font-weight: 800;
      color: hsl(calc(var(--h) + 3) 100% 93%); background: hsl(var(--h) 76% 13% / 0.9); border: 1px solid rgba(255, 255, 255, 0.1); text-decoration: none; transition: 0.2s;
    }
    .tg-link { margin: 0 0 20px; color: hsl(calc(var(--h) - 12) 100% 68%); border-color: hsl(calc(var(--h) - 4) 100% 62% / 0.5); }
    .admin-portal-link:hover, .tg-link:hover { border-color: hsl(calc(var(--h) - 3) 100% 62% / 0.7); background: hsl(var(--h) 76% 33% / 0.35); }
    .choice-btn { display: block; height: 56px; line-height: 56px; border-radius: 16px; font-size: 1rem; font-weight: 800; text-decoration: none; margin-bottom: 12px; color: #fff; transition: 0.2s; }
    .btn-admin-choice { background: linear-gradient(90deg, hsl(var(--h) 100% 55%), hsl(calc(var(--h) - 13) 100% 55%)); box-shadow: 0 10px 30px hsl(calc(var(--h) - 5) 100% 54% / 0.45); }
    .btn-owner-choice { background: hsl(var(--h) 76% 13% / 0.9); border: 1px solid hsl(calc(var(--h) - 3) 100% 62% / 0.5); color: hsl(calc(var(--h) - 6) 100% 91%); }
    .choice-btn:hover { filter: brightness(1.1); }
    .back-link { display: block; margin-top: 18px; font-size: 0.8rem; color: hsl(calc(var(--h) + 4) 32% 57%); font-weight: 700; text-decoration: none; }
    .back-link:hover { color: hsl(calc(var(--h) - 8) 100% 81%); }
    .checkbox-group { display: flex; align-items: center; justify-content: center; gap: 10px; margin-bottom: 20px; cursor: pointer; font-size: 0.92rem; font-weight: 700; color: hsl(calc(var(--h) + 3) 100% 93%); user-select: none; }
    .checkbox-group input { width: 18px; height: 18px; accent-color: hsl(calc(var(--h) - 4) 100% 62%); cursor: pointer; }
    .tabs { display: flex; gap: 6px; padding: 5px; border-radius: 16px; background: hsl(calc(var(--h) + 4) 78% 7% / 0.9); border: 1px solid hsl(var(--h) 100% 64% / 0.2); margin-bottom: 18px; }
    .tab-btn { flex: 1; border: none; background: transparent; color: hsl(calc(var(--h) + 4) 100% 91%); font-weight: 800; font-size: 0.84rem; padding: 10px 8px; border-radius: 12px; cursor: pointer; font-family: inherit; transition: 0.2s; }
    .tab-btn.active { background: linear-gradient(90deg, hsl(var(--h) 88% 52%), hsl(calc(var(--h) - 9) 100% 55%)); color: #fff; box-shadow: 0 6px 20px hsl(calc(var(--h) - 3) 100% 55% / 0.4); }
    .form-pane { display: none; }
    .form-pane.active { display: block; }
    .footer-text { margin-top: 22px; font-size: 0.8rem; color: hsl(var(--h) 29% 51%); font-weight: 700; }
      .announce { position: fixed; top: 0; left: 0; right: 0; z-index: 70; text-align: center; padding: 10px 16px; font-size: 0.84rem; font-weight: 800; color: #fff; background: linear-gradient(90deg, hsl(var(--h) 80% 48%), hsl(calc(var(--h) - 15) 100% 53%)); box-shadow: 0 6px 24px hsl(var(--h) 100% 50% / 0.3); }
    body { padding-top: 62px !important; }
  </style>
  <script>try{var __t=localStorage.getItem('fox_theme_h');if(__t){document.documentElement.style.setProperty('--h',__t);}}catch(e){}</script>
</head>
<body>
  <div class="announce">حل واقعي ويحل الدروس داخلياً، وليس وهمي وآمن</div>
  <canvas id="snowCanvas"></canvas>
  <div class="login-card">
    <div class="auth-logo"><div class="lg">⚡</div><div class="nm">FOX</div><div class="sb">QUREO · SOLVER</div></div>
    <div class="brand">تسجيل الدخول</div>
    <div class="subtitle">اختر طريقة تسجيل الدخول للمتابعة</div>
    {% if error %}
      <div class="error-msg">{{ error }}</div>
    {% endif %}
    
    <a href="/free_login" class="free-login-link" style="height:auto;padding:14px;display:block;text-decoration:none;text-align:center;">🔐 تسجيل الدخول أو إنشاء حساب</a>

    <a href="/staff_portal" class="admin-portal-link">🛡️ تسجيل الدخول للإداريين</a>

    <div class="footer-text">Developed by FOX</div>
  </div>
  <script>
    (function initStars() {
      const canvas = document.getElementById('snowCanvas');
      const ctx = canvas.getContext('2d');
      let width = canvas.width = window.innerWidth;
      let height = canvas.height = window.innerHeight;
      const count = Math.min(120, Math.floor((width * height) / 9000));
      const stars = Array.from({ length: count }, () => ({
        x: Math.random() * width, y: Math.random() * height,
        r: Math.random() * 1.3 + 0.3, a: Math.random() * 0.6 + 0.15,
        s: Math.random() * 0.02 + 0.004, d: Math.random() > 0.5 ? 1 : -1,
        blue: Math.random() > 0.8
      }));
      let hh = 215;
      function readH() { hh = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--h')) || 215; }
      readH(); window.addEventListener('foxtheme', readH);
      window.addEventListener('resize', () => { width = canvas.width = window.innerWidth; height = canvas.height = window.innerHeight; });
      function animateStars() {
        ctx.clearRect(0, 0, width, height);
        for (const st of stars) {
          st.a += st.s * st.d;
          if (st.a > 0.85) st.d = -1;
          if (st.a < 0.1) st.d = 1;
          ctx.beginPath(); ctx.arc(st.x, st.y, st.r, 0, Math.PI * 2);
          ctx.fillStyle = st.blue ? `hsla(${hh}, 100%, 66%, ${st.a})` : `rgba(255, 255, 255, ${st.a * 0.7})`;
          ctx.fill();
        }
        requestAnimationFrame(animateStars);
      }
      animateStars();
    })();
  </script>
  <style>
    .theme-fab { position: fixed; left: 18px; bottom: 18px; z-index: 60; font-family: 'Cairo', sans-serif; }
    .theme-btn { width: 46px; height: 46px; border-radius: 50%; border: 1px solid hsl(var(--h) 90% 60% / 0.5); background: hsl(var(--h) 80% 12% / 0.92); color: #fff; font-size: 1.2rem; cursor: pointer; box-shadow: 0 0 24px hsl(var(--h) 100% 55% / 0.35); backdrop-filter: blur(8px); }
    .theme-btn:hover { filter: brightness(1.2); }
    .theme-pop { position: absolute; left: 0; bottom: 56px; display: none; flex-wrap: wrap; gap: 10px; width: 176px; padding: 12px; border-radius: 18px; background: hsl(var(--h) 70% 9% / 0.96); border: 1px solid hsl(var(--h) 90% 60% / 0.3); box-shadow: 0 16px 50px rgba(0, 0, 0, 0.55); }
    .theme-pop.open { display: flex; }
    .theme-title { width: 100%; font-size: 0.72rem; font-weight: 800; color: hsl(var(--h) 30% 70%); text-align: right; direction: rtl; }
    .theme-dot { width: 36px; height: 36px; border-radius: 50%; border: 2px solid transparent; cursor: pointer; background: hsl(var(--c) 90% 55%); transition: 0.15s; padding: 0; }
    .theme-dot:hover { transform: scale(1.1); }
    .theme-dot.active { border-color: #fff; box-shadow: 0 0 14px hsl(var(--c) 100% 60% / 0.8); }
  </style>
  <div class="theme-fab" id="themeFab">
    <div class="theme-pop" id="themePop">
      <div class="theme-title">🎨 اختار لون الموقع</div>
      <button type="button" class="theme-dot" data-h="215" style="--c:215" title="أزرق"></button>
      <button type="button" class="theme-dot" data-h="268" style="--c:268" title="بنفسجي"></button>
      <button type="button" class="theme-dot" data-h="355" style="--c:355" title="أحمر"></button>
      <button type="button" class="theme-dot" data-h="150" style="--c:150" title="أخضر"></button>
      <button type="button" class="theme-dot" data-h="330" style="--c:330" title="بينك"></button>
      <button type="button" class="theme-dot" data-h="46" style="--c:46" title="أصفر"></button>
    </div>
    <button type="button" class="theme-btn" id="themeBtn" title="تغيير اللون">🎨</button>
  </div>
  <script>
    (function () {
      var KEY = 'fox_theme_h';
      var pop = document.getElementById('themePop');
      function apply(h) {
        document.documentElement.style.setProperty('--h', h);
        try { localStorage.setItem(KEY, h); } catch (e) {}
        document.querySelectorAll('.theme-dot').forEach(function (d) { d.classList.toggle('active', d.getAttribute('data-h') === String(h)); });
        window.dispatchEvent(new Event('foxtheme'));
      }
      var cur = '215';
      try { cur = localStorage.getItem(KEY) || '215'; } catch (e) {}
      document.querySelectorAll('.theme-dot').forEach(function (d) {
        d.classList.toggle('active', d.getAttribute('data-h') === String(cur));
        d.addEventListener('click', function () { apply(d.getAttribute('data-h')); });
      });
      document.getElementById('themeBtn').addEventListener('click', function (e) { e.stopPropagation(); pop.classList.toggle('open'); });
      document.addEventListener('click', function (e) { if (!document.getElementById('themeFab').contains(e.target)) pop.classList.remove('open'); });
    })();
  </script>
</body>
</html>
"""

STAFF_PORTAL_HTML = """<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>بوابة الإداريين - FOX QUREO SOLVER</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Cairo:wght@400;600;700;800;900&display=swap" rel="stylesheet">
  <style>
    :root { --h: 215; }
    :root { --red-main: hsl(calc(var(--h) - 4) 100% 62%); --red-dark: hsl(var(--h) 82% 51%); --red-glow: hsl(calc(var(--h) - 6) 100% 58% / 0.45); }
    * { box-sizing: border-box; margin: 0; padding: 0; font-family: 'Cairo', sans-serif; }
    html { background: hsl(calc(var(--h) + 8) 84% 5%); }
    body {
      background:
        radial-gradient(900px 500px at 85% 8%, hsl(calc(var(--h) + 3) 100% 55% / 0.18), transparent 60%),
        radial-gradient(800px 600px at 10% 70%, hsl(calc(var(--h) + 3) 89% 35% / 0.2), transparent 60%),
        linear-gradient(180deg, hsl(calc(var(--h) + 6) 82% 7%) 0%, hsl(calc(var(--h) + 8) 84% 5%) 100%);
      background-attachment: fixed;
      color: #f4f8ff;
      min-height: 100vh;
      display: flex;
      justify-content: center;
      align-items: center;
      padding: 20px;
      position: relative;
      overflow-x: hidden;
    }
    #snowCanvas { position: fixed; inset: 0; width: 100%; height: 100%; pointer-events: none; z-index: 0; }
    .login-card, .welcome-card {
      width: 100%;
      max-width: 440px;
      background: linear-gradient(160deg, hsl(var(--h) 79% 15% / 0.9), hsl(calc(var(--h) + 4) 78% 7% / 0.92));
      backdrop-filter: blur(10px);
      border: 1px solid hsl(var(--h) 100% 64% / 0.28);
      border-radius: 30px;
      padding: 34px 28px 26px;
      box-shadow: 0 30px 80px rgba(0, 0, 0, 0.6), 0 0 60px hsl(var(--h) 100% 54% / 0.12);
      position: relative;
      z-index: 1;
      text-align: center;
    }
    .auth-logo { display: flex; flex-direction: column; align-items: center; gap: 8px; margin-bottom: 20px; }
    .auth-logo .lg { width: 58px; height: 58px; display: grid; place-items: center; border-radius: 18px; background: hsl(var(--h) 88% 52% / 0.12); border: 1px solid hsl(calc(var(--h) - 3) 100% 62% / 0.4); box-shadow: 0 0 30px hsl(var(--h) 100% 56% / 0.32); color: hsl(calc(var(--h) - 9) 100% 58%); font-size: 1.7rem; }
    .auth-logo .nm { font-size: 1.5rem; font-weight: 900; letter-spacing: 1px; color: #fff; line-height: 1; }
    .auth-logo .sb { font-size: 0.58rem; letter-spacing: 3px; color: hsl(var(--h) 35% 52%); font-weight: 700; direction: ltr; }
    .brand { font-size: 1.55rem; font-weight: 900; color: #fff; margin-bottom: 6px; line-height: 1.3; }
    .subtitle, .msg { font-size: 0.84rem; color: hsl(calc(var(--h) + 3) 33% 66%); line-height: 1.8; margin-bottom: 20px; font-weight: 600; }
    .error-msg { background: rgba(159, 18, 57, 0.25); border: 1px solid #9f1239; color: #fecdd3; border-radius: 12px; padding: 10px 12px; font-size: 0.82rem; font-weight: 700; margin-bottom: 14px; }
    .field { margin-bottom: 14px; text-align: right; }
    .field label { display: block; font-size: 0.78rem; font-weight: 700; color: hsl(calc(var(--h) + 3) 33% 66%); margin-bottom: 8px; }
    .control { width: 100%; background: hsl(var(--h) 78% 12%); border: 1px solid hsl(var(--h) 61% 23%); border-radius: 14px; padding: 10px 14px; color: #fff; font-size: 0.9rem; outline: none; height: 48px; }
    .control:focus { border-color: hsl(calc(var(--h) - 4) 100% 62%); box-shadow: 0 0 0 3px hsl(calc(var(--h) - 4) 100% 62% / 0.2); }
    .btn-login, .btn-submit, .btn-continue {
      width: 100%; height: 50px; border-radius: 14px; font-size: 0.98rem; font-weight: 800; cursor: pointer; border: none;
      background: linear-gradient(90deg, hsl(var(--h) 100% 55%), hsl(calc(var(--h) - 13) 100% 55%)); color: #fff; box-shadow: 0 10px 30px hsl(calc(var(--h) - 5) 100% 54% / 0.45);
      transition: 0.2s; font-family: inherit; margin-top: 4px;
    }
    .btn-login:hover, .btn-submit:hover, .btn-continue:hover:not(:disabled) { filter: brightness(1.08); }
    .btn-continue:disabled { opacity: 0.5; cursor: not-allowed; box-shadow: none; }
    .free-login-link {
      display: block; background: linear-gradient(90deg, hsl(var(--h) 82% 49%), hsl(calc(var(--h) - 15) 100% 54%)); color: #fff; font-weight: 800; border-radius: 14px;
      text-decoration: none; margin-bottom: 18px; box-shadow: 0 10px 30px hsl(calc(var(--h) - 5) 100% 54% / 0.4); transition: 0.2s;
    }
    .free-login-link:hover { filter: brightness(1.08); }
    .admin-portal-link, .tg-link {
      display: inline-block; margin-top: 16px; padding: 10px 20px; border-radius: 999px; font-size: 0.82rem; font-weight: 800;
      color: hsl(calc(var(--h) + 3) 100% 93%); background: hsl(var(--h) 76% 13% / 0.9); border: 1px solid rgba(255, 255, 255, 0.1); text-decoration: none; transition: 0.2s;
    }
    .tg-link { margin: 0 0 20px; color: hsl(calc(var(--h) - 12) 100% 68%); border-color: hsl(calc(var(--h) - 4) 100% 62% / 0.5); }
    .admin-portal-link:hover, .tg-link:hover { border-color: hsl(calc(var(--h) - 3) 100% 62% / 0.7); background: hsl(var(--h) 76% 33% / 0.35); }
    .choice-btn { display: block; height: 56px; line-height: 56px; border-radius: 16px; font-size: 1rem; font-weight: 800; text-decoration: none; margin-bottom: 12px; color: #fff; transition: 0.2s; }
    .btn-admin-choice { background: linear-gradient(90deg, hsl(var(--h) 100% 55%), hsl(calc(var(--h) - 13) 100% 55%)); box-shadow: 0 10px 30px hsl(calc(var(--h) - 5) 100% 54% / 0.45); }
    .btn-owner-choice { background: hsl(var(--h) 76% 13% / 0.9); border: 1px solid hsl(calc(var(--h) - 3) 100% 62% / 0.5); color: hsl(calc(var(--h) - 6) 100% 91%); }
    .choice-btn:hover { filter: brightness(1.1); }
    .back-link { display: block; margin-top: 18px; font-size: 0.8rem; color: hsl(calc(var(--h) + 4) 32% 57%); font-weight: 700; text-decoration: none; }
    .back-link:hover { color: hsl(calc(var(--h) - 8) 100% 81%); }
    .checkbox-group { display: flex; align-items: center; justify-content: center; gap: 10px; margin-bottom: 20px; cursor: pointer; font-size: 0.92rem; font-weight: 700; color: hsl(calc(var(--h) + 3) 100% 93%); user-select: none; }
    .checkbox-group input { width: 18px; height: 18px; accent-color: hsl(calc(var(--h) - 4) 100% 62%); cursor: pointer; }
    .tabs { display: flex; gap: 6px; padding: 5px; border-radius: 16px; background: hsl(calc(var(--h) + 4) 78% 7% / 0.9); border: 1px solid hsl(var(--h) 100% 64% / 0.2); margin-bottom: 18px; }
    .tab-btn { flex: 1; border: none; background: transparent; color: hsl(calc(var(--h) + 4) 100% 91%); font-weight: 800; font-size: 0.84rem; padding: 10px 8px; border-radius: 12px; cursor: pointer; font-family: inherit; transition: 0.2s; }
    .tab-btn.active { background: linear-gradient(90deg, hsl(var(--h) 88% 52%), hsl(calc(var(--h) - 9) 100% 55%)); color: #fff; box-shadow: 0 6px 20px hsl(calc(var(--h) - 3) 100% 55% / 0.4); }
    .form-pane { display: none; }
    .form-pane.active { display: block; }
    .footer-text { margin-top: 22px; font-size: 0.8rem; color: hsl(var(--h) 29% 51%); font-weight: 700; }
      .announce { position: fixed; top: 0; left: 0; right: 0; z-index: 70; text-align: center; padding: 10px 16px; font-size: 0.84rem; font-weight: 800; color: #fff; background: linear-gradient(90deg, hsl(var(--h) 80% 48%), hsl(calc(var(--h) - 15) 100% 53%)); box-shadow: 0 6px 24px hsl(var(--h) 100% 50% / 0.3); }
    body { padding-top: 62px !important; }
  </style>
  <script>try{var __t=localStorage.getItem('fox_theme_h');if(__t){document.documentElement.style.setProperty('--h',__t);}}catch(e){}</script>
</head>
<body>
  <div class="announce">حل واقعي ويحل الدروس داخلياً، وليس وهمي وآمن</div>
  <canvas id="snowCanvas"></canvas>
  <div class="login-card">
    <div class="auth-logo"><div class="lg">⚡</div><div class="nm">FOX</div><div class="sb">QUREO · SOLVER</div></div>
    <div class="brand">🛡️ بوابة الإداريين</div>
    <div class="subtitle">اختر صلاحية الدخول للمتابعة</div>

    <a href="/admin_login" class="choice-btn btn-admin-choice">👨‍💻 تسجيل دخول الأدمن</a>
    <a href="/owner_login" class="choice-btn btn-owner-choice">👑 تسجيل دخول المالك</a>

    <a href="/" class="back-link">→ العودة لصفحة الدخول الرئيسية</a>
    <div class="footer-text">Developed by FOX</div>
  </div>
  <script>
    (function initStars() {
      const canvas = document.getElementById('snowCanvas');
      const ctx = canvas.getContext('2d');
      let width = canvas.width = window.innerWidth;
      let height = canvas.height = window.innerHeight;
      const count = Math.min(120, Math.floor((width * height) / 9000));
      const stars = Array.from({ length: count }, () => ({
        x: Math.random() * width, y: Math.random() * height,
        r: Math.random() * 1.3 + 0.3, a: Math.random() * 0.6 + 0.15,
        s: Math.random() * 0.02 + 0.004, d: Math.random() > 0.5 ? 1 : -1,
        blue: Math.random() > 0.8
      }));
      let hh = 215;
      function readH() { hh = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--h')) || 215; }
      readH(); window.addEventListener('foxtheme', readH);
      window.addEventListener('resize', () => { width = canvas.width = window.innerWidth; height = canvas.height = window.innerHeight; });
      function animateStars() {
        ctx.clearRect(0, 0, width, height);
        for (const st of stars) {
          st.a += st.s * st.d;
          if (st.a > 0.85) st.d = -1;
          if (st.a < 0.1) st.d = 1;
          ctx.beginPath(); ctx.arc(st.x, st.y, st.r, 0, Math.PI * 2);
          ctx.fillStyle = st.blue ? `hsla(${hh}, 100%, 66%, ${st.a})` : `rgba(255, 255, 255, ${st.a * 0.7})`;
          ctx.fill();
        }
        requestAnimationFrame(animateStars);
      }
      animateStars();
    })();
  </script>
  <style>
    .theme-fab { position: fixed; left: 18px; bottom: 18px; z-index: 60; font-family: 'Cairo', sans-serif; }
    .theme-btn { width: 46px; height: 46px; border-radius: 50%; border: 1px solid hsl(var(--h) 90% 60% / 0.5); background: hsl(var(--h) 80% 12% / 0.92); color: #fff; font-size: 1.2rem; cursor: pointer; box-shadow: 0 0 24px hsl(var(--h) 100% 55% / 0.35); backdrop-filter: blur(8px); }
    .theme-btn:hover { filter: brightness(1.2); }
    .theme-pop { position: absolute; left: 0; bottom: 56px; display: none; flex-wrap: wrap; gap: 10px; width: 176px; padding: 12px; border-radius: 18px; background: hsl(var(--h) 70% 9% / 0.96); border: 1px solid hsl(var(--h) 90% 60% / 0.3); box-shadow: 0 16px 50px rgba(0, 0, 0, 0.55); }
    .theme-pop.open { display: flex; }
    .theme-title { width: 100%; font-size: 0.72rem; font-weight: 800; color: hsl(var(--h) 30% 70%); text-align: right; direction: rtl; }
    .theme-dot { width: 36px; height: 36px; border-radius: 50%; border: 2px solid transparent; cursor: pointer; background: hsl(var(--c) 90% 55%); transition: 0.15s; padding: 0; }
    .theme-dot:hover { transform: scale(1.1); }
    .theme-dot.active { border-color: #fff; box-shadow: 0 0 14px hsl(var(--c) 100% 60% / 0.8); }
  </style>
  <div class="theme-fab" id="themeFab">
    <div class="theme-pop" id="themePop">
      <div class="theme-title">🎨 اختار لون الموقع</div>
      <button type="button" class="theme-dot" data-h="215" style="--c:215" title="أزرق"></button>
      <button type="button" class="theme-dot" data-h="268" style="--c:268" title="بنفسجي"></button>
      <button type="button" class="theme-dot" data-h="355" style="--c:355" title="أحمر"></button>
      <button type="button" class="theme-dot" data-h="150" style="--c:150" title="أخضر"></button>
      <button type="button" class="theme-dot" data-h="330" style="--c:330" title="بينك"></button>
      <button type="button" class="theme-dot" data-h="46" style="--c:46" title="أصفر"></button>
    </div>
    <button type="button" class="theme-btn" id="themeBtn" title="تغيير اللون">🎨</button>
  </div>
  <script>
    (function () {
      var KEY = 'fox_theme_h';
      var pop = document.getElementById('themePop');
      function apply(h) {
        document.documentElement.style.setProperty('--h', h);
        try { localStorage.setItem(KEY, h); } catch (e) {}
        document.querySelectorAll('.theme-dot').forEach(function (d) { d.classList.toggle('active', d.getAttribute('data-h') === String(h)); });
        window.dispatchEvent(new Event('foxtheme'));
      }
      var cur = '215';
      try { cur = localStorage.getItem(KEY) || '215'; } catch (e) {}
      document.querySelectorAll('.theme-dot').forEach(function (d) {
        d.classList.toggle('active', d.getAttribute('data-h') === String(cur));
        d.addEventListener('click', function () { apply(d.getAttribute('data-h')); });
      });
      document.getElementById('themeBtn').addEventListener('click', function (e) { e.stopPropagation(); pop.classList.toggle('open'); });
      document.addEventListener('click', function (e) { if (!document.getElementById('themeFab').contains(e.target)) pop.classList.remove('open'); });
    })();
  </script>
</body>
</html>
"""

ADMIN_LOGIN_HTML = """<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>تسجيل دخول الأدمن - FOX QUREO SOLVER</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Cairo:wght@400;600;700;800;900&display=swap" rel="stylesheet">
  <style>
    :root { --h: 215; }
    :root { --red-main: hsl(calc(var(--h) - 4) 100% 62%); --red-dark: hsl(var(--h) 82% 51%); --red-glow: hsl(calc(var(--h) - 6) 100% 58% / 0.45); }
    * { box-sizing: border-box; margin: 0; padding: 0; font-family: 'Cairo', sans-serif; }
    html { background: hsl(calc(var(--h) + 8) 84% 5%); }
    body {
      background:
        radial-gradient(900px 500px at 85% 8%, hsl(calc(var(--h) + 3) 100% 55% / 0.18), transparent 60%),
        radial-gradient(800px 600px at 10% 70%, hsl(calc(var(--h) + 3) 89% 35% / 0.2), transparent 60%),
        linear-gradient(180deg, hsl(calc(var(--h) + 6) 82% 7%) 0%, hsl(calc(var(--h) + 8) 84% 5%) 100%);
      background-attachment: fixed;
      color: #f4f8ff;
      min-height: 100vh;
      display: flex;
      justify-content: center;
      align-items: center;
      padding: 20px;
      position: relative;
      overflow-x: hidden;
    }
    #snowCanvas { position: fixed; inset: 0; width: 100%; height: 100%; pointer-events: none; z-index: 0; }
    .login-card, .welcome-card {
      width: 100%;
      max-width: 440px;
      background: linear-gradient(160deg, hsl(var(--h) 79% 15% / 0.9), hsl(calc(var(--h) + 4) 78% 7% / 0.92));
      backdrop-filter: blur(10px);
      border: 1px solid hsl(var(--h) 100% 64% / 0.28);
      border-radius: 30px;
      padding: 34px 28px 26px;
      box-shadow: 0 30px 80px rgba(0, 0, 0, 0.6), 0 0 60px hsl(var(--h) 100% 54% / 0.12);
      position: relative;
      z-index: 1;
      text-align: center;
    }
    .auth-logo { display: flex; flex-direction: column; align-items: center; gap: 8px; margin-bottom: 20px; }
    .auth-logo .lg { width: 58px; height: 58px; display: grid; place-items: center; border-radius: 18px; background: hsl(var(--h) 88% 52% / 0.12); border: 1px solid hsl(calc(var(--h) - 3) 100% 62% / 0.4); box-shadow: 0 0 30px hsl(var(--h) 100% 56% / 0.32); color: hsl(calc(var(--h) - 9) 100% 58%); font-size: 1.7rem; }
    .auth-logo .nm { font-size: 1.5rem; font-weight: 900; letter-spacing: 1px; color: #fff; line-height: 1; }
    .auth-logo .sb { font-size: 0.58rem; letter-spacing: 3px; color: hsl(var(--h) 35% 52%); font-weight: 700; direction: ltr; }
    .brand { font-size: 1.55rem; font-weight: 900; color: #fff; margin-bottom: 6px; line-height: 1.3; }
    .subtitle, .msg { font-size: 0.84rem; color: hsl(calc(var(--h) + 3) 33% 66%); line-height: 1.8; margin-bottom: 20px; font-weight: 600; }
    .error-msg { background: rgba(159, 18, 57, 0.25); border: 1px solid #9f1239; color: #fecdd3; border-radius: 12px; padding: 10px 12px; font-size: 0.82rem; font-weight: 700; margin-bottom: 14px; }
    .field { margin-bottom: 14px; text-align: right; }
    .field label { display: block; font-size: 0.78rem; font-weight: 700; color: hsl(calc(var(--h) + 3) 33% 66%); margin-bottom: 8px; }
    .control { width: 100%; background: hsl(var(--h) 78% 12%); border: 1px solid hsl(var(--h) 61% 23%); border-radius: 14px; padding: 10px 14px; color: #fff; font-size: 0.9rem; outline: none; height: 48px; }
    .control:focus { border-color: hsl(calc(var(--h) - 4) 100% 62%); box-shadow: 0 0 0 3px hsl(calc(var(--h) - 4) 100% 62% / 0.2); }
    .btn-login, .btn-submit, .btn-continue {
      width: 100%; height: 50px; border-radius: 14px; font-size: 0.98rem; font-weight: 800; cursor: pointer; border: none;
      background: linear-gradient(90deg, hsl(var(--h) 100% 55%), hsl(calc(var(--h) - 13) 100% 55%)); color: #fff; box-shadow: 0 10px 30px hsl(calc(var(--h) - 5) 100% 54% / 0.45);
      transition: 0.2s; font-family: inherit; margin-top: 4px;
    }
    .btn-login:hover, .btn-submit:hover, .btn-continue:hover:not(:disabled) { filter: brightness(1.08); }
    .btn-continue:disabled { opacity: 0.5; cursor: not-allowed; box-shadow: none; }
    .free-login-link {
      display: block; background: linear-gradient(90deg, hsl(var(--h) 82% 49%), hsl(calc(var(--h) - 15) 100% 54%)); color: #fff; font-weight: 800; border-radius: 14px;
      text-decoration: none; margin-bottom: 18px; box-shadow: 0 10px 30px hsl(calc(var(--h) - 5) 100% 54% / 0.4); transition: 0.2s;
    }
    .free-login-link:hover { filter: brightness(1.08); }
    .admin-portal-link, .tg-link {
      display: inline-block; margin-top: 16px; padding: 10px 20px; border-radius: 999px; font-size: 0.82rem; font-weight: 800;
      color: hsl(calc(var(--h) + 3) 100% 93%); background: hsl(var(--h) 76% 13% / 0.9); border: 1px solid rgba(255, 255, 255, 0.1); text-decoration: none; transition: 0.2s;
    }
    .tg-link { margin: 0 0 20px; color: hsl(calc(var(--h) - 12) 100% 68%); border-color: hsl(calc(var(--h) - 4) 100% 62% / 0.5); }
    .admin-portal-link:hover, .tg-link:hover { border-color: hsl(calc(var(--h) - 3) 100% 62% / 0.7); background: hsl(var(--h) 76% 33% / 0.35); }
    .choice-btn { display: block; height: 56px; line-height: 56px; border-radius: 16px; font-size: 1rem; font-weight: 800; text-decoration: none; margin-bottom: 12px; color: #fff; transition: 0.2s; }
    .btn-admin-choice { background: linear-gradient(90deg, hsl(var(--h) 100% 55%), hsl(calc(var(--h) - 13) 100% 55%)); box-shadow: 0 10px 30px hsl(calc(var(--h) - 5) 100% 54% / 0.45); }
    .btn-owner-choice { background: hsl(var(--h) 76% 13% / 0.9); border: 1px solid hsl(calc(var(--h) - 3) 100% 62% / 0.5); color: hsl(calc(var(--h) - 6) 100% 91%); }
    .choice-btn:hover { filter: brightness(1.1); }
    .back-link { display: block; margin-top: 18px; font-size: 0.8rem; color: hsl(calc(var(--h) + 4) 32% 57%); font-weight: 700; text-decoration: none; }
    .back-link:hover { color: hsl(calc(var(--h) - 8) 100% 81%); }
    .checkbox-group { display: flex; align-items: center; justify-content: center; gap: 10px; margin-bottom: 20px; cursor: pointer; font-size: 0.92rem; font-weight: 700; color: hsl(calc(var(--h) + 3) 100% 93%); user-select: none; }
    .checkbox-group input { width: 18px; height: 18px; accent-color: hsl(calc(var(--h) - 4) 100% 62%); cursor: pointer; }
    .tabs { display: flex; gap: 6px; padding: 5px; border-radius: 16px; background: hsl(calc(var(--h) + 4) 78% 7% / 0.9); border: 1px solid hsl(var(--h) 100% 64% / 0.2); margin-bottom: 18px; }
    .tab-btn { flex: 1; border: none; background: transparent; color: hsl(calc(var(--h) + 4) 100% 91%); font-weight: 800; font-size: 0.84rem; padding: 10px 8px; border-radius: 12px; cursor: pointer; font-family: inherit; transition: 0.2s; }
    .tab-btn.active { background: linear-gradient(90deg, hsl(var(--h) 88% 52%), hsl(calc(var(--h) - 9) 100% 55%)); color: #fff; box-shadow: 0 6px 20px hsl(calc(var(--h) - 3) 100% 55% / 0.4); }
    .form-pane { display: none; }
    .form-pane.active { display: block; }
    .footer-text { margin-top: 22px; font-size: 0.8rem; color: hsl(var(--h) 29% 51%); font-weight: 700; }
      .announce { position: fixed; top: 0; left: 0; right: 0; z-index: 70; text-align: center; padding: 10px 16px; font-size: 0.84rem; font-weight: 800; color: #fff; background: linear-gradient(90deg, hsl(var(--h) 80% 48%), hsl(calc(var(--h) - 15) 100% 53%)); box-shadow: 0 6px 24px hsl(var(--h) 100% 50% / 0.3); }
    body { padding-top: 62px !important; }
  </style>
  <script>try{var __t=localStorage.getItem('fox_theme_h');if(__t){document.documentElement.style.setProperty('--h',__t);}}catch(e){}</script>
</head>
<body>
  <div class="announce">حل واقعي ويحل الدروس داخلياً، وليس وهمي وآمن</div>
  <canvas id="snowCanvas"></canvas>
  <div class="login-card">
    <div class="auth-logo"><div class="lg">⚡</div><div class="nm">FOX</div><div class="sb">QUREO · SOLVER</div></div>
    <div class="brand">👨‍💻 تسجيل دخول الأدمن</div>
    <div class="subtitle">أدخل بيانات حساب الأدمن للمتابعة</div>
    {% if error %}
      <div class="error-msg">{{ error }}</div>
    {% endif %}

    <form method="POST" action="/admin_login">
      <div class="field">
        <label for="admin_user">اسم مستخدم الأدمن</label>
        <input type="text" id="admin_user" name="admin_user" class="control" placeholder="أدخل اسم المستخدم..." required autocomplete="off">
      </div>
      <div class="field">
        <label for="admin_pass">كلمة مرور الأدمن</label>
        <input type="password" id="admin_pass" name="admin_pass" class="control" placeholder="أدخل كلمة المرور..." required autocomplete="off">
      </div>
      <button type="submit" class="btn-login">دخول لوحة الأدمن</button>
    </form>

    <a href="/staff_portal" class="back-link">→ العودة لبوابة الإداريين</a>
    <div class="footer-text">Developed by FOX</div>
  </div>
  <script>
    (function initStars() {
      const canvas = document.getElementById('snowCanvas');
      const ctx = canvas.getContext('2d');
      let width = canvas.width = window.innerWidth;
      let height = canvas.height = window.innerHeight;
      const count = Math.min(120, Math.floor((width * height) / 9000));
      const stars = Array.from({ length: count }, () => ({
        x: Math.random() * width, y: Math.random() * height,
        r: Math.random() * 1.3 + 0.3, a: Math.random() * 0.6 + 0.15,
        s: Math.random() * 0.02 + 0.004, d: Math.random() > 0.5 ? 1 : -1,
        blue: Math.random() > 0.8
      }));
      let hh = 215;
      function readH() { hh = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--h')) || 215; }
      readH(); window.addEventListener('foxtheme', readH);
      window.addEventListener('resize', () => { width = canvas.width = window.innerWidth; height = canvas.height = window.innerHeight; });
      function animateStars() {
        ctx.clearRect(0, 0, width, height);
        for (const st of stars) {
          st.a += st.s * st.d;
          if (st.a > 0.85) st.d = -1;
          if (st.a < 0.1) st.d = 1;
          ctx.beginPath(); ctx.arc(st.x, st.y, st.r, 0, Math.PI * 2);
          ctx.fillStyle = st.blue ? `hsla(${hh}, 100%, 66%, ${st.a})` : `rgba(255, 255, 255, ${st.a * 0.7})`;
          ctx.fill();
        }
        requestAnimationFrame(animateStars);
      }
      animateStars();
    })();
  </script>
  <style>
    .theme-fab { position: fixed; left: 18px; bottom: 18px; z-index: 60; font-family: 'Cairo', sans-serif; }
    .theme-btn { width: 46px; height: 46px; border-radius: 50%; border: 1px solid hsl(var(--h) 90% 60% / 0.5); background: hsl(var(--h) 80% 12% / 0.92); color: #fff; font-size: 1.2rem; cursor: pointer; box-shadow: 0 0 24px hsl(var(--h) 100% 55% / 0.35); backdrop-filter: blur(8px); }
    .theme-btn:hover { filter: brightness(1.2); }
    .theme-pop { position: absolute; left: 0; bottom: 56px; display: none; flex-wrap: wrap; gap: 10px; width: 176px; padding: 12px; border-radius: 18px; background: hsl(var(--h) 70% 9% / 0.96); border: 1px solid hsl(var(--h) 90% 60% / 0.3); box-shadow: 0 16px 50px rgba(0, 0, 0, 0.55); }
    .theme-pop.open { display: flex; }
    .theme-title { width: 100%; font-size: 0.72rem; font-weight: 800; color: hsl(var(--h) 30% 70%); text-align: right; direction: rtl; }
    .theme-dot { width: 36px; height: 36px; border-radius: 50%; border: 2px solid transparent; cursor: pointer; background: hsl(var(--c) 90% 55%); transition: 0.15s; padding: 0; }
    .theme-dot:hover { transform: scale(1.1); }
    .theme-dot.active { border-color: #fff; box-shadow: 0 0 14px hsl(var(--c) 100% 60% / 0.8); }
  </style>
  <div class="theme-fab" id="themeFab">
    <div class="theme-pop" id="themePop">
      <div class="theme-title">🎨 اختار لون الموقع</div>
      <button type="button" class="theme-dot" data-h="215" style="--c:215" title="أزرق"></button>
      <button type="button" class="theme-dot" data-h="268" style="--c:268" title="بنفسجي"></button>
      <button type="button" class="theme-dot" data-h="355" style="--c:355" title="أحمر"></button>
      <button type="button" class="theme-dot" data-h="150" style="--c:150" title="أخضر"></button>
      <button type="button" class="theme-dot" data-h="330" style="--c:330" title="بينك"></button>
      <button type="button" class="theme-dot" data-h="46" style="--c:46" title="أصفر"></button>
    </div>
    <button type="button" class="theme-btn" id="themeBtn" title="تغيير اللون">🎨</button>
  </div>
  <script>
    (function () {
      var KEY = 'fox_theme_h';
      var pop = document.getElementById('themePop');
      function apply(h) {
        document.documentElement.style.setProperty('--h', h);
        try { localStorage.setItem(KEY, h); } catch (e) {}
        document.querySelectorAll('.theme-dot').forEach(function (d) { d.classList.toggle('active', d.getAttribute('data-h') === String(h)); });
        window.dispatchEvent(new Event('foxtheme'));
      }
      var cur = '215';
      try { cur = localStorage.getItem(KEY) || '215'; } catch (e) {}
      document.querySelectorAll('.theme-dot').forEach(function (d) {
        d.classList.toggle('active', d.getAttribute('data-h') === String(cur));
        d.addEventListener('click', function () { apply(d.getAttribute('data-h')); });
      });
      document.getElementById('themeBtn').addEventListener('click', function (e) { e.stopPropagation(); pop.classList.toggle('open'); });
      document.addEventListener('click', function (e) { if (!document.getElementById('themeFab').contains(e.target)) pop.classList.remove('open'); });
    })();
  </script>
</body>
</html>
"""

OWNER_LOGIN_HTML = """<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>تسجيل دخول المالك - FOX QUREO SOLVER</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Cairo:wght@400;600;700;800;900&display=swap" rel="stylesheet">
  <style>
    :root { --h: 215; }
    :root { --red-main: hsl(calc(var(--h) - 4) 100% 62%); --red-dark: hsl(var(--h) 82% 51%); --red-glow: hsl(calc(var(--h) - 6) 100% 58% / 0.45); }
    * { box-sizing: border-box; margin: 0; padding: 0; font-family: 'Cairo', sans-serif; }
    html { background: hsl(calc(var(--h) + 8) 84% 5%); }
    body {
      background:
        radial-gradient(900px 500px at 85% 8%, hsl(calc(var(--h) + 3) 100% 55% / 0.18), transparent 60%),
        radial-gradient(800px 600px at 10% 70%, hsl(calc(var(--h) + 3) 89% 35% / 0.2), transparent 60%),
        linear-gradient(180deg, hsl(calc(var(--h) + 6) 82% 7%) 0%, hsl(calc(var(--h) + 8) 84% 5%) 100%);
      background-attachment: fixed;
      color: #f4f8ff;
      min-height: 100vh;
      display: flex;
      justify-content: center;
      align-items: center;
      padding: 20px;
      position: relative;
      overflow-x: hidden;
    }
    #snowCanvas { position: fixed; inset: 0; width: 100%; height: 100%; pointer-events: none; z-index: 0; }
    .login-card, .welcome-card {
      width: 100%;
      max-width: 440px;
      background: linear-gradient(160deg, hsl(var(--h) 79% 15% / 0.9), hsl(calc(var(--h) + 4) 78% 7% / 0.92));
      backdrop-filter: blur(10px);
      border: 1px solid hsl(var(--h) 100% 64% / 0.28);
      border-radius: 30px;
      padding: 34px 28px 26px;
      box-shadow: 0 30px 80px rgba(0, 0, 0, 0.6), 0 0 60px hsl(var(--h) 100% 54% / 0.12);
      position: relative;
      z-index: 1;
      text-align: center;
    }
    .auth-logo { display: flex; flex-direction: column; align-items: center; gap: 8px; margin-bottom: 20px; }
    .auth-logo .lg { width: 58px; height: 58px; display: grid; place-items: center; border-radius: 18px; background: hsl(var(--h) 88% 52% / 0.12); border: 1px solid hsl(calc(var(--h) - 3) 100% 62% / 0.4); box-shadow: 0 0 30px hsl(var(--h) 100% 56% / 0.32); color: hsl(calc(var(--h) - 9) 100% 58%); font-size: 1.7rem; }
    .auth-logo .nm { font-size: 1.5rem; font-weight: 900; letter-spacing: 1px; color: #fff; line-height: 1; }
    .auth-logo .sb { font-size: 0.58rem; letter-spacing: 3px; color: hsl(var(--h) 35% 52%); font-weight: 700; direction: ltr; }
    .brand { font-size: 1.55rem; font-weight: 900; color: #fff; margin-bottom: 6px; line-height: 1.3; }
    .subtitle, .msg { font-size: 0.84rem; color: hsl(calc(var(--h) + 3) 33% 66%); line-height: 1.8; margin-bottom: 20px; font-weight: 600; }
    .error-msg { background: rgba(159, 18, 57, 0.25); border: 1px solid #9f1239; color: #fecdd3; border-radius: 12px; padding: 10px 12px; font-size: 0.82rem; font-weight: 700; margin-bottom: 14px; }
    .field { margin-bottom: 14px; text-align: right; }
    .field label { display: block; font-size: 0.78rem; font-weight: 700; color: hsl(calc(var(--h) + 3) 33% 66%); margin-bottom: 8px; }
    .control { width: 100%; background: hsl(var(--h) 78% 12%); border: 1px solid hsl(var(--h) 61% 23%); border-radius: 14px; padding: 10px 14px; color: #fff; font-size: 0.9rem; outline: none; height: 48px; }
    .control:focus { border-color: hsl(calc(var(--h) - 4) 100% 62%); box-shadow: 0 0 0 3px hsl(calc(var(--h) - 4) 100% 62% / 0.2); }
    .btn-login, .btn-submit, .btn-continue {
      width: 100%; height: 50px; border-radius: 14px; font-size: 0.98rem; font-weight: 800; cursor: pointer; border: none;
      background: linear-gradient(90deg, hsl(var(--h) 100% 55%), hsl(calc(var(--h) - 13) 100% 55%)); color: #fff; box-shadow: 0 10px 30px hsl(calc(var(--h) - 5) 100% 54% / 0.45);
      transition: 0.2s; font-family: inherit; margin-top: 4px;
    }
    .btn-login:hover, .btn-submit:hover, .btn-continue:hover:not(:disabled) { filter: brightness(1.08); }
    .btn-continue:disabled { opacity: 0.5; cursor: not-allowed; box-shadow: none; }
    .free-login-link {
      display: block; background: linear-gradient(90deg, hsl(var(--h) 82% 49%), hsl(calc(var(--h) - 15) 100% 54%)); color: #fff; font-weight: 800; border-radius: 14px;
      text-decoration: none; margin-bottom: 18px; box-shadow: 0 10px 30px hsl(calc(var(--h) - 5) 100% 54% / 0.4); transition: 0.2s;
    }
    .free-login-link:hover { filter: brightness(1.08); }
    .admin-portal-link, .tg-link {
      display: inline-block; margin-top: 16px; padding: 10px 20px; border-radius: 999px; font-size: 0.82rem; font-weight: 800;
      color: hsl(calc(var(--h) + 3) 100% 93%); background: hsl(var(--h) 76% 13% / 0.9); border: 1px solid rgba(255, 255, 255, 0.1); text-decoration: none; transition: 0.2s;
    }
    .tg-link { margin: 0 0 20px; color: hsl(calc(var(--h) - 12) 100% 68%); border-color: hsl(calc(var(--h) - 4) 100% 62% / 0.5); }
    .admin-portal-link:hover, .tg-link:hover { border-color: hsl(calc(var(--h) - 3) 100% 62% / 0.7); background: hsl(var(--h) 76% 33% / 0.35); }
    .choice-btn { display: block; height: 56px; line-height: 56px; border-radius: 16px; font-size: 1rem; font-weight: 800; text-decoration: none; margin-bottom: 12px; color: #fff; transition: 0.2s; }
    .btn-admin-choice { background: linear-gradient(90deg, hsl(var(--h) 100% 55%), hsl(calc(var(--h) - 13) 100% 55%)); box-shadow: 0 10px 30px hsl(calc(var(--h) - 5) 100% 54% / 0.45); }
    .btn-owner-choice { background: hsl(var(--h) 76% 13% / 0.9); border: 1px solid hsl(calc(var(--h) - 3) 100% 62% / 0.5); color: hsl(calc(var(--h) - 6) 100% 91%); }
    .choice-btn:hover { filter: brightness(1.1); }
    .back-link { display: block; margin-top: 18px; font-size: 0.8rem; color: hsl(calc(var(--h) + 4) 32% 57%); font-weight: 700; text-decoration: none; }
    .back-link:hover { color: hsl(calc(var(--h) - 8) 100% 81%); }
    .checkbox-group { display: flex; align-items: center; justify-content: center; gap: 10px; margin-bottom: 20px; cursor: pointer; font-size: 0.92rem; font-weight: 700; color: hsl(calc(var(--h) + 3) 100% 93%); user-select: none; }
    .checkbox-group input { width: 18px; height: 18px; accent-color: hsl(calc(var(--h) - 4) 100% 62%); cursor: pointer; }
    .tabs { display: flex; gap: 6px; padding: 5px; border-radius: 16px; background: hsl(calc(var(--h) + 4) 78% 7% / 0.9); border: 1px solid hsl(var(--h) 100% 64% / 0.2); margin-bottom: 18px; }
    .tab-btn { flex: 1; border: none; background: transparent; color: hsl(calc(var(--h) + 4) 100% 91%); font-weight: 800; font-size: 0.84rem; padding: 10px 8px; border-radius: 12px; cursor: pointer; font-family: inherit; transition: 0.2s; }
    .tab-btn.active { background: linear-gradient(90deg, hsl(var(--h) 88% 52%), hsl(calc(var(--h) - 9) 100% 55%)); color: #fff; box-shadow: 0 6px 20px hsl(calc(var(--h) - 3) 100% 55% / 0.4); }
    .form-pane { display: none; }
    .form-pane.active { display: block; }
    .footer-text { margin-top: 22px; font-size: 0.8rem; color: hsl(var(--h) 29% 51%); font-weight: 700; }
      .announce { position: fixed; top: 0; left: 0; right: 0; z-index: 70; text-align: center; padding: 10px 16px; font-size: 0.84rem; font-weight: 800; color: #fff; background: linear-gradient(90deg, hsl(var(--h) 80% 48%), hsl(calc(var(--h) - 15) 100% 53%)); box-shadow: 0 6px 24px hsl(var(--h) 100% 50% / 0.3); }
    body { padding-top: 62px !important; }
  </style>
  <script>try{var __t=localStorage.getItem('fox_theme_h');if(__t){document.documentElement.style.setProperty('--h',__t);}}catch(e){}</script>
</head>
<body>
  <div class="announce">حل واقعي ويحل الدروس داخلياً، وليس وهمي وآمن</div>
  <canvas id="snowCanvas"></canvas>
  <div class="login-card">
    <div class="auth-logo"><div class="lg">⚡</div><div class="nm">FOX</div><div class="sb">QUREO · SOLVER</div></div>
    <div class="brand">👑 تسجيل دخول المالك</div>
    <div class="subtitle">أدخل بيانات المالك (FOX) للتحكم الكامل</div>
    {% if error %}
      <div class="error-msg">{{ error }}</div>
    {% endif %}

    <form method="POST" action="/owner_login">
      <div class="field">
        <label for="owner_user">اسم مستخدم المالك</label>
        <input type="text" id="owner_user" name="owner_user" class="control" placeholder="أدخل اسم المستخدم..." required autocomplete="off">
      </div>
      <div class="field">
        <label for="owner_pass">كلمة مرور المالك</label>
        <input type="password" id="owner_pass" name="owner_pass" class="control" placeholder="أدخل كلمة المرور..." required autocomplete="off">
      </div>
      <button type="submit" class="btn-login">دخول لوحة المالك</button>
    </form>

    <a href="/staff_portal" class="back-link">→ العودة لبوابة الإداريين</a>
    <div class="footer-text">Developed by FOX</div>
  </div>
  <script>
    (function initStars() {
      const canvas = document.getElementById('snowCanvas');
      const ctx = canvas.getContext('2d');
      let width = canvas.width = window.innerWidth;
      let height = canvas.height = window.innerHeight;
      const count = Math.min(120, Math.floor((width * height) / 9000));
      const stars = Array.from({ length: count }, () => ({
        x: Math.random() * width, y: Math.random() * height,
        r: Math.random() * 1.3 + 0.3, a: Math.random() * 0.6 + 0.15,
        s: Math.random() * 0.02 + 0.004, d: Math.random() > 0.5 ? 1 : -1,
        blue: Math.random() > 0.8
      }));
      let hh = 215;
      function readH() { hh = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--h')) || 215; }
      readH(); window.addEventListener('foxtheme', readH);
      window.addEventListener('resize', () => { width = canvas.width = window.innerWidth; height = canvas.height = window.innerHeight; });
      function animateStars() {
        ctx.clearRect(0, 0, width, height);
        for (const st of stars) {
          st.a += st.s * st.d;
          if (st.a > 0.85) st.d = -1;
          if (st.a < 0.1) st.d = 1;
          ctx.beginPath(); ctx.arc(st.x, st.y, st.r, 0, Math.PI * 2);
          ctx.fillStyle = st.blue ? `hsla(${hh}, 100%, 66%, ${st.a})` : `rgba(255, 255, 255, ${st.a * 0.7})`;
          ctx.fill();
        }
        requestAnimationFrame(animateStars);
      }
      animateStars();
    })();
  </script>
  <style>
    .theme-fab { position: fixed; left: 18px; bottom: 18px; z-index: 60; font-family: 'Cairo', sans-serif; }
    .theme-btn { width: 46px; height: 46px; border-radius: 50%; border: 1px solid hsl(var(--h) 90% 60% / 0.5); background: hsl(var(--h) 80% 12% / 0.92); color: #fff; font-size: 1.2rem; cursor: pointer; box-shadow: 0 0 24px hsl(var(--h) 100% 55% / 0.35); backdrop-filter: blur(8px); }
    .theme-btn:hover { filter: brightness(1.2); }
    .theme-pop { position: absolute; left: 0; bottom: 56px; display: none; flex-wrap: wrap; gap: 10px; width: 176px; padding: 12px; border-radius: 18px; background: hsl(var(--h) 70% 9% / 0.96); border: 1px solid hsl(var(--h) 90% 60% / 0.3); box-shadow: 0 16px 50px rgba(0, 0, 0, 0.55); }
    .theme-pop.open { display: flex; }
    .theme-title { width: 100%; font-size: 0.72rem; font-weight: 800; color: hsl(var(--h) 30% 70%); text-align: right; direction: rtl; }
    .theme-dot { width: 36px; height: 36px; border-radius: 50%; border: 2px solid transparent; cursor: pointer; background: hsl(var(--c) 90% 55%); transition: 0.15s; padding: 0; }
    .theme-dot:hover { transform: scale(1.1); }
    .theme-dot.active { border-color: #fff; box-shadow: 0 0 14px hsl(var(--c) 100% 60% / 0.8); }
  </style>
  <div class="theme-fab" id="themeFab">
    <div class="theme-pop" id="themePop">
      <div class="theme-title">🎨 اختار لون الموقع</div>
      <button type="button" class="theme-dot" data-h="215" style="--c:215" title="أزرق"></button>
      <button type="button" class="theme-dot" data-h="268" style="--c:268" title="بنفسجي"></button>
      <button type="button" class="theme-dot" data-h="355" style="--c:355" title="أحمر"></button>
      <button type="button" class="theme-dot" data-h="150" style="--c:150" title="أخضر"></button>
      <button type="button" class="theme-dot" data-h="330" style="--c:330" title="بينك"></button>
      <button type="button" class="theme-dot" data-h="46" style="--c:46" title="أصفر"></button>
    </div>
    <button type="button" class="theme-btn" id="themeBtn" title="تغيير اللون">🎨</button>
  </div>
  <script>
    (function () {
      var KEY = 'fox_theme_h';
      var pop = document.getElementById('themePop');
      function apply(h) {
        document.documentElement.style.setProperty('--h', h);
        try { localStorage.setItem(KEY, h); } catch (e) {}
        document.querySelectorAll('.theme-dot').forEach(function (d) { d.classList.toggle('active', d.getAttribute('data-h') === String(h)); });
        window.dispatchEvent(new Event('foxtheme'));
      }
      var cur = '215';
      try { cur = localStorage.getItem(KEY) || '215'; } catch (e) {}
      document.querySelectorAll('.theme-dot').forEach(function (d) {
        d.classList.toggle('active', d.getAttribute('data-h') === String(cur));
        d.addEventListener('click', function () { apply(d.getAttribute('data-h')); });
      });
      document.getElementById('themeBtn').addEventListener('click', function (e) { e.stopPropagation(); pop.classList.toggle('open'); });
      document.addEventListener('click', function (e) { if (!document.getElementById('themeFab').contains(e.target)) pop.classList.remove('open'); });
    })();
  </script>
</body>
</html>
"""

FREE_LOGIN_HTML = """<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>حساب المستخدم - FOX QUREO SOLVER</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Cairo:wght@400;600;700;800;900&display=swap" rel="stylesheet">
  <style>
    :root { --h: 215; }
    :root { --red-main: hsl(calc(var(--h) - 4) 100% 62%); --red-dark: hsl(var(--h) 82% 51%); --red-glow: hsl(calc(var(--h) - 6) 100% 58% / 0.45); }
    * { box-sizing: border-box; margin: 0; padding: 0; font-family: 'Cairo', sans-serif; }
    html { background: hsl(calc(var(--h) + 8) 84% 5%); }
    body {
      background:
        radial-gradient(900px 500px at 85% 8%, hsl(calc(var(--h) + 3) 100% 55% / 0.18), transparent 60%),
        radial-gradient(800px 600px at 10% 70%, hsl(calc(var(--h) + 3) 89% 35% / 0.2), transparent 60%),
        linear-gradient(180deg, hsl(calc(var(--h) + 6) 82% 7%) 0%, hsl(calc(var(--h) + 8) 84% 5%) 100%);
      background-attachment: fixed;
      color: #f4f8ff;
      min-height: 100vh;
      display: flex;
      justify-content: center;
      align-items: center;
      padding: 20px;
      position: relative;
      overflow-x: hidden;
    }
    #snowCanvas { position: fixed; inset: 0; width: 100%; height: 100%; pointer-events: none; z-index: 0; }
    .login-card, .welcome-card {
      width: 100%;
      max-width: 440px;
      background: linear-gradient(160deg, hsl(var(--h) 79% 15% / 0.9), hsl(calc(var(--h) + 4) 78% 7% / 0.92));
      backdrop-filter: blur(10px);
      border: 1px solid hsl(var(--h) 100% 64% / 0.28);
      border-radius: 30px;
      padding: 34px 28px 26px;
      box-shadow: 0 30px 80px rgba(0, 0, 0, 0.6), 0 0 60px hsl(var(--h) 100% 54% / 0.12);
      position: relative;
      z-index: 1;
      text-align: center;
    }
    .auth-logo { display: flex; flex-direction: column; align-items: center; gap: 8px; margin-bottom: 20px; }
    .auth-logo .lg { width: 58px; height: 58px; display: grid; place-items: center; border-radius: 18px; background: hsl(var(--h) 88% 52% / 0.12); border: 1px solid hsl(calc(var(--h) - 3) 100% 62% / 0.4); box-shadow: 0 0 30px hsl(var(--h) 100% 56% / 0.32); color: hsl(calc(var(--h) - 9) 100% 58%); font-size: 1.7rem; }
    .auth-logo .nm { font-size: 1.5rem; font-weight: 900; letter-spacing: 1px; color: #fff; line-height: 1; }
    .auth-logo .sb { font-size: 0.58rem; letter-spacing: 3px; color: hsl(var(--h) 35% 52%); font-weight: 700; direction: ltr; }
    .brand { font-size: 1.55rem; font-weight: 900; color: #fff; margin-bottom: 6px; line-height: 1.3; }
    .subtitle, .msg { font-size: 0.84rem; color: hsl(calc(var(--h) + 3) 33% 66%); line-height: 1.8; margin-bottom: 20px; font-weight: 600; }
    .error-msg { background: rgba(159, 18, 57, 0.25); border: 1px solid #9f1239; color: #fecdd3; border-radius: 12px; padding: 10px 12px; font-size: 0.82rem; font-weight: 700; margin-bottom: 14px; }
    .field { margin-bottom: 14px; text-align: right; }
    .field label { display: block; font-size: 0.78rem; font-weight: 700; color: hsl(calc(var(--h) + 3) 33% 66%); margin-bottom: 8px; }
    .control { width: 100%; background: hsl(var(--h) 78% 12%); border: 1px solid hsl(var(--h) 61% 23%); border-radius: 14px; padding: 10px 14px; color: #fff; font-size: 0.9rem; outline: none; height: 48px; }
    .control:focus { border-color: hsl(calc(var(--h) - 4) 100% 62%); box-shadow: 0 0 0 3px hsl(calc(var(--h) - 4) 100% 62% / 0.2); }
    .btn-login, .btn-submit, .btn-continue {
      width: 100%; height: 50px; border-radius: 14px; font-size: 0.98rem; font-weight: 800; cursor: pointer; border: none;
      background: linear-gradient(90deg, hsl(var(--h) 100% 55%), hsl(calc(var(--h) - 13) 100% 55%)); color: #fff; box-shadow: 0 10px 30px hsl(calc(var(--h) - 5) 100% 54% / 0.45);
      transition: 0.2s; font-family: inherit; margin-top: 4px;
    }
    .btn-login:hover, .btn-submit:hover, .btn-continue:hover:not(:disabled) { filter: brightness(1.08); }
    .btn-continue:disabled { opacity: 0.5; cursor: not-allowed; box-shadow: none; }
    .free-login-link {
      display: block; background: linear-gradient(90deg, hsl(var(--h) 82% 49%), hsl(calc(var(--h) - 15) 100% 54%)); color: #fff; font-weight: 800; border-radius: 14px;
      text-decoration: none; margin-bottom: 18px; box-shadow: 0 10px 30px hsl(calc(var(--h) - 5) 100% 54% / 0.4); transition: 0.2s;
    }
    .free-login-link:hover { filter: brightness(1.08); }
    .admin-portal-link, .tg-link {
      display: inline-block; margin-top: 16px; padding: 10px 20px; border-radius: 999px; font-size: 0.82rem; font-weight: 800;
      color: hsl(calc(var(--h) + 3) 100% 93%); background: hsl(var(--h) 76% 13% / 0.9); border: 1px solid rgba(255, 255, 255, 0.1); text-decoration: none; transition: 0.2s;
    }
    .tg-link { margin: 0 0 20px; color: hsl(calc(var(--h) - 12) 100% 68%); border-color: hsl(calc(var(--h) - 4) 100% 62% / 0.5); }
    .admin-portal-link:hover, .tg-link:hover { border-color: hsl(calc(var(--h) - 3) 100% 62% / 0.7); background: hsl(var(--h) 76% 33% / 0.35); }
    .choice-btn { display: block; height: 56px; line-height: 56px; border-radius: 16px; font-size: 1rem; font-weight: 800; text-decoration: none; margin-bottom: 12px; color: #fff; transition: 0.2s; }
    .btn-admin-choice { background: linear-gradient(90deg, hsl(var(--h) 100% 55%), hsl(calc(var(--h) - 13) 100% 55%)); box-shadow: 0 10px 30px hsl(calc(var(--h) - 5) 100% 54% / 0.45); }
    .btn-owner-choice { background: hsl(var(--h) 76% 13% / 0.9); border: 1px solid hsl(calc(var(--h) - 3) 100% 62% / 0.5); color: hsl(calc(var(--h) - 6) 100% 91%); }
    .choice-btn:hover { filter: brightness(1.1); }
    .back-link { display: block; margin-top: 18px; font-size: 0.8rem; color: hsl(calc(var(--h) + 4) 32% 57%); font-weight: 700; text-decoration: none; }
    .back-link:hover { color: hsl(calc(var(--h) - 8) 100% 81%); }
    .checkbox-group { display: flex; align-items: center; justify-content: center; gap: 10px; margin-bottom: 20px; cursor: pointer; font-size: 0.92rem; font-weight: 700; color: hsl(calc(var(--h) + 3) 100% 93%); user-select: none; }
    .checkbox-group input { width: 18px; height: 18px; accent-color: hsl(calc(var(--h) - 4) 100% 62%); cursor: pointer; }
    .tabs { display: flex; gap: 6px; padding: 5px; border-radius: 16px; background: hsl(calc(var(--h) + 4) 78% 7% / 0.9); border: 1px solid hsl(var(--h) 100% 64% / 0.2); margin-bottom: 18px; }
    .tab-btn { flex: 1; border: none; background: transparent; color: hsl(calc(var(--h) + 4) 100% 91%); font-weight: 800; font-size: 0.84rem; padding: 10px 8px; border-radius: 12px; cursor: pointer; font-family: inherit; transition: 0.2s; }
    .tab-btn.active { background: linear-gradient(90deg, hsl(var(--h) 88% 52%), hsl(calc(var(--h) - 9) 100% 55%)); color: #fff; box-shadow: 0 6px 20px hsl(calc(var(--h) - 3) 100% 55% / 0.4); }
    .form-pane { display: none; }
    .form-pane.active { display: block; }
    .footer-text { margin-top: 22px; font-size: 0.8rem; color: hsl(var(--h) 29% 51%); font-weight: 700; }
      .announce { position: fixed; top: 0; left: 0; right: 0; z-index: 70; text-align: center; padding: 10px 16px; font-size: 0.84rem; font-weight: 800; color: #fff; background: linear-gradient(90deg, hsl(var(--h) 80% 48%), hsl(calc(var(--h) - 15) 100% 53%)); box-shadow: 0 6px 24px hsl(var(--h) 100% 50% / 0.3); }
    body { padding-top: 62px !important; }
  </style>
  <script>try{var __t=localStorage.getItem('fox_theme_h');if(__t){document.documentElement.style.setProperty('--h',__t);}}catch(e){}</script>
</head>
<body>
  <div class="announce">حل واقعي ويحل الدروس داخلياً، وليس وهمي وآمن</div>
  <canvas id="snowCanvas"></canvas>
  <div class="login-card">
    <div class="auth-logo"><div class="lg">⚡</div><div class="nm">FOX</div><div class="sb">QUREO · SOLVER</div></div>
    <div class="brand" style="line-height: 1.3;">🎁 تسجيل الدخول</div>
    <div class="subtitle">حساب واحد فقط لكل جهاز</div>
    {% if error %}
      <div class="error-msg">{{ error }}</div>
    {% endif %}

    <div class="tabs">
      <button type="button" id="tabRegBtn" class="tab-btn {% if active_tab != 'login' %}active{% endif %}" onclick="switchFreeTab('register')">✨ إنشاء حساب جديد</button>
      <button type="button" id="tabLogBtn" class="tab-btn {% if active_tab == 'login' %}active{% endif %}" onclick="switchFreeTab('login')">🔑 تسجيل دخول</button>
    </div>

    <div id="paneRegister" class="form-pane {% if active_tab != 'login' %}active{% endif %}">
      <form method="POST" action="/free_login">
        <input type="hidden" name="action_type" value="register">
        <div class="field">
          <label for="reg_name">الاسم</label>
          <input type="text" id="reg_name" name="name" class="control" placeholder="أدخل اسمك..." required autocomplete="off">
        </div>
        <div class="field">
          <label for="reg_phone">رقم الهاتف</label>
          <input type="tel" id="reg_phone" name="phone" class="control" placeholder="01xxxxxxxxx" minlength="11" maxlength="11" pattern="01[0-9]{9}" inputmode="numeric" required autocomplete="off">
          <small style="display:block;color:#9bb6d8;margin-top:5px;font-size:.72rem">رقم مصري مكوّن من 11 رقمًا ويبدأ بـ 01</small>
        </div>
        <div class="field">
          <label for="reg_pass">الباسورد</label>
          <input type="password" id="reg_pass" name="password" class="control" placeholder="أنشئ باسورد لحسابك..." required autocomplete="off">
        </div>
        <button type="submit" class="btn-submit">إنشاء الحساب والحصول على فرصة مجانية</button>
      </form>
    </div>

    <div id="paneLogin" class="form-pane {% if active_tab == 'login' %}active{% endif %}">
      <form method="POST" action="/free_login">
        <input type="hidden" name="action_type" value="login">
        <div class="field">
          <label for="log_phone">رقم الهاتف</label>
          <input type="text" id="log_phone" name="phone" class="control" placeholder="01xxxxxxxxx" minlength="11" maxlength="11" pattern="01[0-9]{9}" inputmode="numeric" required autocomplete="off">
        </div>
        <div class="field">
          <label for="log_pass">الباسورد</label>
          <input type="password" id="log_pass" name="password" class="control" placeholder="أدخل الباسورد..." required autocomplete="off">
        </div>
        <button type="submit" class="btn-submit">تسجيل الدخول</button>
      </form>
    </div>

    <a href="/" class="back-link">→ العودة لصفحة الدخول بالأكواد والإداريين</a>
    <div class="footer-text">Developed by FOX</div>
  </div>
  <script>
    function switchFreeTab(mode) {
      const regBtn = document.getElementById('tabRegBtn');
      const logBtn = document.getElementById('tabLogBtn');
      const regPane = document.getElementById('paneRegister');
      const logPane = document.getElementById('paneLogin');

      if (mode === 'register') {
        regBtn.classList.add('active');
        logBtn.classList.remove('active');
        regPane.classList.add('active');
        logPane.classList.remove('active');
      } else {
        logBtn.classList.add('active');
        regBtn.classList.remove('active');
        logPane.classList.add('active');
        regPane.classList.remove('active');
      }
    }

    (function initStars() {
      const canvas = document.getElementById('snowCanvas');
      const ctx = canvas.getContext('2d');
      let width = canvas.width = window.innerWidth;
      let height = canvas.height = window.innerHeight;
      const count = Math.min(120, Math.floor((width * height) / 9000));
      const stars = Array.from({ length: count }, () => ({
        x: Math.random() * width, y: Math.random() * height,
        r: Math.random() * 1.3 + 0.3, a: Math.random() * 0.6 + 0.15,
        s: Math.random() * 0.02 + 0.004, d: Math.random() > 0.5 ? 1 : -1,
        blue: Math.random() > 0.8
      }));
      let hh = 215;
      function readH() { hh = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--h')) || 215; }
      readH(); window.addEventListener('foxtheme', readH);
      window.addEventListener('resize', () => { width = canvas.width = window.innerWidth; height = canvas.height = window.innerHeight; });
      function animateStars() {
        ctx.clearRect(0, 0, width, height);
        for (const st of stars) {
          st.a += st.s * st.d;
          if (st.a > 0.85) st.d = -1;
          if (st.a < 0.1) st.d = 1;
          ctx.beginPath(); ctx.arc(st.x, st.y, st.r, 0, Math.PI * 2);
          ctx.fillStyle = st.blue ? `hsla(${hh}, 100%, 66%, ${st.a})` : `rgba(255, 255, 255, ${st.a * 0.7})`;
          ctx.fill();
        }
        requestAnimationFrame(animateStars);
      }
      animateStars();
    })();
  </script>
  <style>
    .theme-fab { position: fixed; left: 18px; bottom: 18px; z-index: 60; font-family: 'Cairo', sans-serif; }
    .theme-btn { width: 46px; height: 46px; border-radius: 50%; border: 1px solid hsl(var(--h) 90% 60% / 0.5); background: hsl(var(--h) 80% 12% / 0.92); color: #fff; font-size: 1.2rem; cursor: pointer; box-shadow: 0 0 24px hsl(var(--h) 100% 55% / 0.35); backdrop-filter: blur(8px); }
    .theme-btn:hover { filter: brightness(1.2); }
    .theme-pop { position: absolute; left: 0; bottom: 56px; display: none; flex-wrap: wrap; gap: 10px; width: 176px; padding: 12px; border-radius: 18px; background: hsl(var(--h) 70% 9% / 0.96); border: 1px solid hsl(var(--h) 90% 60% / 0.3); box-shadow: 0 16px 50px rgba(0, 0, 0, 0.55); }
    .theme-pop.open { display: flex; }
    .theme-title { width: 100%; font-size: 0.72rem; font-weight: 800; color: hsl(var(--h) 30% 70%); text-align: right; direction: rtl; }
    .theme-dot { width: 36px; height: 36px; border-radius: 50%; border: 2px solid transparent; cursor: pointer; background: hsl(var(--c) 90% 55%); transition: 0.15s; padding: 0; }
    .theme-dot:hover { transform: scale(1.1); }
    .theme-dot.active { border-color: #fff; box-shadow: 0 0 14px hsl(var(--c) 100% 60% / 0.8); }
  </style>
  <div class="theme-fab" id="themeFab">
    <div class="theme-pop" id="themePop">
      <div class="theme-title">🎨 اختار لون الموقع</div>
      <button type="button" class="theme-dot" data-h="215" style="--c:215" title="أزرق"></button>
      <button type="button" class="theme-dot" data-h="268" style="--c:268" title="بنفسجي"></button>
      <button type="button" class="theme-dot" data-h="355" style="--c:355" title="أحمر"></button>
      <button type="button" class="theme-dot" data-h="150" style="--c:150" title="أخضر"></button>
      <button type="button" class="theme-dot" data-h="330" style="--c:330" title="بينك"></button>
      <button type="button" class="theme-dot" data-h="46" style="--c:46" title="أصفر"></button>
    </div>
    <button type="button" class="theme-btn" id="themeBtn" title="تغيير اللون">🎨</button>
  </div>
  <script>
    (function () {
      var KEY = 'fox_theme_h';
      var pop = document.getElementById('themePop');
      function apply(h) {
        document.documentElement.style.setProperty('--h', h);
        try { localStorage.setItem(KEY, h); } catch (e) {}
        document.querySelectorAll('.theme-dot').forEach(function (d) { d.classList.toggle('active', d.getAttribute('data-h') === String(h)); });
        window.dispatchEvent(new Event('foxtheme'));
      }
      var cur = '215';
      try { cur = localStorage.getItem(KEY) || '215'; } catch (e) {}
      document.querySelectorAll('.theme-dot').forEach(function (d) {
        d.classList.toggle('active', d.getAttribute('data-h') === String(cur));
        d.addEventListener('click', function () { apply(d.getAttribute('data-h')); });
      });
      document.getElementById('themeBtn').addEventListener('click', function (e) { e.stopPropagation(); pop.classList.toggle('open'); });
      document.addEventListener('click', function (e) { if (!document.getElementById('themeFab').contains(e.target)) pop.classList.remove('open'); });
    })();
  </script>
</body>
</html>
"""

HTML_PAGE = """<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>FOX QUREO SOLVER</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Cairo:wght@400;600;700;800;900&display=swap" rel="stylesheet">
  <style>
    :root { --h: 215; }
    :root {
      --bg-page: hsl(calc(var(--h) + 5) 86% 5%);
      --bg-card: hsl(var(--h) 78% 11% / 0.86);
      --bg-input: hsl(var(--h) 78% 12%);
      --bg-log: hsl(calc(var(--h) + 4) 80% 8%);
      --border-card: hsl(var(--h) 100% 64% / 0.18);
      --border-input: hsl(var(--h) 61% 23%);
      --red-main: hsl(calc(var(--h) - 4) 100% 62%);
      --red-dark: hsl(var(--h) 82% 51%);
      --red-glow: hsl(calc(var(--h) - 6) 100% 58% / 0.45);
      --blue-1: hsl(var(--h) 88% 52%);
      --blue-2: hsl(calc(var(--h) - 15) 100% 54%);
      --text-main: #f4f8ff;
      --text-muted: hsl(calc(var(--h) + 3) 33% 66%);
    }
    * { box-sizing: border-box; margin: 0; padding: 0; font-family: 'Cairo', sans-serif; }
    html { scroll-behavior: smooth; background: hsl(calc(var(--h) + 8) 84% 5%); }
    body {
      background:
        radial-gradient(900px 500px at 85% 8%, hsl(calc(var(--h) + 3) 100% 55% / 0.16), transparent 60%),
        radial-gradient(800px 600px at 10% 60%, hsl(calc(var(--h) + 3) 89% 35% / 0.18), transparent 60%),
        linear-gradient(180deg, hsl(calc(var(--h) + 6) 82% 7%) 0%, hsl(calc(var(--h) + 8) 84% 5%) 100%);
      background-attachment: fixed;
      color: var(--text-main);
      min-height: 100vh;
      position: relative;
      overflow-x: hidden;
    }
    #snowCanvas { position: fixed; inset: 0; width: 100%; height: 100%; pointer-events: none; z-index: 0; }
    .page { position: relative; z-index: 1; }

    /* announcement banner */
    .announce { background: linear-gradient(90deg, hsl(var(--h) 82% 49%) 0%, hsl(calc(var(--h) - 6) 92% 53%) 55%, hsl(calc(var(--h) - 16) 100% 54%) 100%); color: #fff; font-size: 0.82rem; font-weight: 700; padding: 9px 16px; display: flex; align-items: center; justify-content: center; gap: 14px; position: relative; }
    .announce a { color: #fff; text-decoration: none; }
    .announce .x { width: 26px; height: 22px; border-radius: 6px; border: 1px solid rgba(255,255,255,0.45); background: hsl(calc(var(--h) + 5) 100% 12% / 0.25); color: #fff; cursor: pointer; font-size: 0.75rem; line-height: 1; }
    .announce .x:hover { background: hsl(calc(var(--h) + 5) 100% 12% / 0.5); }

    .wrap { width: 100%; max-width: 1180px; margin: 0 auto; padding: 18px 16px 40px; }

    /* nav */
    .nav { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; background: hsl(var(--h) 78% 11% / 0.62); border: 1px solid rgba(255,255,255,0.07); border-radius: 22px; padding: 14px 22px; backdrop-filter: blur(10px); }
    .brand { display: flex; align-items: center; gap: 14px; }
    .brand-text { text-align: right; line-height: 1.15; }
    .brand-name { font-size: 1.2rem; font-weight: 900; letter-spacing: 0.5px; color: #fff; }
    .brand-sub { font-size: 0.55rem; letter-spacing: 3px; color: hsl(var(--h) 35% 52%); font-weight: 700; margin-top: 4px; direction: ltr; }
    .brand-logo { width: 46px; height: 46px; display: grid; place-items: center; border-radius: 14px; background: hsl(var(--h) 88% 52% / 0.12); border: 1px solid hsl(calc(var(--h) - 3) 100% 62% / 0.35); box-shadow: 0 0 24px hsl(var(--h) 100% 56% / 0.28); color: hsl(calc(var(--h) - 9) 100% 58%); font-size: 1.35rem; }
    .nav-actions { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
    .nav-pill { display: inline-flex; align-items: center; gap: 7px; padding: 8px 16px; border-radius: 999px; font-size: 0.78rem; font-weight: 800; color: hsl(calc(var(--h) + 3) 100% 93%); background: hsl(var(--h) 76% 13% / 0.9); border: 1px solid rgba(255,255,255,0.09); text-decoration: none; cursor: pointer; transition: 0.2s; font-family: inherit; }
    .nav-pill:hover { border-color: hsl(calc(var(--h) - 3) 100% 62% / 0.6); background: hsl(var(--h) 76% 33% / 0.35); }
    .nav-pill.primary { background: linear-gradient(90deg, hsl(var(--h) 82% 49%), hsl(calc(var(--h) - 9) 100% 55%)); border-color: transparent; color: #fff; box-shadow: 0 6px 26px hsl(var(--h) 100% 55% / 0.45); }
    .nav-pill .dot { width: 7px; height: 7px; border-radius: 50%; background: #22c55e; box-shadow: 0 0 8px #22c55e; }
    .pill-btn { background: hsl(var(--h) 76% 13% / 0.9); border: 1px solid var(--border-card); color: hsl(calc(var(--h) - 6) 100% 91%); font-size: 0.78rem; font-weight: 700; padding: 6px 12px; border-radius: 999px; cursor: pointer; transition: 0.2s; text-decoration: none; display: inline-flex; align-items: center; }
    .pill-btn:hover { border-color: var(--red-main); background: hsl(calc(var(--h) - 4) 100% 62% / 0.16); }

    /* hero */
    .hero { margin-top: 26px; border-radius: 40px; border: 1px solid hsl(var(--h) 100% 64% / 0.16); background: linear-gradient(135deg, hsl(calc(var(--h) + 3) 78% 13% / 0.78), hsl(calc(var(--h) + 5) 82% 6% / 0.82)); padding: 44px 40px 36px; display: grid; grid-template-columns: 1fr 1fr; gap: 40px; align-items: center; box-shadow: 0 30px 80px rgba(0, 0, 0, 0.45); }
    .hero-text { text-align: right; }
    .eyebrow { display: flex; align-items: center; gap: 12px; font-size: 0.7rem; color: hsl(calc(var(--h) + 4) 32% 57%); font-weight: 700; margin-bottom: 14px; }
    .eyebrow .line { width: 28px; height: 2px; background: hsl(calc(var(--h) - 4) 100% 56%); border-radius: 2px; }
    .eyebrow b { color: hsl(calc(var(--h) + 3) 100% 92%); letter-spacing: 1.5px; font-weight: 800; direction: ltr; }
    .hero h1 { font-size: clamp(2rem, 8.5vw, 3.9rem); line-height: 1.18; font-weight: 900; letter-spacing: -1px; color: #fff; white-space: nowrap; }
    .hero h1 .grad { background: linear-gradient(90deg, hsl(var(--h) 88% 53%) 0%, hsl(calc(var(--h) - 17) 100% 54%) 100%); -webkit-background-clip: text; background-clip: text; color: transparent; display: inline-block; }
    .hero p.lead { margin-top: 22px; font-size: 0.92rem; line-height: 2; color: hsl(calc(var(--h) + 3) 33% 66%); max-width: 520px; }
    .hero-btns { display: flex; gap: 12px; margin-top: 26px; flex-wrap: wrap; }
    .hbtn { height: 52px; padding: 0 26px; border-radius: 15px; font-size: 0.95rem; font-weight: 800; cursor: pointer; border: 1px solid rgba(255,255,255,0.1); background: hsl(calc(var(--h) + 3) 75% 13% / 0.9); color: #fff; display: inline-flex; align-items: center; gap: 8px; transition: 0.2s; text-decoration: none; font-family: inherit; }
    .hbtn:hover { border-color: hsl(calc(var(--h) - 3) 100% 62% / 0.6); }
    .hbtn.primary { background: linear-gradient(90deg, hsl(var(--h) 100% 55%), hsl(calc(var(--h) - 13) 100% 55%)); border-color: transparent; box-shadow: 0 10px 34px hsl(calc(var(--h) - 5) 100% 54% / 0.5); }
    .hbtn.primary:hover { filter: brightness(1.08); }
    .hero-points { display: flex; gap: 22px; margin-top: 26px; font-size: 0.72rem; color: hsl(var(--h) 29% 51%); font-weight: 700; flex-wrap: wrap; }
    .hero-points b { color: #fff; margin-left: 6px; font-weight: 800; }

    /* live card */
    .live { border-radius: 32px; border: 1px solid hsl(var(--h) 100% 64% / 0.35); background: radial-gradient(circle at 85% 0%, hsl(calc(var(--h) + 4) 100% 56% / 0.32), transparent 45%), linear-gradient(160deg, hsl(var(--h) 79% 15%) 0%, hsl(var(--h) 81% 8%) 100%); padding: 26px 30px 22px; position: relative; overflow: hidden; box-shadow: 0 0 60px hsl(var(--h) 100% 54% / 0.14); }
    .live-top { display: flex; justify-content: space-between; align-items: center; font-size: 0.62rem; font-weight: 800; letter-spacing: 1.5px; color: hsl(calc(var(--h) + 3) 32% 45%); direction: rtl; }
    .live-top .lv { display: inline-flex; align-items: center; gap: 7px; color: hsl(calc(var(--h) + 3) 33% 52%); direction: ltr; }
    .live-top .lv i { width: 7px; height: 7px; border-radius: 50%; background: hsl(calc(var(--h) - 10) 100% 56%); box-shadow: 0 0 10px hsl(calc(var(--h) - 10) 100% 56%); }
    .live-top .sx { direction: ltr; }
    .live-title { display: flex; justify-content: space-between; align-items: flex-end; margin: 26px 0 18px; gap: 10px; }
    .live-title h3 { font-size: 1.3rem; font-weight: 900; color: #fff; }
    .live-title span { font-size: 0.68rem; color: hsl(calc(var(--h) + 4) 32% 57%); font-weight: 600; }
    .live-row { display: flex; justify-content: space-between; align-items: center; padding: 15px 0; border-top: 1px solid hsl(calc(var(--h) + 3) 69% 69% / 0.12); }
    .live-row .lbl { font-size: 0.82rem; font-weight: 700; color: hsl(var(--h) 51% 82%); }
    .live-row .num { font-size: 1.9rem; font-weight: 900; color: #fff; line-height: 1; }
    .live-row.small .lbl, .live-row.small .num { font-size: 0.74rem; font-weight: 700; color: hsl(calc(var(--h) + 4) 32% 57%); }

    /* tabs */
    .tabs-wrap { display: flex; justify-content: center; margin: 34px 0 22px; }
    .tabs { display: inline-flex; gap: 6px; padding: 6px; border-radius: 20px; background: hsl(var(--h) 78% 11% / 0.85); border: 1px solid hsl(var(--h) 100% 64% / 0.2); box-shadow: 0 0 30px hsl(var(--h) 100% 54% / 0.1); }
    .tab-btn { border: none; background: transparent; color: hsl(calc(var(--h) + 4) 100% 91%); font-weight: 800; font-size: 0.88rem; padding: 11px 24px; border-radius: 14px; cursor: pointer; font-family: inherit; transition: 0.2s; }
    .tab-btn:hover { background: hsl(var(--h) 72% 51% / 0.18); }
    .tab-btn.active { background: linear-gradient(90deg, hsl(var(--h) 88% 52%), hsl(calc(var(--h) - 9) 100% 55%)); color: #fff; box-shadow: 0 6px 22px hsl(calc(var(--h) - 3) 100% 55% / 0.45); }

    /* main two-card grid */
    .grid-main { display: grid; grid-template-columns: 0.82fr 1.1fr; gap: 24px; align-items: start; }
    .card { background: var(--bg-card); backdrop-filter: blur(8px); border: 1px solid var(--border-card); border-radius: 24px; padding: 26px 26px 24px; box-shadow: 0 18px 50px rgba(0, 0, 0, 0.45); position: relative; scroll-margin-top: 20px; }
    .card-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 10px; margin-bottom: 18px; }
    .card-head h2 { font-size: 1.3rem; font-weight: 900; color: #fff; }
    .card-head .sub { font-size: 0.74rem; color: hsl(calc(var(--h) + 4) 32% 57%); font-weight: 600; margin-top: 3px; }
    .field { margin-bottom: 14px; }
    .field > label, .field-label { display: block; font-size: 0.78rem; font-weight: 700; color: hsl(calc(var(--h) + 3) 33% 66%); margin-bottom: 9px; }
    .control { width: 100%; background: var(--bg-input); border: 1px solid var(--border-input); border-radius: 13px; padding: 10px 14px; color: #fff; font-size: 0.88rem; outline: none; height: 46px; }
    .control:focus { border-color: var(--red-main); box-shadow: 0 0 0 3px hsl(calc(var(--h) - 4) 100% 62% / 0.2); }
    select.control option { background: hsl(var(--h) 78% 12%); color: #fff; }
    .sr-hidden { display: none !important; }

    .year-tiles { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
    .tile { height: 62px; border-radius: 16px; border: 1px solid hsl(var(--h) 100% 64% / 0.18); background: hsl(var(--h) 80% 10% / 0.9); color: #fff; font-size: 0.98rem; font-weight: 800; cursor: pointer; font-family: inherit; transition: 0.2s; }
    .tile:hover { border-color: hsl(calc(var(--h) - 3) 100% 62% / 0.6); }
    .tile.active { border-color: hsl(calc(var(--h) - 5) 100% 58%); background: linear-gradient(135deg, hsl(var(--h) 88% 52% / 0.3), hsl(calc(var(--h) + 3) 84% 15% / 0.9)); box-shadow: 0 0 26px hsl(calc(var(--h) - 4) 100% 56% / 0.3); }
    .chips { display: flex; gap: 8px; flex-wrap: wrap; }
    .chip { padding: 7px 16px; border-radius: 999px; border: 1px solid hsl(var(--h) 100% 64% / 0.3); background: hsl(var(--h) 80% 10% / 0.9); color: hsl(calc(var(--h) + 4) 100% 91%); font-size: 0.78rem; font-weight: 800; cursor: pointer; font-family: inherit; transition: 0.2s; }
    .chip:hover { border-color: hsl(calc(var(--h) - 3) 100% 62% / 0.7); }
    .chip.active { background: hsl(var(--h) 88% 52% / 0.25); border-color: hsl(calc(var(--h) - 5) 100% 58%); color: #fff; box-shadow: 0 0 16px hsl(calc(var(--h) - 4) 100% 56% / 0.25); }

    .account-row { display: grid; grid-template-columns: 1fr 1fr auto; gap: 8px; align-items: center; background: hsl(var(--h) 81% 10%); border: 1px solid var(--border-input); border-radius: 14px; padding: 10px; margin-bottom: 10px; }
    .account-row input { height: 42px; background: hsl(calc(var(--h) + 3) 85% 8%); border: 1px solid hsl(var(--h) 61% 23%); border-radius: 10px; padding: 0 12px; color: #fff; font-size: 0.85rem; outline: none; width: 100%; }
    .account-row input:focus { border-color: var(--red-main); box-shadow: 0 0 0 2px hsl(calc(var(--h) - 4) 100% 62% / 0.22); }
    .btn-icon-danger { width: 40px; height: 42px; background: hsl(calc(var(--h) + 4) 80% 22%); border: 1px solid hsl(calc(var(--h) + 4) 74% 40%); color: hsl(calc(var(--h) - 8) 100% 74%); border-radius: 10px; cursor: pointer; font-weight: 800; display: grid; place-items: center; }
    .btn-icon-danger:hover { background: hsl(calc(var(--h) + 3) 75% 29%); }
    .btn-add { width: 100%; height: 44px; background: transparent; border: 1px dashed hsl(calc(var(--h) - 4) 100% 62% / 0.6); color: hsl(calc(var(--h) - 12) 100% 68%); border-radius: 13px; font-weight: 800; cursor: pointer; margin-top: 2px; transition: 0.2s; font-family: inherit; }
    .btn-add:hover { background: hsl(calc(var(--h) - 4) 100% 62% / 0.12); }
    .row-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
    .actions { display: grid; grid-template-columns: 1.6fr 1fr; gap: 10px; margin-top: 18px; }
    .btn { height: 50px; border-radius: 14px; font-size: 0.95rem; font-weight: 800; cursor: pointer; border: none; transition: 0.2s; font-family: inherit; }
    .btn:disabled { opacity: 0.5; cursor: not-allowed; }
    .btn-run { background: linear-gradient(90deg, hsl(var(--h) 100% 55%), hsl(calc(var(--h) - 13) 100% 55%)); color: #fff; box-shadow: 0 8px 28px hsl(calc(var(--h) - 5) 100% 54% / 0.42); }
    .btn-run:hover:not(:disabled) { filter: brightness(1.08); }
    .btn-stop { background: hsl(calc(var(--h) + 3) 75% 13% / 0.9); border: 1px solid hsl(var(--h) 100% 64% / 0.3); color: hsl(calc(var(--h) - 6) 100% 91%); }
    .btn-stop:hover:not(:disabled) { background: hsl(calc(var(--h) + 4) 80% 22%); }

    .empty-box { border: 1px dashed hsl(var(--h) 100% 64% / 0.35); border-radius: 18px; padding: 54px 18px; text-align: center; color: hsl(calc(var(--h) + 4) 32% 57%); font-size: 0.82rem; font-weight: 600; }
    .task-box { background: hsl(calc(var(--h) + 4) 80% 8% / 0.92); border: 1px solid var(--border-card); border-radius: 18px; padding: 16px; margin-bottom: 12px; }
    .task-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; font-size: 0.9rem; font-weight: 800; color: hsl(calc(var(--h) - 4) 100% 95%); gap: 8px; flex-wrap: wrap; }
    .task-controls { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
    .t-btn { border: none; border-radius: 9px; padding: 5px 11px; font-size: 0.74rem; font-weight: 800; cursor: pointer; transition: 0.2s; display: inline-flex; align-items: center; gap: 4px; font-family: inherit; }
    .t-btn:disabled { opacity: 0.45; cursor: not-allowed; }
    .t-btn-stop { background: #4c0519; border: 1px solid #9f1239; color: #fecdd3; }
    .t-btn-stop:hover:not(:disabled) { background: #881337; }
    .t-btn-restart { background: hsl(var(--h) 82% 51% / 0.25); border: 1px solid hsl(calc(var(--h) - 4) 100% 62%); color: hsl(calc(var(--h) - 6) 100% 91%); }
    .t-btn-restart:hover:not(:disabled) { background: hsl(var(--h) 82% 51% / 0.45); }
    .t-btn-remove { background: hsl(var(--h) 68% 14%); border: 1px solid hsl(var(--h) 57% 25%); color: hsl(var(--h) 20% 65%); padding: 5px 9px; }
    .t-btn-remove:hover { color: #fff; border-color: #64748b; }
    .t-meta { background: hsl(calc(var(--h) - 4) 100% 62% / 0.08); border: 1px solid hsl(calc(var(--h) - 4) 100% 62% / 0.22); border-radius: 12px; padding: 9px 12px; margin-bottom: 9px; font-size: 0.79rem; color: hsl(calc(var(--h) + 3) 100% 93%); display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }
    .t-meta b { color: hsl(calc(var(--h) - 8) 100% 81%); }
    .task-lesson-counter { display: flex; justify-content: space-between; align-items: center; background: hsl(calc(var(--h) - 4) 100% 62% / 0.1); border: 1px solid hsl(calc(var(--h) - 4) 100% 62% / 0.28); border-radius: 11px; padding: 7px 12px; margin-bottom: 9px; font-size: 0.82rem; font-weight: 800; color: hsl(calc(var(--h) - 3) 100% 95%); }
    .task-lesson-counter .sub-tag { color: hsl(calc(var(--h) - 12) 100% 68%); font-size: 0.76rem; font-weight: 700; }
    .status-badge { background: hsl(var(--h) 78% 27%); border: 1px solid hsl(calc(var(--h) + 4) 74% 40%); color: hsl(calc(var(--h) - 6) 100% 91%); font-size: 0.74rem; font-weight: 700; padding: 3px 11px; border-radius: 999px; white-space: nowrap; }
    .status-badge.active { background: hsl(var(--h) 82% 51%); border-color: hsl(calc(var(--h) - 4) 100% 62%); color: #fff; box-shadow: 0 0 12px var(--red-glow); }
    .progress-track { width: 100%; height: 8px; background: hsl(var(--h) 68% 14%); border-radius: 999px; overflow: hidden; margin-bottom: 10px; }
    .progress-fill { height: 100%; width: 0%; background: linear-gradient(90deg, hsl(var(--h) 88% 52%), hsl(calc(var(--h) - 15) 100% 54%)); border-radius: 999px; transition: width 0.25s ease; }
    .log-stream { background: var(--bg-log); border: 1px solid hsl(var(--h) 64% 18%); border-radius: 12px; padding: 10px; max-height: 170px; overflow-y: auto; font-size: 0.82rem; line-height: 1.6; color: hsl(calc(var(--h) + 3) 100% 95%); direction: rtl; text-align: right; }
    .log-line { padding: 1px 0; white-space: pre-wrap; word-break: break-word; }

    /* admin panel */
    .admin-box { display: none; margin-top: 22px; background: var(--bg-card); border: 1px solid var(--border-card); border-radius: 24px; padding: 20px; }
    .admin-box.open { display: block; }
    .stats-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; margin-bottom: 14px; }
    .stat-item { background: hsl(var(--h) 81% 10%); border: 1px solid hsl(var(--h) 61% 23%); border-radius: 14px; padding: 12px 8px; text-align: center; }
    .stat-num { font-size: 1.25rem; font-weight: 900; color: hsl(calc(var(--h) - 4) 100% 62%); }
    .stat-lbl { font-size: 0.72rem; color: var(--text-muted); margin-top: 2px; }
    .users-table-wrap { max-height: 180px; overflow-y: auto; border-radius: 12px; border: 1px solid hsl(var(--h) 61% 23%); background: hsl(calc(var(--h) + 3) 85% 8%); }
    table { width: 100%; border-collapse: collapse; font-size: 0.76rem; }
    th, td { padding: 7px 8px; border-bottom: 1px solid hsl(var(--h) 64% 18%); text-align: right; color: hsl(var(--h) 32% 91%); }
    th { background: hsl(var(--h) 73% 16%); color: hsl(calc(var(--h) - 12) 100% 68%); position: sticky; top: 0; }
    .admin-controls-section { background: hsl(var(--h) 81% 10%); border: 1px solid hsl(var(--h) 61% 23%); border-radius: 14px; padding: 12px; margin-top: 12px; }

    .range-single { display: grid; grid-template-columns: 1fr; }
    .range-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; }
    .range-col { background: hsl(var(--h) 81% 10%); border: 1px solid hsl(var(--h) 61% 23%); border-radius: 14px; padding: 10px 8px; }
    .range-single .range-col { display: grid; grid-template-columns: 1fr 1fr; gap: 4px 10px; }
    .range-single .range-title { grid-column: 1 / -1; }
    .range-title { font-size: 0.78rem; font-weight: 800; color: hsl(calc(var(--h) - 4) 100% 95%); margin-bottom: 8px; text-align: center; }
    .range-title small { color: hsl(calc(var(--h) + 4) 32% 57%); font-weight: 700; }
    .range-lbl { display: block; font-size: 0.68rem; font-weight: 700; color: hsl(calc(var(--h) + 3) 33% 66%); margin: 4px 2px 3px; text-align: right; }
    .range-in { height: 40px; text-align: center; padding: 6px 4px; font-size: 0.9rem; font-weight: 800; }
    .range-in.bad { border-color: #f43f5e; box-shadow: 0 0 0 2px rgba(244, 63, 94, 0.25); }
    .footer { text-align: center; margin-top: 34px; font-size: 0.85rem; color: hsl(var(--h) 29% 51%); font-weight: 700; }
    .footer b { color: hsl(calc(var(--h) - 4) 100% 62%); }

    @media (max-width: 900px) {
      .hero { grid-template-columns: 1fr; padding: 28px 20px; gap: 28px; border-radius: 30px; }
      .grid-main { grid-template-columns: 1fr; }
      .nav { padding: 12px 14px; }
      .tabs { width: 100%; }
      .tab-btn { flex: 1; padding: 11px 10px; }
      .stats-grid { grid-template-columns: 1fr; }
    }
    @media (max-width: 520px) {
      .account-row { grid-template-columns: 1fr 1fr; }
      .account-row .btn-icon-danger { grid-column: 1 / -1; width: 100%; height: 36px; }
      .actions { grid-template-columns: 1fr; }
      .card { padding: 20px 16px; }
    }
  </style>
  <script>try{var __t=localStorage.getItem('fox_theme_h');if(__t){document.documentElement.style.setProperty('--h',__t);}}catch(e){}</script>
</head>
<body>
  <canvas id="snowCanvas"></canvas>
  <div class="page">

    <div class="announce" id="announceBar">حل واقعي ويحل الدروس داخلياً، وليس وهمي وآمن</div>

    <div class="wrap">
      <div class="nav">
        <div class="brand">
          <div class="brand-logo">⚡</div>
          <div class="brand-text">
            <div class="brand-name">FOX</div>
            <div class="brand-sub">QUREO · SOLVER</div>
          </div>
        </div>
        <div class="nav-actions">
          {% if role in ['admin', 'owner'] %}
            <button type="button" class="nav-pill primary" onclick="toggleAdminPanel()">⚙️ {% if role == 'owner' %}لوحة تحكم المالك{% else %}لوحة تحكم الأدمن{% endif %}</button>
          {% else %}
            <span class="nav-pill primary">الفرص المتبقية <b id="headerUses">{{ uses_left }}</b> 💎</span>
            <span class="nav-pill" id="accountTimerWrap" style="display:none">الوقت المتبقي <b id="accountTimer">--:--:--</b> ⏳</span>
          {% endif %}
          <span class="nav-pill">متصل <span class="dot"></span></span>
          <a class="nav-pill" href="https://t.me/qureosolver_team" target="_blank">↗ Telegram</a>
          <a class="nav-pill" href="/logout" style="color:hsl(calc(var(--h) - 8) 100% 81%);">خروج ✕</a>
        </div>
      </div>

    {% if role in ['admin', 'owner'] %}
    <div id="adminPanel" class="admin-box">
      <div class="stats-grid">
        <div class="stat-item"><div id="stTotalUsers" class="stat-num">0</div><div class="stat-lbl">إجمالي الحسابات المسجلة</div></div>
        <div class="stat-item"><div id="stActiveStudents" class="stat-num">0</div><div class="stat-lbl">الطلاب النشطون</div></div>
        <div class="stat-item"><div id="stTotalSolves" class="stat-num">0</div><div class="stat-lbl">إجمالي عمليات الحل معا</div></div>
      </div>

      <div style="margin-bottom: 14px;">
        <div style="display:flex; justify-content:space-between; align-items:center; gap:6px; flex-wrap:wrap; margin-bottom:6px;">
          <span style="font-weight:800; font-size:0.85rem; color:hsl(calc(var(--h) - 12) 100% 68%);">🎁 سجل مستخدمي دخول المستخدم:</span>
          <input type="text" id="searchFreePhone" class="control" oninput="filterFreeUsersTable()" placeholder="🔍 بحث برقم الهاتف أو الاسم..." style="height:32px; font-size:0.76rem; width:190px; padding:4px 10px;">
        </div>
        <div class="users-table-wrap" style="max-height:210px; margin-top:6px;">
          <table>
            <thead><tr><th>الاسم</th><th>رقم الهاتف</th><th>باسورد الدخول</th><th>IP الجهاز</th><th>الفرص (المستخدمة / المتبقية)</th><th>التحكم</th></tr></thead>
            <tbody id="freeUsersTableBody"><tr><td colspan="6" style="text-align:center;color:hsl(var(--h) 20% 65%);">جاري التحميل...</td></tr></tbody>
          </table>
        </div>
      </div>

      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
        <span style="font-weight:800; font-size:0.85rem; color:hsl(calc(var(--h) - 12) 100% 68%);">👥 سجل الطلاب المسجلين بالمنصة وحلولهم:</span>
        <button type="button" onclick="clearRegisteredUsers()" style="background:hsl(calc(var(--h) + 4) 74% 40%);color:hsl(calc(var(--h) - 6) 100% 91%);border:none;border-radius:6px;padding:4px 10px;cursor:pointer;font-size:0.75rem;font-weight:700;">🗑️ مسح سجل الطلاب</button>
      </div>
      <div class="users-table-wrap">
        <table>
          <thead><tr><th>اسم الطالب</th><th>رقم / كود الطالب</th><th>باسورد الطالب</th><th>كود الدخول المستخدم</th><th>اسم القائم بالحل</th><th>رقم الهاتف</th><th>باسورد الدخول</th><th>عدد مرات الحل</th><th>آخر نشاط</th></tr></thead>
          <tbody id="usersTableBody"><tr><td colspan="9" style="text-align:center;color:hsl(var(--h) 20% 65%);">جاري التحميل...</td></tr></tbody>
        </table>
      </div>
      
      {% if role == 'owner' %}
      <div class="admin-controls-section" style="margin-bottom: 12px;">
        <div style="font-weight:800; font-size:0.85rem; margin-bottom:6px; color:hsl(calc(var(--h) - 12) 100% 68%);">👑 تغيير بيانات دخول المالك:</div>
        <div style="display:grid; grid-template-columns: 1fr 1fr; gap:6px; margin-bottom:6px;">
          <input type="text" id="newOwnerUser" class="control" placeholder="اسم المستخدم الجديد..." style="height:38px; font-size:0.8rem;">
          <input type="password" id="newOwnerPass" class="control" placeholder="كلمة المرور الجديدة..." style="height:38px; font-size:0.8rem;">
        </div>
        <button type="button" class="btn btn-run" onclick="changeOwnerCredentials()" style="width:100%; height:38px; font-size:0.8rem;">تحديث بيانات المالك</button>
      </div>

      <div class="admin-controls-section" style="margin-bottom: 12px;">
        <div style="font-weight:800; font-size:0.85rem; margin-bottom:6px; color:hsl(calc(var(--h) - 12) 100% 68%);">🛡️ إضافة أدمن جديد (اسم مستخدم وكلمة مرور):</div>
        <div style="display:grid; grid-template-columns: 1fr 1fr 1fr; gap:6px; margin-bottom:8px;">
          <input type="text" id="newAdminUser" class="control" placeholder="اسم المستخدم..." style="height:38px; font-size:0.8rem;">
          <input type="password" id="newAdminPass" class="control" placeholder="كلمة المرور..." style="height:38px; font-size:0.8rem;">
          <input type="text" id="newAdminName" class="control" placeholder="اسم/صفة الأدمن..." style="height:38px; font-size:0.8rem;">
        </div>
        <button type="button" class="btn btn-run" onclick="addNewAdminAccount()" style="width:100%; height:38px; font-size:0.8rem; background:linear-gradient(90deg, hsl(calc(var(--h) + 4) 74% 40%), hsl(var(--h) 82% 51%));">إضافة حساب الأدمن</button>
        
        <div class="users-table-wrap" style="max-height:120px; margin-top:10px;">
          <table>
            <thead><tr><th>اسم المستخدم</th><th>صفة الأدمن</th><th>إجراء</th></tr></thead>
            <tbody id="adminCodesTableBody"><tr><td colspan="3" style="text-align:center;color:hsl(var(--h) 20% 65%);">جاري التحميل...</td></tr></tbody>
          </table>
        </div>
      </div>
      {% else %}
      <div class="admin-controls-section" style="margin-bottom: 12px;">
        <div style="font-weight:800; font-size:0.85rem; margin-bottom:6px; color:hsl(calc(var(--h) - 12) 100% 68%);">🛡️ تغيير بيانات دخول الأدمن الخاص بي:</div>
        <div style="display:grid; grid-template-columns: 1fr 1fr; gap:6px; margin-bottom:6px;">
          <input type="text" id="myNewAdminUser" class="control" placeholder="اسم المستخدم الجديد..." style="height:38px; font-size:0.8rem;">
          <input type="password" id="myNewAdminPass" class="control" placeholder="كلمة المرور الجديدة..." style="height:38px; font-size:0.8rem;">
        </div>
        <button type="button" class="btn btn-run" onclick="changeMyAdminCredentials()" style="width:100%; height:38px; font-size:0.8rem; background:linear-gradient(90deg, hsl(calc(var(--h) + 4) 74% 40%), hsl(var(--h) 82% 51%));">تحديث بياناتي</button>
      </div>
      {% endif %}

      <div class="admin-controls-section">
        <div style="font-weight:800; font-size:0.85rem; margin-bottom:6px; color:hsl(calc(var(--h) - 12) 100% 68%);">إدارة أكواد الطلاب (عدد مرات الحل، الفرص المستخدمة والمتبقية، وزر VIP):</div>
        <div style="display:grid; grid-template-columns: 2fr 1fr auto; gap:6px; margin-bottom:10px; align-items: center;">
          <input type="text" id="newStudentCode" class="control" placeholder="fox-12345" style="height:38px; font-size:0.8rem;">
          <input type="number" id="newStudentUses" class="control" value="1" min="1" placeholder="عدد الفرص" style="height:38px; font-size:0.8rem; text-align:center;">
          <label style="display:flex;align-items:center;gap:5px;font-size:.75rem"><input type="checkbox" id="newStudentUnlimitedUses"> فرص لا نهائية</label>
          <input type="number" id="newStudentDuration" class="control" value="30" min="1" placeholder="المدة" style="height:38px; font-size:0.8rem; text-align:center; margin-top:6px;">
          <select id="newStudentUnit" class="control" style="height:38px;font-size:.8rem;margin-top:6px"><option value="minutes">دقائق</option><option value="hours">ساعات</option><option value="days" selected>أيام</option><option value="months">شهور</option><option value="years">سنين</option></select>
          <label style="display:flex;align-items:center;gap:5px;font-size:.75rem"><input type="checkbox" id="newStudentUnlimited"> مدة لا نهائية</label>
          <label style="display:flex;align-items:center;gap:5px;font-size:.75rem"><input type="checkbox" id="newStudentPermanentUses"> فرص دائمة</label>
          <div style="display:flex; align-items:center; gap:4px; font-size:0.75rem; color:hsl(calc(var(--h) - 12) 100% 68%); white-space:nowrap;">
            <input type="checkbox" id="newStudentVip" style="width:16px; height:16px;"> ⭐ VIP
          </div>
        </div>
        <button type="button" class="btn btn-run" onclick="addNewCode()" style="width:100%; height:38px; font-size:0.8rem; margin-bottom:12px;">إضافة كود جديد</button>
        
        <div style="margin-bottom:8px;">
          <input type="text" id="searchStudentCode" class="control" oninput="filterStudentCodesTable()" placeholder="🔍 بحث لإيجاد الكود في أكواد الطلاب..." style="height:34px; font-size:0.78rem; padding:4px 12px;">
        </div>
        <div class="users-table-wrap" style="max-height:180px;">
          <table>
            <thead><tr><th>الكود</th><th>الحالة</th><th>المدة</th><th>الحساب الذي فعّله</th><th>الهاتف</th><th>الفرص المستخدمة / المتبقية</th><th>كلمة المرور</th><th>إجراء</th></tr></thead>
            <tbody id="codesTableBody"><tr><td colspan="8" style="text-align:center;color:hsl(var(--h) 20% 65%);">جاري التحميل...</td></tr></tbody>
          </table>
        </div>
      </div>
    </div>
    {% endif %}

      {% if role == 'free' %}
      <div class="card" style="margin-bottom:14px;">
        <div class="card-head"><div><h2>تفعيل كود FOX</h2><div class="sub">أدخل الكود الذي استلمته من المالك أو الأدمن لإضافة الفرص والصلاحية.</div></div></div>
        <div style="display:flex;gap:8px;flex-wrap:wrap"><input id="redeemActivationCode" class="control" placeholder="fox-12345" style="flex:1;min-width:160px"><button class="btn btn-run" type="button" onclick="redeemActivationCode()">تفعيل الكود</button></div>
        <div id="redeemMessage" style="margin-top:8px;font-size:.82rem"></div>
      </div>
      {% endif %}
      <div class="hero">
        <div class="hero-text">
          <div class="eyebrow">
            <span class="line"></span>
            <b>FOX ENGINE 2.0</b>
            <span>حل ذكي · سريع · آمن</span>
          </div>
          <h1>خلّص كورسك<br><span class="grad">من غير ما تلمسه.</span></h1>
          <p class="lead">اكتب كود الطالب وكلمة السر. المحرك الجديد بيقرأ الأسئلة ويستخرج الإجابات أثناء الحل، وتشوف كل خطوة لحظة بلحظة.</p>
          <div class="hero-btns">
            <button type="button" class="hbtn primary" onclick="goTab('solve')">ابدأ الحل ⚡</button>
            <button type="button" class="hbtn" onclick="goTab('monitor')">متابعة الحل 📊</button>
          </div>
          <div class="hero-points">
            <span><b>01</b>بدون تعقيد</span>
            <span><b>02</b>متابعة لحظية</span>
            <span><b>03</b>تشغيل موثوق</span>
          </div>
        </div>

        <div class="live">
          <div class="live-top">
            <span class="sx">FOX / 2026</span>
            <span class="lv"><i></i>LIVE SYSTEM</span>
          </div>
          <div class="live-title">
            <span>النظام شغال بكامل طاقته</span>
            <h3>جاهز نبدأ؟</h3>
          </div>
          <div class="live-row"><span class="lbl">جاري حلها الآن</span><span class="num" id="liveRunning">0</span></div>
          <div class="live-row"><span class="lbl">تم الانتهاء منها</span><span class="num" id="liveDone">0</span></div>
          <div class="live-row"><span class="lbl">الفرص المتبقية</span><span class="num" id="liveUses">{% if role in ['admin', 'owner'] %}∞{% else %}{{ uses_left }}{% endif %}</span></div>
          <div class="live-row small"><span class="lbl">إجمالي الحسابات بالشاشة</span><span class="num" id="liveTotal">0</span></div>
        </div>
      </div>

      <div class="tabs-wrap">
        <div class="tabs">
          <button type="button" class="tab-btn active" data-tab="solve" onclick="goTab('solve')">حل جديد ✨</button>
          <button type="button" class="tab-btn" data-tab="monitor" onclick="goTab('monitor')">المتابعة 📊</button>
        </div>
      </div>

      <div class="grid-main">
        <div class="card" id="solveCard">
          <div class="card-head">
            <div>
              <h2>ابدأ حل جديد</h2>
              <div class="sub">أدخل الحسابات واختار السنة.</div>
            </div>
          </div>

          <div class="field">
            <label>أكواد وكلمات مرور الطلاب:</label>
            <div id="accountsContainer"></div>
            <button type="button" class="btn-add" onclick="addAccountRow()">＋ إضافة خانة حساب أخرى</button>
          </div>

          <div class="field">
            <span class="field-label">اختار السنة</span>
            <div class="year-tiles">
              <button type="button" class="tile active" data-grade="grade1" onclick="pickGrade('grade1')">أولى ثانوي</button>
              <button type="button" class="tile" data-grade="grade2" onclick="pickGrade('grade2')">تانية ثانوي</button>
            </div>
            <select id="gradeLevel" class="sr-hidden" onchange="updateSubjectOptions()">
              <option value="grade1" selected>الصف الأول الثانوي</option>
              <option value="grade2">الصف الثاني الثانوي</option>
            </select>
          </div>

          <div class="field">
            <span class="field-label">المسار</span>
            <div class="chips" id="trackChips">
              <button type="button" class="chip active" data-track="general" onclick="pickTrack('general')">عام (عربي)</button>
              <button type="button" class="chip" data-track="azhar" onclick="pickTrack('azhar')">أزهر (عربي)</button>
              <button type="button" class="chip" data-track="languages" onclick="pickTrack('languages')">لغات (English)</button>
            </div>
            <select id="track" class="sr-hidden">
              <option value="general">عام (عربي)</option>
              <option value="azhar">أزهر (عربي)</option>
              <option value="languages">لغات (English)</option>
            </select>
          </div>

          <div class="field">
            <label for="subject">المادة</label>
            <select id="subject" class="control" >
              <option value="js">JavaScript</option>
              <option value="py">Python</option>
              <option value="fin">الثقافة المالية</option>
              <option value="all">جميع المواد</option>
            </select>
          </div>

          <div class="field" id="rangeField" style="display:none;">
            <div id="rangeBox" style="display:none;"></div>
          </div>

          <div class="actions">
            <button id="startBtn" class="btn btn-run" onclick="startAllSolves()">▶️ تشغيل وإضافة للحل معاً</button>
            <button id="stopBtn" class="btn btn-stop" onclick="stopAllSolves()" disabled>⛔ إيقاف الكل</button>
          </div>
        </div>

        <div class="card" id="monitorCard">
          <div class="card-head">
            <div>
              <h2>حلّك الحالي</h2>
              <div class="sub">الكونسول بيتحدث لوحده.</div>
            </div>
            <button type="button" id="clearFinishedBtn" class="pill-btn" style="display:none; font-size:0.72rem; padding:5px 12px;" onclick="clearFinishedTasks()">🧹 مسح المنتهي</button>
          </div>
          <div id="tasksContainer"><div id="emptyTasksMsg" class="empty-box">ابدأ حل جديد — تقدمك هيظهر هنا.</div></div>
        </div>
      </div>

      <div class="footer">Developed by <b>FOX</b></div>
    </div>
  </div>

  <script>
    (function initStars() {
      const canvas = document.getElementById('snowCanvas');
      const ctx = canvas.getContext('2d');
      let width = canvas.width = window.innerWidth;
      let height = canvas.height = window.innerHeight;
      const count = Math.min(140, Math.floor((width * height) / 9000));
      const stars = Array.from({ length: count }, () => ({
        x: Math.random() * width, y: Math.random() * height,
        r: Math.random() * 1.3 + 0.3, a: Math.random() * 0.6 + 0.15,
        s: Math.random() * 0.02 + 0.004, d: Math.random() > 0.5 ? 1 : -1,
        blue: Math.random() > 0.8
      }));
      let hh = 215;
      function readH() { hh = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--h')) || 215; }
      readH(); window.addEventListener('foxtheme', readH);
      window.addEventListener('resize', () => {
        width = canvas.width = window.innerWidth;
        height = canvas.height = window.innerHeight;
      });
      function animateStars() {
        ctx.clearRect(0, 0, width, height);
        for (const st of stars) {
          st.a += st.s * st.d;
          if (st.a > 0.85) st.d = -1;
          if (st.a < 0.1) st.d = 1;
          ctx.beginPath(); ctx.arc(st.x, st.y, st.r, 0, Math.PI * 2);
          ctx.fillStyle = st.blue ? `hsla(${hh}, 100%, 66%, ${st.a})` : `rgba(255, 255, 255, ${st.a * 0.7})`;
          ctx.fill();
        }
        requestAnimationFrame(animateStars);
      }
      animateStars();
    })();

    function goTab(name) {
      document.querySelectorAll('.tab-btn').forEach(b => b.classList.toggle('active', b.dataset.tab === name));
      const el = document.getElementById(name === 'monitor' ? 'monitorCard' : 'solveCard');
      if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }

    function pickGrade(val) {
      document.getElementById('gradeLevel').value = val;
      document.querySelectorAll('.tile').forEach(t => t.classList.toggle('active', t.dataset.grade === val));
      updateSubjectOptions();
    }

    function pickTrack(val) {
      document.getElementById('track').value = val;
      document.querySelectorAll('#trackChips .chip').forEach(c => c.classList.toggle('active', c.dataset.track === val));
    }

    function refreshLive() {
      const boxes = document.querySelectorAll('#tasksContainer .task-box');
      let run = 0, done = 0;
      boxes.forEach(b => { if (b.dataset.running === 'true') run++; else done++; });
      const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
      set('liveRunning', run);
      set('liveDone', done);
      set('liveTotal', run + done);
      const hu = document.getElementById('headerUses');
      if (hu) set('liveUses', hu.textContent);
    }
    window.addEventListener('DOMContentLoaded', () => {
      const tc = document.getElementById('tasksContainer');
      if (tc) new MutationObserver(refreshLive).observe(tc, { childList: true, subtree: true, attributes: true, attributeFilter: ['data-running'] });
      const hu = document.getElementById('headerUses');
      if (hu) new MutationObserver(refreshLive).observe(hu, { childList: true, characterData: true, subtree: true });
      refreshLive();
    });

    let activeTaskIds = [];
    let pollTimer = null;
    let accountsList = [{ id: '', password: '' }];

    function renderAccounts() {
      const container = document.getElementById('accountsContainer');
      container.innerHTML = accountsList.map((acc, idx) => `
        <div class="account-row">
          <input type="text" placeholder="كود الطالب (ID)" value="${escapeHtml(acc.id)}" oninput="updateAcc(${idx}, 'id', this.value)" autocomplete="off">
          <input type="password" placeholder="كلمة المرور (Password)" value="${escapeHtml(acc.password)}" oninput="updateAcc(${idx}, 'password', this.value)" autocomplete="off">
          <button type="button" class="btn-icon-danger" onclick="removeAcc(${idx})" title="حذف">✕</button>
        </div>
      `).join('');
    }

    function addAccountRow() { accountsList.push({ id: '', password: '' }); renderAccounts(); }
    function removeAcc(idx) {
      if (accountsList.length > 1) { accountsList.splice(idx, 1); } else { accountsList[0] = { id: '', password: '' }; }
      renderAccounts();
    }
    function updateAcc(idx, field, val) { accountsList[idx][field] = val.trim(); }

    const RANGE_LIMITS = { grade1: { js: 42 }, grade2: { js: 54, py: 25, fin: 134 } };
    const RANGE_NAMES = { js: 'JavaScript', py: 'Python', fin: 'الثقافة المالية' };
    let rangeState = {};

    function currentRangeKeys() {
      const grade = document.getElementById('gradeLevel').value;
      const subject = document.getElementById('subject').value;
      if (grade === 'grade1') return ['js'];
      return subject === 'all' ? ['js', 'py', 'fin'] : [subject];
    }

    function renderRanges() {
      const box = document.getElementById('rangeBox');
      if (!box) return;
      const grade = document.getElementById('gradeLevel').value;
      const keys = currentRangeKeys();
      box.className = keys.length > 1 ? 'range-grid' : 'range-single';
      box.innerHTML = keys.map(k => {
        const mx = RANGE_LIMITS[grade][k];
        const st = rangeState[grade + ':' + k] || { from: 1, to: mx };
        return `
          <div class="range-col">
            <div class="range-title">${RANGE_NAMES[k]} <small>(1 - ${mx})</small></div>
            <div>
              <label class="range-lbl" for="rf_${k}">من فصل</label>
              <input type="number" inputmode="numeric" class="control range-in" id="rf_${k}" min="1" max="${mx}" value="${st.from}" oninput="onRangeInput('${k}')" onblur="fixRange('${k}')">
            </div>
            <div>
              <label class="range-lbl" for="rt_${k}">إلى فصل</label>
              <input type="number" inputmode="numeric" class="control range-in" id="rt_${k}" min="1" max="${mx}" value="${st.to}" oninput="onRangeInput('${k}')" onblur="fixRange('${k}')">
            </div>
          </div>`;
      }).join('');
    }

    function readRange(k) {
      const grade = document.getElementById('gradeLevel').value;
      const mx = RANGE_LIMITS[grade][k];
      const f = parseInt(document.getElementById('rf_' + k).value, 10);
      const t = parseInt(document.getElementById('rt_' + k).value, 10);
      const bad = isNaN(f) || isNaN(t) || f < 1 || t < 1 || f > mx || t > mx || f > t;
      return { from: f, to: t, max: mx, bad: bad };
    }

    function onRangeInput(k) {
      const grade = document.getElementById('gradeLevel').value;
      const r = readRange(k);
      if (!isNaN(r.from) && !isNaN(r.to)) rangeState[grade + ':' + k] = { from: r.from, to: r.to };
      document.getElementById('rf_' + k).classList.toggle('bad', r.bad);
      document.getElementById('rt_' + k).classList.toggle('bad', r.bad);
    }

    function fixRange(k) {
      const grade = document.getElementById('gradeLevel').value;
      const mx = RANGE_LIMITS[grade][k];
      const fEl = document.getElementById('rf_' + k);
      const tEl = document.getElementById('rt_' + k);
      let f = parseInt(fEl.value, 10);
      let t = parseInt(tEl.value, 10);
      if (isNaN(f)) f = 1;
      if (isNaN(t)) t = mx;
      f = Math.min(Math.max(f, 1), mx);
      t = Math.min(Math.max(t, 1), mx);
      fEl.value = f;
      tEl.value = t;
      onRangeInput(k);
    }

    function collectRanges() {
      const ranges = {};
      const grade = document.getElementById('gradeLevel').value;
      const sub = document.getElementById('subject').value;
      const keys = (grade === 'grade1') ? ['js'] : (sub === 'all' ? ['js', 'py', 'fin'] : [sub]);
      for (const k of keys) {
        const mx = RANGE_LIMITS[grade][k];
        ranges[k] = { from: 1, to: mx };
      }
      return { ranges: ranges };
    }

    function updateSubjectOptions() {
      updateSubjectOptionsBase();
      renderRanges();
    }

    function updateSubjectOptionsBase() {
      const grade = document.getElementById('gradeLevel').value;
      const subSelect = document.getElementById('subject');
      if (grade === 'grade1') {
        subSelect.innerHTML = `<option value="js">JavaScript فقط</option>`;
      } else {
        subSelect.innerHTML = `
          <option value="js">JavaScript</option>
          <option value="py">Python</option>
          <option value="fin">الثقافة المالية</option>
          <option value="all">جميع المواد (حل في نفس الوقت)</option>
        `;
      }
    }

    function getVisitorId() {
      let vid = localStorage.getItem('fox_visitor_id');
      if (!vid) { vid = 'v_' + Math.random().toString(36).slice(2) + Date.now().toString(36); localStorage.setItem('fox_visitor_id', vid); }
      return vid;
    }

    async function clearRegisteredUsers() {
      if (!confirm("هل أنت متأكد من مسح جميع سجلات الطلاب المسجلين؟")) return;
      try {
        const res = await fetch('/api/clear_registered_users', { method: 'POST' });
        if (res.ok) { loadStats(); alert('تم مسح السجل بنجاح'); }
        else { alert('فشل مسح السجل'); }
      } catch (e) {}
    }

    let cachedFreeUsers = [];
    let cachedStudentCodes = [];
    let cachedActivationHistory = [];

    function renderFreeUsersRows() {
      const freeTbody = document.getElementById('freeUsersTableBody');
      if (!freeTbody) return;
      const q = (document.getElementById('searchFreePhone')?.value || '').trim().toLowerCase();
      const filtered = cachedFreeUsers.filter(f => !q || (f.phone || '').toLowerCase().includes(q) || (f.name || '').toLowerCase().includes(q) || (f.ip || '').toLowerCase().includes(q));
      if (!filtered.length) {
        freeTbody.innerHTML = '<tr><td colspan="6" style="text-align:center;color:hsl(var(--h) 20% 65%);">لا توجد نتائج مطابقة</td></tr>';
        return;
      }
      freeTbody.innerHTML = filtered.map(f => {
        let statusHtml = f.is_vip ? '<span style="color:#facc15;font-weight:800;">⭐ VIP (∞)</span>' : `<b>${f.uses_left}</b> متبقية (${f.used_uses} مستخدمة / ${f.initial_uses} إجمالي)`;
        if (f.is_banned) statusHtml += ' <span style="background:#9f1239;color:#fff;padding:1px 5px;border-radius:4px;font-size:0.65rem;">🚫 محظور</span>';
        if (f.is_deleted) statusHtml += ' <span style="background:#475569;color:#fff;padding:1px 5px;border-radius:4px;font-size:0.65rem;">🗑️ محذوف</span>';

        const ipDisplay = f.is_deleted ? `<span style="color:#64748b;text-decoration:line-through;">${escapeHtml(f.deleted_ip || 'لا يوجد')}</span>` : (escapeHtml(f.ip || 'غير مرتبط'));

        let btns = `
          <button type="button" onclick="editFreeUses('${escapeHtml(f.phone)}', ${f.uses_left})" style="background:hsl(var(--h) 25% 27%);color:#fff;border:none;border-radius:4px;padding:2px 5px;cursor:pointer;font-size:0.68rem;margin:1px;" title="تعديل الفرص">✏️ فرص</button>
          <button type="button" onclick="freeAction('${escapeHtml(f.phone)}', 'toggle_vip')" style="background:${f.is_vip ? '#ca8a04' : 'hsl(calc(var(--h) + 6) 83% 53%)'};color:#fff;border:none;border-radius:4px;padding:2px 5px;cursor:pointer;font-size:0.68rem;margin:1px;" title="VIP لا نهائي">${f.is_vip ? 'إلغاء VIP' : '⭐ VIP'}</button>
          <button type="button" onclick="freeAction('${escapeHtml(f.phone)}', 'zero_uses')" style="background:hsl(var(--h) 82% 51%);color:#fff;border:none;border-radius:4px;padding:2px 5px;cursor:pointer;font-size:0.68rem;margin:1px;" title="تصفير الفرص">تصفير</button>
          <button type="button" onclick="freeAction('${escapeHtml(f.phone)}', 'reset_ip')" style="background:hsl(calc(var(--h) - 15) 98% 39%);color:#fff;border:none;border-radius:4px;padding:2px 5px;cursor:pointer;font-size:0.68rem;margin:1px;" title="فك ربط IP الجهاز">فك IP</button>
        `;
        if (f.is_deleted) {
          btns += `<button type="button" onclick="freeAction('${escapeHtml(f.phone)}', 'restore')" style="background:#15803d;color:#fff;border:none;border-radius:4px;padding:2px 5px;cursor:pointer;font-size:0.68rem;margin:1px;" title="إرجاع الحساب القديم">♻️ إرجاع</button>`;
        }
        btns += `<button type="button" onclick="freeAction('${escapeHtml(f.phone)}', 'permanent_delete')" style="background:#be123c;color:#fff;border:none;border-radius:4px;padding:2px 5px;cursor:pointer;font-size:0.68rem;margin:1px;" title="حذف الحساب وكل آثاره وإتاحة التسجيل من جديد">🗑️ حذف الحساب</button>`;
        if (f.is_banned) {
          btns += `<button type="button" onclick="freeAction('${escapeHtml(f.phone)}', 'unban')" style="background:#0d9488;color:#fff;border:none;border-radius:4px;padding:2px 5px;cursor:pointer;font-size:0.68rem;margin:1px;" title="فك حظر">🔓 فك حظر</button>`;
        } else {
          btns += `<button type="button" onclick="freeAction('${escapeHtml(f.phone)}', 'ban')" style="background:#881337;color:#fecdd3;border:none;border-radius:4px;padding:2px 5px;cursor:pointer;font-size:0.68rem;margin:1px;" title="حظر">🚫 حظر</button>`;
        }

        return `
          <tr style="${f.is_deleted ? 'opacity:0.75;background:hsl(calc(var(--h) + 7) 47% 11% / 0.5);' : ''}">
            <td>${escapeHtml(f.name)}</td>
            <td style="font-family:monospace;">${escapeHtml(f.phone)}</td>
            <td style="font-family:monospace; color:hsl(calc(var(--h) - 12) 100% 68%);">${escapeHtml(f.password || '-')}</td>
            <td style="font-family:monospace; color:hsl(calc(var(--h) - 12) 100% 68%); font-size:0.7rem;">${ipDisplay}</td>
            <td>${statusHtml}</td>
            <td style="white-space:normal; min-width:165px;">${btns}</td>
          </tr>
        `;
      }).join('');
    }

    function filterFreeUsersTable() {
      renderFreeUsersRows();
    }

    function formatCodeDuration(c) {
      if (c.is_unlimited) return 'لا نهائية';
      const sec = Number(c.duration_seconds || 0);
      if (!sec) return 'غير محددة';
      const units = [['سنة',31536000],['شهر',2592000],['يوم',86400],['ساعة',3600],['دقيقة',60]];
      let left = sec, parts = [];
      for (const [label, size] of units) { const n = Math.floor(left / size); if (n) { parts.push(n + ' ' + label); left %= size; } }
      if (!parts.length) parts.push(left + ' ثانية');
      return parts.join(' و ');
    }

    function renderStudentCodesRows() {
      const tbody = document.getElementById('codesTableBody');
      if (!tbody) return;
      const q = (document.getElementById('searchStudentCode')?.value || '').trim().toLowerCase();
      const history = (cachedActivationHistory || []).map(h => ({...h, redeemed:!!h.redeemed_at, is_vip:h.is_vip, duration_seconds:h.duration_seconds, is_unlimited:h.is_unlimited, uses_left:h.account_remaining, used_uses:h.account_used}));
      const historyCodes = new Set(history.map(h => h.code));
      const live = (cachedStudentCodes || []).filter(c => !historyCodes.has(c.code)).map(c => ({...c, redeemed:false}));
      const allRows = [...history, ...live];
      const filtered = allRows.filter(c => !q || [c.code,c.account_name,c.account_phone,c.bound_ip].some(v => String(v||'').toLowerCase().includes(q)));
      if (!filtered.length) {
        tbody.innerHTML = '<tr><td colspan="8" style="text-align:center;color:hsl(var(--h) 20% 65%);">لا توجد أكواد أو عمليات تفعيل مطابقة</td></tr>';
        return;
      }
      tbody.innerHTML = filtered.map(c => `
        <tr>
          <td style="font-family:monospace;color:#fff;font-weight:800;">${escapeHtml(c.code)}</td>
          <td>${c.redeemed ? '<span style="color:#22c55e;font-weight:800;">تم التفعيل</span>' : (c.is_vip ? '<span style="color:#facc15;font-weight:800;">⭐ VIP</span>' : 'بانتظار التفعيل')}</td>
          <td>${escapeHtml(formatCodeDuration(c))}<div style="font-size:.68rem;opacity:.75;margin-top:3px">إصدار: ${escapeHtml(c.issued_at || '—')}<br>${c.redeemed_at ? 'تفعيل: ' + escapeHtml(c.redeemed_at) : 'لم يُفعّل'}</div></td>
          <td>${escapeHtml(c.account_name || 'لم يُستخدم بعد')}</td>
          <td style="font-family:monospace;">${escapeHtml(c.account_phone || '—')}</td>
          <td>${c.redeemed ? `${Number(c.account_used||0)} مستخدمة / ${c.is_vip ? '∞ VIP' : (c.account_remaining === null ? '∞' : Number(c.account_remaining||0)+' متبقية')}` : `${Number(c.used_uses||0)} مستخدمة / ${Number(c.uses_left||0)} متبقية`}</td>
          <td style="font-size:.75rem;">${escapeHtml(c.password_display || '—')}</td>
          <td>
            <button type="button" onclick="editCode('${escapeHtml(c.code)}', ${Number(c.uses_left||0)}, ${Number(c.is_vip||0)}, ${Number(c.duration_seconds||0)}, ${c.is_unlimited ? 1 : 0})" style="background:hsl(var(--h) 25% 27%);color:#fff;border:none;border-radius:4px;padding:2px 6px;cursor:pointer;font-size:0.7rem;">تعديل</button>
            <button type="button" onclick="deleteCode('${escapeHtml(c.code)}')" style="background:hsl(calc(var(--h) + 4) 74% 40%);color:#fff;border:none;border-radius:4px;padding:2px 6px;cursor:pointer;font-size:0.7rem;">حذف نهائي</button></td>
        </tr>
      `).join('');
    }

    function filterStudentCodesTable() {
      renderStudentCodesRows();
    }

    async function loadStats() {
      try {
        const res = await fetch('/api/stats');
        const data = await res.json();
        if(document.getElementById('stTotalUsers')) {
          document.getElementById('stTotalUsers').textContent = data.total_registered ?? 0;
          document.getElementById('stActiveStudents').textContent = data.active_students ?? 0;
          document.getElementById('stTotalSolves').textContent = data.total_solves ?? 0;
          
          cachedFreeUsers = data.free_users || [];
          renderFreeUsersRows();

          const tbody = document.getElementById('usersTableBody');
          if (!data.users || !data.users.length) { tbody.innerHTML = '<tr><td colspan="9" style="text-align:center;color:hsl(var(--h) 20% 65%);">لا يوجد مسجلون بعد</td></tr>'; }
          else { 
            tbody.innerHTML = data.users.map(u => `
              <tr>
                <td>${escapeHtml(u.student_name)}</td>
                <td style="font-family:monospace; font-weight:800; color:#fff;">${escapeHtml(u.student_id)}</td>
                <td style="font-family:monospace; color:hsl(calc(var(--h) - 12) 100% 68%); font-weight:800;">${escapeHtml(u.student_password || '-')}</td>
                <td style="font-family:monospace; color:hsl(calc(var(--h) - 17) 93% 60%);">${escapeHtml(u.access_code)}</td>
                <td style="color:#facc15; font-weight:800;">${escapeHtml(u.solver_name || '-')}</td>
                <td style="font-family:monospace; color:#34d399; font-weight:800;">${escapeHtml(u.solver_phone || '-')}</td>
                <td style="font-family:monospace; color:#f472b6; font-weight:800;">${escapeHtml(u.solver_password || '-')}</td>
                <td style="color:hsl(calc(var(--h) - 12) 100% 68%); font-weight:800; text-align:center;">${u.solves_count} مرات</td>
                <td>${escapeHtml(u.last_seen)}</td>
              </tr>
            `).join(''); 
          }
        }
      } catch (e) {}
    }

    async function editFreeUses(phoneVal, currentUses) {
      const newUses = prompt(`أدخل عدد الفرص الجديدة للمستخدم برقم (${phoneVal}):`, currentUses);
      if (newUses === null) return;
      let val = parseInt(newUses);
      if (isNaN(val)) { alert('قيمة غير صحيحة'); return; }
      try {
        const res = await fetch('/api/update_free_uses', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ phone: phoneVal, uses_left: val })
        });
        if (res.ok) { loadStats(); }
        else { alert('فشل التحديث'); }
      } catch (e) {}
    }

    async function freeAction(phoneVal, actionName) {
      const confirmMsgs = {
        'zero_uses': `هل تريد تصفير الفرص وإلغاء VIP للحساب (${phoneVal})؟`,
        'reset_ip': `هل تريد فك ربط IP الجهاز للحساب (${phoneVal})؟`,
        'permanent_delete': `حذف الحساب (${phoneVal}) نهائيًا؟ سيتم حذف الحساب وكل سجلات أكواده ونشاطه من قاعدة البيانات، وتحرير رقم الهاتف والجهاز. عند التسجيل من جديد سيبدأ بفرصة واحدة وبدون عداد وقت. لا يمكن التراجع عن ذلك.`,
        'restore': `هل تريد إرجاع الحساب المحذوف (${phoneVal}) وتشغيله مجدداً على IP الجهاز المنشئ الأول؟`,
        'ban': `هل تريد حظر رقم الهاتف (${phoneVal}) من الدخول نهائياً؟`,
        'unban': `هل تريد فك الحظر عن رقم الهاتف (${phoneVal})؟`
      };
      if (confirmMsgs[actionName] && !confirm(confirmMsgs[actionName])) return;

      try {
        const res = await fetch('/api/free_user_action', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ phone: phoneVal, action: actionName })
        });
        const data = await res.json();
        if (res.ok) {
          loadStats();
          if (data.message) alert(data.message);
        } else {
          alert('خطأ: ' + (data.error || 'فشل تنفيذ الإجراء'));
        }
      } catch (e) {
        alert('حدث خطأ في الاتصال');
      }
    }

    async function loadCodes() {
      try {
        const res = await fetch('/api/list_codes');
        if (!res.ok) return;
        const data = await res.json();
        
        if (data.role === 'owner') {
          const adminTbody = document.getElementById('adminCodesTableBody');
          if (adminTbody) {
            if (!data.admin_codes || !data.admin_codes.length) {
              adminTbody.innerHTML = '<tr><td colspan="3" style="text-align:center;color:hsl(var(--h) 20% 65%);">لا توجد حسابات أدمن مضافة</td></tr>';
            } else {
              adminTbody.innerHTML = data.admin_codes.map(a => `
                <tr>
                  <td style="font-family:monospace; color:#fff;">${escapeHtml(a.code)}</td>
                  <td>${escapeHtml(a.owner_name || 'أدمن')}</td>
                  <td>
                    <button type="button" onclick="deleteCode('${escapeHtml(a.code)}')" style="background:hsl(calc(var(--h) + 4) 74% 40%);color:hsl(calc(var(--h) - 6) 100% 91%);border:none;border-radius:4px;padding:2px 6px;cursor:pointer;font-size:0.7rem;">حذف</button>
                  </td>
                </tr>
              `).join('');
            }
          }
        }

        cachedStudentCodes = data.student_codes || [];
        cachedActivationHistory = data.activation_history || [];
        renderStudentCodesRows();
      } catch (e) {}
    }

    async function toggleCodeVip(codeVal, currentVip) {
      const nextVip = currentVip ? 0 : 1;
      try {
        const res = await fetch('/api/update_code_uses', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ code: codeVal, is_vip: nextVip })
        });
        if (res.ok) { loadCodes(); }
      } catch (e) {}
    }

    async function addNewAdminAccount() {
      const userInp = document.getElementById('newAdminUser');
      const passInp = document.getElementById('newAdminPass');
      const nameInp = document.getElementById('newAdminName');
      const userVal = (userInp ? userInp.value : '').trim();
      const passVal = (passInp ? passInp.value : '').trim();
      const nameVal = (nameInp ? nameInp.value : '').trim() || 'أدمن جديد';

      if (!userVal || !passVal) { alert('يرجى إدخال اسم المستخدم وكلمة المرور للأدمن أولاً'); return; }
      try {
        const res = await fetch('/api/add_code', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ code: userVal, password: passVal, role: 'admin', owner_name: nameVal })
        });
        const data = await res.json();
        if (res.ok) {
          if (userInp) userInp.value = '';
          if (passInp) passInp.value = '';
          if (nameInp) nameInp.value = '';
          alert('تم إضافة حساب الأدمن بنجاح!');
          loadCodes();
        } else {
          alert('خطأ: ' + (data.error || 'فشل إضافة الأدمن'));
        }
      } catch (e) {
        alert('حدث خطأ في الاتصال');
      }
    }

    async function changeMyAdminCredentials() {
      const userInp = document.getElementById('myNewAdminUser');
      const passInp = document.getElementById('myNewAdminPass');
      const newUser = userInp.value.trim();
      const newPass = passInp.value.trim();
      if (!newUser && !newPass) { alert('يرجى إدخال اسم المستخدم أو كلمة المرور الجديدة على الأقل'); return; }
      if (!confirm('هل أنت متأكد من تحديث بيانات الدخول الخاصة بك؟')) return;
      try {
        const res = await fetch('/api/change_admin_credentials', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ new_user: newUser, new_pass: newPass })
        });
        const data = await res.json();
        if (res.ok) {
          userInp.value = '';
          passInp.value = '';
          alert('تم تحديث بياناتك بنجاح! يرجى إعادة تسجيل الدخول.');
          window.location.href = '/logout';
        } else {
          alert('خطأ: ' + (data.error || 'فشل التحديث'));
        }
      } catch (e) {
        alert('حدث خطأ في الاتصال');
      }
    }

    function toggleAdminPanel() {
      const box = document.getElementById('adminPanel');
      box.classList.toggle('open');
      if (box.classList.contains('open')) { loadStats(); loadCodes(); }
    }

    async function changeOwnerCredentials() {
      const userInp = document.getElementById('newOwnerUser');
      const passInp = document.getElementById('newOwnerPass');
      const newUser = userInp.value.trim();
      const newPass = passInp.value.trim();
      if (!newUser && !newPass) { alert('يرجى إدخال اسم المستخدم أو كلمة المرور الجديدة على الأقل'); return; }
      if (!confirm('هل أنت متأكد من تحديث بيانات دخول المالك؟')) return;
      try {
        const res = await fetch('/api/change_owner_credentials', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ new_user: newUser, new_pass: newPass })
        });
        const data = await res.json();
        if (res.ok) {
          userInp.value = '';
          passInp.value = '';
          alert('تم تحديث بيانات المالك بنجاح!');
          loadCodes();
        } else {
          alert('خطأ: ' + (data.error || 'فشل التحديث'));
        }
      } catch (e) {
        alert('حدث خطأ في الاتصال');
      }
    }

    async function redeemActivationCode() {
      const input = document.getElementById('redeemActivationCode');
      const msg = document.getElementById('redeemMessage');
      const code = (input?.value || '').trim();
      if (!code) { msg.textContent = 'اكتب كود التفعيل أولاً'; return; }
      try {
        const res = await fetch('/api/redeem_code', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({code})});
        const data = await res.json();
        msg.textContent = res.ok ? 'تم تفعيل الكود وإضافة الفرص والصلاحية لحسابك.' : (data.error || 'تعذر تفعيل الكود');
        if (res.ok) { input.value=''; setTimeout(()=>location.reload(),700); }
      } catch(e) { msg.textContent = 'حدث خطأ في الاتصال'; }
    }

    async function addNewCode() {
      const codeInput = document.getElementById('newStudentCode');
      const usesInput = document.getElementById('newStudentUses');
      const vipInput = document.getElementById('newStudentVip');
      const unlimitedUsesInput = document.getElementById('newStudentUnlimitedUses');
      const durationInput = document.getElementById('newStudentDuration');
      const unitInput = document.getElementById('newStudentUnit');
      const unlimitedInput = document.getElementById('newStudentUnlimited');
      const permanentUsesInput = document.getElementById('newStudentPermanentUses');
      const codeVal = codeInput.value.trim();
      const usesVal = unlimitedUsesInput.checked ? 2147483647 : Math.max(1, parseInt(usesInput.value) || 1);
      const isVip = vipInput.checked ? 1 : 0;

      if (!codeVal) { alert('يرجى إدخال الكود أولاً'); return; }
      try {
        const res = await fetch('/api/add_code', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ code: codeVal, uses_left: usesVal, initial_uses: usesVal, is_vip: isVip, duration_value: parseInt(durationInput.value) || 1, duration_unit: unitInput.value, is_unlimited: unlimitedInput.checked ? 1 : 0, permanent_uses: permanentUsesInput.checked ? 1 : 0 })
        });
        const data = await res.json();
        if (res.ok) {
          codeInput.value = '';
          usesInput.value = '1';
          unlimitedUsesInput.checked = false;
          vipInput.checked = false;
          unlimitedInput.checked = false;
          permanentUsesInput.checked = false;
          loadCodes();
        } else {
          alert('خطأ: ' + (data.error || 'فشل الإضافة'));
        }
      } catch (e) {
        alert('حدث خطأ في الاتصال');
      }
    }

    async function editCode(codeVal, currentUses, currentVip, currentDuration, currentUnlimited) {
      const newUses = prompt(`الفرص المتبقية للحساب المرتبط بالكود (${codeVal}):`, currentUses || 0);
      if (newUses === null) return;
      const uses = parseInt(newUses, 10);
      if (!Number.isInteger(uses) || uses < 0) { alert('أدخل عدد فرص صحيحاً لا يقل عن صفر'); return; }
      const vipAnswer = prompt('VIP؟ اكتب 1 للتفعيل أو 0 للإيقاف:', currentVip ? '1' : '0');
      if (vipAnswer === null) return;
      if (!['0','1'].includes(vipAnswer.trim())) { alert('اكتب 1 أو 0 فقط'); return; }
      const unlimitedAnswer = prompt('مدة لا نهائية؟ اكتب 1 نعم أو 0 لتحديد مدة:', currentUnlimited ? '1' : '0');
      if (unlimitedAnswer === null) return;
      if (!['0','1'].includes(unlimitedAnswer.trim())) { alert('اكتب 1 أو 0 فقط'); return; }
      let seconds = 0;
      if (unlimitedAnswer.trim() === '0') {
        const value = prompt('أدخل المدة الجديدة كعدد (بالأيام/الساعات/الدقائق حسب الوحدة التالية):', currentDuration ? Math.max(1, Math.round(currentDuration / 86400)) : '30');
        if (value === null) return;
        const amount = Number(value);
        if (!Number.isFinite(amount) || amount < 0) { alert('مدة غير صحيحة'); return; }
        const unit = prompt('اختر الوحدة بكتابة واحدة من: minutes أو hours أو days أو months أو years', 'days');
        if (unit === null) return;
        const factors = {minutes:60, hours:3600, days:86400, months:2592000, years:31536000};
        if (!Object.prototype.hasOwnProperty.call(factors, unit.trim())) { alert('وحدة غير صحيحة'); return; }
        seconds = Math.floor(amount * factors[unit.trim()]);
      }
      try {
        const res = await fetch('/api/update_code_uses', {
          method: 'POST', headers: {'Content-Type':'application/json'},
          body: JSON.stringify({code:codeVal, uses_left:uses, initial_uses:uses, is_vip:Number(vipAnswer), duration_seconds:seconds, is_unlimited:Number(unlimitedAnswer), reset_duration:true})
        });
        const data = await res.json();
        if (res.ok) { alert(data.redeemed ? 'تم تحديث فرص ومدة الحساب المفعّل.' : 'تم تحديث الكود.'); loadCodes(); }
        else alert(data.error || 'فشل التعديل');
      } catch (e) { alert('حدث خطأ في الاتصال'); }
    }

    async function resetIp(codeVal) {
      if (!confirm(`هل تريد فك ربط جهاز الكود (${codeVal}) ليتمكن من العمل على جهاز جديد؟`)) return;
      try {
        const res = await fetch('/api/reset_code_ip', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ code: codeVal })
        });
        if (res.ok) { loadCodes(); alert('تم فك ربط الجهاز بنجاح'); }
        else { alert('فشل فك الربط'); }
      } catch (e) {}
    }

    async function zeroUses(codeVal) {
      if (!confirm(`هل أنت متأكد من تصفير الفرص للكود: ${codeVal}؟`)) return;
      try {
        const res = await fetch('/api/update_code_uses', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ code: codeVal, uses_left: 0 })
        });
        if (res.ok) { loadCodes(); }
      } catch (e) {}
    }

    async function deleteCode(codeVal) {
      if (!confirm(`هل أنت متأكد من حذف الكود نهائياً: ${codeVal}؟\nإذا كان الكود مفعّلاً، ستعود فرص الحساب ومدة الصلاحية وميزة VIP إلى حالتها قبل تفعيل هذا الكود، مع الحفاظ على أي أكواد أخرى مفعّلة. وإذا لم يتبقَّ أي كود بمدة، سيختفي العداد. وأي محاولة لاستخدام الكود بعد الحذف ستظهر أنه غير صحيح.`)) return;
      try {
        const res = await fetch('/api/delete_code', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ code: codeVal })
        });
        if (res.ok) { loadCodes(); }
      } catch (e) {}
    }

    function escapeHtml(str) {
      return String(str || '').replace(/[&<>"']/g, s => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[s]));
    }

    function ensurePolling() {
      if (!pollTimer && activeTaskIds.length > 0) {
        pollTimer = setInterval(pollAllStatus, 600);
      }
    }

    async function startAllSolves() {
      const validAccounts = accountsList.filter(a => a.id && a.password);
      const grade = document.getElementById('gradeLevel').value;
      const subject = document.getElementById('subject').value;
      const track = document.getElementById('track').value;
      if (!validAccounts.length) { alert('يرجى إدخال كود الطالب وكلمة المرور لحساب واحد على الأقل.'); return; }
      const formattedAccounts = validAccounts.map(a => ({ student_id: a.id, password: a.password }));
      const rangeCheck = collectRanges();
      if (rangeCheck.error) { alert(rangeCheck.error); return; }

      const startBtn = document.getElementById('startBtn');
      startBtn.disabled = true;
      try {
        const res = await fetch('/api/start_multi', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ visitor_id: getVisitorId(), accounts: formattedAccounts, grade: grade, subject: subject, track: track, ranges: rangeCheck.ranges })
        });
        const data = await res.json();
        startBtn.disabled = false;

        if (!res.ok || !data.task_ids) { 
          alert('خطأ: ' + (data.error || 'فشل بدء العمليات'));
          return; 
        }

        const emptyMsg = document.getElementById('emptyTasksMsg');
        if (emptyMsg) emptyMsg.remove();

        for (const tid of data.task_ids) {
          if (!activeTaskIds.includes(tid)) {
            activeTaskIds.push(tid);
          }
        }

        accountsList = [{ id: '', password: '' }];
        renderAccounts();

        if (document.getElementById('headerUses') && data.remaining_uses !== undefined) {
          document.getElementById('headerUses').textContent = data.remaining_uses;
        }
        document.getElementById('stopBtn').disabled = false;
        ensurePolling();
        pollAllStatus();
      } catch (err) {
        startBtn.disabled = false;
        alert('خطأ: ' + err.message);
      }
    }

    async function stopAllSolves() {
      if (!activeTaskIds.length) return;
      document.getElementById('stopBtn').disabled = true;
      await fetch('/api/stop_multi', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ task_ids: activeTaskIds }) });
      pollAllStatus();
    }

    async function stopSingleTask(tid) {
      const btn = document.querySelector(`#task-box-${tid} .t-btn-stop`);
      if (btn) btn.disabled = true;
      try {
        await fetch('/api/stop_multi', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ task_ids: [tid] })
        });
        pollAllStatus();
      } catch (e) {}
    }

    async function restartSingleTask(tid) {
      const btn = document.querySelector(`#task-box-${tid} .t-btn-restart`);
      if (btn) btn.disabled = true;
      try {
        const res = await fetch('/api/restart_task', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ task_id: tid, visitor_id: getVisitorId() })
        });
        const data = await res.json();
        if (!res.ok || !data.new_task_id) {
          if (btn) btn.disabled = false;
          alert('خطأ: ' + (data.error || 'فشل إعادة التشغيل'));
          return;
        }

        if (document.getElementById('headerUses') && data.remaining_uses !== undefined) {
          document.getElementById('headerUses').textContent = data.remaining_uses;
        }

        const oldBox = document.getElementById(`task-box-${tid}`);
        const idx = activeTaskIds.indexOf(tid);
        if (idx !== -1) {
          activeTaskIds[idx] = data.new_task_id;
        } else {
          activeTaskIds.push(data.new_task_id);
        }

        if (oldBox) {
          oldBox.id = `task-box-${data.new_task_id}`;
          oldBox.querySelector('.t-btn-stop').setAttribute('onclick', `stopSingleTask('${data.new_task_id}')`);
          oldBox.querySelector('.t-btn-stop').disabled = false;
          oldBox.querySelector('.t-btn-restart').setAttribute('onclick', `restartSingleTask('${data.new_task_id}')`);
          oldBox.querySelector('.t-btn-restart').disabled = false;
          oldBox.querySelector('.t-btn-remove').setAttribute('onclick', `removeSingleTask('${data.new_task_id}')`);
          const logStream = oldBox.querySelector('.t-logs');
          logStream.innerHTML = '';
          logStream.dataset.count = '0';
          oldBox.querySelector('.t-progress').style.width = '0%';
        }

        document.getElementById('stopBtn').disabled = false;
        ensurePolling();
        pollAllStatus();
      } catch (e) {
        if (btn) btn.disabled = false;
        alert('خطأ: ' + e.message);
      }
    }

    function removeSingleTask(tid) {
      activeTaskIds = activeTaskIds.filter(id => id !== tid);
      const box = document.getElementById(`task-box-${tid}`);
      if (box) box.remove();
      if (!activeTaskIds.length) {
        document.getElementById('tasksContainer').innerHTML = '<div id="emptyTasksMsg" class="empty-box">ابدأ حل جديد — تقدمك هيظهر هنا.</div>';
        document.getElementById('clearFinishedBtn').style.display = 'none';
      }
    }

    function clearFinishedTasks() {
      const boxes = document.querySelectorAll('.task-box');
      boxes.forEach(box => {
        if (box.dataset.running === 'false') {
          const tid = box.id.replace('task-box-', '');
          activeTaskIds = activeTaskIds.filter(id => id !== tid);
          box.remove();
        }
      });
      if (!activeTaskIds.length) {
        document.getElementById('tasksContainer').innerHTML = '<div id="emptyTasksMsg" class="empty-box">ابدأ حل جديد — تقدمك هيظهر هنا.</div>';
      }
      document.getElementById('clearFinishedBtn').style.display = 'none';
    }

    async function pollAllStatus() {
      if (!activeTaskIds.length) {
        if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
        document.getElementById('stopBtn').disabled = true;
        return;
      }
      try {
        const res = await fetch('/api/status_multi', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ task_ids: activeTaskIds }) });
        if (!res.ok) return;
        const data = await res.json();
        const tasks = data.tasks || {};
        if (document.getElementById('headerUses') && data.remaining_uses !== undefined) {
          document.getElementById('headerUses').textContent = data.remaining_uses;
        }
        let anyRunning = false;
        let anyFinished = false;
        const container = document.getElementById('tasksContainer');

        for (const tid of activeTaskIds) {
          const st = tasks[tid];
          if (!st) continue;
          if (st.running) anyRunning = true;
          else anyFinished = true;

          let box = document.getElementById(`task-box-${tid}`);
          if (!box) {
            box = document.createElement('div');
            box.id = `task-box-${tid}`;
            box.className = 'task-box';
            box.innerHTML = `
              <div class="task-header">
                <span class="t-title"></span>
                <div class="task-controls">
                  <span class="status-badge t-badge"></span>
                  <button type="button" class="t-btn t-btn-stop" onclick="stopSingleTask('${tid}')" title="إيقاف هذا الكود">⛔ إيقاف</button>
                  <button type="button" class="t-btn t-btn-restart" onclick="restartSingleTask('${tid}')" title="بدء حل جديد لهذا الكود">🔄 بدء جديد</button>
                  <button type="button" class="t-btn t-btn-remove" onclick="removeSingleTask('${tid}')" title="إخفاء">✕</button>
                </div>
              </div>
              <div class="t-meta">
                <div>🎓 <b>كود المنصة:</b> <span class="t-platform-id" style="font-family:monospace; color:#fff;"></span></div>
                <div>🛡️ <b>القائم بالحل:</b> <span class="t-login-auth" style="font-family:monospace; color:hsl(calc(var(--h) - 17) 93% 60%);"></span></div>
              </div>
              <div class="task-lesson-counter"><span class="t-counter">جاري التحضير...</span><span class="sub-tag t-sub"></span></div>
              <div class="progress-track"><div class="progress-fill t-progress" style="width: 0%"></div></div>
              <div class="log-stream t-logs" data-count="0"></div>
            `;
            container.prepend(box);
          }

          box.dataset.running = st.running ? 'true' : 'false';
          box.querySelector('.t-title').textContent = `📊 متابعة الحل (${st.student_id})`;
          box.querySelector('.t-platform-id').textContent = st.student_id || '-';
                    
          box.querySelector('.t-login-auth').textContent = st.login_auth_code || '-';

          const badgeEl = box.querySelector('.t-badge');
          badgeEl.textContent = st.badge || 'جاهز';
          badgeEl.className = `status-badge t-badge ${st.running ? 'active' : ''}`;

          const stopSingleBtn = box.querySelector('.t-btn-stop');
          if (stopSingleBtn) stopSingleBtn.disabled = !st.running;

          const removeBtn = box.querySelector('.t-btn-remove');
          if (removeBtn) removeBtn.style.display = st.running ? 'none' : 'inline-flex';

          const counterEl = box.querySelector('.t-counter');
          const subEl = box.querySelector('.t-sub');
          if (st.total > 0) {
            const extra = (st.status && st.status.includes('|')) ? ` (${st.status})` : '';
            counterEl.textContent = `📚 جاري حل ${st.current || 1} من ${st.total}${extra}`;
          } else {
            counterEl.textContent = `📚 ${st.status || 'جاري الاتصال...'}`;
          }
          subEl.textContent = st.subject ? `(${st.subject})` : '';

          box.querySelector('.t-progress').style.width = `${st.percent || 0}%`;

          const logStream = box.querySelector('.t-logs');
          const logs = st.logs || [];
          const prevCount = parseInt(logStream.dataset.count || '0', 10);

          if (logs.length !== prevCount) {
            const isNearBottom = logStream.scrollHeight - logStream.scrollTop - logStream.clientHeight < 40;
            for (let i = prevCount; i < logs.length; i++) {
              const line = document.createElement('div');
              line.className = 'log-line';
              line.textContent = logs[i];
              logStream.appendChild(line);
            }
            logStream.dataset.count = logs.length;
            if (isNearBottom) { logStream.scrollTop = logStream.scrollHeight; }
          }
        }

        document.getElementById('stopBtn').disabled = !anyRunning;
        document.getElementById('clearFinishedBtn').style.display = anyFinished ? 'inline-flex' : 'none';

        if (!anyRunning) {
          clearInterval(pollTimer);
          pollTimer = null;
          loadStats();
        }
      } catch (e) {}
    }

    renderAccounts();
    updateSubjectOptions();
  </script>
  <style>
    .theme-fab { position: fixed; left: 18px; bottom: 18px; z-index: 60; font-family: 'Cairo', sans-serif; }
    .theme-btn { width: 46px; height: 46px; border-radius: 50%; border: 1px solid hsl(var(--h) 90% 60% / 0.5); background: hsl(var(--h) 80% 12% / 0.92); color: #fff; font-size: 1.2rem; cursor: pointer; box-shadow: 0 0 24px hsl(var(--h) 100% 55% / 0.35); backdrop-filter: blur(8px); }
    .theme-btn:hover { filter: brightness(1.2); }
    .theme-pop { position: absolute; left: 0; bottom: 56px; display: none; flex-wrap: wrap; gap: 10px; width: 176px; padding: 12px; border-radius: 18px; background: hsl(var(--h) 70% 9% / 0.96); border: 1px solid hsl(var(--h) 90% 60% / 0.3); box-shadow: 0 16px 50px rgba(0, 0, 0, 0.55); }
    .theme-pop.open { display: flex; }
    .theme-title { width: 100%; font-size: 0.72rem; font-weight: 800; color: hsl(var(--h) 30% 70%); text-align: right; direction: rtl; }
    .theme-dot { width: 36px; height: 36px; border-radius: 50%; border: 2px solid transparent; cursor: pointer; background: hsl(var(--c) 90% 55%); transition: 0.15s; padding: 0; }
    .theme-dot:hover { transform: scale(1.1); }
    .theme-dot.active { border-color: #fff; box-shadow: 0 0 14px hsl(var(--c) 100% 60% / 0.8); }
  </style>
  <div class="theme-fab" id="themeFab">
    <div class="theme-pop" id="themePop">
      <div class="theme-title">🎨 اختار لون الموقع</div>
      <button type="button" class="theme-dot" data-h="215" style="--c:215" title="أزرق"></button>
      <button type="button" class="theme-dot" data-h="268" style="--c:268" title="بنفسجي"></button>
      <button type="button" class="theme-dot" data-h="355" style="--c:355" title="أحمر"></button>
      <button type="button" class="theme-dot" data-h="150" style="--c:150" title="أخضر"></button>
      <button type="button" class="theme-dot" data-h="330" style="--c:330" title="بينك"></button>
      <button type="button" class="theme-dot" data-h="46" style="--c:46" title="أصفر"></button>
    </div>
    <button type="button" class="theme-btn" id="themeBtn" title="تغيير اللون">🎨</button>
  </div>
  <script>
    (function () {
      var KEY = 'fox_theme_h';
      var pop = document.getElementById('themePop');
      function apply(h) {
        document.documentElement.style.setProperty('--h', h);
        try { localStorage.setItem(KEY, h); } catch (e) {}
        document.querySelectorAll('.theme-dot').forEach(function (d) { d.classList.toggle('active', d.getAttribute('data-h') === String(h)); });
        window.dispatchEvent(new Event('foxtheme'));
      }
      var cur = '215';
      try { cur = localStorage.getItem(KEY) || '215'; } catch (e) {}
      document.querySelectorAll('.theme-dot').forEach(function (d) {
        d.classList.toggle('active', d.getAttribute('data-h') === String(cur));
        d.addEventListener('click', function () { apply(d.getAttribute('data-h')); });
      });
      document.getElementById('themeBtn').addEventListener('click', function (e) { e.stopPropagation(); pop.classList.toggle('open'); });
      document.addEventListener('click', function (e) { if (!document.getElementById('themeFab').contains(e.target)) pop.classList.remove('open'); });
    })();
  </script>
<script>
  (function(){
    const wrap=document.getElementById('accountTimerWrap'), out=document.getElementById('accountTimer'), uses=document.getElementById('headerUses');
    if(!wrap||!out)return; let remaining=null, tick=null, expiryNotified=false;
    function draw(){if(remaining===null)return;remaining=Math.max(0,remaining);const h=Math.floor(remaining/3600),m=Math.floor((remaining%3600)/60),sec=remaining%60;out.textContent=String(h).padStart(2,'0')+':'+String(m).padStart(2,'0')+':'+String(sec).padStart(2,'0');if(remaining===0){if(uses)uses.textContent='0';if(!expiryNotified){expiryNotified=true;fetch('/api/account_status',{cache:'no-store'}).catch(()=>{});}}if(remaining>0)remaining--;}
    async function refresh(){try{const r=await fetch('/api/account_status',{cache:'no-store'});if(!r.ok)return;const d=await r.json();if(!d.has_timer){wrap.style.display='none';remaining=null;if(tick){clearInterval(tick);tick=null;}if(uses)uses.textContent=d.is_vip?'∞ (VIP)':d.uses_left;return;}wrap.style.display='inline-flex';remaining=Math.max(0,Number(d.remaining_seconds)||0);expiryNotified=false;if(uses)uses.textContent=d.is_vip?'∞ (VIP)':d.uses_left;draw();if(tick)clearInterval(tick);tick=setInterval(draw,1000);}catch(e){}}
    refresh();setInterval(refresh,5000);
  })();
  </script>
</body>
</html>
"""

@app.before_request
def check_session_code():
    if session.get("authenticated") and session.get("code"):
        code = session.get("code")
        client_ip = get_client_ip()
        role = session.get("role")
        if role == "free":
            with DB_LOCK:
                conn = sqlite3.connect(DB_FILE, timeout=30.0)
                c = conn.cursor()
                c.execute("SELECT ip, is_deleted, is_banned, expires_at FROM free_logins WHERE phone = ?", (code,))
                row = c.fetchone()
                if row and not row[1] and not row[2] and (not row[0] or row[0] == ""):
                    c.execute("UPDATE free_logins SET ip = ? WHERE phone = ?", (client_ip, code))
                    conn.commit()
                    row = (client_ip, row[1], row[2])
                conn.close()
            if row and row[3] and row[3] <= datetime.utcnow().isoformat(timespec="seconds"):
                with DB_LOCK:
                    exp_conn = sqlite3.connect(DB_FILE, timeout=30.0)
                    exp_conn.execute("UPDATE free_logins SET uses_left=0 WHERE phone=?", (code,))
                    exp_conn.commit(); exp_conn.close()
            if not row or row[1] or row[2] or (row[3] and row[3] <= datetime.utcnow().isoformat(timespec="seconds")) or row[0] != client_ip:
                session.clear()
                if request.path.startswith("/api/"):
                    return jsonify({"error": "هذا الحساب محذوف أو محظور أو مسجل على جهاز آخر"}), 401
                return redirect(url_for("index"))
            return

        with DB_LOCK:
            conn = sqlite3.connect(DB_FILE, timeout=30.0)
            c = conn.cursor()
            c.execute("SELECT role, uses_left, is_vip, bound_ip FROM access_codes WHERE code = ?", (code,))
            row = c.fetchone()
            conn.close()
        if not row:
            session.clear()
            if request.path.startswith("/api/"):
                return jsonify({"error": "تم حذف الحساب الخاص بك"}), 401
            return redirect(url_for("index"))
        
        role_db, _, _, bound_ip = row
        if role_db not in ('admin', 'owner') and bound_ip and bound_ip != client_ip:
            session.clear()
            if request.path.startswith("/api/"):
                return jsonify({"error": "تم تسجيل الدخول من جهاز آخر. انتهت صلاحية الجلسة"}), 401
            return redirect(url_for("index"))

@app.route("/", methods=["GET"])
def index():
    if not session.get("authenticated"):
        if not session.get("telegram_joined"):
            return render_template_string(WELCOME_HTML)
        return render_template_string(LOGIN_HTML, error=None)
    
    role = session.get("role", "student")
    code = session.get("code", "")
    uses_left = 0
    if role == 'free':
        with DB_LOCK:
            conn = sqlite3.connect(DB_FILE, timeout=30.0)
            c = conn.cursor()
            c.execute("SELECT uses_left, is_vip FROM free_logins WHERE phone = ? AND is_deleted = 0", (code,))
            row = c.fetchone()
            conn.close()
            if row:
                uses_left = "∞ (VIP)" if row[1] else row[0]
    elif role == 'student' and code:
        with DB_LOCK:
            conn = sqlite3.connect(DB_FILE, timeout=30.0)
            c = conn.cursor()
            c.execute("SELECT uses_left, is_vip FROM access_codes WHERE code = ?", (code,))
            row = c.fetchone()
            conn.close()
            if row:
                uses_left = "∞ (VIP)" if row[1] else row[0]
    
    return render_template_string(HTML_PAGE, role=role, uses_left=uses_left)

@app.route("/staff_portal", methods=["GET"])
def staff_portal():
    if session.get("authenticated"):
        return redirect(url_for("index"))
    if not session.get("telegram_joined"):
        return redirect(url_for("index"))
    return render_template_string(STAFF_PORTAL_HTML)

@app.route("/admin_login", methods=["GET", "POST"])
def admin_login_page():
    if session.get("authenticated"):
        return redirect(url_for("index"))
    if not session.get("telegram_joined"):
        return redirect(url_for("index"))

    if request.method == "GET":
        return render_template_string(ADMIN_LOGIN_HTML, error=None)

    admin_user = (request.form.get("admin_user") or "").strip()
    admin_pass = (request.form.get("admin_pass") or "").strip()
    if not admin_user or not admin_pass:
        return render_template_string(ADMIN_LOGIN_HTML, error="يرجى إدخال اسم المستخدم وكلمة المرور للأدمن.")

    with DB_LOCK:
        conn = sqlite3.connect(DB_FILE, timeout=30.0)
        c = conn.cursor()
        c.execute("SELECT code, password FROM access_codes WHERE role = 'admin' AND code = ? AND password = ?", (admin_user, admin_pass))
        row = c.fetchone()
        conn.close()

    if not row:
        return render_template_string(ADMIN_LOGIN_HTML, error="اسم المستخدم أو كلمة المرور للأدمن غير صحيحة.")

    session["authenticated"] = True
    session["role"] = "admin"
    session["code"] = admin_user
    return redirect(url_for("index"))

@app.route("/owner_login", methods=["GET", "POST"])
def owner_login_page():
    if session.get("authenticated"):
        return redirect(url_for("index"))
    if not session.get("telegram_joined"):
        return redirect(url_for("index"))

    if request.method == "GET":
        return render_template_string(OWNER_LOGIN_HTML, error=None)

    owner_user = (request.form.get("owner_user") or "").strip()
    owner_pass = (request.form.get("owner_pass") or "").strip()
    if not owner_user or not owner_pass:
        return render_template_string(OWNER_LOGIN_HTML, error="يرجى إدخال اسم المستخدم وكلمة المرور للمالك.")

    with DB_LOCK:
        conn = sqlite3.connect(DB_FILE, timeout=30.0)
        c = conn.cursor()
        c.execute("SELECT code, password FROM access_codes WHERE role = 'owner'")
        row = c.fetchone()
        conn.close()

    if not row or row[0] != owner_user or row[1] != owner_pass:
        return render_template_string(OWNER_LOGIN_HTML, error="اسم المستخدم أو كلمة المرور للمالك غير صحيحة.")

    session["authenticated"] = True
    session["role"] = "owner"
    session["code"] = owner_user
    return redirect(url_for("index"))

@app.route("/free_login", methods=["GET", "POST"])
def free_login_page():
    if session.get("authenticated"):
        return redirect(url_for("index"))
    if not session.get("telegram_joined"):
        return redirect(url_for("index"))

    if request.method == "GET":
        return render_template_string(FREE_LOGIN_HTML, error=None, active_tab="register")

    action_type = (request.form.get("action_type") or "register").strip()
    phone = (request.form.get("phone") or "").strip()
    password = (request.form.get("password") or "").strip()
    name = (request.form.get("name") or "").strip()
    client_ip = get_client_ip()

    if action_type == "register":
        import re
        if not name or not phone or not password:
            return render_template_string(FREE_LOGIN_HTML, error="أدخل الاسم ورقم الهاتف وكلمة المرور.", active_tab="register")
        if not re.fullmatch(r"01(?:0|1|2|5)[0-9]{8}", phone):
            return render_template_string(FREE_LOGIN_HTML, error="رقم الهاتف يجب أن يكون مصريًا من 11 رقمًا ويبدأ بـ 010 أو 011 أو 012 أو 015.", active_tab="register")
        with DB_LOCK:
            conn = sqlite3.connect(DB_FILE, timeout=30.0)
            c = conn.cursor()
            c.execute("SELECT phone FROM free_logins WHERE ip = ? AND is_deleted = 0", (client_ip,))
            row_ip = c.fetchone()
            if row_ip:
                conn.close()
                return render_template_string(FREE_LOGIN_HTML, error="هذا الجهاز لديه حساب بالفعل؛ استخدم تسجيل الدخول.", active_tab="login")
            c.execute("SELECT id, is_deleted, is_banned, deleted_ip FROM free_logins WHERE phone = ?", (phone,))
            row_phone = c.fetchone()
            if row_phone:
                rec_id, is_del, is_ban, old_del_ip = row_phone
                if is_ban:
                    conn.close()
                    return render_template_string(FREE_LOGIN_HTML, error="رقم الهاتف هذا محظور من التسجيل أو الدخول.", active_tab="register")
                if not is_del:
                    conn.close()
                    return render_template_string(FREE_LOGIN_HTML, error="رقم الهاتف هذا مسجل بالفعل.", active_tab="register")
                if old_del_ip and old_del_ip == client_ip:
                    conn.close()
                    return render_template_string(FREE_LOGIN_HTML, error="لا يمكن إعادة إنشاء الحساب المحذوف من نفس الجهاز.", active_tab="register")
                c.execute("UPDATE free_logins SET ip=?, name=?, password=?, uses_left=1, initial_uses=1, is_vip=0, is_deleted=0, is_banned=0, deleted_ip='', expires_at='' WHERE id=?", (client_ip,name,password,rec_id))
            else:
                try:
                    c.execute("INSERT INTO free_logins (ip,name,phone,password,uses_left,initial_uses,is_vip,is_deleted,is_banned,deleted_ip,expires_at) VALUES (?,?,?,?,1,1,0,0,0,'','')", (client_ip,name,phone,password))
                except sqlite3.IntegrityError:
                    conn.close()
                    return render_template_string(FREE_LOGIN_HTML, error="تعذر إنشاء الحساب؛ راجع البيانات.", active_tab="register")
            conn.commit()
            conn.close()
        session["authenticated"] = True
        session["role"] = "free"
        session["code"] = phone
        return redirect(url_for("index"))

    else:
        import re
        if not phone or not password:
            return render_template_string(FREE_LOGIN_HTML, error="يرجى إدخال رقم الهاتف والباسورد.", active_tab="login")
        if not re.fullmatch(r"01(?:0|1|2|5)[0-9]{8}", phone):
            return render_template_string(FREE_LOGIN_HTML, error="رقم الهاتف يجب أن يكون مصريًا من 11 رقمًا ويبدأ بـ 010 أو 011 أو 012 أو 015.", active_tab="login")

        with DB_LOCK:
            conn = sqlite3.connect(DB_FILE, timeout=30.0)
            c = conn.cursor()
            c.execute("SELECT ip, password, is_deleted, is_banned, expires_at FROM free_logins WHERE phone = ?", (phone,))
            row = c.fetchone()
            if not row:
                conn.close()
                return render_template_string(FREE_LOGIN_HTML, error="لم يتم العثور على حساب بهذا الرقم. يمكنك إنشاء حساب جديد أولاً.", active_tab="login")

            db_ip, db_pass, is_del, is_ban, expiry = row[0], row[1], row[2], row[3], row[4]
            if expiry and expiry <= datetime.utcnow().isoformat(timespec="seconds"):
                conn.close()
                return render_template_string(FREE_LOGIN_HTML, error="انتهت صلاحية الحساب؛ تواصل مع الإدارة.", active_tab="login")
            if is_ban:
                conn.close()
                return render_template_string(FREE_LOGIN_HTML, error="عذراً، رقم الهاتف هذا محظور نهائياً من الدخول إلى الموقع!", active_tab="login")
            if is_del:
                conn.close()
                return render_template_string(FREE_LOGIN_HTML, error="عذراً، هذا الحساب محذوف حالياً!", active_tab="login")

            if db_pass != password:
                conn.close()
                return render_template_string(FREE_LOGIN_HTML, error="الباسورد غير صحيح. يرجى المحاولة مرة أخرى.", active_tab="login")

            if not db_ip or db_ip == "":
                c.execute("SELECT phone FROM free_logins WHERE ip = ? AND is_deleted = 0 AND phone != ?", (client_ip, phone))
                if c.fetchone():
                    conn.close()
                    return render_template_string(FREE_LOGIN_HTML, error="عذراً، هذا الجهاز مرتبط بحساب المستخدم آخر بالفعل!", active_tab="login")
                c.execute("UPDATE free_logins SET ip = ? WHERE phone = ?", (client_ip, phone))
                conn.commit()
            elif db_ip != client_ip:
                conn.close()
                return render_template_string(FREE_LOGIN_HTML, error="عذراً، هذا الحساب مسجل على جهاز آخر ولا يمكن فتحه من هذا الجهاز!", active_tab="login")

            conn.close()

        session["authenticated"] = True
        session["role"] = "free"
        session["code"] = phone
        return redirect(url_for("index"))

@app.route("/login", methods=["POST"])
def login():
    client_ip = get_client_ip()
    code = (request.form.get("code") or "").strip()
    if not code:
        return render_template_string(LOGIN_HTML, error="يرجى إدخال الكود.")

    with DB_LOCK:
        conn = sqlite3.connect(DB_FILE, timeout=30.0)
        c = conn.cursor()
        c.execute("SELECT role, uses_left, is_vip, bound_ip FROM access_codes WHERE code = ?", (code,))
        row = c.fetchone()
        
        if not row:
            conn.close()
            return render_template_string(LOGIN_HTML, error="الكود غير صحيح. يرجى التأكد من الكود المدخل.")

        role, uses_left, is_vip, bound_ip = row[0], row[1], row[2], row[3]

        if role in ("admin", "owner"):
            conn.close()
            return render_template_string(LOGIN_HTML, error="عذراً، هذا الحساب إداري! يرجى الدخول من بوابة الإداريين.")

        if not bound_ip or bound_ip == "":
            c.execute("UPDATE access_codes SET bound_ip = ? WHERE code = ?", (client_ip, code))
            conn.commit()
        else:
            if bound_ip != client_ip:
                conn.close()
                return render_template_string(LOGIN_HTML, error="عذراً، هذا الكود مستخدم بالفعل على جهاز آخر ولا يمكن تشغيله إلا من نفس الجهاز!")

        conn.close()

    session["authenticated"] = True
    session["role"] = role
    session["code"] = code
    return redirect(url_for("index"))

@app.route("/welcome_done", methods=["POST"])
def welcome_done():
    session["telegram_joined"] = True
    return redirect(url_for("index"))

@app.route("/logout", methods=["GET"])
def logout():
    session.clear()
    return redirect(url_for("index"))

@app.route("/api/list_codes", methods=["GET"])
def api_list_codes():
    role = session.get("role")
    if role not in ("admin", "owner"):
        return jsonify({"error": "غير مصرح لك"}), 403
    with DB_LOCK:
        conn = sqlite3.connect(DB_FILE, timeout=30.0)
        c = conn.cursor()
        admin_codes = []
        if role == "owner":
            c.execute("SELECT code, role, owner_name, uses_left, initial_uses, is_vip, bound_ip FROM access_codes WHERE role = 'admin' ORDER BY created_at DESC")
            admin_codes = [{"code": r[0], "role": r[1], "owner_name": r[2], "uses_left": r[3], "initial_uses": r[4], "is_vip": r[5], "bound_ip": r[6]} for r in c.fetchall()]

        c.execute("""
            SELECT a.code, a.role, a.owner_name, a.uses_left, a.initial_uses, a.is_vip, a.bound_ip,
                   (SELECT COALESCE(SUM(r.solves_count), 0) FROM registered_users r WHERE r.access_code = a.code) as solves,
                   COALESCE(a.duration_seconds, 0), COALESCE(a.is_unlimited, 0), COALESCE(a.created_at, '')
            FROM access_codes a WHERE a.role = 'student' ORDER BY a.created_at DESC
        """)
        student_codes = [{
            "code": r[0], "role": r[1], "owner_name": r[2], "uses_left": r[3], "initial_uses": r[4],
            "used_uses": max(0, (r[4] or 0) - (r[3] or 0)), "is_vip": r[5], "bound_ip": r[6],
            "solves_count": r[7] or 0, "duration_seconds": r[8], "is_unlimited": r[9],
            "issued_at": r[10], "redeemed": False, "account_name": "", "account_phone": "",
            "account_used": 0, "account_remaining": 0, "account_expiry": "", "password_display": "—"
        } for r in c.fetchall()]

        c.execute("""
            SELECT h.code, h.issued_by, h.issued_at, h.issued_uses, h.is_vip, h.duration_seconds,
                   h.is_unlimited, h.redeemed_at, h.account_phone, h.account_name,
                   f.initial_uses, f.uses_left, f.expires_at
            FROM activation_code_history h
            LEFT JOIN free_logins f ON f.phone = h.account_phone
            ORDER BY h.issued_at DESC
        """)
        history = [{
            "code": r[0], "issued_by": r[1], "issued_at": r[2], "issued_uses": r[3], "is_vip": r[4],
            "duration_seconds": r[5], "is_unlimited": r[6], "redeemed_at": r[7], "account_phone": r[8],
            "account_name": r[9], "account_used": max(0, int(r[10] or 0)-int(r[11] or 0)) if r[8] else 0,
            "account_remaining": r[11] if r[8] and r[11] is not None else None, "account_expiry": r[12] or "",
            "password_display": "محفوظة — لا يتم عرض كلمات المرور" if r[8] else "—"
        } for r in c.fetchall()]
        conn.close()
    return jsonify({"role": role, "admin_codes": admin_codes, "student_codes": student_codes, "activation_history": history})

@app.route("/api/update_free_uses", methods=["POST"])
def api_update_free_uses():
    if session.get("role") not in ("admin", "owner"):
        return jsonify({"error": "غير مصرح لك"}), 403
    data = request.get_json(silent=True) or {}
    phone = (data.get("phone") or "").strip()
    uses_left = int(data.get("uses_left") if data.get("uses_left") is not None else 0)
    if not phone:
        return jsonify({"error": "رقم الهاتف فارغ"}), 400
    with DB_LOCK:
        conn = sqlite3.connect(DB_FILE, timeout=30.0)
        c = conn.cursor()
        c.execute("UPDATE free_logins SET uses_left = ?, initial_uses = MAX(initial_uses, ?) WHERE phone = ?", (uses_left, uses_left, phone))
        conn.commit()
        conn.close()
    return jsonify({"ok": True})

@app.route("/api/free_user_action", methods=["POST"])
def api_free_user_action():
    if session.get("role") not in ("admin", "owner"):
        return jsonify({"error": "غير مصرح لك"}), 403
    data = request.get_json(silent=True) or {}
    phone = (data.get("phone") or "").strip()
    action = (data.get("action") or "").strip()
    if not phone or not action:
        return jsonify({"error": "بيانات ناقصة"}), 400

    with DB_LOCK:
        conn = sqlite3.connect(DB_FILE, timeout=30.0)
        c = conn.cursor()
        c.execute("SELECT ip, is_vip, is_deleted, is_banned, deleted_ip FROM free_logins WHERE phone = ?", (phone,))
        row = c.fetchone()
        if not row:
            conn.close()
            return jsonify({"error": "الحساب غير موجود"}), 404

        cur_ip, cur_vip, cur_del, cur_ban, del_ip = row

        if action == "permanent_delete":
            # Hard-reset the account as if it had never registered: remove its vouchers,
            # activation history, baseline snapshot, and account-linked activity records.
            c.execute("SELECT ip, deleted_ip FROM free_logins WHERE phone = ?", (phone,))
            ip_row = c.fetchone() or ('', '')
            linked_ips = [x for x in ip_row if x]
            c.execute("SELECT code FROM activation_code_history WHERE account_phone = ?", (phone,))
            linked_codes = [r[0] for r in c.fetchall()]
            for linked_code in linked_codes:
                c.execute("DELETE FROM access_codes WHERE code = ? AND role = 'student'", (linked_code,))
            c.execute("DELETE FROM activation_code_history WHERE account_phone = ?", (phone,))
            c.execute("DELETE FROM activation_account_baselines WHERE account_phone = ?", (phone,))
            # Remove activity rows explicitly attributed to this account. Also clear
            # legacy free-IP references so old activity cannot be shown as this account.
            c.execute("DELETE FROM registered_users WHERE solver_phone = ?", (phone,))
            for old_ip in linked_ips:
                c.execute("DELETE FROM registered_users WHERE access_code = ?", (f"مجاني:{old_ip}",))
            # A physical delete releases the unique phone and device binding; the next
            # registration creates a fresh row with exactly one chance and no expiry.
            c.execute("DELETE FROM free_logins WHERE phone = ?", (phone,))
            conn.commit()
            conn.close()
            return jsonify({"ok": True, "message": "تم حذف الحساب وكل آثاره. يمكن التسجيل من جديد بنفس الرقم، بفرصة واحدة وبدون عداد وقت."})

        if action == "toggle_vip":
            new_vip = 0 if cur_vip else 1
            c.execute("UPDATE free_logins SET is_vip = ? WHERE phone = ?", (new_vip, phone))
        elif action == "zero_uses":
            c.execute("UPDATE free_logins SET uses_left = 0, is_vip = 0 WHERE phone = ?", (phone,))
        elif action == "reset_ip":
            c.execute("UPDATE free_logins SET ip = '', deleted_ip = '' WHERE phone = ?", (phone,))
        elif action == "soft_delete":
            saved_ip = cur_ip or del_ip or ""
            c.execute("UPDATE free_logins SET is_deleted = 1, deleted_ip = ?, ip = '' WHERE phone = ?", (saved_ip, phone))
        elif action == "restore":
            target_ip = del_ip or cur_ip or ""
            if target_ip:
                c.execute("SELECT phone FROM free_logins WHERE ip = ? AND is_deleted = 0 AND phone != ?", (target_ip, phone))
                conflict = c.fetchone()
                if conflict:
                    conn.close()
                    return jsonify({"error": f"لا يمكن الإرجاع لأن الجهاز ({target_ip}) مستخدم حالياً بحساب آخر ({conflict[0]})!"}), 400
            c.execute("UPDATE free_logins SET is_deleted = 0, ip = ? WHERE phone = ?", (target_ip, phone))
        elif action == "ban":
            c.execute("UPDATE free_logins SET is_banned = 1 WHERE phone = ?", (phone,))
        elif action == "unban":
            c.execute("UPDATE free_logins SET is_banned = 0 WHERE phone = ?", (phone,))
        else:
            conn.close()
            return jsonify({"error": "إجراء غير معروف"}), 400

        conn.commit()
        conn.close()
    return jsonify({"ok": True})

@app.route("/api/change_owner_credentials", methods=["POST"])
def api_change_owner_credentials():
    if session.get("role") != "owner":
        return jsonify({"error": "هذه الصلاحية للمالك فقط"}), 403
    data = request.get_json(silent=True) or {}
    new_user = (data.get("new_user") or "").strip()
    new_pass = (data.get("new_pass") or "").strip()
    
    try:
        with DB_LOCK:
            conn = sqlite3.connect(DB_FILE, timeout=30.0)
            c = conn.cursor()
            c.execute("SELECT code, password FROM access_codes WHERE role = 'owner'")
            row = c.fetchone()
            if not row:
                conn.close()
                return jsonify({"error": "حساب المالك غير موجود"}), 400
            
            cur_user_db, cur_pass_db = row[0], row[1]
            target_user = new_user if new_user else cur_user_db
            target_pass = new_pass if new_pass else cur_pass_db

            if new_user and new_user != cur_user_db:
                c.execute("SELECT code FROM access_codes WHERE code = ?", (new_user,))
                if c.fetchone():
                    conn.close()
                    return jsonify({"error": "اسم المستخدم الجديد مستخدم بالفعل"}), 400

            c.execute("UPDATE access_codes SET code = ?, password = ? WHERE role = 'owner'", (target_user, target_pass))
            conn.commit()
            conn.close()
            
        session["code"] = target_user
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@app.route("/api/change_admin_credentials", methods=["POST"])
def api_change_admin_credentials():
    if session.get("role") != "admin":
        return jsonify({"error": "هذه الصلاحية للأدمن فقط"}), 403
    data = request.get_json(silent=True) or {}
    new_user = (data.get("new_user") or "").strip()
    new_pass = (data.get("new_pass") or "").strip()
    current_admin_user = session.get("code")

    if not new_user and not new_pass:
        return jsonify({"error": "يرجى إدخال اسم المستخدم أو كلمة المرور الجديدة"}), 400

    try:
        with DB_LOCK:
            conn = sqlite3.connect(DB_FILE, timeout=30.0)
            c = conn.cursor()
            target_user = new_user if new_user else current_admin_user
            
            if new_user and new_user != current_admin_user:
                c.execute("SELECT code FROM access_codes WHERE code = ?", (new_user,))
                if c.fetchone():
                    conn.close()
                    return jsonify({"error": "اسم المستخدم الجديد مستخدم بالفعل"}), 400

            if new_pass:
                c.execute("UPDATE access_codes SET code = ?, password = ? WHERE code = ? AND role = 'admin'", (target_user, new_pass, current_admin_user))
            else:
                c.execute("UPDATE access_codes SET code = ? WHERE code = ? AND role = 'admin'", (target_user, current_admin_user))
            conn.commit()
            conn.close()
            
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@app.route("/api/add_code", methods=["POST"])
def api_add_code():
    role = session.get("role")
    if role not in ("admin", "owner"):
        return jsonify({"error": "غير مصرح لك"}), 403
    data = request.get_json(silent=True) or {}
    code_val = (data.get("code") or "").strip()
    code_role = (data.get("role") or "student").strip()
    
    if code_role == "admin" and role != "owner":
        return jsonify({"error": "إضافة أدمن جديد مقتصرة على المالك فقط"}), 403

    password_val = (data.get("password") or "").strip() if code_role == 'admin' else ""
    uses_left = int(data.get("uses_left") or (9999 if code_role == 'admin' else 5))
    initial_uses = int(data.get("initial_uses") or uses_left)
    is_vip = int(data.get("is_vip") or (1 if code_role == 'admin' else 0))
    owner_name = (data.get("owner_name") or ("أدمن نظام" if code_role == 'admin' else "كود تفعيل")).strip()
    duration_value = max(1, int(data.get("duration_value") or 1))
    duration_unit = (data.get("duration_unit") or "days").strip()
    unit_seconds = {"minutes":60, "hours":3600, "days":86400, "months":2592000, "years":31536000}
    if duration_unit not in unit_seconds:
        return jsonify({"error":"وحدة المدة غير صحيحة"}), 400
    is_unlimited = int(data.get("is_unlimited") or 0)
    permanent_uses = 1 if data.get("permanent_uses") else 0
    duration_seconds = 0 if (is_unlimited or permanent_uses) else duration_value * unit_seconds[duration_unit]
    validity_days = max(1, min((duration_seconds // 86400) if duration_seconds else 0, 365000))
    code_expiry = ""
    
    if not code_val:
        return jsonify({"error": "الحقل فارغ"}), 400
    if code_role == 'admin' and not password_val:
        return jsonify({"error": "كلمة المرور مطلوبة للأدمن"}), 400

    try:
        with DB_LOCK:
            with sqlite3.connect(DB_FILE, timeout=30.0) as conn:
                conn.execute("INSERT INTO access_codes (code, role, owner_name, uses_left, initial_uses, is_vip, bound_ip, password, validity_days, duration_seconds, is_unlimited, expires_at, permanent_uses) VALUES (?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?)",
                             (code_val, code_role, owner_name, uses_left, initial_uses, is_vip, password_val, validity_days, duration_seconds, is_unlimited, code_expiry, permanent_uses))
                if code_role == 'student':
                    conn.execute("""INSERT OR REPLACE INTO activation_code_history
                        (code, issued_by, issued_uses, is_vip, duration_seconds, is_unlimited, permanent_uses)
                        VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (code_val, session.get('code', role), initial_uses, is_vip, duration_seconds, is_unlimited, permanent_uses))
        return jsonify({"ok": True})
    except sqlite3.IntegrityError:
        return jsonify({"error": "اسم المستخدم أو الكود موجود مسبقاً"}), 400

@app.route("/api/redeem_code", methods=["POST"])
def api_redeem_code():
    if not session.get("authenticated") or session.get("role") != "free":
        return jsonify({"error":"سجّل الدخول بحسابك أولاً"}), 401
    phone = session.get("code", "")
    code = ((request.get_json(silent=True) or {}).get("code") or "").strip()
    if not code:
        return jsonify({"error":"اكتب كود التفعيل"}), 400
    with DB_LOCK:
        conn = sqlite3.connect(DB_FILE, timeout=30.0)
        c = conn.cursor()
        c.execute("SELECT role, uses_left, is_vip, duration_seconds, is_unlimited, permanent_uses FROM access_codes WHERE code=?", (code,))
        voucher = c.fetchone()
        if not voucher or voucher[0] != "student":
            conn.close(); return jsonify({"error":"كود التفعيل غير صحيح"}), 400
        c.execute("SELECT redeemed_at FROM activation_code_history WHERE code=?", (code,))
        redemption = c.fetchone()
        if redemption and redemption[0]:
            conn.close(); return jsonify({"error":"تم استخدام كود التفعيل من قبل"}), 400
        if int(voucher[1] or 0) <= 0 and not voucher[2]:
            conn.close(); return jsonify({"error":"الكود لا يحتوي على فرص"}), 400
        c.execute("SELECT uses_left, is_vip, expires_at, initial_uses FROM free_logins WHERE phone=? AND is_deleted=0", (phone,))
        account = c.fetchone()
        if not account:
            conn.close(); return jsonify({"error":"الحساب غير موجود"}), 404
        add_uses, vip, seconds, unlimited, permanent_uses = int(voucher[1] or 0), int(voucher[2] or 0), int(voucher[3] or 0), int(voucher[4] or 0), int(voucher[5] or 0)
        current_uses = int(account[0] or 0)
        prior_uses, prior_vip, prior_expiry, prior_initial = current_uses, int(account[1] or 0), account[2] or "", int(account[3] or 0)
        c.execute("""INSERT OR IGNORE INTO activation_account_baselines
            (account_phone, baseline_uses, baseline_initial_uses, baseline_is_vip, baseline_expires_at)
            VALUES (?, ?, ?, ?, ?)""",
            (phone, prior_uses, prior_initial, prior_vip, prior_expiry))
        new_uses = current_uses + add_uses
        new_vip = max(int(account[1] or 0), vip)
        now = datetime.utcnow()
        expiry = account[2] or ""
        duration_start = None
        duration_end = None
        if not unlimited and seconds > 0:
            duration_start = now
            if expiry:
                try:
                    existing_expiry = datetime.fromisoformat(expiry)
                    if existing_expiry > duration_start:
                        duration_start = existing_expiry
                except Exception:
                    pass
            duration_end = duration_start + timedelta(seconds=seconds)
            expiry = duration_end.isoformat(timespec="seconds")
        elif unlimited:
            expiry = ""
        c.execute("UPDATE free_logins SET uses_left=?, initial_uses=initial_uses+?, is_vip=?, expires_at=? WHERE phone=?", (new_uses, add_uses, new_vip, expiry, phone))
        c.execute("SELECT name FROM free_logins WHERE phone=?", (phone,))
        account_name_row = c.fetchone()
        account_name = account_name_row[0] if account_name_row else ''
        c.execute("""INSERT OR REPLACE INTO activation_code_history
            (code, issued_by, issued_uses, is_vip, duration_seconds, is_unlimited, permanent_uses, redeemed_at, account_phone, account_name,
             prior_uses, prior_initial_uses, prior_is_vip, prior_expires_at, duration_start_at, duration_end_at)
            VALUES (?, COALESCE((SELECT issued_by FROM activation_code_history WHERE code=?), ''),
                    COALESCE((SELECT issued_uses FROM activation_code_history WHERE code=?), ?), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (code, code, code, add_uses, vip, seconds, unlimited, permanent_uses, now.isoformat(timespec='seconds'), phone, account_name,
             prior_uses, prior_initial, prior_vip, prior_expiry,
             duration_start.isoformat(timespec='seconds') if duration_start else None,
             duration_end.isoformat(timespec='seconds') if duration_end else None))
        # Keep the voucher row so the owner/admin can manage the linked account later.
        # Its redemption is recorded in activation_code_history and blocks reuse.
        c.execute("UPDATE access_codes SET uses_left=0 WHERE code=? AND role='student'", (code,))
        conn.commit(); conn.close()
    return jsonify({"ok":True, "uses_left":new_uses, "is_vip":new_vip})

@app.route("/api/update_code_uses", methods=["POST"])
def api_update_code_uses():
    if session.get("role") not in ("admin", "owner"):
        return jsonify({"error": "غير مصرح لك"}), 403
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip()
    if not code:
        return jsonify({"error": "الكود فارغ"}), 400

    try:
        with DB_LOCK:
            conn = sqlite3.connect(DB_FILE, timeout=30.0)
            c = conn.cursor()
            c.execute("SELECT role, uses_left, initial_uses, is_vip, duration_seconds, is_unlimited FROM access_codes WHERE code=?", (code,))
            code_row = c.fetchone()
            if not code_row or code_row[0] != 'student':
                conn.close(); return jsonify({"error": "الكود غير موجود"}), 404

            c.execute("SELECT redeemed_at, account_phone FROM activation_code_history WHERE code=?", (code,))
            hist = c.fetchone()
            redeemed = bool(hist and hist[0] and hist[1])
            phone = hist[1] if redeemed else ''

            uses_left = data.get('uses_left')
            is_vip = data.get('is_vip')
            duration_seconds = data.get('duration_seconds')
            is_unlimited = data.get('is_unlimited')
            if uses_left is not None:
                uses_left = int(uses_left)
                if uses_left < 0:
                    conn.close(); return jsonify({"error": "عدد الفرص لا يمكن أن يكون سالباً"}), 400
                c.execute("UPDATE access_codes SET uses_left=?, initial_uses=MAX(initial_uses, ?) WHERE code=?", (uses_left, uses_left, code))
            if is_vip is not None:
                is_vip = 1 if int(is_vip) else 0
                c.execute("UPDATE access_codes SET is_vip=? WHERE code=?", (is_vip, code))
            if duration_seconds is not None or is_unlimited is not None:
                duration_seconds = max(0, int(duration_seconds if duration_seconds is not None else code_row[4] or 0))
                is_unlimited = 1 if (is_unlimited if is_unlimited is not None else code_row[5]) else 0
                c.execute("UPDATE access_codes SET duration_seconds=?, is_unlimited=? WHERE code=?", (duration_seconds, is_unlimited, code))
            else:
                duration_seconds = int(code_row[4] or 0)
                is_unlimited = int(code_row[5] or 0)

            if redeemed:
                c.execute("SELECT uses_left, initial_uses, is_vip FROM free_logins WHERE phone=?", (phone,))
                account = c.fetchone()
                if account:
                    new_remaining = int(uses_left) if uses_left is not None else int(account[0] or 0)
                    new_vip = int(is_vip) if is_vip is not None else int(account[2] or 0)
                    used_so_far = max(0, int(account[1] or 0) - int(account[0] or 0))
                    new_initial = used_so_far + new_remaining
                    expiry = '' if is_unlimited else (datetime.utcnow() + timedelta(seconds=duration_seconds)).isoformat(timespec='seconds') if (duration_seconds is not None or data.get('reset_duration')) else None
                    if expiry is None:
                        c.execute("UPDATE free_logins SET uses_left=?, initial_uses=?, is_vip=? WHERE phone=?", (new_remaining, new_initial, new_vip, phone))
                    else:
                        c.execute("UPDATE free_logins SET uses_left=?, initial_uses=?, is_vip=?, expires_at=? WHERE phone=?", (new_remaining, new_initial, new_vip, expiry, phone))
                    c.execute("UPDATE activation_code_history SET issued_uses=?, is_vip=?, duration_seconds=?, is_unlimited=? WHERE code=?", (new_remaining, new_vip, duration_seconds, is_unlimited, code))
            conn.commit(); conn.close()
        return jsonify({"ok": True, "redeemed": redeemed})
    except (ValueError, TypeError):
        return jsonify({"error": "القيم المدخلة غير صحيحة"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@app.route("/api/reset_code_ip", methods=["POST"])
def api_reset_code_ip():
    if session.get("role") not in ("admin", "owner"):
        return jsonify({"error": "غير مصرح لك"}), 403
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip()
    if not code:
        return jsonify({"error": "الكود فارغ"}), 400
    with DB_LOCK:
        conn = sqlite3.connect(DB_FILE, timeout=30.0)
        c = conn.cursor()
        c.execute("UPDATE access_codes SET bound_ip = '' WHERE code = ? AND role != 'admin'", (code,))
        conn.commit()
        conn.close()
    return jsonify({"ok": True})

@app.route("/api/delete_code", methods=["POST"])
def api_delete_code():
    role = session.get("role")
    if role not in ("admin", "owner"):
        return jsonify({"error": "غير مصرح لك"}), 403
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip()
    if not code:
        return jsonify({"error": "الكود فارغ"}), 400

    with DB_LOCK:
        conn = sqlite3.connect(DB_FILE, timeout=30.0)
        c = conn.cursor()
        c.execute("SELECT account_phone, redeemed_at, prior_uses, prior_initial_uses, prior_is_vip, prior_expires_at, issued_uses FROM activation_code_history WHERE code = ?", (code,))
        hist = c.fetchone()
        if role == "owner":
            c.execute("DELETE FROM access_codes WHERE code = ? AND role != 'owner'", (code,))
        else:
            c.execute("DELETE FROM access_codes WHERE code = ? AND role = 'student'", (code,))
        deleted = c.rowcount

        if deleted and hist and hist[0] and hist[1]:
            phone = hist[0]
            c.execute("SELECT baseline_uses, baseline_initial_uses, baseline_is_vip, baseline_expires_at FROM activation_account_baselines WHERE account_phone = ?", (phone,))
            baseline = c.fetchone()
            if not baseline:
                c.execute("""SELECT prior_uses, prior_initial_uses, prior_is_vip, prior_expires_at
                             FROM activation_code_history WHERE account_phone = ? AND redeemed_at != ''
                             ORDER BY redeemed_at ASC LIMIT 1""", (phone,))
                baseline = c.fetchone() or (hist[2], hist[3], hist[4], hist[5])
                c.execute("""INSERT OR REPLACE INTO activation_account_baselines
                    (account_phone, baseline_uses, baseline_initial_uses, baseline_is_vip, baseline_expires_at)
                    VALUES (?, ?, ?, ?, ?)""", (phone, baseline[0] or 0, baseline[1] or 0, baseline[2] or 0, baseline[3] or ''))

            base_uses = int(baseline[0] or 0)
            base_initial = int(baseline[1] or 0)
            base_vip = int(baseline[2] or 0)
            base_expiry = baseline[3] or ''

            now = datetime.utcnow()
            target_issued = max(0, int(hist[6] or 0))
            c.execute("DELETE FROM activation_code_history WHERE code = ?", (code,))
            # Keep only the unused part of each activated code. Credits from other
            # codes are protected first; usage is charged against the code being removed.
            c.execute("SELECT uses_left, initial_uses FROM free_logins WHERE phone = ?", (phone,))
            current_account = c.fetchone() or (base_uses, base_initial)
            current_uses, current_initial = int(current_account[0] or 0), int(current_account[1] or 0)
            c.execute("""SELECT issued_uses, is_vip, duration_seconds, is_unlimited, redeemed_at,
                              duration_start_at, duration_end_at, permanent_uses
                       FROM activation_code_history
                       WHERE account_phone = ? AND redeemed_at != '' AND code != ?""", (phone, code))
            remaining_codes = c.fetchall()
            other_allocated = sum(max(0, int(row[0] or 0)) for row in remaining_codes)
            target_remaining = min(target_issued, max(0, current_uses - base_uses - other_allocated))
            restored_uses = max(0, current_uses - target_remaining)
            restored_initial = max(restored_uses, current_initial - target_remaining)
            restored_vip = max([base_vip] + [int(row[1] or 0) for row in remaining_codes])

            # Rebuild the timer from the original account expiry plus only the
            # still-valid time segments belonging to codes that remain activated.
            unlimited_active = any(int(row[3] or 0) for row in remaining_codes)
            base_dt = now
            if base_expiry:
                try:
                    parsed_base = datetime.fromisoformat(base_expiry)
                    if parsed_base > base_dt:
                        base_dt = parsed_base
                except Exception:
                    pass

            remaining_seconds = 0
            for row in remaining_codes:
                duration_seconds = max(0, int(row[2] or 0))
                if int(row[3] or 0) or duration_seconds <= 0:
                    continue
                try:
                    if row[6]:
                        segment_start = datetime.fromisoformat(row[5]) if row[5] else now
                        segment_end = datetime.fromisoformat(row[6])
                        remaining_from = max(now, segment_start)
                        remaining_seconds += max(0, int((segment_end - remaining_from).total_seconds()))
                    elif row[4]:
                        # Older activation records may not have segment timestamps.
                        redeemed_at = datetime.fromisoformat(row[4])
                        remaining_seconds += max(0, duration_seconds - max(0, int((now - redeemed_at).total_seconds())))
                    else:
                        remaining_seconds += duration_seconds
                except Exception:
                    remaining_seconds += duration_seconds

            if unlimited_active:
                restored_expiry = ''
            elif remaining_seconds > 0 or (base_expiry and base_dt > now):
                restored_expiry = (base_dt + timedelta(seconds=remaining_seconds)).isoformat(timespec='seconds')
            else:
                restored_expiry = ''

            c.execute("""UPDATE free_logins SET uses_left = ?, initial_uses = ?, is_vip = ?, expires_at = ?
                         WHERE phone = ?""", (restored_uses, restored_initial, restored_vip, restored_expiry, phone))
            if not remaining_codes:
                c.execute("DELETE FROM activation_account_baselines WHERE account_phone = ?", (phone,))
        elif deleted:
            c.execute("DELETE FROM activation_code_history WHERE code = ?", (code,))

        conn.commit()
        conn.close()
    return jsonify({"ok": True, "deleted": bool(deleted)})

@app.route("/api/clear_registered_users", methods=["POST"])
def api_clear_registered_users():
    if session.get("role") not in ("admin", "owner"):
        return jsonify({"error": "غير مصرح لك"}), 403
    with DB_LOCK:
        conn = sqlite3.connect(DB_FILE, timeout=30.0)
        c = conn.cursor()
        c.execute("DELETE FROM registered_users")
        conn.commit()
        conn.close()
    return jsonify({"ok": True})

@app.route("/api/stats")
def api_stats():
    if not session.get("authenticated"):
        return jsonify({"error": "غير مصرح"}), 401
    return jsonify(get_registered_stats())

@app.route("/api/start_multi", methods=["POST"])
def api_start_multi():
    if not session.get("authenticated"):
        return jsonify({"error": "غير مصرح"}), 401
    
    code = session.get("code")
    role = session.get("role")
    client_ip = get_client_ip()
    remaining_uses = 0

    data = request.get_json(silent=True) or {}
    visitor_id = (data.get("visitor_id") or "").strip() or uuid.uuid4().hex
    accounts = data.get("accounts") or []
    grade = (data.get("grade") or "grade2").strip()
    subject = (data.get("subject") or "js").strip()
    track = (data.get("track") or "general").strip()
    try:
        ranges = parse_ranges(data.get("ranges"), grade)
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400
    
    access_code = session.get("code", "") if role == 'student' else ""

    if not accounts:
        return jsonify({"error": "يرجى إدخال حساب واحد على الأقل."}), 400

    if role == 'free':
        with DB_LOCK:
            conn = sqlite3.connect(DB_FILE, timeout=30.0)
            c = conn.cursor()
            c.execute("SELECT uses_left, is_vip, is_deleted, is_banned, expires_at FROM free_logins WHERE phone = ? AND ip = ?", (code, client_ip))
            row = c.fetchone()
            if not row or row[2] or row[3]:
                conn.close()
                return jsonify({"error": "جلسة غير صالحة أو الحساب محظور/محذوف!"}), 403
            free_uses, free_vip, _, _, expiry = row
            if expiry and expiry <= datetime.utcnow().isoformat(timespec="seconds"):
                c.execute("UPDATE free_logins SET uses_left=0 WHERE phone=?", (code,)); conn.commit(); conn.close()
                return jsonify({"error": "انتهت مدة حسابك والفرص المتبقية أصبحت صفرًا."}), 403
            if not free_vip:
                chance_cost = 3 if grade == "grade2" and subject == "all" else 1
                if free_uses < chance_cost:
                    conn.close()
                    return jsonify({"error": f"هذا الاختيار يحتاج {chance_cost} فرص، والمتاح لديك {free_uses}."}), 403
                allowed_count = min(len(accounts), free_uses // chance_cost)
                accounts = accounts[:allowed_count]
                remaining_uses = free_uses
            else:
                remaining_uses = "∞ (VIP)"
            conn.close()
    elif role == 'student' and code:
        with DB_LOCK:
            conn = sqlite3.connect(DB_FILE, timeout=30.0)
            c = conn.cursor()
            c.execute("SELECT uses_left, is_vip FROM access_codes WHERE code = ?", (code,))
            row = c.fetchone()
            if not row:
                conn.close()
                return jsonify({"error": "الكود غير صالح!"}), 403
            uses_left, is_vip = row[0], row[1]
            
            if not is_vip:
                if uses_left <= 0:
                    conn.close()
                    return jsonify({"error": "عذراً، انتهت جميع الفرص المتاحة لهذا الكود!"}), 403
                
                allowed_count = min(len(accounts), uses_left)
                if allowed_count <= 0:
                    conn.close()
                    return jsonify({"error": "عذراً، لا توجد فرص كافية لحل أي حساب إضافي!"}), 403
                
                accounts = accounts[:allowed_count]
                remaining_uses = uses_left
            else:
                remaining_uses = 999
            conn.close()
    elif role in ('owner', 'admin'):
        remaining_uses = 999

    task_ids = []
    for acc in accounts:
        student_id = (acc.get("student_id") or "").strip()
        password = (acc.get("password") or "").strip()
        if not student_id or not password:
            continue

        task_id = uuid.uuid4().hex
        stop_event = threading.Event()
        with SESSIONS_LOCK:
            SESSIONS[task_id] = {
                "running": True,
                "stop_event": stop_event,
                "badge": "جاري الحل",
                "student_id": student_id,
                "password": password,
                "grade": grade,
                "raw_subject": subject,
                "ranges": ranges,
                "track": track,
                "visitor_id": visitor_id,
                "access_code": access_code,
                "student_name": "",
                "subject": subject,
                "status": "بدء الاتصال",
                "current": 0,
                "total": 0,
                "percent": 0,
                "login_auth_code": code or "مدير النظام",
                "logs": [f"[{student_id}] ... بدء الاتصال | كود المنصة: {student_id} | القائم بالحل: {code or 'مدير النظام'}"],
            }
        task_ids.append(task_id)

        t = threading.Thread(target=worker_solve, args=(task_id, visitor_id, student_id, password, grade, subject, track, access_code, role == 'free', client_ip, code or 'مدير النظام', ranges), daemon=True)
        t.start()

    return jsonify({"task_ids": task_ids, "remaining_uses": remaining_uses})

@app.route("/api/restart_task", methods=["POST"])
def api_restart_task():
    if not session.get("authenticated"):
        return jsonify({"error": "غير مصرح"}), 401

    data = request.get_json(silent=True) or {}
    old_tid = (data.get("task_id") or "").strip()
    visitor_id = (data.get("visitor_id") or "").strip() or uuid.uuid4().hex
    role = session.get("role")
    client_ip = get_client_ip()
    code = session.get("code")

    if role == 'free':
        with DB_LOCK:
            conn = sqlite3.connect(DB_FILE, timeout=30.0)
            c = conn.cursor()
            c.execute("SELECT uses_left, is_vip, is_deleted, is_banned FROM free_logins WHERE phone = ? AND ip = ?", (code, client_ip))
            row = c.fetchone()
            conn.close()
            if not row or row[2] or row[3]:
                return jsonify({"error": "الحساب محظور أو محذوف!"}), 403
            if not row[1] and row[0] <= 0:
                return jsonify({"error": "انتهت فرصك المتاحة! يرجى التواصل مع المالك لزيادة الفرص."}), 403

    with SESSIONS_LOCK:
        old_sess = SESSIONS.get(old_tid)
        if not old_sess:
            return jsonify({"error": "المهمة غير موجودة"}), 404
        old_sess["stop_event"].set()
        student_id = old_sess["student_id"]
        password = old_sess.get("password", "")
        grade = old_sess.get("grade", "grade2")
        subject = old_sess.get("raw_subject", "js")
        track = old_sess.get("track", "general")
        ranges = old_sess.get("ranges")
        access_code = old_sess.get("access_code", "")

    remaining_uses = 0

    if role == 'student' and code:
        with DB_LOCK:
            conn = sqlite3.connect(DB_FILE, timeout=30.0)
            c = conn.cursor()
            c.execute("SELECT uses_left, is_vip FROM access_codes WHERE code = ?", (code,))
            row = c.fetchone()
            conn.close()
            if not row:
                return jsonify({"error": "الكود غير صالح!"}), 403
            uses_left, is_vip = row[0], row[1]
            if not is_vip and uses_left <= 0:
                return jsonify({"error": "عذراً، انتهت جميع الفرص المتاحة لهذا الكود!"}), 403
            remaining_uses = 999 if is_vip else uses_left

    new_task_id = uuid.uuid4().hex
    stop_event = threading.Event()
    with SESSIONS_LOCK:
        SESSIONS[new_task_id] = {
            "running": True,
            "stop_event": stop_event,
            "badge": "جاري الحل",
            "student_id": student_id,
            "password": password,
            "grade": grade,
            "raw_subject": subject,
            "ranges": ranges,
            "track": track,
            "visitor_id": visitor_id,
            "access_code": access_code,
            "student_name": "",
            "subject": subject,
            "status": "بدء جديد...",
            "current": 0,
            "total": 0,
            "percent": 0,
            "login_auth_code": code or "مدير النظام",
            "logs": [f"[{student_id}] 🔄 بدء حل جديد... | كود المنصة: {student_id} | القائم بالحل: {code or 'مدير النظام'}"],
        }

    t = threading.Thread(target=worker_solve, args=(new_task_id, visitor_id, student_id, password, grade, subject, track, access_code, role == 'free', client_ip, code or 'مدير النظام', ranges), daemon=True)
    t.start()

    return jsonify({"new_task_id": new_task_id, "remaining_uses": remaining_uses})

@app.route("/api/stop_multi", methods=["POST"])
def api_stop_multi():
    if not session.get("authenticated"):
        return jsonify({"error": "غير مصرح"}), 401
    data = request.get_json(silent=True) or {}
    task_ids = data.get("task_ids") or []
    with SESSIONS_LOCK:
        for task_id in task_ids:
            sess = SESSIONS.get(task_id)
            if sess:
                sess["stop_event"].set()
    return jsonify({"ok": True})

@app.route("/api/account_status", methods=["GET"])
def api_account_status():
    if not session.get("authenticated"):
        return jsonify({"error":"غير مصرح"}), 401
    role=session.get("role"); code=session.get("code", "")
    if role in ("admin", "owner"):
        return jsonify({"unlimited":True,"is_vip":True,"uses_left":"∞"})
    if role == "free":
        with DB_LOCK:
            conn=sqlite3.connect(DB_FILE, timeout=30.0); c=conn.cursor()
            c.execute("SELECT uses_left,is_vip,expires_at FROM free_logins WHERE phone=? AND is_deleted=0",(code,)); row=c.fetchone()
            if not row:
                conn.close(); return jsonify({"error":"الحساب غير موجود"}),404
            uses_left,is_vip,expires_at=row
            if expires_at:
                try:
                    remaining=max(0,int((datetime.fromisoformat(expires_at)-datetime.utcnow()).total_seconds()))
                    if remaining == 0:
                        # Expire timed benefits but retain the unused permanent chances.
                        c.execute("SELECT baseline_uses FROM activation_account_baselines WHERE account_phone=?", (code,))
                        b = c.fetchone(); base = int(b[0] or 0) if b else 1
                        c.execute("SELECT COALESCE(SUM(issued_uses),0) FROM activation_code_history WHERE account_phone=? AND redeemed_at!='' AND permanent_uses=1", (code,))
                        perm_total = int((c.fetchone() or [0])[0] or 0)
                        c.execute("SELECT COALESCE(SUM(issued_uses),0) FROM activation_code_history WHERE account_phone=? AND redeemed_at!='' AND permanent_uses=0", (code,))
                        timed_total = int((c.fetchone() or [0])[0] or 0)
                        permanent_left = min(perm_total, max(0, int(uses_left or 0) - base - timed_total))
                        uses_left = max(0, base + permanent_left)
                        c.execute("UPDATE free_logins SET uses_left=?, initial_uses=MAX(initial_uses, ?), expires_at='' WHERE phone=?", (uses_left, uses_left, code))
                        conn.commit(); conn.close()
                        return jsonify({"has_timer":False,"unlimited":False,"uses_left":uses_left,"is_vip":bool(is_vip)})
                    conn.close()
                    return jsonify({"has_timer":True,"unlimited":False,"remaining_seconds":remaining,"uses_left":uses_left,"is_vip":bool(is_vip)})
                except Exception:
                    # Invalid legacy timestamps should not leave a broken visible timer.
                    c.execute("UPDATE free_logins SET expires_at='' WHERE phone=?",(code,))
                    conn.commit()
            conn.close()
        return jsonify({"has_timer":False,"unlimited":True,"uses_left":uses_left,"is_vip":bool(is_vip)})
    return jsonify({"unlimited":True,"uses_left":"∞"})


@app.route("/api/status_multi", methods=["POST"])
def api_status_multi():
    if not session.get("authenticated"):
        return jsonify({"error": "غير مصرح"}), 401
    data = request.get_json(silent=True) or {}
    task_ids = data.get("task_ids") or []
    result = {}
    
    code = session.get("code")
    role = session.get("role")
    client_ip = get_client_ip()
    current_uses_left = 999 if role in ('owner', 'admin') else 0
    
    if role == 'free':
        with DB_LOCK:
            conn = sqlite3.connect(DB_FILE, timeout=30.0)
            c = conn.cursor()
            c.execute("SELECT uses_left, is_vip FROM free_logins WHERE phone = ? AND is_deleted = 0", (code,))
            row = c.fetchone()
            if row:
                current_uses_left = "∞ (VIP)" if row[1] else row[0]
            conn.close()
    elif role == 'student' and code:
        with DB_LOCK:
            conn = sqlite3.connect(DB_FILE, timeout=30.0)
            c = conn.cursor()
            c.execute("SELECT uses_left, is_vip FROM access_codes WHERE code = ?", (code,))
            row = c.fetchone()
            if row:
                current_uses_left = "∞ (VIP)" if row[1] else row[0]
            conn.close()

    with SESSIONS_LOCK:
        for task_id in task_ids:
            sess = SESSIONS.get(task_id)
            if sess:
                result[task_id] = {
                    "running": sess["running"],
                    "badge": sess["badge"],
                    "student_id": sess["student_id"],
                    "password": sess["password"],
                    "student_name": sess["student_name"],
                    "subject": sess["subject"],
                    "status": sess["status"],
                    "current": sess["current"],
                    "total": sess["total"],
                    "percent": sess["percent"],
                    "login_auth_code": sess.get("login_auth_code", "-"),
                    "logs": sess["logs"],
                }
    return jsonify({"tasks": result, "remaining_uses": current_uses_left})

if __name__ == "__main__":
    init_db()
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
