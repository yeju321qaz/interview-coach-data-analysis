"""중간보고서 수동 검수 표본 48개 → items48.json, labeler48.html (기존 items.json·labeler.html은 그대로 둠)

- 문항 ID는 H01~H48 (기존 T01~T40과 같은 저장소에서 겹치지 않게)
- 조 배정은 기존 도구와 같은 방식: A조(예주·리현) H01~H24, B조(소영·주원) H25~H48. 두 명이 같은 문항을 따로 채점해 kappa 계산
- 연습 문항은 기존 도구의 P1~P5를 그대로 씀
실행: python star_labeling/make_items48.py
"""
import csv
import json
import random
import re
from pathlib import Path

d = Path(__file__).parent
ROOT = d.parent
rows = list(csv.DictReader(open(ROOT / "phase2_review_stt_20261029/review/review_subset48.csv", encoding="utf-8-sig")))
assert len(rows) == 48


def split(t):  # 기존 make_items.py와 같은 문장 분리
    return [s.strip() for s in re.split(r"(?<=[.?!])\s+", t) if s.strip()]


random.Random(20261201).shuffle(rows)  # 질문 유형이 한쪽 조에 몰리지 않게 섞음
items = [{"id": f"H{i + 1:02d}", "source_id": r["id"], "question": r["q_text"], "sentences": split(r["a_text"]),
          "rule_question_types": r["rule_question_types"], "practice": False} for i, r in enumerate(rows)]
practice = [x for x in json.loads((d / "items.json").read_text(encoding="utf-8")) if x["practice"]]
(d / "items48.json").write_text(json.dumps(items + practice, ensure_ascii=False, indent=1), encoding="utf-8")

blind = [{k: x[k] for k in ("id", "question", "sentences", "practice")} for x in items + practice]
old = 'const PAIRS = [{ name: "A조", raters: ["예주", "리현"], from: 1, to: 20 }, { name: "B조", raters: ["소영", "주원"], from: 21, to: 40 }];'
new = 'const PAIRS = [{ name: "A조", raters: ["예주", "리현"], from: 1, to: 24 }, { name: "B조", raters: ["소영", "주원"], from: 25, to: 48 }];'
html = (d / "template.html").read_text(encoding="utf-8")
assert html.count(old) == 1 and html.count("/*ITEMS*/[]") == 1
html = html.replace(old, new).replace("/*ITEMS*/[]", json.dumps(blind, ensure_ascii=False))
(d / "labeler48.html").write_text(html, encoding="utf-8")
print("items48.json", len(items), "문항 +", len(practice), "연습 / labeler48.html", len(html.encode()) // 1024, "KB")
print("문장 수 범위:", min(len(x["sentences"]) for x in items), "~", max(len(x["sentences"]) for x in items))
