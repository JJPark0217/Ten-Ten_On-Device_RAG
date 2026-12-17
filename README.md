# 폐쇄망 환경용 적응형 On-Device RAG

인터넷이 끊긴 산업 현장에서 작업자가 장비 매뉴얼에 질문하면, 매뉴얼에서 찾은 근거와 출처(문서명·버전·쪽)를 붙여 답하는 질의응답 시스템입니다. 2026-2학기 컴퓨터공학 종합설계(캡스톤디자인), 팀 텐텐.

- 시연 영상: https://www.youtube.com/watch?v=sLpkwDmP0kE

## 구성

| 구성 요소 | 하는 일 | 주요 기술 |
|---|---|---|
| 관리 서버 (내부망 GPU PC) | 매뉴얼 등록·삭제, 단말기 승인·권한 관리, 단말기 질문 처리, 단말기 동기화, 오프라인 답변의 사후 검증, 관리 화면(`/admin`) | FastAPI, Ollama(qwen2.5:7b, 검증용 exaone3.5:7.8b·gemma2:9b), SQLite, ChromaDB |
| 단말기 (Raspberry Pi 5 + 7인치 터치 화면) | 대화 화면, 서버 연결 상태에 따른 운용 모드 전환, 서버가 답하지 못할 때 직접 답변, 매뉴얼 동기화 | llama.cpp(Qwen2.5-1.5B-Instruct, 4bit), SQLite, ChromaDB, Chromium 키오스크 |
| 공통 코어 `ragcore` | 서버와 단말기가 같은 코드로 질문을 처리: 질문 분석, 위험도 판정, 검색, 신뢰도 평가, 처리 모드 결정, 일관성 검증, 답변 생성 | multilingual-e5-small 임베딩, scikit-learn 위험도 분류기 |

- **운용 모드**: 단말기는 서버에 연결되어 있으면 질문을 서버로 보내고(내부망 모드), 연결이 끊기거나 서버가 제한 시간 안에 답하지 못하면 같은 질문을 단말기 sLLM으로 이어서 처리합니다(오프라인 모드). 다시 연결되면 오프라인 답변을 서버가 다시 처리해 결과를 알립니다.
- **처리 모드**: 질문마다 위험도·검색 신뢰도·단말기 자원 상태로 ECO·NORMAL·SAFE·보류 가운데 하나를 고릅니다. 위험하거나 근거가 애매한 질문은 검색을 넓히고 문서 사이의 장비·수치 일관성을 검사하며, 근거가 없거나, 장비가 모호하거나, 문서끼리 수치가 다르면 답 대신 보류 이유를 보여 줍니다.
- **동기화**: 단말기는 자기 권한 등급 이하의 문서만 받고, 다 받은 뒤 커밋 한 번으로 새 매뉴얼로 바꿉니다.

## 폴더 구조

| 경로 | 내용 |
|---|---|
| `ondevice_rag/ragcore/` | 공통 코어(질의 파이프라인, 판정·검증, 포트와 어댑터) |
| `ondevice_rag/server/` | 관리 서버(API, 관리 화면, 문서 등록, 동기화, 사후 검증) |
| `ondevice_rag/device/` | 단말기 App(운용 모드, 질의 조정, 동기화, 대화 화면) |
| `ondevice_rag/install/` | 서버·단말기 설치 프로그램 |
| `config/` | 기본 설정 `config.yaml`, 환경별 설정 예시 `config.local.example.yaml` (`config.local.yaml`은 설치 파일이 만듭니다) |
| `rules/` | 위험 키워드, 동의어, 장비 사전, 측정 항목 규칙 묶음 |
| `deploy/` | 설치 파일, 패키지 잠금 파일, 설치 안내서, systemd 서비스·키오스크 설정 ([deploy/README.md](deploy/README.md)) |
| `dev/` | 시험(`dev/tests`), 평가 도구와 질문셋(`dev/eval`), 위험도 분류기 학습 스크립트와 로그 집계 등 도구(`dev/scripts`). 설치 파일이 `dev/scripts/train_risk_classifier.py`와 `dev/eval/classifier_train/`의 학습 질문으로 분류기를 만들므로 지우면 안 됩니다 |
| `docs/` | 상세설계서, 구현 체크리스트, 이슈 기록. 저장소에만 있고 제출 압축(`git archive`)에서는 빠집니다 |

## 설치와 실행

자세한 순서, 필요한 용량, 문제 해결은 설치 안내서에 있습니다.

- 서버(Windows·Linux): [deploy/server/서버_설치_안내.pdf](deploy/server/서버_설치_안내.pdf)
- 단말기(Raspberry Pi OS, x86_64 Linux 가상머신): [deploy/device/단말기_설치_안내.pdf](deploy/device/단말기_설치_안내.pdf)

| 대상 | 1. 준비물 내려받기 (인터넷 필요) | 2. 설치 | 3. 시작 |
|---|---|---|---|
| Windows 서버 | `deploy\server\windows\download.cmd` | `deploy\server\windows\install.cmd` | `deploy\server\windows\start.cmd` |
| Linux 서버 | `bash deploy/server/linux/download.sh` | `bash deploy/server/linux/install.sh` | `bash deploy/server/linux/start.sh` |
| 단말기 | `bash deploy/device/download.sh` | `bash deploy/device/install.sh` | `bash deploy/device/start.sh` |

압축을 푼 폴더에서 실행합니다. 단말기 설치는 켜져 있는 서버에서 인증서를 받으므로, 서버를 먼저 설치하고 시작한 뒤 단말기를 설치합니다.

- **준비물**: 서버는 NVIDIA GPU(GPU 메모리 24GB 이상 권장, 드라이버 580 이상), 단말기는 Raspberry Pi 5(8GB) 또는 x86_64 Linux 가상머신(Debian 12 등, Windows에는 설치할 수 없음)입니다. 둘 다 Python 3.11~3.14를 쓰며, 없으면 1단계가 Python 3.11을 받아 설치 폴더에 둡니다.
- **큰 파일은 저장소에 없습니다.** Python, Python 패키지, 임베딩 모델, 토크나이저, Ollama, 서버 LLM, 단말기 sLLM은 1단계의 내려받기 스크립트가 공개 저장소(PyPI, PyTorch, Hugging Face, GitHub, Ollama)에서 받습니다. 미리 받아 두면 설치와 실행에는 인터넷이 필요 없습니다.
- **서버와 단말기는 압축을 따로 풀어 다른 폴더에 설치합니다.** 같은 PC에서 시험할 때도 마찬가지입니다.
- 서버 설치가 끝나면 주소·포트·확인 코드를 보여 줍니다(다시 보기: `deploy\server\windows\show-connection.cmd`, `bash deploy/server/linux/show-connection.sh`). 단말기 설치가 이 값을 물어 서버 인증서를 확인하고 고정합니다.
- 설치 파일은 명령으로 실행해도 되고, 파일 관리자에서 더블클릭해도 됩니다.
- 제출 압축은 `git archive --format=zip -o <파일>.zip HEAD`로 만듭니다. 그래야 Linux용 `.sh`의 실행 권한이 남습니다.
- Pi에서 전원을 켜면 단말기와 키오스크 화면이 자동으로 뜨게 하는 방법은 [deploy/device/pi-setup.md](deploy/device/pi-setup.md)에 있습니다(설치 위치 `/opt/ondevice-rag` 기준이며, 설치 파일로 설치한 폴더와 잇는 순서는 실물에서 확인하지 않았습니다).

### 처음 사용하기

1. 단말기의 브라우저에서 설치 끝에 나온 `http://127.0.0.1:<화면 포트>/`를 열면 '승인 대기 중'이 나옵니다. 서버 관리 화면(`https://<서버 주소>:<포트>/admin`)의 '단말기' 메뉴에서 승인하고 권한 등급을 정합니다. 관리 화면은 자체 서명 인증서라 브라우저가 경고하면 '고급 → 계속'을 누르며, 기본 설정에서는 로그인 없이 열립니다.
2. 관리 화면의 '문서 등록' 메뉴에서 문서의 권한 등급을 골라 매뉴얼 PDF를 올립니다. 단말기 등급 이하인 문서만 그 단말기로 갑니다. 파일 이름은 `문서명_v버전.pdf`(예: `PU-300_운전매뉴얼_v1.0.pdf`) 형식이고, 글자가 들어 있는 PDF여야 합니다. 시험용 매뉴얼은 저장소에 없으므로 직접 준비합니다.
3. 연결된 단말기가 새 문서를 받아 반영하면, 단말기 화면에서 질문합니다.

## 시험

```
pip install -r dev/requirements.txt
python -m pytest dev/tests -q -rs
```

필요한 패키지가 없는 시험은 건너뜁니다. 실제 GGUF 모델 시험과 화면 시험의 조건은 [dev/requirements.txt](dev/requirements.txt) 맨 위의 설명을 봅니다.

## 모델과 라이선스

| 모델·패키지 | 쓰는 곳 | 라이선스 |
|---|---|---|
| qwen2.5:7b, Qwen2.5-1.5B-Instruct | 서버 주 모델, 단말기 sLLM·서버 토크나이저 | Apache-2.0 |
| exaone3.5:7.8b | 서버 검증용 | EXAONE AI Model License (비상업·연구 용도) |
| gemma2:9b | 서버 검증용 | Gemma 이용 약관 |
| multilingual-e5-small | 임베딩(서버·단말기) | MIT |
| PyMuPDF | PDF 글자 추출 | AGPL-3.0 |

상업적으로 배포하려면 EXAONE, Gemma, PyMuPDF는 조건을 확인하거나 다른 것으로 바꿔야 합니다.

## 팀

텐텐: 박재준, 누진명, 윤찬혁, 장호천
