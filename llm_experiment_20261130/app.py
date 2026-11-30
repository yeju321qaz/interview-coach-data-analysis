"""범용 LLM vs TOKI 나란히 재생 시연. 실험 결과(replay.json)를 재생만 하므로 API를 호출하지 않는다.

실행 (저장소 루트에서): streamlit run llm_experiment_20261130/app.py
"""
import html
import json
import time
from pathlib import Path

import streamlit as st

RES = Path(__file__).resolve().parent.parent / "outputs" / "experiment"
TYPE_KO = {"normal": "정상 답변", "temporary_drift": "잠깐 샜다 돌아옴", "sustained_drift": "계속 샘"}
COND_KO = {"0": "범용 LLM (같은 모델, 단순 프롬프트)", "0+": "범용 LLM (더 큰 모델 Sol)", "B": "TOKI (기준서 + 서버 규칙)"}
STATE = {"on": ("정상", "#1a7f37"), "off": ("이탈", "#cf222e"), "hold": ("판단 보류", "#6e7781")}

st.set_page_config(page_title="TOKI 비교 시연", layout="wide")


@st.cache_data
def load(p):
    return json.loads(Path(p).read_text(encoding="utf-8"))


files = [p for p in (RES / "replay.json", RES / "replay_mock.json") if p.exists()]
if not files:
    st.error("실험 결과가 없습니다. 먼저 `python llm_experiment_20261130/run.py`를 실행하세요.")
    st.stop()

sb = st.sidebar
path = sb.selectbox("결과 파일", files, format_func=lambda p: p.name)
data = load(str(path))
if data["meta"]["mock"]:
    sb.warning("MOCK 결과입니다 (실제 API 판단 아님).")


def showcase(s):  # 발표 핵심 장면: 범용 LLM만 알림
    c = s["conditions"]
    return bool(c["0"]["alerts"]) and not c["B"]["alerts"]


typ = sb.radio("답변 유형", list(TYPE_KO), format_func=TYPE_KO.get)
cand = [s for s in data["samples"] if s["type"] == typ]
if sb.checkbox("범용 LLM만 알림이 뜬 샘플만 (★)"):
    cand = [s for s in cand if showcase(s)] or cand
s = cand[sb.selectbox("샘플", range(len(cand)), format_func=lambda i: cand[i]["source_id"] + (" ★" if showcase(cand[i]) else ""))]
base = sb.selectbox("왼쪽 비교 대상", [c for c in ("0", "0+") if c in s["conditions"]], format_func=COND_KO.get)
speed = sb.slider("재생 속도 (배)", 1, 10, 4)
show_gold = sb.checkbox("정답 이탈 구간 표시", value=True)

tab_demo, tab_result = st.tabs(["나란히 재생", "실험 결과 표"])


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
    return f"<h4>{esc(COND_KO[cond])} · 알림 {n_al}회</h4>" + "".join(rows)


def render(ph, k):
    with ph.container():
        l, r = st.columns(2)
        l.markdown(column(base, k), unsafe_allow_html=True)
        r.markdown(column("B", k), unsafe_allow_html=True)


with tab_demo:
    st.markdown(f"**질문** {esc(s['question'])}")
    st.caption(f"유형: {TYPE_KO[s['type']]} · 문장 발화 시간은 음절 수 / {data['meta']['config']['sps']}로 추정"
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
        for a in s["conditions"]["B"]["alerts"]:
            j = s["conditions"]["B"]["judgments"][a] or {}
            sent, ev = s["sentences"][a], j.get("evidence") or ""
            hl = esc(sent).replace(esc(ev), f"<mark>{esc(ev)}</mark>") if ev else esc(sent)
            st.markdown(f"**{a + 1}번 문장** {hl}  \n연결된 요구사항: {esc(j.get('links_to_requirement_id'))} · "
                        f"배경 설명: {esc(j.get('is_background'))}", unsafe_allow_html=True)
        holds = [i + 1 for i, x in enumerate(s["conditions"]["B"]["labels"]) if x == "hold"]
        if not s["conditions"]["B"]["alerts"]:
            st.caption("알림 없음")
        if holds:
            st.caption(f"판단 보류 구간: {holds}번 문장 (보류는 알림 판단에서 세지 않음)")
        with st.expander("요구사항 (질문 분석 결과)"):
            for q in s.get("requirements", []):
                st.markdown(f"- {esc(q.get('id'))}: {esc(q.get('text'))}")

with tab_result:
    md = path.with_name(path.name.replace("replay", "summary").replace(".json", ".md"))
    st.markdown(md.read_text(encoding="utf-8") if md.exists() else "요약 파일이 없습니다.")
