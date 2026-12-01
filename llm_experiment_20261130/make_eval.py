"""평가용 합성 세트 생성: 개발용(outputs/synthetic_eval.jsonl)과 같은 생성 함수, 다른 시드.
개발용에 쓴 답변 ID와 질문 문장은 제외한다. 출력: outputs/synthetic_eval_test.jsonl

실행 (저장소 루트에서): python llm_experiment_20261130/make_eval.py
"""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from proposal_analysis import OUT, build_synthetic  # noqa: E402

SEEDS = {"normal": 101, "sustained_drift": 102, "temporary_drift": 103, "star_missing": 104}  # 개발용은 1~4
RNG_SEED = 20261130  # 끼워 넣을 다른 답변 선택용 (개발용은 42)

dev = [json.loads(l) for l in open(OUT / "synthetic_eval.jsonl", encoding="utf-8")]
df = pd.read_csv(OUT / "coach_answers.csv")
st = pd.read_csv(OUT / "star.csv", encoding="utf-8-sig")
build_synthetic(df, st, print, seeds=SEEDS, rng=np.random.default_rng(RNG_SEED),
                exclude_ids={x["source_id"] for x in dev}, exclude_questions={x["question"] for x in dev},
                out_name="synthetic_eval_test.jsonl")

test = [json.loads(l) for l in open(OUT / "synthetic_eval_test.jsonl", encoding="utf-8")]
assert not {x["source_id"] for x in test} & {x["source_id"] for x in dev}, "개발용과 답변이 겹침"
assert not {x["question"] for x in test} & {x["question"] for x in dev}, "개발용과 질문이 겹침"
print("겹침 없음 확인:", {t: sum(x["type"] == t for x in test) for t in SEEDS})
