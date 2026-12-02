"""범용 LLM vs TOKI 나란히 재생 시연. 실험 결과(replay.json)를 재생만 하므로 API를 호출하지 않는다.

실행 (저장소 루트에서): streamlit run llm_experiment_20261130/app.py
"""
import html
import importlib
import json
import sys
import time
from pathlib import Path

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run import alert_chain  # noqa: E402  실험과 같은 규칙 함수로 근거 문장을 묶는다

RES = Path(__file__).resolve().parent.parent / "outputs" / "experiment"
TYPE_KO = {"normal": "정상 답변", "temporary_drift": "잠깐 샜다 돌아옴", "sustained_drift": "계속 샘"}
COND_KO = {"0": "범용 LLM (같은 모델, 단순 프롬프트)", "0+": "범용 LLM (더 큰 모델 Sol)", "B": "TOKI (기준서 + 서버 규칙)"}
STATE = {"on": ("정상", "#1a7f37"), "off": ("이탈", "#cf222e"), "hold": ("판단 보류", "#6e7781"),
         "incomplete": ("미완성", "#9a6700")}

st.set_page_config(page_title="TOKI 비교 시연", layout="wide")


@st.cache_data
def load(p, mtime):  # mtime: 실험을 다시 돌려 파일이 바뀌면 새로 읽는다
    return json.loads(Path(p).read_text(encoding="utf-8"))


# 결과 파일 이름 replay_{데이터}_{프롬프트}.json -> 사이드바 표시 이름 (긴 이름부터 맞춰야 _clean이 _filler_clean에 먹히지 않음)
DATA_KO = [("synthetic_eval_test_filler_clean", "평가용 · 간투사 넣고 서버가 제거 (v4-b)"),
           ("synthetic_eval_test_filler", "평가용 · 간투사 상위 10%"),
           ("synthetic_eval_test_seg05", "평가용 · 침묵 0.5초 구간"),
           ("synthetic_eval_test_clean", "평가용 · 간투사 제거 (최종 버전)"),
           ("synthetic_eval_test_temp", "평가용 · 일시 이탈 50개 (Sol 비교)"),
           ("synthetic_eval_test", "평가용"),
           ("synthetic_eval", "개발용")]
VER_KO = {"v1": "v1 기준서", "v2": "v2 + STAR", "v3": "v3 구간 입력", "v4": "v4 간투사 무시", "v5b": "v5-b few-shot"}


def file_label(p):
    stem = p.stem.removeprefix("replay_")
    mock = stem.endswith("_mock")
    stem = stem.removesuffix("_mock")
    for key, ko in DATA_KO:
        if stem.startswith(key + "_"):
            ver = stem[len(key) + 1:]
            return f"{VER_KO.get(ver, ver)} | {ko}" + (" (MOCK)" if mock else "")
    return f"{stem} (이전 파일)" + (" (MOCK)" if mock else "")


files = sorted(RES.glob("replay_*.json"), key=lambda p: ("MOCK" in file_label(p), "이전" in file_label(p), file_label(p)))
if not files:
    st.error("실험 결과가 없습니다. 먼저 `python llm_experiment_20261130/run.py`를 실행하세요.")
    st.stop()

sb = st.sidebar
path = sb.selectbox("프롬프트 버전 | 데이터", files, format_func=file_label)
data = load(str(path), path.stat().st_mtime)
ver = data["meta"].get("prompt_version", "v1")
COND_KO = dict(COND_KO, B=f"TOKI {VER_KO.get(ver, ver)} (기준서 + 서버 규칙)")
sb.caption(f"파일: {path.name}")
if data["meta"]["mock"]:
    sb.warning("MOCK 결과입니다 (실제 API 판단 아님).")


def showcase(s):  # 발표 핵심 장면: 범용 LLM만 알림
    c = s["conditions"]
    return bool(c["0"]["alerts"]) and not c["B"]["alerts"]


typ = sb.radio("답변 유형", [t for t in TYPE_KO if any(x["type"] == t for x in data["samples"])], format_func=TYPE_KO.get)
cand = [s for s in data["samples"] if s["type"] == typ]
if sb.checkbox("범용 LLM만 알림이 뜬 샘플만 (★)"):
    cand = [s for s in cand if showcase(s)] or cand
def correct(cond, x=None):
    """정답 = 지속 이탈은 이탈 구간 안에서만 알림, 그 외는 알림 없음."""
    x = x or s
    a = x["conditions"][cond]["alerts"]
    if not x.get("expected_alert", x["type"] == "sustained_drift"):
        return not a
    return any(i >= x["drift_span"][0] for i in a) and not any(i < x["drift_span"][0] for i in a)


def label(x):
    """예: '★ 상사가 회사의 이익… 범용✗ TOKI✓'"""
    q = x["question"][:12] + "…"
    ok = lambda c: "✓" if correct(c, x) else "✗"
    return f"{'★ ' if showcase(x) else ''}{q} 범용{ok('0')} TOKI{ok('B')}"


sb.caption(f"{len(cand)}개 샘플")
s = cand[sb.selectbox("샘플", range(len(cand)), format_func=lambda i: label(cand[i]))]
sb.caption(f"ID: {s['source_id']}")
base = sb.selectbox("왼쪽 비교 대상", [c for c in ("0", "0+") if c in s["conditions"]], format_func=COND_KO.get)
speed = sb.slider("재생 속도 (배)", 1, 10, 4)
show_gold = sb.checkbox("정답 이탈 구간 표시", value=True)

tab_demo, tab_prompt, tab_result = st.tabs(["나란히 재생", "입력 프롬프트", "실험 결과 표"])


def esc(x):
    return html.escape(str(x))


def line(i, text, chip="", alert=False):
    sp = s["drift_span"]
    gold = show_gold and sp and sp[0] <= i <= sp[1]
    bg = "background:#fff8c5;" if gold else ""
    out = (f"<div style='{bg}padding:4px 6px;border-radius:4px;margin:2px 0'>"
           f"<span style='color:#6e7781;font-size:12px'>{s['ends'][i]:.0f}초</span> {chip}{esc(text)}</div>")
    if alert:
        out += ("<div style='background:#ffebe9;border-left:4px solid #cf222e;padding:6px 10px;margin:4px 0;"
                "font-weight:600'>⚠ 알림: 질문의 핵심에서 벗어나고 있어요</div>")
    return out


def column(cond, k):
    c = s["conditions"][cond]
    rows = []
    for i in range(k):
        lab = c["labels"][i]
        if cond == "B":
            name, color = STATE[lab]
        else:
            name, color = ("이탈 판단", "#cf222e") if lab else ("정상", "#1a7f37")
        chip = f"<span style='color:{color};font-size:12px;font-weight:600'>[{name}]</span> "
        rows.append(line(i, s["sentences"][i], chip, i in c["alerts"]))
    n_al = sum(a < k for a in c["alerts"])
    head = f"<h4>{esc(COND_KO[cond])} · 알림 {n_al}회"
    if k == len(s["sentences"]):  # 끝까지 재생했을 때만 정답 여부 표시
        head += " ✅ 정답" if correct(cond) else " ❌ 오답"
    return head + "</h4>" + "".join(rows)




def req_text(rid):
    r = next((r for r in s.get("requirements", []) if r.get("id") == rid), None)
    return f"{rid} ({r['text']})" if r else str(rid)


def render(ph, k):
    with ph.container():
        l, r = st.columns(2)
        l.markdown(column(base, k), unsafe_allow_html=True)
        r.markdown(column("B", k), unsafe_allow_html=True)


with tab_demo:
    st.markdown(f"**질문** {esc(s['question'])}")
    sp = s["drift_span"]
    want = s.get("expected_alert", s["type"] == "sustained_drift")
    gold = (f"**정답** {TYPE_KO[s['type']]}"
            + (f" · 이탈 구간 {sp[0] + 1}~{sp[1] + 1}번 문장" if sp else " · 이탈 없음")
            + f" · **알림이 {'있어야' if want else '없어야'} 함**")
    (st.warning if want else st.info)(gold)
    cfg = data["meta"]["config"]
    st.caption(f"문장 발화 시간은 음절 수 / {cfg['sps']}로 추정 · TOKI 규칙: 유예 {cfg['grace']:g}초, "
               f"연속 {cfg['n_consec']}구간, 보류={cfg.get('hold_policy', 'skip')}"
               + (" · 노란 배경 = 삽입된 이탈 문장" if show_gold else ""))
    n = len(s["sentences"])
    play = st.button("▶ 재생")
    k = st.slider("현재 시점 (문장 수)", 0, n, n, key=f"k_{s['source_id']}")
    ph = st.empty()
    if play:
        prev = 0.0
        for j in range(n + 1):
            render(ph, j)
            if j < n:
                time.sleep(max(0.2, (s["ends"][j] - prev) / speed))
                prev = s["ends"][j]
    else:
        render(ph, k)

    st.divider()
    st.subheader("왜 알렸나 (답변 후 공개)")
    l, r = st.columns(2)
    with l:
        for a in s["conditions"][base]["alerts"]:
            j = s["conditions"][base]["judgments"][a] or {}
            st.markdown(f"**{a + 1}번 문장** {esc(s['sentences'][a])}  \n이유: {esc(j.get('reason', '-'))}")
        if not s["conditions"][base]["alerts"]:
            st.caption("알림 없음")
    with r:
        B = s["conditions"]["B"]
        ids = ", ".join(q.get("id", "?") for q in s.get("requirements", []))
        for a in B["alerts"]:
            chain = alert_chain(B["labels"], s["ends"], a, cfg["grace"], cfg["n_consec"], cfg.get("hold_policy", "skip"))
            st.markdown(f"**알림 {s['ends'][a]:.0f}초** · {', '.join(f'{i + 1}번' for i in chain)} 문장이 "
                        f"연속으로 질문 요구사항과 연결되지 않아 알렸어요.")
            for i in chain:
                j = B["judgments"][i] or {}
                ev = j.get("evidence") or ""
                hl = esc(s["sentences"][i]).replace(esc(ev), f"<mark>{esc(ev)}</mark>") if ev else esc(s["sentences"][i])
                why = ("판단 보류 (근거가 부족해 세지 않음)" if B["labels"][i] == "hold"
                       else f"질문이 묻는 {ids} 중 어느 것과도 연결되지 않았어요")
                st.markdown(f"- **{i + 1}번** {hl}  \n  {why}", unsafe_allow_html=True)
        if not B["alerts"]:
            st.caption("알림 없음")
        holds = [i + 1 for i, x in enumerate(B["labels"]) if x == "hold"]
        if holds:
            rule = "연속 카운트를 초기화" if cfg.get("hold_policy") == "reset" else "건너뜀"
            st.caption(f"판단 보류: {holds}번 문장 (보류는 {rule})")
        with st.expander(f"요구사항 · {s.get('requirements_source', 'AI 생성')}"):
            for q in s.get("requirements", []):
                st.markdown(f"- {esc(q.get('id'))}: {esc(q.get('text'))}")
        with st.expander("문장별 원래 판단 값 (개발자용)"):
            for i, j in enumerate(B["judgments"]):
                lab = STATE[B["labels"][i]][0]
                link = j.get("links_to_requirement_id") if isinstance(j, dict) else None
                st.markdown(f"- {i + 1}번 [{lab}] " + (f"{esc(req_text(link))}와 연결" if link else "")
                            + f" · `{esc(json.dumps(j, ensure_ascii=False))}`")

with tab_prompt:
    # 실험 때와 같은 버전의 프롬프트 파일로 메시지를 다시 만든다 (같은 함수·같은 입력이라 실제로 보낸 메시지와 같음)
    P = importlib.import_module(f"prompts_{ver}")
    mcfg = data["meta"]["config"]
    n_s = len(s["sentences"])
    i = st.slider("몇 번째 문장 시점의 입력인가", 1, n_s, n_s, key=f"p_{path.name}_{s['source_id']}") - 1
    st.caption("문장이 하나 들어올 때마다 아래 메시지를 한 번씩 보냈어요. 범용 LLM은 같은 모델(Luna)과 더 큰 모델(Sol)에 똑같은 프롬프트를 보냈고, TOKI는 Luna만 썼어요.")
    for col, cond in zip(st.columns(2), (base, "B")):
        model = mcfg["strong"] if cond == "0+" else mcfg["model"]
        msgs = P.simple_msgs(s["question"], s["sentences"], i) if cond in ("0", "0+") else \
            P.check_msgs(s["question"], s["requirements"], s["sentences"], i, **s.get("check_kw", {}))
        with col:
            st.markdown(f"**{esc(COND_KO[cond])}** · 모델 `{model}` · 프롬프트 `prompts_{ver}.py`")
            for m in msgs:
                st.caption("시스템 메시지" if m["role"] == "system" else "사용자 메시지")
                st.code(m["content"], language=None, wrap_lines=True)
            st.caption(f"모델 응답 ({i + 1}번 문장)")
            st.json(s["conditions"][cond]["judgments"][i])
    with st.expander("질문 분석 단계 프롬프트 (답변 전 질문별 1회, TOKI만)"):
        for m in P.req_msgs(s["question"]):
            st.code(m["content"], language=None, wrap_lines=True)
        st.caption(f"응답 → 요구사항 ({s.get('requirements_source', 'AI 생성')})")
        st.json(s.get("requirements", []))
        if hasattr(P, "qtype_msgs"):
            st.caption("질문 유형·STAR 적용 여부 (v2부터)")
            for m in P.qtype_msgs(s["question"]):
                st.code(m["content"], language=None, wrap_lines=True)

with tab_result:
    md = path.with_name(path.name.replace("replay", "summary").replace(".json", ".md"))
    st.markdown(md.read_text(encoding="utf-8") if md.exists() else "요약 파일이 없습니다.")
