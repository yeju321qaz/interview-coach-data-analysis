"""items.json → labeler.html (채점 화면에는 문항 id·질문·문장만 넣음. 출처 유형은 블라인드)"""
import json
from pathlib import Path
d = Path(__file__).parent
items = json.loads((d / "items.json").read_text(encoding="utf-8"))
blind = [{k: x[k] for k in ("id", "question", "sentences", "practice")} for x in items]
html = (d / "template.html").read_text(encoding="utf-8").replace("/*ITEMS*/[]", json.dumps(blind, ensure_ascii=False))
(d / "labeler.html").write_text(html, encoding="utf-8")
print("labeler.html", len(html.encode()) // 1024, "KB")
