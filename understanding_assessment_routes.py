from __future__ import annotations

import asyncio
import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from understanding_assessment_questions import ASSESSMENT_DEFINITIONS, LEGACY_DEFINITIONS
from gpt_module import GPTModule

BASE = Path(__file__).resolve().parent
DB_PATH = BASE / "data" / "understanding_assessments.db"
SITE_PATH = BASE / "data" / "site.json"
SITE = json.loads(SITE_PATH.read_text(encoding="utf-8")) if SITE_PATH.exists() else {"site_name": "BSSBU AI Studio"}
P = "/understanding"
KST = timezone(timedelta(hours=9))
COOKIE_SECURE = os.getenv("CHECKLIST_COOKIE_SECURE", "0") == "1"
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
router = APIRouter(prefix=P, include_in_schema=False)
templates = Jinja2Templates(directory=str(BASE / "templates"))
gpt = GPTModule()


@contextmanager
def db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
        connection.commit()
    finally:
        connection.close()


def init_db():
    with db() as connection:
        connection.execute("""CREATE TABLE IF NOT EXISTS attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            assessment_key TEXT NOT NULL,
            token TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            email TEXT NOT NULL,
            answers_json TEXT NOT NULL,
            score INTEGER NOT NULL,
            area_json TEXT NOT NULL,
            ai_report TEXT,
            created_at TEXT NOT NULL
        )""")
        if "version" not in {row[1] for row in connection.execute("PRAGMA table_info(attempts)")}:
            connection.execute("ALTER TABLE attempts ADD COLUMN version INTEGER NOT NULL DEFAULT 1")


init_db()


def now():
    return datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")


def definition(key, attempt=None):
    if attempt and attempt["version"] == 1:
        return LEGACY_DEFINITIONS.get(key)
    return ASSESSMENT_DEFINITIONS.get(key)


def page(request: Request, template_name: str, **context):
    return templates.TemplateResponse(request=request, name=f"understanding/{template_name}", context={"site": SITE, "page_title": "이해도 평가 & 자가진단", **context})


def cookie_name(key):
    return f"understanding_{key.replace('-', '_')}_token"


def set_cookie(response, key, value):
    response.set_cookie(cookie_name(key), value, max_age=60 * 60 * 12, httponly=True, samesite="lax", secure=COOKIE_SECURE, path=P)


def get_attempt(token):
    if not token:
        return None
    with db() as connection:
        return connection.execute("SELECT * FROM attempts WHERE token=?", (token,)).fetchone()


def safe_json(value, default):
    try:
        parsed = json.loads(str(value or "{}"))
        return parsed if isinstance(parsed, (dict, list)) else default
    except (TypeError, json.JSONDecodeError):
        return default


def area_scores(questions, answers):
    result = {}
    for question in questions:
        item = result.setdefault(question["area"], {"correct": 0, "total": 0})
        item["total"] += 1
        if answers.get(str(question["id"])) == question["answer"]:
            item["correct"] += 1
    for item in result.values():
        item["percent"] = round(item["correct"] / item["total"] * 100)
    return result


async def make_report(defn, score, areas, answers):
    wrong = [q for q in defn["questions"] if answers[str(q["id"])] != q["answer"]]
    focus = [area for area in sorted(areas, key=lambda a: areas[a]["percent"]) if areas[area]["percent"] < 100]
    steps = []
    for area in focus:
        q = next(item for item in wrong if item["area"] == area)
        steps.append(f'{area} · {q["id"]}번 {q["title"]} 문제에서 내 선택과 정답의 차이를 설명해 보세요.')
    result = {
        "level": f'{len(defn["questions"]) - len(wrong)}/{len(defn["questions"])}문항 정답',
        "summary": f"먼저 {focus[0]} 영역의 오답을 복습하세요." if focus else "모든 영역에서 전 문항을 맞혔습니다.",
        "focus": focus,
        "next_step": steps or ["실습 환경에서 조건을 하나 바꾸고 결과가 어떻게 달라지는지 확인해 보세요."],
    }
    if gpt.available and wrong:
        prompt = json.dumps({"과목": defn["title"], "점수": score, "영역": areas,
                             "오답 주제": [q["title"] for q in wrong]}, ensure_ascii=False)
        try:
            advice = await asyncio.wait_for(asyncio.to_thread(
                asyncio.run, gpt._text_request(
                    "주니어 학습자에게 오답 주제 하나를 연습하는 구체적인 실습과 확인 기준을 한국어 두 문장으로 제안하세요. 점수나 숙련도를 추측하지 마세요.",
                    prompt, 350)), timeout=10)
            if advice:
                result["advice"] = advice
        except (RuntimeError, OSError, ValueError, IndexError, TypeError, AttributeError):
            pass  # Scores and review remain available without the external service.
    return json.dumps(result, ensure_ascii=False)


@router.get("")
@router.get("/")
def hub(request: Request):
    return page(request, "hub.html", assessments=ASSESSMENT_DEFINITIONS)


@router.get("/{key}")
def assessment_start(request: Request, key: str):
    if key == "admin":
        return admin(request)
    defn = definition(key)
    if not defn:
        return Response("평가를 찾을 수 없습니다.", status_code=404)
    return page(request, "start.html", key=key, assessment=defn, question_count=len(defn["questions"]))


@router.post("/{key}/start")
async def assessment_start_post(request: Request, key: str):
    defn = definition(key)
    if not defn:
        return Response("평가를 찾을 수 없습니다.", status_code=404)
    form = await request.form()
    name = str(form.get("name", "")).strip()
    email = str(form.get("email", "")).strip()
    if not name or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return page(request, "start.html", key=key, assessment=defn, question_count=len(defn["questions"]), error="이름과 올바른 이메일 주소를 입력해 주세요.", name=name, email=email)
    token = secrets.token_urlsafe(24)
    with db() as connection:
        connection.execute("INSERT INTO attempts(assessment_key,token,name,email,answers_json,score,area_json,ai_report,created_at,version) VALUES(?,?,?,?,?,?,?,?,?,2)", (key, token, name, email, "{}", 0, "{}", "{}", now()))
    response = RedirectResponse(f"{P}/{key}/quiz", status_code=303)
    set_cookie(response, key, token)
    return response


@router.get("/{key}/quiz")
def quiz(request: Request, key: str):
    attempt = get_attempt(request.cookies.get(cookie_name(key)))
    defn = definition(key, attempt)
    if not defn:
        return Response("평가를 찾을 수 없습니다.", status_code=404)
    if not attempt or attempt["assessment_key"] != key:
        return RedirectResponse(f"{P}/{key}", status_code=303)
    if attempt["answers_json"] != "{}":
        return RedirectResponse(f"{P}/{key}/report/{attempt['token']}", status_code=303)
    return page(request, "quiz.html", key=key, assessment=defn, questions=defn["questions"], name=attempt["name"], question_count=len(defn["questions"]))


@router.post("/{key}/submit")
async def submit(request: Request, key: str):
    token = request.cookies.get(cookie_name(key))
    attempt = get_attempt(token)
    defn = definition(key, attempt)
    if not defn:
        return Response("평가를 찾을 수 없습니다.", status_code=404)
    if not attempt or attempt["assessment_key"] != key:
        return RedirectResponse(f"{P}/{key}", status_code=303)
    form = await request.form()
    if attempt["answers_json"] != "{}":
        return RedirectResponse(f"{P}/{key}/report/{token}", status_code=303)
    answers = {}
    for question in defn["questions"]:
        raw = form.get(f"q_{question['id']}")
        if raw in ("0", "1", "2", "3"):
            answers[str(question["id"])] = int(raw)
    if len(answers) != len(defn["questions"]):
        return Response("모든 문항에 답한 뒤 제출해 주세요.", status_code=422)
    correct = sum(answers.get(str(question["id"])) == question["answer"] for question in defn["questions"])
    score = round(correct / len(defn["questions"]) * 100)
    areas = area_scores(defn["questions"], answers)
    report = await make_report(defn, score, areas, answers)
    with db() as connection:
        connection.execute("UPDATE attempts SET answers_json=?,score=?,area_json=?,ai_report=? WHERE token=? AND answers_json='{}'", (json.dumps(answers), score, json.dumps(areas, ensure_ascii=False), report, token))
    return RedirectResponse(f"{P}/{key}/report/{token}", status_code=303)


@router.get("/{key}/report/{token}/download")
@router.get("/{key}/report/{token}")
def report(request: Request, key: str, token: str):
    attempt = get_attempt(token)
    defn = definition(key, attempt)
    if not defn or not attempt or attempt["assessment_key"] != key:
        return Response("리포트를 찾을 수 없습니다.", status_code=404)
    if request.cookies.get(cookie_name(key)) != token and not is_admin(request):
        return Response("접근 권한이 없습니다.", status_code=403)
    answers = safe_json(attempt["answers_json"], {})
    if not answers:
        return Response("아직 제출하지 않았습니다.", status_code=409)
    areas = area_scores(defn["questions"], answers)
    review = []
    for question in defn["questions"]:
        selected = answers.get(str(question["id"]))
        review.append({**question, "is_correct": selected == question["answer"], "selected_text": question["choices"][selected] if isinstance(selected, int) and 0 <= selected < len(question["choices"]) else "응답하지 않음", "answer_text": question["choices"][question["answer"]]})
    ranked_areas = sorted(areas.items(), key=lambda pair: pair[1]["percent"], reverse=True)
    download = request.url.path.endswith("/download")
    css = (BASE / "static/css/aws-assessment.css").read_text(encoding="utf-8") if download else None
    response = page(request, "report.html", download_css=css, key=key, assessment=defn, attempt=attempt, areas=areas, ranked_areas=ranked_areas, review=review, ai=safe_json(attempt["ai_report"], {}), admin_view=is_admin(request), question_count=len(defn["questions"]))
    response.headers["Cache-Control"] = "private, no-store"
    if download:
        response.headers["Content-Disposition"] = f'attachment; filename="{key}-report.html"'
    return response


@router.get("/admin/login")
def admin_login(request: Request):
    if is_admin(request):
        return RedirectResponse(f"{P}/admin", status_code=303)
    return page(request, "admin_login.html")


@router.post("/admin/login")
async def admin_login_post(request: Request):
    form = await request.form()
    if not ADMIN_PASSWORD or not hmac.compare_digest(str(form.get("password", "")), ADMIN_PASSWORD):
        return page(request, "admin_login.html", error="관리자 비밀번호가 맞지 않습니다.")
    response = RedirectResponse(f"{P}/admin", status_code=303)
    response.set_cookie("understanding_admin", hmac.new(ADMIN_PASSWORD.encode(), b"understanding-admin", hashlib.sha256).hexdigest(), max_age=60 * 60 * 12, httponly=True, samesite="lax", secure=COOKIE_SECURE, path=P)
    return response


def is_admin(request: Request):
    if not ADMIN_PASSWORD:
        return False
    expected = hmac.new(ADMIN_PASSWORD.encode(), b"understanding-admin", hashlib.sha256).hexdigest()
    return hmac.compare_digest(request.cookies.get("understanding_admin", ""), expected)


@router.get("/admin")
def admin(request: Request):
    if not is_admin(request):
        return RedirectResponse(f"{P}/admin/login", status_code=303)
    with db() as connection:
        rows = connection.execute("SELECT id,assessment_key,name,email,score,created_at,token,version FROM attempts WHERE answers_json!='{}' ORDER BY id DESC").fetchall()
    return page(request, "admin.html", rows=rows, assessments=ASSESSMENT_DEFINITIONS)


@router.get("/admin/export.csv")
def export_csv(request: Request):
    if not is_admin(request):
        return RedirectResponse(f"{P}/admin/login", status_code=303)
    with db() as connection:
        rows = connection.execute("SELECT id,assessment_key,name,email,score,area_json,created_at,version FROM attempts WHERE answers_json!='{}' ORDER BY id DESC").fetchall()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["ID", "평가", "이름", "이메일", "점수", "영역별 결과", "응시 시각", "시험 버전"])
    for row in rows:
        writer.writerow(list(row))
    return Response("\ufeff" + output.getvalue(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": "attachment; filename=understanding-assessment-results.csv"})
