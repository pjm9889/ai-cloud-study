from __future__ import annotations

import hashlib
import hmac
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

from aws_part2_questions import PART2_AREA_ORDER, PART2_QUESTIONS
from gpt_module import GPTModule

BASE = Path(__file__).resolve().parent
DB_PATH = BASE / "data" / "aws_part2_assessment.db"
SITE_PATH = BASE / "data" / "site.json"
SITE = json.loads(SITE_PATH.read_text(encoding="utf-8")) if SITE_PATH.exists() else {"site_name": "BSSBU AI Studio"}
P = "/aws-assessment/part2"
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
        connection.execute("""CREATE TABLE IF NOT EXISTS part2_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            email TEXT NOT NULL,
            answers_json TEXT NOT NULL,
            score INTEGER NOT NULL,
            area_json TEXT NOT NULL,
            ai_report TEXT,
            created_at TEXT NOT NULL
        )""")
        connection.execute("""CREATE TABLE IF NOT EXISTS part2_chat_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            attempt_token TEXT NOT NULL,
            actor TEXT NOT NULL,
            message TEXT NOT NULL,
            response TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""")


init_db()


def now():
    return datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")


def page(request: Request, template_name: str, **context):
    return templates.TemplateResponse(
        request=request,
        name=f"aws_assessment/{template_name}",
        context={
            "site": SITE,
            "page_title": "AWS Part 2 이해도 평가",
            "question_count": len(PART2_QUESTIONS),
            **context,
        },
    )


def set_cookie(response, name, value, max_age=60 * 60 * 4):
    response.set_cookie(name, value, max_age=max_age, httponly=True, samesite="lax", secure=COOKIE_SECURE, path=P)


def get_attempt(token):
    if not token:
        return None
    with db() as connection:
        return connection.execute("SELECT * FROM part2_attempts WHERE token=?", (token,)).fetchone()


def safe_json(value, default):
    try:
        parsed = json.loads(str(value or "{}"))
        return parsed if isinstance(parsed, (dict, list)) else default
    except (TypeError, json.JSONDecodeError):
        return default


def area_scores(answers):
    result = {}
    for question in PART2_QUESTIONS:
        area = question["area"]
        item = result.setdefault(area, {"correct": 0, "total": 0})
        item["total"] += 1
        if answers.get(str(question["id"])) == question["answer"]:
            item["correct"] += 1
    for item in result.values():
        item["percent"] = round(item["correct"] / item["total"] * 100)
    return result


def fallback_report(score, areas):
    weakest = sorted(areas.items(), key=lambda pair: pair[1]["percent"])
    if score >= 85:
        level = "Part 2 배포 구조를 안정적으로 이해하고 있습니다"
        next_step = ["GitHub Actions의 실패 복구와 운영 로그를 직접 검증해 보세요."]
    elif score >= 65:
        level = "핵심 흐름은 이해했지만 운영 검증을 더 연습해야 합니다"
        next_step = ["Docker·ECR·SSM 흐름과 S3 데이터 보호 실습을 다시 수행하세요."]
    else:
        level = "Part 2의 배포·운영 기초를 다시 정리할 필요가 있습니다"
        next_step = ["Docker 이미지와 EC2 실행 관계부터 시작해 ECR·SSM·Cron 순서로 복습하세요."]
    focus = [f"{name} ({data['percent']}%)" for name, data in weakest[:3]]
    return json.dumps({
        "level": level,
        "summary": f"{score}% 정답률입니다. 우선 보완할 영역은 {', '.join(focus)}입니다.",
        "focus": focus,
        "next_step": next_step,
    }, ensure_ascii=False)


async def ai_report(score, areas, answers):
    if not gpt.available:
        return fallback_report(score, areas)
    wrong = [question["text"] for question in PART2_QUESTIONS if answers.get(str(question["id"])) != question["answer"]]
    return await gpt.assessment_consult(score, areas, wrong)


def save_chat(token, actor, message, response):
    with db() as connection:
        connection.execute(
            "INSERT INTO part2_chat_messages(attempt_token,actor,message,response,created_at) VALUES(?,?,?,?,?)",
            (token, actor, message, response, now()),
        )


@router.get("")
@router.get("/")
def part2_start(request: Request):
    return page(request, "part2_start.html")


@router.post("/start")
async def part2_start_post(request: Request):
    form = await request.form()
    name = str(form.get("name", "")).strip()
    email = str(form.get("email", "")).strip()
    if not name or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return page(request, "part2_start.html", error="이름과 올바른 이메일 주소를 입력해 주세요.", name=name, email=email)
    token = secrets.token_urlsafe(24)
    response = RedirectResponse(f"{P}/quiz", status_code=303)
    set_cookie(response, "aws_part2_token", token)
    with db() as connection:
        connection.execute(
            "INSERT INTO part2_attempts(token,name,email,answers_json,score,area_json,created_at) VALUES(?,?,?,?,?,?,?)",
            (token, name, email, "{}", 0, "{}", now()),
        )
    return response


@router.get("/quiz")
def part2_quiz(request: Request):
    attempt = get_attempt(request.cookies.get("aws_part2_token"))
    if not attempt:
        return RedirectResponse(P, status_code=303)
    return page(request, "part2_quiz.html", questions=PART2_QUESTIONS, name=attempt["name"])


@router.post("/submit")
async def part2_submit(request: Request):
    token = request.cookies.get("aws_part2_token")
    attempt = get_attempt(token)
    if not attempt:
        return RedirectResponse(P, status_code=303)
    form = await request.form()
    answers = {}
    for question in PART2_QUESTIONS:
        raw = form.get(f"q_{question['id']}")
        if raw is not None and str(raw).isdigit() and 0 <= int(raw) < len(question["choices"]):
            answers[str(question["id"])] = int(raw)
    correct = sum(answers.get(str(question["id"])) == question["answer"] for question in PART2_QUESTIONS)
    score = round(correct / len(PART2_QUESTIONS) * 100)
    areas = area_scores(answers)
    report = await ai_report(score, areas, answers)
    with db() as connection:
        connection.execute(
            "UPDATE part2_attempts SET answers_json=?,score=?,area_json=?,ai_report=? WHERE token=?",
            (json.dumps(answers), score, json.dumps(areas, ensure_ascii=False), report, token),
        )
    return RedirectResponse(f"{P}/report/{token}", status_code=303)


@router.get("/report/{token}")
def part2_report(request: Request, token: str):
    attempt = get_attempt(token)
    if not attempt:
        return RedirectResponse(P, status_code=303)
    if request.cookies.get("aws_part2_token") != token:
        return Response("접근 권한이 없습니다.", status_code=403)
    answers = safe_json(attempt["answers_json"], {})
    areas = area_scores(answers)
    review = []
    for question in PART2_QUESTIONS:
        selected = answers.get(str(question["id"]))
        review.append({
            **question,
            "is_correct": selected == question["answer"],
            "selected_text": question["choices"][selected] if isinstance(selected, int) and 0 <= selected < len(question["choices"]) else "응답하지 않음",
            "answer_text": question["choices"][question["answer"]],
        })
    ranked_areas = sorted(areas.items(), key=lambda pair: pair[1]["percent"], reverse=True)
    ai = safe_json(attempt["ai_report"], {})
    return page(request, "part2_report.html", attempt=attempt, areas=areas, ranked_areas=ranked_areas, review=review, ai=ai)


@router.post("/api/report-chat")
async def part2_report_chat(request: Request):
    token = request.cookies.get("aws_part2_token", "")
    attempt = get_attempt(token)
    if not attempt:
        return JSONResponse({"answer": "Part 2 리포트 인증이 필요합니다."}, status_code=401)
    payload = await request.json()
    message = str(payload.get("message", "")).strip()
    if not message:
        return JSONResponse({"answer": "Docker·ECR·EC2·SSM·GitHub Actions·Cron 중 궁금한 영역을 질문해 주세요."})
    areas = safe_json(attempt["area_json"], {})
    report_data = {"score": attempt["score"], "areas": areas, "ai_report": safe_json(attempt["ai_report"], {})}
    if gpt.available:
        answer = await gpt.assessment_report_chat(message, report_data)
    else:
        answer = "AI 리포트 상담은 현재 연결되지 않았습니다. 점수가 낮은 영역부터 Part 2 실습을 다시 확인해 보세요."
    save_chat(token, "part2_report_user", message, answer)
    return JSONResponse({"answer": answer})


@router.get("/report/{token}/download")
def part2_report_download(request: Request, token: str):
    attempt = get_attempt(token)
    if not attempt or request.cookies.get("aws_part2_token") != token:
        return Response("접근 권한이 없습니다.", status_code=403)
    areas = safe_json(attempt["area_json"], {})
    lines = ["<!doctype html><html lang='ko'><meta charset='utf-8'><title>AWS Part 2 이해도 평가 리포트</title><body>", f"<h1>AWS Part 2 이해도 평가 리포트</h1><p>응시자: {attempt['name']} · 점수: {attempt['score']}%</p><h2>영역별 결과</h2><ul>"]
    lines += [f"<li>{name}: {data['correct']}/{data['total']} ({data['percent']}%)</li>" for name, data in areas.items()]
    lines += ["</ul></body></html>"]
    return HTMLResponse("".join(lines), headers={"Content-Disposition": f"attachment; filename=aws-part2-assessment-{attempt['id']}.html"})
