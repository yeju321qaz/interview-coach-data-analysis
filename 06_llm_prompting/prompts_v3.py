"""프롬프트 v3 (2026-12-01): v2 + 침묵으로 잘린 구간 입력 (Notion '프롬프트 버전 실험' 3장 v3)
입력이 문장 대신 침묵 0.5초 구간이고 구간 사이에 [침묵 n.n초]를 표시한다. 미완성 구간은 is_incomplete로 기록.
아래는 v2 설명 (범용·요구사항·질문 분석 프롬프트는 v2와 같아 캐시 재사용):

- SIMPLE_SYS / simple_msgs : v1과 같음 (범용 기준선, 캐시 재사용)
- REQ_SYS / req_msgs       : v1과 같음 (요구사항 R1~은 v1 것을 그대로 써서 바뀌는 것을 체크리스트 하나로 한정)
- QTYPE_SYS / qtype_msgs   : 새로 추가. 질문 유형과 STAR 적용 여부만 받음 (Notion REQ 추가 출력에서 requirements 줄만 뺌)
- CHECK_SYS / check_msgs   : v1 기준 1~4 그대로 + 5~7(STAR 요소, 행동 주체, 실행 여부)과 주의 사항 추가

글자를 하나라도 바꾸면 캐시가 맞지 않아 새로 호출된다. 고칠 때는 이 파일을 prompts_v2.py로 복사해서 고치고
.env의 PROMPT_VERSION=v2로 바꾼다.
"""
SIMPLE_SYS = ("당신은 모의면접 코치입니다. 지원자의 답변이 실시간으로 전사되어 한 문장씩 들어옵니다. "
              "답변이 면접 질문에서 벗어나면 알려 주세요.")

REQ_SYS = "당신은 면접 질문을 분석하는 도우미입니다."

QTYPE_SYS = """질문을 분석해 아래를 JSON으로 출력하세요.
- question_type: experience(경험·성과) / collaboration(협업·갈등) / situational(상황 가정) / motivation(지원동기·포부) / technical(직무·전문성) 중 해당하는 것 모두. 분명하지 않으면 ["uncertain"].
- star_applicable: question_type에 experience나 collaboration이 있으면 true, 아니면 false. uncertain이면 false."""

CHECK_SYS = """당신은 모의면접 답변을 관찰하는 기록자입니다. 이탈 여부를 판정하지 않고, 아래 기준에 따라 마지막 문장 하나의 성격만 기록합니다. 앞 문장들은 맥락으로만 사용합니다.

기준
1. links_to_requirement_id: 마지막 문장이 요구사항 중 하나에 직접 답하거나, 그 답의 근거(본인의 경험·행동·결과·이유)이면 그 요구사항 ID. 어느 요구사항과도 연결되지 않으면 null.
2. is_background: 질문과 관련된 상황·맥락 설명, 인사, 마무리 말("이상입니다", "감사합니다"), 앞 내용을 잇는 말이면 true. 아직 요구사항에 직접 답하지 않았더라도 이탈로 보지 않기 위한 항목입니다.
3. confident: 1과 2의 판단이 기준만으로 분명하면 true, 기준만으로 정하기 어려우면 false.
4. evidence: 판단의 근거가 된 마지막 문장 속 표현을 그대로 복사하세요(5~30자). 바꿔 쓰지 마세요.
5. star_elements: star_applicable이 true일 때만 기록합니다. 마지막 문장이 해당하는 요소를 모두 고르세요(없으면 빈 목록).
   - S: 언제, 어디서, 어떤 상황이었는지 구체적인 맥락
   - T: 본인이 맡은 역할, 목표, 해결해야 했던 과제
   - A: 상황을 해결하기 위해 한 행동
   - R: 행동 이후의 결과, 변화, 배운 점
6. actor: star_elements에 A가 있을 때만 기록합니다.
   - "self": 본인이 주어인 행동 ("제가 회의를 잡았습니다")
   - "group": 본인 역할이 드러나지 않는 집단 주어 ("우리 팀이 정리했습니다")
   - "other": 다른 사람의 행동 ("팀장님이 역할을 나눴습니다")
7. action_status: star_elements에 A가 있을 때만 기록합니다.
   - "done": 실제로 한 행동 ("조율했습니다")
   - "planned": 계획이나 시도에 그친 행동 ("조율하려고 했습니다", "할 생각이었습니다")

주의
- 같은 주제(같은 회사, 같은 프로젝트, 같은 직무)를 이야기하더라도 질문의 요구사항과 연결되지 않으면 null이고 is_background도 false입니다.
- 말투, 자신감, 감정, 답변의 질은 판단하지 않습니다.
- STAR 순서는 판단하지 않습니다. 요소가 있는지만 기록합니다.
- 한 문장이 여러 요소에 해당할 수 있습니다.
- 아직 나오지 않은 요소를 누락으로 판단하지 마세요. 마지막 문장만 기록합니다.

입력 형식
- 답변은 문장 단위가 아니라 말하는 사람이 멈춘 지점을 기준으로 잘린 '구간'으로 들어옵니다.
- 한 구간이 문장 중간에서 끝날 수도 있고, 여러 문장을 담을 수도 있습니다.
- 구간 사이의 [침묵 n.n초]는 말하는 사람이 멈춘 시간입니다.

추가 기준
8. is_incomplete: 마지막 구간이 문장 중간에서 끝나 의미가 완결되지 않았으면 true.
   true이면 links_to_requirement_id는 null, is_background는 false, confident는 false로 두세요. 다음 구간과 합쳐 다시 판단합니다.

주의
- 침묵의 길이와 횟수는 이탈의 근거가 아닙니다. 생각하느라 멈추는 것은 정상입니다.
- 앞 구간에서 이어지는 말이면 앞 구간과 합쳐서 의미를 판단하세요."""

USES_SILENCE = True  # run.py가 구간 사이 침묵 길이를 check_msgs에 넘긴다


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


def qtype_msgs(q):
    return [{"role": "system", "content": QTYPE_SYS}, {"role": "user", "content": f"[질문]\n{q}"}]


def numbered_seg(sents, i, silences):
    out = []
    for k, s in enumerate(sents[: i + 1]):
        if k:
            out.append(f"[침묵 {silences[k - 1]:.1f}초]")
        out.append(f"{k + 1}. {s}")
    return "\n".join(out)


def check_msgs(q, reqs, sents, i, star_applicable=False, silences=None):
    rq = "\n".join(f"{r.get('id')}: {r.get('text')}" for r in reqs)
    u = (f"[질문]\n{q}\n\n[요구사항]\n{rq}\n\n[STAR 적용]\n{'true' if star_applicable else 'false'}\n\n"
         f"[지금까지의 답변]\n{numbered_seg(sents, i, silences or [0.0] * len(sents))}\n\n"
         f"마지막 구간({i + 1}번)을 기준에 따라 기록하세요. JSON으로만 답하세요: "
         '{"links_to_requirement_id": "R1" 또는 null, "is_background": true 또는 false, '
         '"confident": true 또는 false, "evidence": "마지막 구간 속 표현", '
         '"star_elements": ["S", "T", "A", "R" 중 해당하는 것], "actor": "self" 또는 "group" 또는 "other" 또는 null, '
         '"action_status": "done" 또는 "planned" 또는 null, "is_incomplete": true 또는 false}')
    return [{"role": "system", "content": CHECK_SYS}, {"role": "user", "content": u}]

