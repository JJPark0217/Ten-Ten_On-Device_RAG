# ISS-182 검색 품질 측정 (운영 청크, 11-29)

더미 매뉴얼 10개를 실제 서버(`build_runtime_app`, Qwen 토크나이저 256/32토큰, multilingual-e5-small)에 등록하고
Pi로 동기화한 Chroma 컬렉션(청크 290개)에서, 정답 근거 문장 라벨이 붙은 질문 135개로 검색 재현율을 쟀다.

## 파일
- `questions.jsonl`: 질문 135개. 더미 매뉴얼 10개(생성기 `dev/scripts/make_dummy_manuals.py`는 아직 main에 없고 브랜치 cksgur-dummy-manuals c37264b에 있다)의 본문에서 만든 것이다.
  수치(경보·정지·정상) 54, 절차 36, 버전 12는 답이 있는 질문(ANSWER)이고, 등급 밖 12·장비 모호 6·매뉴얼에 없음 15는 보류해야 하는 질문(ABSTAIN)이다.
  `expected.gold_any`가 정답 근거 문장 후보이고, 청크 본문(공백 무시)에 그중 하나가 있으면 정답 청크(RELEVANT)로 본다.
- `measure_retrieval.py`: 단말기·서버 첫 검색과 같은 방식으로 질문마다 top-30을 뽑는다.
  규칙 사전으로 장비·버전을 뽑고, 질문 원문을 임베딩해 `PermissionAwareRetriever`로 찾는다. SAFE 2차 검색(동의어 확장, k=10)도 같이 잰다.
  먼저 정답 문장이 청크 경계에서 잘리지 않았는지 점검한다.
- `result_1129.txt`: 11-29 Pi 실행 결과(같은 입력으로 두 번 돌려 같은 숫자).

## 다시 재는 법 (Pi)
서비스와 `/opt`는 건드리지 않고 복사본으로 잰다.
1. 저장소에서 `git archive HEAD ondevice_rag`를 Pi 실험 폴더의 `src/`에 푼다. 이 폴더의 스크립트와 `questions.jsonl`도 옮긴다.
2. `sudo cp -a /opt/ondevice-rag/var/chroma chroma`로 복사하고 소유자를 바꾼다.
3. `device.sqlite3`를 읽기 전용으로 열어 `local_documents`(ACTIVE)와 `device_settings`의 `active_collection`·`db_version`을 `docs.json`(`{"collection", "db_version", "documents": [...]}`)으로 뽑는다.
4. `var/rules/<N>.json`은 `{"version", "dictionaries": {...}}` 꼴이라 `{"version": N, **dictionaries}`로 편다.
5. `/opt/ondevice-rag/.venv/bin/python measure_retrieval.py --src src --chroma chroma --docs docs.json --questions questions.jsonl --rules rules_flat.json --embed /opt/ondevice-rag/models/embedding --out out.jsonl`
   (약 1분. `out.jsonl`에는 청크 본문이 들어가니 저장소에 올리지 않는다)

## 한계
더미 매뉴얼은 틀에서 찍어 낸 문서라 같은 문장 틀('문: …이 이상할 때 … 무엇을 하는가?')이 문서마다 되풀이된다. 실제 매뉴얼의 재현율로 읽으면 안 된다.
