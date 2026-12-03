# AI 면접 코치: 데이터 분석과 실시간 이탈 감지 프롬프트 실험

AI 면접 코치 서비스 기획(「실시간 피드백에서 성장 리포트까지」)을 구체화한 프로젝트입니다.

1. **데이터 분석**: AI Hub **채용면접 인터뷰 데이터**로 답변 길이·침묵·STAR 구조를 분석해 서비스 기준값을 정했습니다.
2. **검증·프로토타입**: 분석 재현, 사람 검수 도구, STT 비교, 실시간 알림 정책을 만들었습니다.
3. **LLM 프롬프트 실험**: 답변이 질문에서 벗어나는지 실시간으로 알려 주는 기능(TOKI)을 범용 LLM과 비교하며 프롬프트를 v1~v5까지 개선했습니다.

- 전체 분석 보고서: [데이터분석_보고서.md](데이터분석_보고서.md)
- 공개 웹 보고서: [PUBLIC_REPORT_URL.md](PUBLIC_REPORT_URL.md)

## 주요 결과

- 면접 질문·답변 음성 76,105쌍(답변 약 1,698시간) 분석
- 데이터에는 "좋은/나쁜 답변" 정답이 없음 → 이탈 감지 라벨은 직접 만들어야 함
- STAR 네 요소를 모두 말한 답변은 9%, '결과'는 보통 답변 60% 지점 이후에 등장
- 전사 구간 확정 기준: 침묵 0.5\~0.7초 + 최대 10\~15초 강제 확정 권장
- 실시간 이탈 알림(TOKI) LLM 실험, 평가용 합성 답변 150개 기준
  - 최종 채택: **v2 프롬프트 + 서버에서 간투사('어'·'음') 제거 + 서버 규칙**
  - 답변 정답 104/150 (범용 LLM 74/150, McNemar p=9.2e-06), 알림 정밀도 0.64, 지속 이탈 재현율 76%
  - 2회 실행 일치도 kappa: 문장 0.83, 알림 여부 0.87 (실패선 0.61 통과)
  - 채택 안 한 버전: v3(0.5초 구간 입력, 미완성 표시가 많아 재현율 72%→24%), v4-a(간투사 주의 프롬프트, 차이 없음), v5-b(경계 사례 few-shot, 105/150, p=1.0)

## 폴더 구조

| 경로 | 내용 |
|---|---|
| `src/` | 기본 분석 코드 (라벨 통계, 음향 특성, 코칭 지표, 기획 검증) |
| `outputs/` | 요약 통계(`*_summary.txt`, `*_norms.csv`)와 그림 |
| `01_verification/` | 기본 분석 재현·검증, 녹음 수집·라벨링 양식 (10/29) |
| `02_review_stt/` | 사람 검수 화면, 한국어 STT 비교, 녹음 계획 보완 (10/29) |
| `03_midterm_integrated/` | 중간발표용 질문 이탈 감지 프로토타입 통합 (10/29) |
| `04_alert_timing/` | 실시간 알림 시점·정책 분석 (11/02) |
| `05_star_labeling/` | STAR·이탈 사람 채점 도구 (문항 생성 `make_items*.py`, 화면 생성 `build.py`) |
| `06_llm_prompting/` | 범용 LLM vs TOKI 비교 실험(`run.py`), 프롬프트 버전별 파일(`prompts_v1~v5b.py`), 교란 데이터 생성, Streamlit 시연(`app.py`) (11/30~12/02) |
| `report/` | HTML 보고서 (원문 질문표가 있는 통합본은 제외) |
| `report_tools/` | 공개 웹 보고서 생성 스크립트(`prepare_public_report.py` 등)와 `history/`의 문구·디자인 수정 기록 |

## 실행 방법

1. [AI Hub 채용면접 인터뷰 데이터](https://www.aihub.or.kr/aihubdata/data/view.do?dataSetSn=71592)를 승인받아 내려받습니다.
2. 다음 구조로 `data/` 아래에 넣습니다.
   ```
   data/
     Training/02.라벨링데이터/TL_*/
     Validation/01.원천데이터/VS_*/
     Validation/02.라벨링데이터/VL_*/
   ```
3. 패키지를 설치하고 실행합니다.
   ```
   pip install -r 01_verification/requirements_verified.txt
   python src/label_stats.py
   python src/audio_features.py
   python src/coach_features.py
   python src/proposal_analysis.py
   ```

### LLM 실험 (`06_llm_prompting/`)

1. 저장소 루트에 `.env`를 만들고 API 키와 설정을 넣습니다 (`OPENAI_API_KEY`, `PROMPT_VERSION=v2`, `EVAL_PATH`, `BUDGET_USD` 등, 실행 시 준 환경변수가 `.env`보다 우선).
2. 평가 데이터를 만듭니다 (위 `src/proposal_analysis.py` 실행 후).
   ```
   python 06_llm_prompting/make_eval.py       # 평가용 합성 세트 outputs/synthetic_eval_test.jsonl
   python 06_llm_prompting/make_fillers.py    # 간투사 삽입/제거 버전 (최종 평가 입력 포함)
   python 06_llm_prompting/make_segments.py   # 0.5초 구간 교란 데이터 (v3용)
   ```
3. 실험을 실행합니다. 결과는 `outputs/experiment/`, 호출 캐시는 `outputs/cache/`에 저장됩니다.
   ```
   python 06_llm_prompting/run.py --selftest   # 규칙 함수 점검
   python 06_llm_prompting/run.py --estimate   # 예상 비용만 확인
   python 06_llm_prompting/run.py              # 실제 실행
   streamlit run 06_llm_prompting/app.py       # 결과 재생 시연 (API 호출 없음)
   ```

### 라벨링 도구 (`05_star_labeling/`)

```
python 05_star_labeling/make_items.py && python 05_star_labeling/build.py   # items.json → labeler.html
python 05_star_labeling/make_items48.py                                     # 중간보고서 검수 표본 48개 → labeler48.html
```

## 데이터 관련 안내

원본 데이터와 원본 전사문이 들어 있는 파생 파일(`labels.csv`, `coach_answers.csv`, 합성 평가 세트, 실험 결과·캐시, 라벨링 문항·채점 화면, few-shot 예시 `prompts_v5b_examples.txt` 등)은 AI Hub 이용정책에 따라 이 레포에 포함하지 않았습니다. 위 실행 방법으로 직접 다시 만들 수 있습니다.
