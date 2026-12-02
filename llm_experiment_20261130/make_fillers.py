"""v4 교란 데이터: 평가용 답변(문장 단위)에 간투사를 넣고, v4-b용으로 서버가 지운 버전도 만든다.

- 개수: 답변별 추정 발화 시간(음절 수 / 4.15) x 11.31회/분 (AI Hub 34세 이하 신입 전사 31,713건의 간투사 분당 횟수
  상위 10%, outputs/target_norms.csv), 반올림
- 종류: 독립된 '어'와 '음'. 비율은 AI Hub 전사 표기 빈도(어 231,302 / 음 18,531, outputs/proposal_summary.txt)
- 위치: 답변 전체 어절 사이(문장 맨 앞 포함) 무작위. 문장 수와 이탈 위치는 그대로라 정답 라벨이 바뀌지 않음
- v4-b(서버 처리): 독립된 '어'·'음' 어절을 모두 지움 (원래 있던 것 포함, 단어 안의 글자는 그대로)

실행: python llm_experiment_20261130/make_fillers.py
  -> outputs/synthetic_eval_test_filler.jsonl, outputs/synthetic_eval_test_filler_clean.jsonl
"""
import json
import re
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
SPS, PER_MIN, SEED = 4.15, 11.31, 20261203
P_EO = 231302 / (231302 + 18531)
TYPES = ["normal", "temporary_drift", "sustained_drift"]
FILLERS = {"어", "음"}
rng = np.random.default_rng(SEED)


def insert(x):
    words = [(i, w) for i, s in enumerate(x["sentences"]) for w in s.split()]
    dur = sum(len(re.findall("[가-힣]", s)) for s in x["sentences"]) / SPS
    n = int(round(dur / 60 * PER_MIN))
    slots = sorted(rng.choice(len(words), size=n, replace=True))  # 이 어절 앞에 넣음
    add = {}
    for k in slots:
        add.setdefault(k, []).append("어" if rng.random() < P_EO else "음")
    out = [[] for _ in x["sentences"]]
    for k, (i, w) in enumerate(words):
        out[i] += add.get(k, []) + [w]
    return dict(x, sentences=[" ".join(ws) for ws in out], fillers_added=n)


def clean(x):
    return dict(x, sentences=[" ".join(w for w in s.split() if w not in FILLERS) for s in x["sentences"]])


src = [json.loads(l) for l in open(ROOT / "outputs/synthetic_eval_test.jsonl", encoding="utf-8")]
src = [x for x in src if x["type"] in TYPES]
fill = [insert(x) for x in src]
cl = [clean(x) for x in fill]
for x, f, c in zip(src, fill, cl):
    assert len(f["sentences"]) == len(x["sentences"]) == len(c["sentences"])
    assert [w for s in f["sentences"] for w in s.split() if w not in FILLERS] == [w for s in x["sentences"] for w in s.split() if w not in FILLERS]
orig_clean = [clean(x) for x in src]  # 최종 버전(v2 + v4-b) 평가 입력: 원문의 독립 '어'·'음'만 지움 (= filler_clean과 같음)
assert [x["sentences"] for x in orig_clean] == [x["sentences"] for x in cl]
for name, rows in [("filler", fill), ("filler_clean", cl), ("clean", orig_clean)]:
    with open(ROOT / f"outputs/synthetic_eval_test_{name}.jsonl", "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

orig = sum(w in FILLERS for x in src for s in x["sentences"] for w in s.split())
added = sum(x["fillers_added"] for x in fill)
print(f"답변 {len(src)}개: 원래 있던 독립 '어'·'음' {orig}개, 넣은 간투사 {added}개 (답변당 평균 {added / len(src):.1f}개)")
print(f"v4-b 정리 후 남은 독립 '어'·'음': {sum(w in FILLERS for x in cl for s in x['sentences'] for w in s.split())}개")
