"""채점용 문항 40개 + 연습 5개 선정 → items.json (블라인드: 채점 화면엔 출처 유형을 보여주지 않음)"""
import json, random, re, sys
from pathlib import Path
import pandas as pd
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from coach_features import QUESTION_TYPES

ROOT = Path(__file__).resolve().parents[1]
rng = random.Random(20261112)
syn = [json.loads(l) for l in open(ROOT / "outputs/synthetic_eval.jsonl", encoding="utf-8")]
by = {t: [x for x in syn if x["type"] == t] for t in ["normal", "sustained_drift", "temporary_drift", "star_missing"]}
for v in by.values(): rng.shuffle(v)

def split(t):  # 문장 분리: 합성 세트와 같은 기준(마침표·물음표·느낌표)
    return [s.strip() for s in re.split(r"(?<=[.?!])\s+", t) if s.strip()]

lab = pd.read_csv(ROOT / "outputs/labels.csv", usecols=["id", "q_text", "a_text"]).dropna()
star_pat = QUESTION_TYPES["경험/성과"] + "|" + QUESTION_TYPES["협업/갈등"]
non = lab[~lab.q_text.str.contains(star_pat) & lab.q_text.str.contains(
    QUESTION_TYPES["지원동기/입사후포부"] + "|" + QUESTION_TYPES["상황가정/대처"] + "|" + QUESTION_TYPES["직무/전문성"])]
non = non[non.a_text.map(lambda t: 4 <= len(split(t)) <= 12)].sample(frac=1, random_state=7)
nonstar = [{"type": "non_star", "source_id": r.id, "question": r.q_text, "sentences": split(r.a_text),
            "drift_sentence_span": None, "expected_alert": False} for r in non.head(12).itertuples()]

main = by["normal"][:18] + by["sustained_drift"][:6] + by["temporary_drift"][:4] + by["star_missing"][:2] + nonstar[:10]
practice = [by["normal"][18], by["sustained_drift"][6], by["temporary_drift"][4], by["star_missing"][2], nonstar[10]]
rng.shuffle(main); rng.shuffle(practice)
assert len(main) == 40 and len({x["source_id"] + x["type"] for x in main + practice}) == 45

items = [dict(x, id=f"T{i+1:02d}", practice=False) for i, x in enumerate(main)] + \
        [dict(x, id=f"P{i+1}", practice=True) for i, x in enumerate(practice)]
(Path(__file__).parent / "items.json").write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
print(pd.Series([x["type"] for x in main]).value_counts().to_dict())
