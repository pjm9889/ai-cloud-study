from __future__ import annotations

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

from understanding_assessment_questions import ASSESSMENT_DEFINITIONS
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


init_db()


def now():
    return datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")


def definition(key):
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


def fallback_report(title, score, areas):
    weakest = sorted(areas.items(), key=lambda pair: pair[1]["percent"])
    focus = [f"{name} ({data['percent']}%)" for name, data in weakest[:3]]
    if score >= 85:
        level = f"{title}의 핵심 구조를 안정적으로 이해하고 있습니다"
        next_step = ["실제 구성 파일과 장애 상황을 연결하는 실습으로 확장해 보세요."]
    elif score >= 65:
        level = "기본 개념은 있으나 구성과 운영 상황에서 복습이 필요합니다"
        next_step = ["점수가 낮은 영역의 용어와 통신 흐름을 작은 실습으로 다시 확인하세요."]
    else:
        level = "기초 개념을 순서대로 다시 정리할 필요가 있습니다"
        next_step = ["네트워크 경로·실행 단위·권한·상태 저장 순서로 기초를 복습하세요."]
    return json.dumps({"level": level, "summary": f"{score}% 정답률입니다. 우선 보완할 영역은 {', '.join(focus)}입니다.", "focus": focus, "next_step": next_step}, ensure_ascii=False)


async def make_report(defn, score, areas, answers):
    if not gpt.available:
        return fallback_report(defn["title"], score, areas)
    questions = defn["questions"]
    wrong = [question["text"] for question in questions if answers.get(str(question["id"])) != question["answer"]]
    return await gpt.assessment_consult(score, areas, wrong)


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
        connection.execute("INSERT INTO attempts(assessment_key,token,name,email,answers_json,score,area_json,ai_report,created_at) VALUES(?,?,?,?,?,?,?,?,?)", (key, token, name, email, "{}", 0, "{}", "{}", now()))
    response = RedirectResponse(f"{P}/{key}/quiz", status_code=303)
    set_cookie(response, key, token)
    return response


@router.get("/{key}/quiz")
def quiz(request: Request, key: str):
    defn = definition(key)
    attempt = get_attempt(request.cookies.get(cookie_name(key)))
    if not defn:
        return Response("평가를 찾을 수 없습니다.", status_code=404)
    if not attempt:
        return RedirectResponse(f"{P}/{key}", status_code=303)
    return page(request, "quiz.html", key=key, assessment=defn, questions=defn["questions"], name=attempt["name"], question_count=len(defn["questions"]))


@router.post("/{key}/submit")
async def submit(request: Request, key: str):
    defn = definition(key)
    token = request.cookies.get(cookie_name(key))
    attempt = get_attempt(token)
    if not defn:
        return Response("평가를 찾을 수 없습니다.", status_code=404)
    if not attempt or attempt["assessment_key"] != key:
        return RedirectResponse(f"{P}/{key}", status_code=303)
    form = await request.form()
    answers = {}
    for question in defn["questions"]:
        raw = form.get(f"q_{question['id']}")
        if raw is not None and str(raw).isdigit() and 0 <= int(raw) < len(question["choices"]):
            answers[str(question["id"])] = int(raw)
    correct = sum(answers.get(str(question["id"])) == question["answer"] for question in defn["questions"])
    score = round(correct / len(defn["questions"]) * 100)
    areas = area_scores(defn["questions"], answers)
    report = await make_report(defn, score, areas, answers)
    with db() as connection:
        connection.execute("UPDATE attempts SET answers_json=?,score=?,area_json=?,ai_report=? WHERE token=?", (json.dumps(answers), score, json.dumps(areas, ensure_ascii=False), report, token))
    return RedirectResponse(f"{P}/{key}/report/{token}", status_code=303)


@router.get("/{key}/report/{token}")
def report(request: Request, key: str, token: str):
    defn = definition(key)
    attempt = get_attempt(token)
    if not defn or not attempt or attempt["assessment_key"] != key:
        return Response("리포트를 찾을 수 없습니다.", status_code=404)
    if request.cookies.get(cookie_name(key)) != token and not is_admin(request):
        return Response("접근 권한이 없습니다.", status_code=403)
    answers = safe_json(attempt["answers_json"], {})
    areas = area_scores(defn["questions"], answers)
    review = []
    for question in defn["questions"]:
        selected = answers.get(str(question["id"]))
        review.append({**question, "is_correct": selected == question["answer"], "selected_text": question["choices"][selected] if isinstance(selected, int) and 0 <= selected < len(question["choices"]) else "응답하지 않음", "answer_text": question["choices"][question["answer"]]})
    ranked_areas = sorted(areas.items(), key=lambda pair: pair[1]["percent"], reverse=True)
    return page(request, "report.html", key=key, assessment=defn, attempt=attempt, areas=areas, ranked_areas=ranked_areas, review=review, ai=safe_json(attempt["ai_report"], {}), admin_view=is_admin(request), question_count=len(defn["questions"]))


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
        rows = connection.execute("SELECT id,assessment_key,name,email,score,created_at,token FROM attempts ORDER BY id DESC").fetchall()
    return page(request, "admin.html", rows=rows, assessments=ASSESSMENT_DEFINITIONS)


@router.get("/admin/export.csv")
def export_csv(request: Request):
    if not is_admin(request):
        return RedirectResponse(f"{P}/admin/login", status_code=303)
    with db() as connection:
        rows = connection.execute("SELECT id,assessment_key,name,email,score,area_json,created_at FROM attempts ORDER BY id DESC").fetchall()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["ID", "평가", "이름", "이메일", "점수", "영역별 결과", "응시 시각"])
    for row in rows:
        writer.writerow(list(row))
    return Response("\ufeff" + output.getvalue(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": "attachment; filename=understanding-assessment-results.csv"})
