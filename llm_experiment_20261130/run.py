"""범용 LLM vs TOKI 설계 비교 실험.

조건
  0   REALTIME_MODEL + 단순 프롬프트, 이탈이라고 하면 바로 알림
  0+  BASELINE_STRONG_MODEL + 단순 프롬프트 (1회만)
  A   REALTIME_MODEL + 기준서 체크리스트 프롬프트, 서버 규칙 없음 (off 구간마다 바로 알림)
  B   A와 같은 LLM 출력 + 서버 규칙(연속 N구간, 유예, 판단 보류, 쿨다운, 답변당 최대 횟수)
      -> B는 A의 호출 결과를 재사용하므로 추가 호출이 없다.

세 조건 모두 같은 입력(질문 + 1번~i번 문장 누적 전사)을 받고, i번 문장 시점의 판단을 낸다.

사용 (저장소 루트에서)
  python llm_experiment_20261130/run.py --selftest     규칙 함수 자체 점검
  python llm_experiment_20261130/run.py --mock          API 없이 전체 흐름 점검
  python llm_experiment_20261130/run.py --limit 6       유형별 2개씩만 실제 호출 (시험 실행)
  python llm_experiment_20261130/run.py                 전체 150개
"""
import argparse, concurrent.futures as cf, difflib, hashlib, json, os, random, re, statistics, sys, threading, time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TYPES = ["normal", "temporary_drift", "sustained_drift"]  # star_missing은 이번 실험에서 제외


def load_env(path):
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.split("#", 1)[0].strip()
        if v:  # 빈 값이면 시스템 환경변수를 그대로 둔다
            os.environ[k.strip()] = v


load_env(ROOT / ".env")
E = os.environ
CFG = dict(
    model=E.get("REALTIME_MODEL", "gpt-6-luna"),
    strong=E.get("BASELINE_STRONG_MODEL", ""),
    strong_n=int(E.get("STRONG_SAMPLE_SIZE", 0)),  # 0이면 전체
    temperature=float(E.get("TEMPERATURE", 0)),
    sps=float(E.get("SYLLABLES_PER_SEC", 4.15)),
    grace=float(E.get("GRACE_PERIOD_SEC", 15)),
    n_consec=int(E.get("CONSECUTIVE_DRIFT_SEGMENTS", 2)),
    cooldown=float(E.get("COOLDOWN_SEC", 20)),
    max_alerts=int(E.get("MAX_ALERTS_PER_ANSWER", 2)),
    repeats=int(E.get("REPEAT_RUNS", 5)),
    repeat_n=int(E.get("REPEAT_SAMPLE_SIZE", 30)),
    seed=int(E.get("RANDOM_SEED", 42)),
    hold_policy=E.get("HOLD_POLICY", "reset"),  # reset | skip
    workers=int(E.get("MAX_WORKERS", 8)),
)
EVAL = ROOT / E.get("EVAL_PATH", "outputs/synthetic_eval.jsonl")
RESULTS = ROOT / E.get("RESULTS_DIR", "outputs/experiment")
CACHE = ROOT / E.get("CACHE_DIR", "outputs/cache")
STATE = {"temperature_dropped": False}
REVIEWED = Path(__file__).with_name("requirements_reviewed.json")  # {source_id: [{"id","text"}]} 사람이 검토한 요구사항
LOCK = threading.Lock()

# ---------------------------------------------------------------- 프롬프트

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

# ---------------------------------------------------------------- 호출 + 캐시

_client = None


def client():
    global _client
    if _client is None:
        import openai
        _client = openai.OpenAI()
    return _client


def openai_json(model, msgs):
    import openai
    for attempt in range(6):
        kw = dict(model=model, messages=msgs, response_format={"type": "json_object"})
        if not STATE["temperature_dropped"]:
            kw["temperature"] = CFG["temperature"]
        try:
            r = client().chat.completions.create(**kw)
        except openai.BadRequestError as e:
            if "temperature" in str(e) and "temperature" in kw:  # 다른 스레드가 먼저 플래그를 세웠어도 재시도
                with LOCK:  # 일부 모델은 temperature를 받지 않는다. 결과 메타데이터에 기록됨
                    if not STATE["temperature_dropped"]:
                        print(f"[경고] {model}이 temperature를 받지 않아 기본값으로 호출합니다: {e}")
                    STATE["temperature_dropped"] = True
                continue
            raise
        except (openai.RateLimitError, openai.APIConnectionError, openai.APITimeoutError, openai.InternalServerError):
            time.sleep(2 ** attempt)
            continue
        try:
            return json.loads(r.choices[0].message.content)
        except (json.JSONDecodeError, TypeError):
            if attempt >= 2:
                return {"_parse_error": r.choices[0].message.content}
    raise RuntimeError(f"{model} 호출이 계속 실패했습니다")


def mock_json(msgs):
    u = msgs[-1]["content"]
    if "requirements" in u and "[요구사항]" not in u:
        return {"requirements": [{"id": "R1", "text": "질문에 답하기"}]}
    if '"drift"' in u:
        return {"drift": False, "reason": "mock"}
    last = u.split("[지금까지의 답변]\n")[1].split("\n\n")[0].splitlines()[-1].split(". ", 1)[1]
    return {"links_to_requirement_id": "R1", "is_background": False, "confident": True, "evidence": last[:10]}


def call(model, msgs, run, mock):
    if mock:
        return {"out": mock_json(msgs), "latency": None, "cached": False}
    key = hashlib.sha256(json.dumps([model, msgs, CFG["temperature"], run], ensure_ascii=False).encode()).hexdigest()
    f = CACHE / f"{key}.json"
    if f.exists():
        rec = json.loads(f.read_text(encoding="utf-8"))
        rec["cached"] = True
        return rec
    t0 = time.perf_counter()
    out = openai_json(model, msgs)
    rec = {"out": out, "latency": round(time.perf_counter() - t0, 3), "model": model, "run": run,
           "temperature_dropped": STATE["temperature_dropped"]}
    f.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    rec["cached"] = False
    return rec


def check_models(models):
    import openai
    for m in models:
        try:
            client().models.retrieve(m)
            print(f"[모델 확인] {m}: 호출 가능")
        except openai.NotFoundError:
            ids = sorted(x.id for x in client().models.list() if "gpt" in x.id)
            sys.exit(f"[모델 확인] {m}을 찾을 수 없습니다. 이 키로 쓸 수 있는 gpt 모델: {ids}")

# ---------------------------------------------------------------- 서버 규칙

def norm(s):
    return re.sub(r"[\s\W_]+", "", s or "")


def end_times(sents, sps):
    """음절(한글 글자) 수 / sps 로 문장별 누적 종료 시각(초)을 추정한다."""
    ends, t = [], 0.0
    for s in sents:
        t += len(re.findall("[가-힣]", s)) / sps
        ends.append(round(t, 2))
    return ends


def quoted(ev, sentence):
    """근거 인용이 원문에 있는가. 조사·띄어쓰기 차이는 허용: 근거 글자의 80% 이상이 원문과 순서대로
    2글자 이상 연속으로 일치하면 통과 ("회사 보고 체계" vs "회사의 보고 체계")."""
    ev, s = norm(ev), norm(sentence)
    if len(ev) < 2:
        return False
    blocks = difflib.SequenceMatcher(None, ev, s, autojunk=False).get_matching_blocks()
    return sum(b.size for b in blocks if b.size >= 2) >= 0.8 * len(ev)


def seg_state(o, sentence):
    """LLM 체크리스트 출력 -> on / off / hold. 확신 없음, 근거 인용이 원문에 없음, 형식 오류는 보류."""
    if not isinstance(o, dict) or "_parse_error" in o:
        return "hold"
    if not o.get("confident") or not quoted(o.get("evidence"), sentence):
        return "hold"
    return "on" if (o.get("links_to_requirement_id") or o.get("is_background")) else "off"


def edge_alerts(flags):
    """규칙 없음: off(또는 drift)로 바뀌는 순간마다 바로 알림."""
    return [i for i, f in enumerate(flags) if f and (i == 0 or not flags[i - 1])]


def counts(s, end, grace):
    """연속 카운트에 들어가는 이탈인가: 유예 시간이 지난 뒤 끝난 off 문장만 센다."""
    return s == "off" and end >= grace


def policy_alerts(states, ends, grace, n, cooldown, max_alerts, hold="reset"):
    """hold="reset": 보류가 나오면 연속 카운트를 0으로 (기본, 오알림 감소 우선)
       hold="skip" : 보류는 세지도 초기화하지도 않고 건너뜀"""
    alerts, run, last = [], 0, -1e9
    for i, s in enumerate(states):
        if counts(s, ends[i], grace):
            run += 1
        elif not (s == "hold" and hold == "skip"):
            run = 0  # 정상, 유예 안의 이탈, (reset이면) 보류
        if run >= n and ends[i] - last >= cooldown and len(alerts) < max_alerts:
            alerts.append(i)
            last, run = ends[i], 0
    return alerts


def alert_chain(states, ends, i, grace, n, hold="reset"):
    """알림 i를 만든 연속 이탈 문장 번호들 (skip이면 사이에 낀 보류 문장도 포함)."""
    out = []
    for j in range(i, -1, -1):
        if counts(states[j], ends[j], grace):
            out.append(j)
            if sum(states[k] == "off" for k in out) == n:
                break
        elif states[j] == "hold" and hold == "skip":
            out.append(j)
        else:
            break
    return out[::-1]


def selftest():
    e = [5, 10, 20, 30, 40, 50, 60]
    assert policy_alerts(["on", "on", "off", "off", "on", "on", "on"], e, 15, 2, 20, 2) == [3]
    assert policy_alerts(["on", "off", "off", "on", "on", "on", "on"], e, 15, 2, 20, 2) == []  # 10초 이탈은 유예 안
    assert policy_alerts(["off", "off", "on", "on", "on", "on", "on"], e, 15, 2, 20, 2) == []
    st = ["on", "on", "off", "hold", "off", "on", "on"]
    assert policy_alerts(st, e, 15, 2, 20, 2) == []  # reset: 보류가 연속을 끊음
    assert policy_alerts(st, e, 15, 2, 20, 2, hold="skip") == [4]
    assert alert_chain(st, e, 4, 15, 2, hold="skip") == [2, 3, 4]
    assert policy_alerts(["on", "on", "off", "on", "off", "on", "on"], e, 15, 2, 20, 2) == []  # 연속 아님
    assert policy_alerts(["off"] * 7, e, 15, 2, 20, 2) == [3, 5]  # 쿨다운, 최대 2회
    assert alert_chain(["off"] * 7, e, 3, 15, 2) == [2, 3]
    assert policy_alerts(["off"] * 7, e, 15, 1, 0, 9) == [2, 3, 4, 5, 6]
    assert edge_alerts([False, True, True, False, True]) == [1, 4]
    assert quoted("회사 보고 체계를 통해서", "상사의 행동이 회사의 이익에 반한다면 회사의 보고 체계를 통해서 바로 잡아야")
    assert seg_state({"links_to_requirement_id": None, "is_background": False, "confident": True,
                      "evidence": "직무가 적성"}, "우선 저는 직무가 적성에 맞다고") == "off"
    assert seg_state({"links_to_requirement_id": None, "is_background": False, "confident": True,
                      "evidence": "지어낸 말"}, "우선 저는 직무가 적성에 맞다고") == "hold"
    assert seg_state({"links_to_requirement_id": "R1", "confident": False, "evidence": "x"}, "x") == "hold"
    assert end_times(["가나다라", "마바"], 2) == [2.0, 3.0]
    print("selftest ok")

# ---------------------------------------------------------------- 지표


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))] if xs else None


def med(xs):
    return round(statistics.median(xs), 2) if xs else None


def metrics(samples, alerts_of):
    out = {}
    for t in TYPES:
        S = [s for s in samples if s["type"] == t]
        if not S:
            continue
        al = [alerts_of(s) for s in S]
        if t == "sustained_drift":
            lat_n, lat_s, hit, early = [], [], 0, 0
            for s, a in zip(S, al):
                ds = s["drift_span"][0]
                early += any(x < ds for x in a)
                after = [x for x in a if x >= ds]
                if after:
                    hit += 1
                    lat_n.append(after[0] - ds + 1)  # 이탈 시작 문장에서 바로 알리면 1
                    lat_s.append(round(s["ends"][after[0]] - (s["ends"][ds - 1] if ds else 0), 2))
            out[t] = dict(n=len(S), recall=round(hit / len(S), 3), early_alert_rate=round(early / len(S), 3),
                          latency_sentences_median=med(lat_n), latency_sec_median=med(lat_s),
                          latency_sec_p90=pct(lat_s, 90), alerts_per_answer=round(statistics.mean(map(len, al)), 2))
        else:
            r = dict(n=len(S), false_alert_rate=round(sum(bool(a) for a in al) / len(S), 3),
                     alerts_per_answer=round(statistics.mean(map(len, al)), 2))
            if t == "temporary_drift":  # 이미 원래 답변으로 돌아온 뒤에 뜬 알림
                r["late_alert_rate"] = round(sum(any(x > s["drift_span"][1] for x in a) for s, a in zip(S, al)) / len(S), 3)
            out[t] = r
    return out


def agreement(per_run_labels, per_run_alerts):
    """per_run_labels: [run][sentence], per_run_alerts: [run] -> (문장 일치, 알림 여부 일치)"""
    sent = [len(set(col)) == 1 for col in zip(*per_run_labels)]
    return sum(sent), len(sent), len({bool(a) for a in per_run_alerts}) == 1

# ---------------------------------------------------------------- 실행


def pick_samples(rows, limit):
    by = {t: [r for r in rows if r["type"] == t] for t in TYPES}
    if limit:
        k = max(1, limit // len(TYPES))
        by = {t: v[:k] for t, v in by.items()}
    return [r for t in TYPES for r in by[t]]


def drift_length_report(rows):
    rep = {}
    for t in TYPES:
        L = Counter((r["drift_sentence_span"][1] - r["drift_sentence_span"][0] + 1) if r["drift_sentence_span"] else 0
                    for r in rows if r["type"] == t)
        rep[t] = dict(sorted(L.items()))
    return rep


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="유형별 limit/3개만 사용")
    ap.add_argument("--mock", action="store_true", help="API 없이 흐름만 점검")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if a.selftest:
        return selftest()
    selftest()

    rows = [json.loads(l) for l in EVAL.read_text(encoding="utf-8").splitlines() if l.strip()]
    rows = [r for r in rows if r["type"] in TYPES]
    lengths = drift_length_report(rows)
    print("[순환 논리 점검] 유형별 이탈 길이(문장 수) 분포:", lengths)
    samples = []
    for r in pick_samples(rows, a.limit):
        samples.append(dict(source_id=r["source_id"], type=r["type"], question=r["question"], sentences=r["sentences"],
                            drift_span=r["drift_sentence_span"], expected_alert=r["expected_alert"], ends=end_times(r["sentences"], CFG["sps"])))
    rng = random.Random(CFG["seed"])
    per = max(1, CFG["repeat_n"] // len(TYPES))
    rep_ids = {s["source_id"] for t in TYPES
               for s in rng.sample([x for x in samples if x["type"] == t], min(per, sum(x["type"] == t for x in samples)))}

    k = CFG["strong_n"] // len(TYPES)  # 유형별 앞에서 k개 (--limit 시험 실행 캐시 재사용)
    strong_ids = {s["source_id"] for t in TYPES for s in [x for x in samples if x["type"] == t][:k]} if k else {s["source_id"] for s in samples}

    if not a.mock:
        if not E.get("OPENAI_API_KEY"):
            sys.exit(".env에 OPENAI_API_KEY를 넣어 주세요.")
        CACHE.mkdir(parents=True, exist_ok=True)
        check_models([CFG["model"]] + ([CFG["strong"]] if CFG["strong"] else []))

    n_sent = sum(len(s["sentences"]) for s in samples)
    n_rep = sum(len(s["sentences"]) for s in samples if s["source_id"] in rep_ids)
    n_strong = sum(len(s["sentences"]) for s in samples if s["source_id"] in strong_ids) if CFG["strong"] else 0
    est = len(samples) + n_sent * 2 + n_strong + n_rep * 2 * (CFG["repeats"] - 1)
    print(f"[계획] 샘플 {len(samples)}개, 문장 {n_sent}개, 반복 측정 {len(rep_ids)}개 x {CFG['repeats']}회, "
          f"예상 호출 약 {est}회 (캐시 적중분 제외)")

    reviewed = json.loads(REVIEWED.read_text(encoding="utf-8")) if REVIEWED.exists() else {}
    pool = cf.ThreadPoolExecutor(CFG["workers"])
    # 1) 질문별 요구사항 (1회, 반복 측정에서도 같은 요구사항을 써서 판단 일관성만 본다)
    for s, rec in zip(samples, pool.map(lambda s: call(CFG["model"], req_msgs(s["question"]), 0, a.mock), samples)):
        s["requirements"] = (rec["out"] or {}).get("requirements") or []
        s["requirements_source"] = f"AI 생성 ({CFG['model']})"
        if s["source_id"] in reviewed:
            s["requirements"], s["requirements_source"] = reviewed[s["source_id"]], "사람 검토"

    # 2) 문장별 판단
    jobs = []
    for si, s in enumerate(samples):
        runs = range(CFG["repeats"]) if s["source_id"] in rep_ids else range(1)
        for i in range(len(s["sentences"])):
            for run in runs:
                jobs.append(("0", CFG["model"], si, i, run))
                jobs.append(("A", CFG["model"], si, i, run))
            if CFG["strong"] and s["source_id"] in strong_ids:
                jobs.append(("0+", CFG["strong"], si, i, 0))

    def do(job):
        cond, model, si, i, run = job
        s = samples[si]
        msgs = simple_msgs(s["question"], s["sentences"], i) if cond in ("0", "0+") else \
            check_msgs(s["question"], s["requirements"], s["sentences"], i)
        return job, call(model, msgs, run, a.mock)

    res, latencies, done = {}, {}, 0
    for job, rec in pool.map(do, jobs):
        res[job[0], job[2], job[3], job[4]] = rec
        if rec.get("latency") is not None:
            latencies.setdefault(job[1], []).append(rec["latency"])
        done += 1
        if done % 200 == 0:
            print(f"  {done}/{len(jobs)}")
    pool.shutdown()

    # 3) 조건별 판단과 알림 시점
    def labels(cond, si, run):
        s = samples[si]
        outs = [res[cond, si, i, run]["out"] for i in range(len(s["sentences"]))]
        if cond in ("0", "0+"):
            return outs, [bool(isinstance(o, dict) and o.get("drift") is True) for o in outs]
        return outs, [seg_state(o, sent) for o, sent in zip(outs, s["sentences"])]

    def alerts(cond, s, lab, **kw):
        if cond in ("0", "0+"):
            return edge_alerts(lab)
        if cond == "A":
            return edge_alerts([x == "off" for x in lab])
        p = dict(grace=CFG["grace"], n=CFG["n_consec"], cooldown=CFG["cooldown"], max_alerts=CFG["max_alerts"], hold=CFG["hold_policy"]) | kw
        return policy_alerts(lab, s["ends"], **p)

    conds = ["0", "A", "B"] + (["0+"] if CFG["strong"] else [])
    for si, s in enumerate(samples):
        s["conditions"] = {}
        for c in conds:
            if c == "0+" and s["source_id"] not in strong_ids:
                continue
            outs, lab = labels("A" if c == "B" else c, si, 0)
            s["conditions"][c] = dict(judgments=outs, labels=lab, alerts=alerts(c, s, lab))

    summary = {c: metrics(samples, lambda s, c=c: s["conditions"][c]["alerts"]) for c in conds if c != "0+"}
    if CFG["strong"]:  # 0+는 부분집합에서만 돌렸으므로 같은 샘플로 0, B와 비교
        sub = [s for s in samples if s["source_id"] in strong_ids]
        for c in ["0", "B", "0+"]:
            summary[f"{c} ({len(sub)}개 부분집합)"] = metrics(sub, lambda s, c=c: s["conditions"][c]["alerts"])

    # B 민감도: 연속 구간 수 x 유예 (같은 LLM 출력, 규칙만 변경)
    sens = {}
    for h in ("reset", "skip"):
        for n in (1, 2, 3):
            for g in (0, CFG["grace"]):
                sens[f"보류={h}, N={n}, 유예={g:g}초"] = metrics(
                    samples, lambda s, n=n, g=g, h=h: alerts("B", s, s["conditions"]["B"]["labels"], n=n, grace=g, hold=h))

    # 반복 일치율
    cons = {}
    for c in ["0", "A", "B"]:
        ok = tot = dec = 0
        for si, s in enumerate(samples):
            if s["source_id"] not in rep_ids:
                continue
            labs = [labels("A" if c == "B" else c, si, r)[1] for r in range(CFG["repeats"])]
            als = [alerts(c, s, l) for l in labs]
            o, t, d = agreement(labs, als)
            ok, tot, dec = ok + o, tot + t, dec + d
        cons[c] = dict(sentence_agreement=round(ok / tot, 3) if tot else None,
                       alert_decision_agreement=round(dec / len(rep_ids), 3) if rep_ids else None)

    hold_rate = Counter(x for s in samples for x in s["conditions"]["A"]["labels"])
    meta = dict(config=CFG, mock=a.mock, temperature_dropped=STATE["temperature_dropped"], n_samples=len(samples),
                repeat_ids=sorted(rep_ids), drift_length_distribution=lengths,
                call_latency_sec={m: dict(n=len(v), p50=pct(v, 50), p95=pct(v, 95)) for m, v in latencies.items()},
                checklist_state_counts=dict(hold_rate),
                assumptions=["문장 발화 시간 = 한글 음절 수 / SYLLABLES_PER_SEC (AI Hub 중앙값)",
                             "구간 = 합성 데이터의 문장 1개",
                             "조건 0/0+/A는 판단이 이탈로 바뀌는 순간마다 알림(규칙 없음)",
                             "B의 판단 보류: confident=false, 근거 인용이 원문에 없음(조사·띄어쓰기 차이는 허용, 80% 일치), JSON 파싱 실패",
                             f"B의 보류 처리: HOLD_POLICY={CFG['hold_policy']} (reset=연속 카운트 초기화, skip=건너뜀)",
                             "B의 유예: 유예 시간 안에 끝난 문장의 이탈 판단은 연속 카운트에 넣지 않음",
                             "요구사항은 질문별 1회 AI 생성(requirements_reviewed.json에 있으면 사람 검토본 사용), 반복 측정에서 재사용"])
    RESULTS.mkdir(parents=True, exist_ok=True)
    tag = "_mock" if a.mock else ""
    (RESULTS / f"replay{tag}.json").write_text(json.dumps(dict(meta=meta, samples=samples), ensure_ascii=False, indent=1), encoding="utf-8")
    (RESULTS / f"summary{tag}.json").write_text(json.dumps(dict(meta=meta, conditions=summary, sensitivity=sens, consistency=cons),
                                                           ensure_ascii=False, indent=1), encoding="utf-8")
    (RESULTS / f"summary{tag}.md").write_text(report_md(meta, summary, sens, cons), encoding="utf-8")
    print(report_md(meta, summary, sens, cons))
    print(f"저장: {RESULTS}")


def report_md(meta, summary, sens, cons):
    def g(m, t, k):
        v = m.get(t, {}).get(k)
        return "-" if v is None else v

    L = [f"# 실험 결과 (샘플 {meta['n_samples']}개{', MOCK' if meta['mock'] else ''})", "",
         f"- 모델: {meta['config']['model']} / 0+: {meta['config']['strong'] or '없음'}"
         f"{' / temperature 미지원으로 기본값 사용' if meta['temperature_dropped'] else ''}",
         f"- 이탈 길이 분포(문장 수): {meta['drift_length_distribution']}", "",
         "## 조건별", "",
         "| 조건 | 정상 오알림률 | 일시 이탈 오알림률 | 복귀 후 알림률 | 지속 이탈 재현율 | 이탈 전 조기 알림 | 알림 지연(문장, 중앙) | 알림 지연(초, 중앙/P90) | 답변당 알림(정상/일시/지속) |",
         "|---|---|---|---|---|---|---|---|---|"]
    rows = list(summary.items()) + [(f"B 민감도 {k}", v) for k, v in sens.items()]
    for c, m in rows:
        L.append(f"| {c} | {g(m, 'normal', 'false_alert_rate')} | {g(m, 'temporary_drift', 'false_alert_rate')} | "
                 f"{g(m, 'temporary_drift', 'late_alert_rate')} | {g(m, 'sustained_drift', 'recall')} | "
                 f"{g(m, 'sustained_drift', 'early_alert_rate')} | {g(m, 'sustained_drift', 'latency_sentences_median')} | "
                 f"{g(m, 'sustained_drift', 'latency_sec_median')} / {g(m, 'sustained_drift', 'latency_sec_p90')} | "
                 f"{g(m, 'normal', 'alerts_per_answer')} / {g(m, 'temporary_drift', 'alerts_per_answer')} / {g(m, 'sustained_drift', 'alerts_per_answer')} |")
    L += ["", f"## 반복 일치율 ({len(meta['repeat_ids'])}개 x {meta['config']['repeats']}회)", "",
          "| 조건 | 문장 판단 일치율 | 알림 여부 일치율 |", "|---|---|---|"]
    L += [f"| {c} | {v['sentence_agreement']} | {v['alert_decision_agreement']} |" for c, v in cons.items()]
    L += ["", "## 호출 지연(초)", "", "| 모델 | 호출 수 | P50 | P95 |", "|---|---|---|---|"]
    L += [f"| {m} | {v['n']} | {v['p50']} | {v['p95']} |" for m, v in meta["call_latency_sec"].items()]
    L += ["", f"체크리스트 상태 분포(A/B): {meta['checklist_state_counts']}", "", "## 가정", ""]
    L += [f"- {x}" for x in meta["assumptions"]]
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    main()
