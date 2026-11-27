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

from aws_assessment_questions import QUESTIONS
from gpt_module import GPTModule

BASE = Path(__file__).resolve().parent
DB_PATH = BASE / "data" / "aws_assessment.db"
SITE_PATH = BASE / "data" / "site.json"
SITE = json.loads(SITE_PATH.read_text(encoding="utf-8")) if SITE_PATH.exists() else {"site_name": "BSSBU AI Studio"}
P = "/aws-assessment"
KST = timezone(timedelta(hours=9))
COOKIE_SECURE = os.getenv("CHECKLIST_COOKIE_SECURE", "0") == "1"
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
router = APIRouter(prefix=P, include_in_schema=False)
templates = Jinja2Templates(directory=str(BASE / "templates"))
gpt = GPTModule()

REPORT_AREA_GROUPS = {
    "AWS 구조·운영": {"AWS 기본 구조", "AZ·네트워크 설계", "운영 설계"},
    "VPC·네트워크": {"VPC·네트워크"},
    "컴퓨팅·스토리지": {"EC2", "EC2·스토리지"},
    "보안·접근 제어": {"보안 그룹", "IAM·보안", "SSM"},
    "DNS·데이터 서비스": {"DNS", "RDS", "Athena"},
}


@contextmanager
def db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS aws_attempts (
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
        c.execute("""CREATE TABLE IF NOT EXISTS aws_chat_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            attempt_token TEXT,
            actor TEXT NOT NULL,
            message TEXT NOT NULL,
            response TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS aws_agent_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            attempt_token TEXT,
            question TEXT NOT NULL,
            agents_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""")


init_db()


def now():
    return datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")


def page(request: Request, template_name: str, **context):
    return templates.TemplateResponse(request=request, name=f"aws_assessment/{template_name}", context={"site": SITE, "page_title": "AWS 이해도 평가", "question_count": len(QUESTIONS), **context})


def set_cookie(response, name, value, max_age=60 * 60 * 24):
    response.set_cookie(name, value, max_age=max_age, httponly=True, samesite="lax", secure=COOKIE_SECURE, path=P)


def admin_value():
    if not ADMIN_PASSWORD:
        return ""
    return hmac.new(ADMIN_PASSWORD.encode(), b"aws-assessment-admin", hashlib.sha256).hexdigest()


def is_admin(request: Request):
    return bool(ADMIN_PASSWORD) and hmac.compare_digest(request.cookies.get("aws_assessment_admin", ""), admin_value())


def get_attempt(token):
    with db() as c:
        return c.execute("SELECT * FROM aws_attempts WHERE token=?", (token,)).fetchone()


def save_chat(token, actor, message, response):
    with db() as c:
        c.execute("INSERT INTO aws_chat_messages(attempt_token,actor,message,response,created_at) VALUES(?,?,?,?,?)", (token, actor, message, response, now()))


def save_agent_run(token, question, agents):
    with db() as c:
        c.execute("INSERT INTO aws_agent_runs(attempt_token,question,agents_json,created_at) VALUES(?,?,?,?)", (token, question, json.dumps(agents, ensure_ascii=False), now()))


def area_scores(answers):
    result = {}
    for q in QUESTIONS:
        area = next((name for name, members in REPORT_AREA_GROUPS.items() if q["area"] in members), q["area"])
        item = result.setdefault(area, {"correct": 0, "total": 0})
        item["total"] += 1
        if answers.get(str(q["id"])) == q["answer"]:
            item["correct"] += 1
    for item in result.values():
        item["percent"] = round(item["correct"] / item["total"] * 100)
    return result


def fallback_report(score, areas):
    weak = sorted(areas.items(), key=lambda pair: pair[1]["percent"])
    if score >= 85:
        level = "기초 구조가 안정적입니다"
        next_step = ["Terraform으로 VPC·EC2·RDS를 코드로 옮기는 실습을 시작해도 좋습니다."]
    elif score >= 65:
        level = "핵심 개념은 있으나 구성 시 확인이 필요합니다"
        next_step = ["네트워크와 운영 접근 경로를 작은 실습으로 반복한 뒤 Terraform으로 넘어가세요."]
    else:
        level = "AWS 인프라 기초를 다시 다질 필요가 있습니다"
        next_step = ["VPC·AZ·라우팅·EC2·IAM·SSM 순서로 기초 실습을 먼저 진행하세요."]
    focus = [f"{name} ({data['percent']}%)" for name, data in weak[:3]]
    return json.dumps({"level": level, "summary": f"{score}% 정답률입니다. 통합 평가영역 기준 우선 보완할 항목은 {', '.join(focus)}입니다.", "focus": focus, "next_step": next_step}, ensure_ascii=False)


async def ai_report(score, areas, answers):
    if not gpt.available:
        return fallback_report(score, areas)
    wrong = [q["text"] for q in QUESTIONS if answers.get(str(q["id"])) != q["answer"]]
    return await gpt.assessment_consult(score, areas, wrong)


def safe_json(value, default):
    try:
        text = str(value or "").strip().replace(chr(96) * 3 + "json", "").replace(chr(96) * 3, "").strip()
        start, end = text.find("{"), text.rfind("}")
        parsed = json.loads(text[start:end + 1] if start >= 0 and end > start else text)
        if isinstance(parsed, str):
            parsed = json.loads(parsed)
        return parsed if isinstance(parsed, (dict, list)) else default
    except (TypeError, json.JSONDecodeError):
        return default


def normalize_ai_report(value):
    ai = safe_json(value, {})
    if not isinstance(ai, dict):
        return {}
    nested = ai.get("summary")
    if isinstance(nested, str) and nested.lstrip().startswith("{"):
        parsed = safe_json(nested, {})
        if isinstance(parsed, dict) and parsed.get("summary"):
            ai = parsed
    if isinstance(ai.get("focus"), str): ai["focus"] = [ai["focus"]]
    if isinstance(ai.get("next_step"), str): ai["next_step"] = [ai["next_step"]]
    return ai


@router.get("")
@router.get("/")
def assessment_start(request: Request):
    return page(request, "start.html")


@router.post("/start")
async def assessment_start_post(request: Request):
    form = await request.form()
    name = str(form.get("name", "")).strip()
    email = str(form.get("email", "")).strip()
    if not name or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return page(request, "start.html", error="이름과 올바른 이메일 주소를 입력해 주세요.", name=name, email=email)
    token = secrets.token_urlsafe(24)
    response = RedirectResponse(f"{P}/quiz", status_code=303)
    set_cookie(response, "aws_assessment_token", token, 60 * 60 * 4)
    with db() as c:
        c.execute("INSERT INTO aws_attempts(token,name,email,answers_json,score,area_json,created_at) VALUES(?,?,?,?,?,?,?)", (token, name, email, "{}", 0, "{}", now()))
    return response


@router.get("/quiz")
def quiz(request: Request):
    token = request.cookies.get("aws_assessment_token")
    attempt = get_attempt(token) if token else None
    if not attempt:
        return RedirectResponse(P, status_code=303)
    return page(request, "quiz.html", questions=QUESTIONS, name=attempt["name"])


@router.post("/submit")
async def submit(request: Request):
    token = request.cookies.get("aws_assessment_token")
    attempt = get_attempt(token) if token else None
    if not attempt:
        return RedirectResponse(P, status_code=303)
    form = await request.form()
    answers = {}
    for q in QUESTIONS:
        raw = form.get(f"q_{q['id']}")
        if raw is not None and str(raw).isdigit() and 0 <= int(raw) < len(q["choices"]):
            answers[str(q["id"])] = int(raw)
    score = sum(answers.get(str(q["id"])) == q["answer"] for q in QUESTIONS)
    percent = round(score / len(QUESTIONS) * 100)
    areas = area_scores(answers)
    report = await ai_report(percent, areas, answers)
    with db() as c:
        c.execute("UPDATE aws_attempts SET answers_json=?,score=?,area_json=?,ai_report=? WHERE token=?", (json.dumps(answers), percent, json.dumps(areas, ensure_ascii=False), report, token))
    return RedirectResponse(f"{P}/report/{token}", status_code=303)


@router.get("/report/{token}")
def report(request: Request, token: str):
    attempt = get_attempt(token)
    if not attempt:
        return RedirectResponse(P, status_code=303)
    if not (request.cookies.get("aws_assessment_token") == token or is_admin(request)):
        return Response("접근 권한이 없습니다.", status_code=403)
    answers = safe_json(attempt["answers_json"], {})
    areas = area_scores(answers)
    correct_count = sum(answers.get(str(q["id"])) == q["answer"] for q in QUESTIONS)
    ai = normalize_ai_report(attempt["ai_report"])
    review = []
    for q in QUESTIONS:
        selected = answers.get(str(q["id"]))
        review.append({
            **q,
            "selected": selected,
            "is_correct": selected == q["answer"],
            "selected_text": q["choices"][selected] if isinstance(selected, int) and 0 <= selected < len(q["choices"]) else "응답하지 않음",
            "answer_text": q["choices"][q["answer"]],
        })
    ranked_areas = sorted(areas.items(), key=lambda pair: pair[1]["percent"], reverse=True)
    return page(request, "report.html", attempt=attempt, areas=areas, ranked_areas=ranked_areas,
                correct_count=correct_count, review=review, ai=ai, questions=QUESTIONS,
                admin_view=is_admin(request))


@router.get("/report/{token}/download")
def report_download(request: Request, token: str):
    attempt = get_attempt(token)
    if not attempt or not (request.cookies.get("aws_assessment_token") == token or is_admin(request)):
        return Response("접근 권한이 없습니다.", status_code=403)
    areas = area_scores(safe_json(attempt["answers_json"], {}))
    ai = normalize_ai_report(attempt["ai_report"])
    lines = ["<!doctype html><html lang='ko'><meta charset='utf-8'><title>AWS 이해도 평가 리포트</title><body>", f"<h1>AWS 이해도 평가 리포트</h1><p>응시자: {attempt['name']} · 점수: {attempt['score']}%</p>", "<h2>영역별 결과</h2><ul>"]
    lines += [f"<li>{name}: {data['correct']}/{data['total']} ({data['percent']}%)</li>" for name, data in areas.items()]
    lines += ["</ul><h2>AI 컨설팅</h2>", f"<p>{ai.get('summary','')}</p><p>{ai.get('next_step','')}</p>", "</body></html>"]
    return HTMLResponse("".join(lines), headers={"Content-Disposition": f"attachment; filename=aws-assessment-{attempt['id']}.html"})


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
    set_cookie(response, "aws_assessment_admin", admin_value(), 60 * 60 * 12)
    return response


@router.get("/admin/logout")
def admin_logout():
    response = RedirectResponse(f"{P}/admin/login", status_code=303)
    response.delete_cookie("aws_assessment_admin", path=P)
    return response


@router.get("/admin")
def admin(request: Request):
    if not is_admin(request):
        return RedirectResponse(f"{P}/admin/login", status_code=303)
    with db() as c:
        attempts = c.execute("SELECT id,token,name,email,score,created_at FROM aws_attempts ORDER BY id DESC").fetchall()
    return page(request, "admin.html", attempts=attempts)


@router.get("/admin/export.csv")
def admin_export(request: Request):
    if not is_admin(request):
        return RedirectResponse(f"{P}/admin/login", status_code=303)
    with db() as c:
        rows = c.execute("SELECT id,name,email,score,area_json,created_at FROM aws_attempts ORDER BY id DESC").fetchall()
    buf = io.StringIO(); writer = csv.writer(buf); writer.writerow(["ID", "이름", "이메일", "점수", "영역별 결과", "응시 시각"])
    for row in rows:
        writer.writerow([row["id"], row["name"], row["email"], row["score"], row["area_json"], row["created_at"]])
    return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": "attachment; filename=aws-assessment-results.csv"})


@router.post("/api/chat")
async def chat(request: Request):
    payload = await request.json()
    message = str(payload.get("message", "")).strip()
    if not message:
        return JSONResponse({"answer": "문항 번호, 전체 문항 수, 영어 번역 등을 질문해 주세요."})
    token = request.cookies.get("aws_assessment_token")
    answered_ids = {str(value).replace("q_", "") for value in payload.get("answered_ids", [])}
    if not gpt.available:
        answer = "문항 안내 AI가 현재 연결되지 않았습니다. 잠시 후 다시 시도해 주세요."
        save_chat(token, "user", message, answer)
        return JSONResponse({"answer": answer}, status_code=503)
    try:
        intent = await gpt.assessment_question_intent(message, QUESTIONS)
    except Exception:
        answer = "문항 안내 AI가 요청을 분류하지 못했습니다. 문항 번호나 주제를 조금 더 구체적으로 입력해 주세요."
        save_chat(token, "user", message, answer)
        return JSONResponse({"answer": answer})
    kind = str(intent.get("intent", "unknown"))
    ids = []
    for value in intent.get("question_ids", []):
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if any(q["id"] == number for q in QUESTIONS) and number not in ids:
            ids.append(number)
    if kind == "count":
        answer = f"현재 AWS 이해도 평가에는 총 {len(QUESTIONS)}문제가 있습니다."
    elif kind == "unanswered":
        answered_count = len({value for value in answered_ids if value.isdigit() and 1 <= int(value) <= len(QUESTIONS)})
        answer = f"현재 체크한 문항은 {answered_count}개이고, 아직 체크하지 않은 문항은 {len(QUESTIONS) - answered_count}개입니다."
    elif kind == "refuse":
        answer = "시험 답안이나 해설은 제공하지 않습니다. 문항 확인, 선택지 연결, 영어 번역만 도와드릴 수 있습니다."
    elif kind in {"show", "translate"} and ids:
        selected = [q for q in QUESTIONS if q["id"] in ids]
        if kind == "translate":
            public = [{"id": q["id"], "title": q["title"], "scenario": q["scenario"], "text": q["text"], "choices": q["choices"]} for q in selected]
            answer = await gpt.assessment_question_chat(message, public)
        else:
            blocks = []
            for q in selected:
                blocks.append(f"문제 {q['id']} · {q['title']}\n\n{q['scenario']}\n{q['text']}\n\n" + "\n".join(f"{chr(65+i)}. {choice}" for i, choice in enumerate(q["choices"])))
            answer = "\n\n".join(blocks)
    else:
        answer = "문항 수, 특정 번호, 주제별 문항, 영어 번역을 도와드릴 수 있습니다. 예: ‘VPC 관련 문제 1, 2, 3 알려줘’"
    save_chat(token, "user", message, answer)
    return JSONResponse({"answer": answer})


@router.post("/api/admin-chat")
async def admin_chat(request: Request):
    if not is_admin(request):
        return JSONResponse({"answer": "강사 인증이 필요합니다."}, status_code=401)
    payload = await request.json()
    message = str(payload.get("message", "")).strip()
    token = str(payload.get("token", "")).strip()
    attempt = get_attempt(token)
    if not attempt:
        return JSONResponse({"answer": "선택된 응시 리포트를 찾을 수 없습니다."}, status_code=404)
    if not message:
        return JSONResponse({"answer": "응시자의 취약 영역이나 다음 실습을 질문해 주세요."})
    report_data = {"name": attempt["name"], "score": attempt["score"], "areas": safe_json(attempt["area_json"], {}), "ai_report": safe_json(attempt["ai_report"], {})}
    if gpt.available:
        answer, agents = await gpt.assessment_admin_multi_agent(message, report_data)
        save_agent_run(token, message, agents)
    else:
        answer = "OPENAI_API_KEY가 설정되지 않아 AI 상담을 실행할 수 없습니다. 저장된 점수와 영역별 결과는 확인할 수 있습니다."
    save_chat(token, "admin", message, answer)
    return JSONResponse({"answer": answer})


@router.post("/api/report-chat")
async def report_chat(request: Request):
    token = request.cookies.get("aws_assessment_token", "")
    attempt = get_attempt(token)
    if not attempt:
        return JSONResponse({"answer": "응시 리포트 인증이 필요합니다."}, status_code=401)
    payload = await request.json()
    message = str(payload.get("message", "")).strip()
    if not message:
        return JSONResponse({"answer": "본인 리포트의 보완 학습이나 실습 순서를 질문해 주세요."})
    report_data = {"score": attempt["score"], "areas": safe_json(attempt["area_json"], {}), "ai_report": safe_json(attempt["ai_report"], {})}
    if gpt.available:
        answer = await gpt.assessment_report_chat(message, report_data)
    else:
        answer = "AI 리포트 상담은 현재 API 키가 설정된 서버에서 사용할 수 있습니다. 우선 리포트의 점수가 낮은 영역부터 VPC·EC2·IAM·SSM 순서로 복습해 보세요."
    save_chat(token, "report_user", message, answer)
    return JSONResponse({"answer": answer})
