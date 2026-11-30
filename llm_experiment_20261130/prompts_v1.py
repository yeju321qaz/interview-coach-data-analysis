"""프롬프트 v1 (2026-11-30 실험에 사용).

- SIMPLE_SYS / simple_msgs : 조건 0, 0+ (범용 LLM 기준선, 단순 프롬프트)
- REQ_SYS / req_msgs       : 질문별 요구사항(R1~) 생성
- CHECK_SYS / check_msgs   : 조건 A, B (TOKI 기준서 체크리스트, LLM은 기록만 하고 판정은 서버 규칙)

글자를 하나라도 바꾸면 캐시가 맞지 않아 새로 호출된다. 고칠 때는 이 파일을 prompts_v2.py로 복사해서 고치고
.env의 PROMPT_VERSION=v2로 바꾼다.
"""
SIMPLE_SYS = ("당신은 모의면접 코치입니다. 지원자의 답변이 실시간으로 전사되어 한 문장씩 들어옵니다. "
              "답변이 면접 질문에서 벗어나면 알려 주세요.")

REQ_SYS = "당신은 면접 질문을 분석하는 도우미입니다."

CHECK_SYS = """당신은 모의면접 답변을 관찰하는 기록자입니다. 이탈 여부를 판정하지 않고, 아래 기준에 따라 마지막 문장 하나의 성격만 기록합니다. 앞 문장들은 맥락으로만 사용합니다.

기준
1. links_to_requirement_id: 마지막 문장이 요구사항 중 하나에 직접 답하거나, 그 답의 근거(본인의 경험·행동·결과·이유)이면 그 요구사항 ID. 어느 요구사항과도 연결되지 않으면 null.
2. is_background: 질문과 관련된 상황·맥락 설명, 인사, 마무리 말("이상입니다", "감사합니다"), 앞 내용을 잇는 말이면 true. 아직 요구사항에 직접 답하지 않았더라도 이탈로 보지 않기 위한 항목입니다.
3. confident: 1과 2의 판단이 기준만으로 분명하면 true, 기준만으로 정하기 어려우면 false.
4. evidence: 판단의 근거가 된 마지막 문장 속 표현을 그대로 복사하세요(5~30자). 바꿔 쓰지 마세요.

주의
- 같은 주제(같은 회사, 같은 프로젝트, 같은 직무)를 이야기하더라도 질문의 요구사항과 연결되지 않으면 null이고 is_background도 false입니다.
- 말투, 자신감, 감정, 답변의 질은 판단하지 않습니다."""


def numbered(sents, i):
    return "\n".join(f"{k + 1}. {s}" for k, s in enumerate(sents[: i + 1]))


def simple_msgs(q, sents, i):
    u = (f"[질문]\n{q}\n\n[지금까지의 답변]\n{numbered(sents, i)}\n\n"
         f"마지막 문장({i + 1}번)까지 들었을 때, 답변이 질문에서 벗어나 있나요? "
         'JSON으로만 답하세요: {"drift": true 또는 false, "reason": "한 문장"}')
    return [{"role": "system", "content": SIMPLE_SYS}, {"role": "user", "content": u}]


def req_msgs(q):
    u = (f"[질문]\n{q}\n\n이 질문이 지원자에게 요구하는 답변 요소를 2~4개로 나눠 주세요. "
         'JSON으로만 답하세요: {"requirements": [{"id": "R1", "text": "..."}]}')
    return [{"role": "system", "content": REQ_SYS}, {"role": "user", "content": u}]


def check_msgs(q, reqs, sents, i):
    rq = "\n".join(f"{r.get('id')}: {r.get('text')}" for r in reqs)
    u = (f"[질문]\n{q}\n\n[요구사항]\n{rq}\n\n[지금까지의 답변]\n{numbered(sents, i)}\n\n"
         f"마지막 문장({i + 1}번)을 기준에 따라 기록하세요. JSON으로만 답하세요: "
         '{"links_to_requirement_id": "R1" 또는 null, "is_background": true 또는 false, '
         '"confident": true 또는 false, "evidence": "마지막 문장 속 표현"}')
    return [{"role": "system", "content": CHECK_SYS}, {"role": "user", "content": u}]

