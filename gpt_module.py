"""Reusable server-side GPT module for BSSBU and future projects."""
import json, os, urllib.error, urllib.request
def _load_env(path=None):
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env')
    if not os.path.exists(path): return
    with open(path,encoding='utf-8') as f:
        for raw in f:
            line=raw.strip()
            if not line or line.startswith('#') or '=' not in line: continue
            key,val=line.split('=',1); os.environ.setdefault(key.strip(),val.strip().strip('"').strip("'"))
class GPTModule:
    def __init__(self):
        _load_env(); self.api_key=os.getenv('OPENAI_API_KEY','').strip(); self.model=os.getenv('OPENAI_MODEL','gpt-4o-mini').strip(); self.base_url=os.getenv('OPENAI_BASE_URL','https://api.openai.com/v1/chat/completions').strip()
    @property
    def available(self): return bool(self.api_key)
    async def sql_from_text(self, instruction, schema):
        if not self.available: raise RuntimeError('OPENAI_API_KEY가 서버 .env에 설정되지 않았습니다.')
        system='''너는 SQLite 관리자용 SQL 생성기다. 사용자의 자연어 요청을 SQLite SQL 한 문장으로 변환하라. 제공된 스키마에 존재하는 테이블과 컬럼만 사용하라. 결과는 마크다운, 설명, 코드펜스 없이 SQL 한 문장만 출력하라. 사용자가 조회를 원하면 SELECT를, 데이터 추가/수정 요청이면 INSERT/UPDATE를 사용하라. DROP, ALTER, ATTACH, DETACH, VACUUM, REINDEX는 만들지 마라. 요청이 모호하면 가장 안전한 SELECT를 만들고, 존재하지 않는 테이블을 임의로 만들지 마라.'''
        prompt=f'현재 SQLite 스키마:\n{json.dumps(schema,ensure_ascii=False)}\n\n자연어 요청:\n{instruction}'
        body=json.dumps({'model':self.model,'messages':[{'role':'system','content':system},{'role':'user','content':prompt}],'temperature':0,'max_tokens':400}).encode()
        req=urllib.request.Request(self.base_url,data=body,headers={'Authorization':f'Bearer {self.api_key}','Content-Type':'application/json'})
        try:
            with urllib.request.urlopen(req,timeout=45) as response: data=json.loads(response.read().decode())
            return data['choices'][0]['message']['content'].strip().replace('```sql','').replace('```','').strip()
        except (urllib.error.HTTPError,urllib.error.URLError,KeyError,json.JSONDecodeError) as exc: raise RuntimeError(f'GPT SQL 생성 실패: {exc}') from exc
    async def reply(self,message,detections,events,messages,kind='chat'):
        if not self.available: raise RuntimeError('OPENAI_API_KEY가 서버 .env에 설정되지 않았습니다.')
        if kind == 'summary':
            system='너는 BSSBU AI Studio의 장면 해석 AI다. 제공된 COCO-SSD 탐지 결과와 이벤트를 단순 나열하지 말고, 운영자 관점에서 현재 장면의 의미, 주의할 점, 다음 행동을 한국어로 3~5문장으로 요약하라. 관측되지 않은 사실은 추측하지 말라.'
        elif kind == 'vision_insight':
            system='너는 BSSBU AI Studio의 이미지 분석 인사이트 AI다. 이미지는 제공되지 않았고, 브라우저가 계산한 OpenCV 계열 통계(밝기 평균, 명암 표준편차, 채도, 16구간 밝기 히스토그램, 엣지 밀도)와 전이학습 분류 결과만 제공된다. 이 수치를 해석해 노출·대비·색감·디테일·분류 신뢰도를 설명하고, 사진 정리나 보정에 도움이 되는 다음 행동을 한국어 3~5문장으로 제안하라. 이미지 내용을 추측하거나 객체를 단정하지 말라.'
        else:
            system='너는 BSSBU AI Studio의 일반 GPT 대화 모듈이다. 사용자의 질문에 일반적인 지식과 자연스러운 대화로 답하라. 카메라 탐지 컨텍스트는 관련 질문일 때만 참고하고, 관련 없으면 무시하라. 확실하지 않은 사실은 추측하지 말고 한국어로 자연스럽게 답하라.'
        context={'detections':detections[-30:],'events':events[-12:],'recent_messages':messages[-10:]}
        prompt=f'현재 관측 컨텍스트:\n{json.dumps(context,ensure_ascii=False)}\n\n운영자 요청:\n{message}'
        body=json.dumps({'model':self.model,'messages':[{'role':'system','content':system},{'role':'user','content':prompt}],'temperature':.2,'max_tokens':500}).encode()
        req=urllib.request.Request(self.base_url,data=body,headers={'Authorization':f'Bearer {self.api_key}','Content-Type':'application/json'})
        try:
            with urllib.request.urlopen(req,timeout=45) as response: data=json.loads(response.read().decode())
            return data['choices'][0]['message']['content'].strip()
        except (urllib.error.HTTPError,urllib.error.URLError,KeyError,json.JSONDecodeError) as exc: raise RuntimeError(f'GPT 요청 실패: {exc}') from exc

    async def _text_request(self, system, prompt, max_tokens=700):
        if not self.available: raise RuntimeError('OPENAI_API_KEY가 서버 .env에 설정되지 않았습니다.')
        body=json.dumps({'model':self.model,'messages':[{'role':'system','content':system},{'role':'user','content':prompt}],'temperature':.2,'max_tokens':max_tokens}).encode()
        req=urllib.request.Request(self.base_url,data=body,headers={'Authorization':f'Bearer {self.api_key}','Content-Type':'application/json'})
        try:
            with urllib.request.urlopen(req,timeout=45) as response: data=json.loads(response.read().decode())
            return data['choices'][0]['message']['content'].strip()
        except (urllib.error.HTTPError,urllib.error.URLError,KeyError,json.JSONDecodeError) as exc: raise RuntimeError(f'GPT 요청 실패: {exc}') from exc

    async def assessment_consult(self, score, areas, wrong_questions):
        system='''너는 AWS 기초 이해도 평가의 학습 컨설턴트다. 반드시 유효한 JSON만 출력하라. 마크다운 코드펜스, 머리말, 추가 설명을 절대 붙이지 마라.
JSON 키는 level, summary, focus, next_step이다. focus와 next_step은 문자열 배열이며 각각 최대 3개다.
제공된 점수와 통합 평가영역 결과만 근거로 판단하고, 점수에 없는 사실이나 학습자의 경험을 추측하지 마라.
summary에는 전체 점수와 가장 중요한 보완 방향을 자연스러운 한국어로 작성하라. focus에는 낮은 점수의 통합영역을 우선순위 순으로 넣어라. next_step에는 Terraform·Kubernetes에 들어가기 전 수행할 구체적인 실습 순서를 넣어라.
시험 정답, 특정 문항의 정답·해설, 원문 JSON을 출력하지 마라.'''
        prompt=json.dumps({'score':score,'areas':areas,'wrong_question_topics':wrong_questions},ensure_ascii=False)
        text=await self._text_request(system,prompt,500)
        try:
            cleaned=text.replace(chr(96) * 3 + "json","").replace(chr(96) * 3,"").strip()
            start, end = cleaned.find("{"), cleaned.rfind("}")
            data=json.loads(cleaned[start:end+1] if start >= 0 and end > start else cleaned)
            data.setdefault("focus", []); data.setdefault("next_step", [])
            if isinstance(data["focus"], str): data["focus"]=[data["focus"]]
            if isinstance(data["next_step"], str): data["next_step"]=[data["next_step"]]
            return json.dumps(data,ensure_ascii=False)
        except json.JSONDecodeError:
            return json.dumps({'level':'보완 학습이 필요합니다','summary':text[:700],'focus':[],'next_step':'VPC·EC2·IAM·SSM 순서로 기초 실습을 진행하세요.'},ensure_ascii=False)

    async def assessment_question_chat(self, message, questions):
        system='''너는 AWS 이해도 평가 화면의 문항 안내 챗봇이다. 제공된 문제와 선택지만 사용하라. 총 문항 수, 특정 문항 보기, 선택지 연결, 영어 번역만 도와라. 정답, 해설, 정답 유추, 점수 예측, 학습 조언은 절대 제공하지 말고 정중히 거절하라. 번역 요청이면 문제 본문과 선택지만 영어로 번역하라. 결과는 한국어 또는 요청한 영어로 간결하게 답하라.'''
        prompt=f'문항 데이터:\n{json.dumps(questions,ensure_ascii=False)}\n\n사용자 요청:\n{message}'
        return await self._text_request(system,prompt,900)

    async def assessment_question_intent(self, message, questions):
        system='''너는 AWS 이해도 평가의 문항 안내 요청을 분류하는 라우터다.
정답이나 해설을 생성하지 말고, 사용자의 요청을 아래 JSON 하나로만 분류하라.
허용 intent: count(전체 문항 수), unanswered(현재 체크하지 않은 문항 수), show(특정 문항 또는 주제별 문항 보기), translate(특정 문항 번역), refuse(정답·해설·점수·학습조언 요청), unknown.
question_ids에는 요청에 해당하는 문항 번호만 넣어라. 주제 요청이면 제공된 area/title/text를 근거로 관련 문항을 최대 8개까지 고른다.
문항 번호가 한국어로 '문제 1,2,3', '첫째부터 셋째'처럼 표현되어도 숫자로 변환한다.
반드시 유효한 JSON만 출력하라. 예: {"intent":"show","question_ids":[1,2,3]}'''
        catalog=[{'id':q['id'],'area':q['area'],'title':q['title'],'text':q['text']} for q in questions]
        prompt=f'문항 목록:\n{json.dumps(catalog,ensure_ascii=False)}\n\n사용자 요청:\n{message}'
        text=await self._text_request(system,prompt,350)
        try:
            start=text.find('{'); end=text.rfind('}')
            return json.loads(text[start:end+1]) if start >= 0 and end > start else {'intent':'unknown','question_ids':[]}
        except (json.JSONDecodeError, TypeError):
            return {'intent':'unknown','question_ids':[]}

    async def assessment_admin_chat(self, message, report):
        system='''너는 강사용 AWS 평가 리포트 분석 챗봇이다. 제공된 응시 결과와 영역별 점수만 근거로 답하라. 응시자에게 보낼 수 있는 보완 항목, 다음 실습, Terraform/Kubernetes 진입 준비도를 제안할 수 있다. 시험 정답 원문을 새로 만들어 공개하지 말고, 개인정보를 추측하지 마라. 모르는 내용은 모른다고 말하라. 한국어로 답하라.'''
        prompt=f'응시 리포트:\n{json.dumps(report,ensure_ascii=False)}\n\n강사 질문:\n{message}'
        return await self._text_request(system,prompt,900)

    async def assessment_report_chat(self, message, report):
        system='''너는 AWS 이해도 평가를 받은 학습자용 리포트 상담 챗봇이다. 제공된 본인 리포트만 근거로 보완 학습, 실습 순서, 용어 이해를 돕는다. 시험 정답, 특정 문항의 정답·해설, 점수 조작 방법은 절대 제공하지 않는다. 정답을 요구하면 거절하고 리포트의 취약 영역을 공부하는 방법으로 안내한다. Terraform/Kubernetes 이전 단계라는 맥락을 유지하고, 한국어로 친절하고 구체적으로 답하라.'''
        prompt=f'학습자 리포트:\n{json.dumps(report,ensure_ascii=False)}\n\n학습자 질문:\n{message}'
        return await self._text_request(system,prompt,800)

    async def assessment_admin_multi_agent(self, message, report):
        analysis = await self._text_request('''너는 AWS 평가 결과 분석 에이전트다. 제공된 리포트에서 강점, 취약 영역, 반복해서 보완할 개념을 구조적으로 정리하라. 시험 정답을 재현하지 말고 점수와 영역 결과만 근거로 하라.''', json.dumps({'report':report,'question':message},ensure_ascii=False), 650)
        plan = await self._text_request('''너는 AWS 교육과정 설계 에이전트다. 분석 결과를 Terraform·Kubernetes 이전의 학습 순서로 바꾸고, 짧은 실습 과제를 제안하라. 초보자에게 실행 가능한 순서로 작성하라.''', json.dumps({'analysis':analysis,'report':report,'question':message},ensure_ascii=False), 650)
        review = await self._text_request('''너는 교육 리포트 품질검수 에이전트다. 아래 분석과 학습 계획에서 근거 없는 주장, 개인정보 노출, 시험 정답 노출, 너무 어려운 순서를 찾아 수정 의견을 작성하라.''', json.dumps({'analysis':analysis,'plan':plan},ensure_ascii=False), 500)
        final = await self._text_request('''너는 강사용 AWS 리포트 종합 에이전트다. 분석 에이전트·교육과정 에이전트·품질검수 에이전트의 결과를 합쳐 강사가 바로 사용할 수 있는 한국어 답변을 작성하라. 1) 판단 2) 보완 항목 3) 추천 실습 4) 다음 평가 시점 순서로 간결하게 작성하고, 시험 정답은 쓰지 마라.''', json.dumps({'question':message,'analysis':analysis,'plan':plan,'review':review},ensure_ascii=False), 900)
        return final, {'analysis':analysis,'plan':plan,'review':review}

