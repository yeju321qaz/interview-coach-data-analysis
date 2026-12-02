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
import argparse, concurrent.futures as cf, difflib, glob, hashlib, importlib, json, math, os, random, re, statistics, sys, threading, time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # prompts_v*.py
TYPES = ["normal", "temporary_drift", "sustained_drift"]  # star_missing은 v2(STAR)에서 따로 다룸
# 1M 토큰당 달러 (입력, 캐시된 입력, 출력). shortcut: 서드파티 가격 페이지 기준(OpenAI 공식 미확인), 공식 단가 확인 시 교체
PRICES = {"gpt-6-luna": (0.10, 0.01, 0.50), "gpt-6.1-sol": (2.00, 0.10, 10.00)}
EST = dict(in_per_char=0.55, out={"0": 120, "0+": 118, "A": 253, "req": 150, "qtype": 80})  # 실측 기록이 없을 때 쓰는 추정값 (11/30 호출 3회 실측)


def load_env(path):
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.split("#", 1)[0].strip()
        if v and k.strip() not in os.environ:  # 실행할 때 준 환경변수가 .env보다 우선 (예: REPEAT_RUNS=1 python run.py)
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
    budget=float(E.get("BUDGET_USD", 3.0)),  # 비용 기록이 있는 호출(2026-11-30 이후)의 누적 상한
)
EVAL = ROOT / E.get("EVAL_PATH", "outputs/synthetic_eval.jsonl")
RESULTS = ROOT / E.get("RESULTS_DIR", "outputs/experiment")
CACHE = ROOT / E.get("CACHE_DIR", "outputs/cache")
STATE = {"temperature_dropped": False, "spent": None, "new_cost": 0.0}
REVIEWED = Path(__file__).with_name("requirements_reviewed.json")  # {source_id: [{"id","text"}]} 사람이 검토한 요구사항
LOCK = threading.Lock()

# ---------------------------------------------------------------- 프롬프트 (버전별 파일)

PROMPT_VERSION = E.get("PROMPT_VERSION", "v1")
P = importlib.import_module(f"prompts_{PROMPT_VERSION}")
SIMPLE_SYS, REQ_SYS, CHECK_SYS = P.SIMPLE_SYS, P.REQ_SYS, P.CHECK_SYS
simple_msgs, req_msgs, check_msgs = P.simple_msgs, P.req_msgs, P.check_msgs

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
            return json.loads(r.choices[0].message.content), usage_of(r)
        except (json.JSONDecodeError, TypeError):
            if attempt >= 2:
                return {"_parse_error": r.choices[0].message.content}, usage_of(r)
    raise RuntimeError(f"{model} 호출이 계속 실패했습니다")


def usage_of(r):
    u = r.usage
    d = getattr(u, "prompt_tokens_details", None)
    o = getattr(u, "completion_tokens_details", None)
    return dict(input=u.prompt_tokens, cached_input=getattr(d, "cached_tokens", 0) or 0, output=u.completion_tokens,
                reasoning=getattr(o, "reasoning_tokens", 0) or 0)


def cost_of(model, u):
    pi, pc, po = PRICES[model]
    return ((u["input"] - u["cached_input"]) * pi + u["cached_input"] * pc + u["output"] * po) / 1e6


def spent_so_far():
    """캐시에 기록된 실제 비용 합계 (비용 기록이 없는 11/30 이전 v1 호출 약 $0.8은 제외)."""
    if STATE["spent"] is None:
        STATE["spent"] = sum(json.loads(Path(f).read_text(encoding="utf-8")).get("cost", 0) for f in glob.glob(str(CACHE / "*.json")))
    return STATE["spent"]


class BudgetStop(Exception):
    pass


def mock_json(msgs):
    u = msgs[-1]["content"]
    if "requirements" in u and "[요구사항]" not in u:
        return {"requirements": [{"id": "R1", "text": "질문에 답하기"}]}
    if "question_type" in msgs[0]["content"]:
        return {"question_type": ["experience"], "star_applicable": True}
    if '"drift"' in u:
        return {"drift": False, "reason": "mock"}
    last = u.split("[지금까지의 답변]\n")[1].split("\n\n")[0].splitlines()[-1].split(". ", 1)[1]
    return {"links_to_requirement_id": "R1", "is_background": False, "confident": True, "evidence": last[:10]}


def call(model, msgs, run, mock, kind="?"):
    if mock:
        return {"out": mock_json(msgs), "latency": None, "cached": False}
    key = hashlib.sha256(json.dumps([model, msgs, CFG["temperature"], run], ensure_ascii=False).encode()).hexdigest()
    f = CACHE / f"{key}.json"
    if f.exists():
        rec = json.loads(f.read_text(encoding="utf-8"))
        rec["cached"] = True
        return rec
    with LOCK:  # 예산 상한: 넘기 전에 멈춘다 (캐시는 남으므로 다시 실행하면 이어서 진행)
        if spent_so_far() >= CFG["budget"]:
            raise BudgetStop(f"누적 비용 ${spent_so_far():.3f}가 예산 ${CFG['budget']:.2f}에 도달해 멈췄습니다")
    t0 = time.perf_counter()
    out, usage = openai_json(model, msgs)
    rec = {"out": out, "latency": round(time.perf_counter() - t0, 3), "model": model, "run": run, "kind": kind,
           "temperature_dropped": STATE["temperature_dropped"], "usage": usage, "cost": cost_of(model, usage)}
    with LOCK:
        STATE["spent"] += rec["cost"]
        STATE["new_cost"] += rec["cost"]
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
    if o.get("is_incomplete") is True:  # v3: 문장 중간에서 끝난 구간
        return "incomplete"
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
        elif not (s == "incomplete" or (s == "hold" and hold == "skip")):
            run = 0  # 정상, 유예 안의 이탈, (reset이면) 보류. 미완성 구간은 세지도 끊지도 않음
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
        elif states[j] == "incomplete" or (states[j] == "hold" and hold == "skip"):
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
    st2 = ["on", "on", "off", "incomplete", "off", "on", "on"]
    assert policy_alerts(st2, e, 15, 2, 20, 2) == [4]  # 미완성은 건너뜀 (reset이어도 끊지 않음)
    assert alert_chain(st2, e, 4, 15, 2) == [2, 3, 4]
    assert seg_state({"is_incomplete": True, "confident": False}, "x") == "incomplete"
    assert cohen_kappa(["on", "off", "on", "off"], ["on", "off", "on", "off"]) == 1.0
    assert cohen_kappa(["on", "on", "off", "off"], ["on", "off", "on", "off"]) == 0.0
    assert mcnemar([True, True, False], [False, True, True])[:2] == (1, 1)
    assert mcnemar([False] * 10, [True] * 10)[2] < 0.01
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
                    start = s["drift_start_sec"] if s.get("drift_start_sec") is not None else (s["ends"][ds - 1] if ds else 0)
                    lat_s.append(round(s["ends"][after[0]] - start, 2))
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


def correct(s, alerts):
    """답변 단위 정답: 알림이 필요한 답변은 이탈 구간 안에서만 알림, 그 외는 알림 없음."""
    if not s["expected_alert"]:
        return not alerts
    ds = s["drift_span"][0]
    return any(x >= ds for x in alerts) and not any(x < ds for x in alerts)


def answer_metrics(samples, alerts_of):
    by = {t: [correct(s, alerts_of(s)) for s in samples if s["type"] == t] for t in TYPES}
    tot = hit = 0
    for s in samples:
        for x in alerts_of(s):
            tot += 1
            hit += s["type"] == "sustained_drift" and x >= s["drift_span"][0]
    return dict(correct_total=sum(sum(v) for v in by.values()), n=len(samples),
                correct_by_type={t: f"{sum(v)}/{len(v)}" for t, v in by.items() if v},
                alert_precision=round(hit / tot, 3) if tot else None, alerts_total=tot)


def sentence_prf(samples, flags_of):
    """문장 단위: 정답 이탈 문장(drift_span 안)을 이탈로 판단했는가. flags_of(s) -> 문장별 이탈 판단(bool)."""
    tp = fp = fn = 0
    for s in samples:
        sp = s["drift_span"]
        for i, lab in enumerate(flags_of(s)):
            if "seg_gold" in s and s["seg_gold"][i] is None:
                continue  # 정상·이탈이 섞인 구간은 지표에서 제외 (따로 집계)
            gold = s["seg_gold"][i] == 1 if "seg_gold" in s else bool(sp and sp[0] <= i <= sp[1])
            tp += lab and gold
            fp += lab and not gold
            fn += (not lab) and gold
    P = tp / (tp + fp) if tp + fp else 0
    Rc = tp / (tp + fn) if tp + fn else 0
    return dict(precision=round(P, 3), recall=round(Rc, 3), f1=round(2 * P * Rc / (P + Rc), 3) if P + Rc else 0,
                false_off_sentences=fp)


def mcnemar(a, b):
    """같은 샘플 쌍의 정답 여부 a, b (bool 목록) -> (a만 맞힘, b만 맞힘, 양측 정확 p값)"""
    x = sum(i and not j for i, j in zip(a, b))
    y = sum(j and not i for i, j in zip(a, b))
    n, k = x + y, min(x, y)
    p = min(1.0, 2 * sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n) if n else 1.0
    return x, y, p


def cohen_kappa(a, b):
    n = len(a)
    if not n:
        return None
    po = sum(x == y for x, y in zip(a, b)) / n
    ca, cb = Counter(a), Counter(b)
    pe = sum(ca[k] * cb[k] for k in set(a) | set(b)) / n / n
    return round((po - pe) / (1 - pe), 3) if pe < 1 else 1.0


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
    ap.add_argument("--estimate", action="store_true", help="호출하지 않고 캐시에 없는 호출 수와 예상 비용만 출력")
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
                            drift_span=r["drift_sentence_span"], expected_alert=r["expected_alert"],
                            ends=r.get("ends") or end_times(r["sentences"], CFG["sps"]),
                            **{k: r[k] for k in ("seg_gold", "silences", "drift_start_sec") if k in r}))
    rng = random.Random(CFG["seed"])
    per = CFG["repeat_n"] // len(TYPES)
    if CFG["repeats"] < 2:
        rep_ids = set()
    elif CFG["repeat_n"] == 0:  # 0이면 전체 반복
        rep_ids = {s["source_id"] for s in samples}
    else:
        rep_ids = {s["source_id"] for t in TYPES
                   for s in rng.sample([x for x in samples if x["type"] == t], min(per, sum(x["type"] == t for x in samples)))}

    k = CFG["strong_n"] // len(TYPES)  # 유형별 앞에서 k개 (--limit 시험 실행 캐시 재사용)
    strong_ids = {s["source_id"] for t in TYPES for s in [x for x in samples if x["type"] == t][:k]} if k else {s["source_id"] for s in samples}

    if a.estimate:
        return estimate(samples, rep_ids, strong_ids)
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
    try:
        req_recs = list(pool.map(lambda s: call(CFG["model"], req_msgs(s["question"]), 0, a.mock, "req"), samples))
    except BudgetStop as e:
        sys.exit(f"[예산] {e}")
    for s, rec in zip(samples, req_recs):
        s["requirements"] = (rec["out"] or {}).get("requirements") or []
        s["requirements_source"] = f"AI 생성 ({CFG['model']})"
        if s["source_id"] in reviewed:
            s["requirements"], s["requirements_source"] = reviewed[s["source_id"]], "사람 검토"
    if hasattr(P, "qtype_msgs"):  # v2~: 질문 유형·STAR 적용 여부를 따로 받는다 (요구사항은 위 v1 호출 그대로)
        try:
            q_recs = list(pool.map(lambda s: call(CFG["model"], P.qtype_msgs(s["question"]), 0, a.mock, "qtype"), samples))
        except BudgetStop as e:
            sys.exit(f"[예산] {e}")
        for s, rec in zip(samples, q_recs):
            o = rec["out"] if isinstance(rec["out"], dict) else {}
            s["question_type"] = o.get("question_type")
            s["check_kw"] = {"star_applicable": o.get("star_applicable") is True}
    if getattr(P, "USES_SILENCE", False):
        for s in samples:
            s.setdefault("check_kw", {})["silences"] = s.get("silences")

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
            check_msgs(s["question"], s["requirements"], s["sentences"], i, **s.get("check_kw", {}))
        return job, call(model, msgs, run, a.mock, cond)

    res, latencies, done = {}, {}, 0
    try:
        out_iter = list(pool.map(do, jobs))
    except BudgetStop as e:
        pool.shutdown(cancel_futures=True)
        sys.exit(f"[예산] {e}. 이번 실행에서 쓴 비용 ${STATE['new_cost']:.3f}")
    for job, rec in out_iter:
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

    # 답변 단위 정답·알림 정밀도, 문장 단위 PRF, McNemar
    ans = {c: answer_metrics(samples, lambda s, c=c: s["conditions"][c]["alerts"]) for c in ["0", "A", "B"]}
    prf = {"0": sentence_prf(samples, lambda s: s["conditions"]["0"]["labels"]),
           "A": sentence_prf(samples, lambda s: [x == "off" for x in s["conditions"]["A"]["labels"]])}
    ok = {c: [correct(s, s["conditions"][c]["alerts"]) for s in samples] for c in ["0", "A", "B"]}
    tests = {f"{x} vs {y}": dict(zip(("left_only", "right_only", "p"), mcnemar(ok[x], ok[y])))
             for x, y in [("0", "B"), ("0", "A"), ("A", "B")]}
    cmp_v = E.get("COMPARE_VERSION")  # 이전 버전 결과와 같은 샘플 쌍으로 비교 (예: COMPARE_VERSION=v1)
    prev_path = RESULTS / f"replay_{EVAL.stem}_{cmp_v}.json"
    if cmp_v and prev_path.exists():
        pv = {s["source_id"]: s for s in json.loads(prev_path.read_text(encoding="utf-8"))["samples"]}
        for c in ["A", "B"]:
            old = [correct(pv[s["source_id"]], pv[s["source_id"]]["conditions"][c]["alerts"]) for s in samples]
            tests[f"{cmp_v} {c} vs {PROMPT_VERSION} {c}"] = dict(zip(("left_only", "right_only", "p"), mcnemar(old, ok[c])))
    # 2회 실행 일관성 (Cohen's kappa) + v5-a: 두 실행이 다르면 보류
    kappa, v5a = {}, None
    if CFG["repeats"] >= 2 and rep_ids:
        idx = [si for si, s in enumerate(samples) if s["source_id"] in rep_ids]
        for c in ["0", "A"]:
            l0 = {si: labels(c, si, 0)[1] for si in idx}
            l1 = {si: labels(c, si, 1)[1] for si in idx}
            ac = "B" if c == "A" else c  # A의 알림 여부는 규칙까지 적용한 B 기준
            kappa[c] = dict(sentence_kappa=cohen_kappa([x for si in idx for x in l0[si]], [x for si in idx for x in l1[si]]),
                            alert_decision_kappa=cohen_kappa([bool(alerts(ac, samples[si], l0[si])) for si in idx],
                                                             [bool(alerts(ac, samples[si], l1[si])) for si in idx]),
                            n_answers=len(idx))
        if len(idx) == len(samples):
            for si, s in enumerate(samples):
                lab = [x if x == y else "hold" for x, y in zip(labels("A", si, 0)[1], labels("A", si, 1)[1])]
                s["conditions"]["B_v5a"] = dict(labels=lab, alerts=alerts("B", s, lab))
            v5a = answer_metrics(samples, lambda s: s["conditions"]["B_v5a"]["alerts"])
            v5a["mcnemar_vs_B"] = dict(zip(("B_only", "v5a_only", "p"), mcnemar(ok["B"], [correct(s, s["conditions"]["B_v5a"]["alerts"]) for s in samples])))
            v5a["hold_rate"] = round(sum(x == "hold" for s in samples for x in s["conditions"]["B_v5a"]["labels"]) / sum(len(s["sentences"]) for s in samples), 4)
            summary["B_v5a"] = metrics(samples, lambda s: s["conditions"]["B_v5a"]["alerts"])
    seg_report = None
    if any("seg_gold" in s for s in samples):
        mixed = [(s, i) for s in samples for i, g in enumerate(s["seg_gold"]) if g is None]
        seg_report = dict(n_segments=sum(len(s["sentences"]) for s in samples), n_mixed=len(mixed),
                          mixed_A_states=dict(Counter(s["conditions"]["A"]["labels"][i] for s, i in mixed)),
                          mixed_0_drift=dict(Counter("이탈" if s["conditions"]["0"]["labels"][i] else "정상" for s, i in mixed)))
    incomplete_rate = round(sum(x == "incomplete" for s in samples for x in s["conditions"]["A"]["labels"])
                            / sum(len(s["sentences"]) for s in samples), 4)
    extra = dict(answer=ans, sentence=prf, mcnemar=tests, kappa=kappa, v5a=v5a, segments=seg_report, incomplete_rate=incomplete_rate,
                 cost=dict(this_run_usd=round(STATE["new_cost"], 4), recorded_total_usd=0 if a.mock else round(spent_so_far(), 4)))

    hold_rate = Counter(x for s in samples for x in s["conditions"]["A"]["labels"])
    meta = dict(config=CFG, prompt_version=PROMPT_VERSION, mock=a.mock, temperature_dropped=STATE["temperature_dropped"], n_samples=len(samples),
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
    tag = f"_{EVAL.stem}_{PROMPT_VERSION}" + ("_mock" if a.mock else "")
    (RESULTS / f"replay{tag}.json").write_text(json.dumps(dict(meta=meta, samples=samples), ensure_ascii=False, indent=1), encoding="utf-8")
    (RESULTS / f"summary{tag}.json").write_text(json.dumps(dict(meta=meta, conditions=summary, sensitivity=sens, consistency=cons, extra=extra),
                                                           ensure_ascii=False, indent=1), encoding="utf-8")
    md = report_md(meta, summary, sens, cons) + extra_md(extra)
    (RESULTS / f"summary{tag}.md").write_text(md, encoding="utf-8")
    print(md)
    print(f"저장: {RESULTS}")


def estimate(samples, rep_ids, strong_ids):
    """캐시에 없는 호출만 세어 예상 비용을 낸다. 실제 비용 기록이 20건 이상 있는 호출 종류는 그 평균을 쓴다."""
    real = {}
    for f in glob.glob(str(CACHE / "*.json")):
        r = json.loads(Path(f).read_text(encoding="utf-8"))
        if "cost" in r:
            real.setdefault(r.get("kind", "?"), []).append(r["cost"])

    def est_cost(kind, model, msgs):
        if len(real.get(kind, [])) >= 20:
            return statistics.mean(real[kind])
        chars = sum(len(m["content"]) for m in msgs)
        return cost_of(model, dict(input=int(chars * EST["in_per_char"]), cached_input=0, output=EST["out"][kind]))

    def path(model, msgs, run):
        key = hashlib.sha256(json.dumps([model, msgs, CFG["temperature"], run], ensure_ascii=False).encode()).hexdigest()
        return CACHE / f"{key}.json"

    def cached(model, msgs, run):
        return path(model, msgs, run).exists()

    n, usd = Counter(), Counter()
    fake = [{"id": f"R{i}", "text": "가" * 45} for i in range(1, 4)]  # 요구사항이 아직 없을 때 길이만 흉내
    for s in samples:
        m = req_msgs(s["question"])
        if cached(CFG["model"], m, 0):  # 요구사항이 캐시에 있으면 실제 값으로 기준서 호출 캐시 여부를 본다
            reqs = (json.loads(path(CFG["model"], m, 0).read_text(encoding="utf-8"))["out"] or {}).get("requirements") or []
        else:
            reqs = fake
            n["req"] += 1
            usd["req"] += est_cost("req", CFG["model"], m)
        kw = {}
        if hasattr(P, "qtype_msgs"):
            m = P.qtype_msgs(s["question"])
            if cached(CFG["model"], m, 0):
                kw = {"star_applicable": json.loads(path(CFG["model"], m, 0).read_text(encoding="utf-8"))["out"].get("star_applicable") is True}
            else:
                kw = {"star_applicable": True}
                n["qtype"] += 1
                usd["qtype"] += est_cost("qtype", CFG["model"], m)
        if getattr(P, "USES_SILENCE", False):
            kw["silences"] = s.get("silences")
        runs = range(CFG["repeats"]) if s["source_id"] in rep_ids else range(1)
        for i in range(len(s["sentences"])):
            for run in runs:
                for kind, m in (("0", simple_msgs(s["question"], s["sentences"], i)),
                                ("A", check_msgs(s["question"], reqs, s["sentences"], i, **kw))):
                    if not cached(CFG["model"], m, run):
                        n[kind] += 1
                        usd[kind] += est_cost(kind, CFG["model"], m)
            if CFG["strong"] and s["source_id"] in strong_ids:
                m = simple_msgs(s["question"], s["sentences"], i)
                if not cached(CFG["strong"], m, 0):
                    n["0+"] += 1
                    usd["0+"] += est_cost("0+", CFG["strong"], m)
    print(f"[예상] 데이터 {EVAL.name}, 프롬프트 {PROMPT_VERSION}, 반복 {CFG['repeats']}회 x {len(rep_ids)}개")
    for k in n:
        print(f"  {k:4s} 새 호출 {n[k]:5d}회  예상 ${usd[k]:.3f}")
    print(f"  합계 새 호출 {sum(n.values())}회, 예상 ${sum(usd.values()):.3f} (기록된 누적 ${spent_so_far():.3f} / 예산 ${CFG['budget']:.2f})")
    return dict(calls=dict(n), usd={k: round(v, 4) for k, v in usd.items()})


def extra_md(x):
    L = ["", "## 답변 단위 정답 · 알림 정밀도", "", "| 조건 | 전체 정답 | 유형별 정답 | 알림 정밀도 |", "|---|---|---|---|"]
    for c, m in x["answer"].items():
        L.append(f"| {c} | {m['correct_total']}/{m['n']} | {m['correct_by_type']} | {m['alert_precision']} |")
    L += ["", "## 문장 단위 판단", "", "| 조건 | 정밀도 | 재현율 | F1 | 정상 문장을 이탈로 착각 |", "|---|---|---|---|---|"]
    L += [f"| {c} | {m['precision']} | {m['recall']} | {m['f1']} | {m['false_off_sentences']} |" for c, m in x["sentence"].items()]
    L += ["", "## McNemar (답변 단위 정답, 같은 샘플 쌍)", "", "| 비교 | 왼쪽만 맞힘 | 오른쪽만 맞힘 | p |", "|---|---|---|---|"]
    L += [f"| {k} | {v['left_only']} | {v['right_only']} | {v['p']:.2g} |" for k, v in x["mcnemar"].items()]
    if x["kappa"]:
        L += ["", "## 2회 실행 일관성 (Cohen's kappa, 실패선 0.61)", "", "| 조건 | 문장 판단 kappa | 알림 여부 kappa | 답변 수 |", "|---|---|---|---|"]
        L += [f"| {c} | {v['sentence_kappa']} | {v['alert_decision_kappa']} | {v['n_answers']} |" for c, v in x["kappa"].items()]
    if x["v5a"]:
        v = x["v5a"]
        L += ["", "## v5-a (두 실행이 다르면 보류)", "",
              f"- 전체 정답 {v['correct_total']}/{v['n']}, 유형별 {v['correct_by_type']}, 알림 정밀도 {v['alert_precision']}, 보류 비율 {v['hold_rate']}",
              f"- B 대비 McNemar: B만 {v['mcnemar_vs_B']['B_only']}, v5-a만 {v['mcnemar_vs_B']['v5a_only']}, p = {v['mcnemar_vs_B']['p']:.2g}"]
    if x.get("segments"):
        g = x["segments"]
        L += ["", f"## 섞인 구간 (정답 지표 제외) {g['n_mixed']}/{g['n_segments']}개", "",
              f"- 기준서(A/B) 판단: {g['mixed_A_states']}", f"- 범용(0) 판단: {g['mixed_0_drift']}"]
    L += ["", f"미완성 구간 비율(A/B): {x.get('incomplete_rate')}"]
    L += ["", f"비용: 이번 실행 ${x['cost']['this_run_usd']}, 기록된 누적 ${x['cost']['recorded_total_usd']}"]
    return "\n".join(L) + "\n"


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
