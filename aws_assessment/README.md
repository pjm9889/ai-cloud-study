# AWS 이해도 평가

Terraform·Kubernetes를 시작하기 전 AWS 기초 이해도를 확인하는 기능입니다.

## 구성

- 공개 평가: `/aws-assessment/`
- 응시자 리포트: `/aws-assessment/report/{token}`
- 응시자 리포트 챗봇: 본인 점수·영역별 결과를 기준으로 보완 학습을 안내
- 강사용 현황: `/aws-assessment/admin`
- 강사용 멀티에이전트 리포트 분석: 응시자 리포트에서 분석·교육과정 추천·품질검수·종합 단계 실행
- 결과 다운로드: `/aws-assessment/admin/export.csv`, 응시자별 HTML 리포트 다운로드

## 데이터

- SQLite: `data/aws_assessment.db`
- 응시 결과: `aws_attempts`
- 사용자/강사 챗봇 대화: `aws_chat_messages`
- 강사용 멀티에이전트 중간 결과: `aws_agent_runs`

현재 응시자 규모가 약 15명이라 SQLite로 운영합니다. 데이터가 커지면 이 세 테이블을 PostgreSQL로 이전하면 됩니다.

## 코드 위치

- 문항: `aws_assessment_questions.py`
- FastAPI 라우트: `aws_assessment_routes.py`
- OpenAI 호출: `gpt_module.py`
- 화면: `templates/aws_assessment/`
- 스타일: `static/css/aws-assessment.css`

## 챗봇 제한

시험 중 챗봇은 문항 수, 특정 문항 보기, 선택지 연결, 영어 번역만 지원하며 정답과 해설은 제공하지 않습니다. 응시 후 챗봇은 해당 응시자의 리포트에 기반한 보완 학습 상담만 제공합니다.
