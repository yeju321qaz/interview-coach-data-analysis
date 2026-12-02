"""v3 교란 데이터: 평가용 답변을 문장 대신 '침묵 0.5초로 잘린 구간'으로 다시 자른다.

- 구간 길이: AI Hub 음성 1,198개를 0.5초 침묵으로 자른 실제 구간 길이(alert_timing_20261102/audio_segments.csv)에서 뽑음.
  최대 구간 길이 12초(중간보고서 p.20)를 넘으면 12초로 자름. 음절 수 = 길이 x 4.15
- 구간 사이 침묵: 같은 분할 결과에서 이어진 두 구간 사이 간격의 실제 분포에서 뽑음
- 자르는 위치: 목표 음절 수에 처음 닿는 어절 경계 (문장 경계와 무관하므로 문장 중간 절단이 생김)
- 정답: 이탈 위치는 그대로. 구간별 정답은 이탈 음절 비율이 0이면 정상(0), 1이면 이탈(1), 섞이면 None(지표에서 제외)
- 시각: 구간 사이 침묵을 포함한 누적 시각. 알림 지연 기준은 이탈 첫 음절 시각(drift_start_sec)

실행: python llm_experiment_20261130/make_segments.py  -> outputs/synthetic_eval_test_seg05.jsonl
"""
import json
import re
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
SPS, MAX_SEG, SEED = 4.15, 12.0, 20261202
TYPES = ["normal", "temporary_drift", "sustained_drift"]

seg = pd.read_csv(ROOT / "alert_timing_20261102/audio_segments.csv", encoding="utf-8-sig")
seg = seg[seg.thr == 0.5].sort_values(["file", "idx"])
SEG_LEN = seg.seg_s.to_numpy()
GAPS = (seg.groupby("file").start_s.shift(-1) - seg.end_s).dropna().to_numpy()
rng = np.random.default_rng(SEED)


def syl(w):
    return max(1, len(re.findall("[가-힣]", w)))  # 한글이 없는 어절(숫자 등)도 1음절로 침


def resegment(x):
    sp = x["drift_sentence_span"]
    words = [(w, i) for i, s in enumerate(x["sentences"]) for w in s.split()]  # (어절, 원래 문장 번호)
    segs, k = [], 0
    while k < len(words):
        target = min(rng.choice(SEG_LEN), MAX_SEG) * SPS
        take, n = [], 0
        while k < len(words) and (not take or n < target):
            take.append(words[k])
            n += syl(words[k][0])
            k += 1
        segs.append(take)
    texts, ends, gold, silences, t = [], [], [], [], 0.0
    drift_start = first = last = None
    for j, take in enumerate(segs):
        start = t
        dsyl = tot = 0
        for w, i in take:
            is_drift = bool(sp and sp[0] <= i <= sp[1])
            if is_drift and drift_start is None:
                drift_start = round(start + tot / SPS, 2)
            dsyl += syl(w) * is_drift
            tot += syl(w)
        t = start + tot / SPS
        texts.append(" ".join(w for w, _ in take))
        ends.append(round(t, 2))
        gold.append(0 if dsyl == 0 else 1 if dsyl == tot else None)
        if dsyl:
            first = j if first is None else first
            last = j
        if j < len(segs) - 1:
            g = round(float(rng.choice(GAPS)), 1)
            silences.append(g)
            t += g
    assert " ".join(texts).split() == [w for w, _ in words]  # 어절이 빠지거나 바뀌지 않음
    return dict(x, sentences=texts, drift_sentence_span=[first, last] if sp else None, ends=ends, seg_gold=gold,
                silences=silences, drift_start_sec=drift_start, source_sentences=x["sentences"],
                source_drift_span=sp)


src = [json.loads(l) for l in open(ROOT / "outputs/synthetic_eval_test.jsonl", encoding="utf-8")]
out = [resegment(x) for x in src if x["type"] in TYPES]
with open(ROOT / "outputs/synthetic_eval_test_seg05.jsonl", "w", encoding="utf-8") as f:
    for o in out:
        f.write(json.dumps(o, ensure_ascii=False) + "\n")

n_seg = sum(len(o["sentences"]) for o in out)
n_sent = sum(len(o["source_sentences"]) for o in out)
mixed = sum(g is None for o in out for g in o["seg_gold"])
mid = sum(not re.search(r"(니다|어요|에요|죠|다|요)$", t) for o in out for t in o["sentences"][:-1])
print(f"답변 {len(out)}개: 문장 {n_sent}개 -> 구간 {n_seg}개 ({n_seg / n_sent:.2f}배)")
print(f"섞인 구간(정답 지표 제외) {mixed}개, 문장 중간에서 끝나는 것으로 보이는 구간 {mid}개 ({mid / n_seg:.0%})")
print(f"구간 길이 중앙 {np.median([b - a for o in out for a, b in zip([0] + o['ends'][:-1], o['ends'])]):.2f}초(침묵 포함 간격), 침묵 중앙 {np.median([g for o in out for g in o['silences']]):.2f}초")
