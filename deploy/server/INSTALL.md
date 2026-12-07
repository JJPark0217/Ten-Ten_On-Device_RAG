# 서버 설치 안내 (Windows·Linux)

| 항목 | 내용 |
|---|---|
| 대상 | 관리 서버(FastAPI)와 서버 LLM(Ollama)을 GPU가 있는 PC 한 대에 설치합니다 |
| 설치 파일 | Windows: `deploy\server\windows\*.cmd` / Linux: `deploy/server/linux/*.sh` 중 운영체제에 맞는 쪽 하나를 씁니다 |
| 단말기 | [deploy/device/INSTALL.md](../device/INSTALL.md) |
| 관련 | R-07(폐쇄망 설치), R-09(서버 GPU), A-02~A-05(주소·인증서·HTTPS·고정) |
| 상태 | 설치 파일은 2026-12-07에 만들었습니다. 시험(`dev/tests/install/`)으로 흐름·크기·인증서·연결을 확인했고, 실제 GPU PC에서 처음부터 끝까지 설치해 본 기록은 아직 없습니다. 더블클릭 실행(0절)은 터미널을 흉내 낸 시험으로만 확인했고, 실제 Windows 탐색기·Ubuntu 파일 화면에서 눌러 본 기록은 없습니다 |

크기는 모두 **GB = 10⁹바이트**입니다. 괄호 안 숫자는 바이트입니다. Windows 탐색기는 같은 크기를 약 7% 작게(GiB로) 보여 줍니다.

## 0. 먼저 읽을 것

- **큰 파일은 제출물에 없습니다.** 제출물은 저장소 파일을 압축해 메일로 보내는 것이라, 서버에 필요한 Python 패키지·모델·Ollama·서버 LLM(합계 약 20GB, 2절)은 넣지 않았습니다. 받는 쪽에서 3절대로 **미리 설치**합니다. 이 항목들은 공개 저장소(PyPI, PyTorch, Hugging Face, GitHub, Ollama 레지스트리)에서 받으며, 설치 파일은 받을 주소와 SHA-256을 [deploy/install-manifest.json](../install-manifest.json)과 잠금 파일(`deploy/server/locks/`)에 고정해 둡니다.
- **미리 설치한 뒤에는 인터넷이 필요 없습니다.** 설치 파일(`install`)은 3절의 항목이 있으면 인터넷에 접속하지 않고 설치를 마칩니다. 인터넷을 쓰는 것은 사용자가 고른 내려받기(`download`, 또는 설치 중 `[D]`)뿐입니다.
- **서버와 단말기를 같은 폴더에 두지 마세요.** 같은 PC에서 둘 다 시험하더라도 압축을 **따로 두 번** 풀어 각각 설치합니다. 두 쪽이 같은 `config/config.local.yaml`, `var/`, `certs/`를 쓰기 때문입니다. 설치 파일은 다른 쪽으로 쓰던 폴더이면 멈춥니다.
- 이미 설치되어 있는 것은 그대로 씁니다. Python 3.11~3.14, 패키지가 다 들어 있는 Python 환경, Hugging Face 캐시의 임베딩·토크나이저, 켜져 있는 Ollama와 그 모델을 찾으면 그쪽에 연결합니다.
- **명령을 치지 않고 더블클릭으로 실행할 수 있습니다.** 이 안내서의 명령 블록(`deploy\server\windows\install.cmd`, `bash deploy/server/linux/install.sh` 등)은 같은 파일을 명령으로 실행하는 방법입니다. 질문(`[y/N]`, `[R/D/Q]` 등)은 열린 창에서 답합니다.
  - Windows: 압축을 **모두 푼 뒤** 탐색기에서 `deploy\server\windows\` 안의 `.cmd`를 더블클릭합니다. 압축 파일 안에서 바로 열면 `run.ps1`을 찾지 못합니다. 메일로 받은 압축에서 푼 파일이면 처음에 보안 경고가 나올 수 있습니다. '실행'(또는 '추가 정보' → '실행')을 누릅니다. 끝나면 `계속하려면 아무 키나 누르십시오`에서 키를 누르면 창이 닫힙니다.
  - Linux 데스크톱(Ubuntu 등): 파일 관리자에서 `deploy/server/linux/` 안의 `.sh`를 실행합니다. Ubuntu의 파일(Files)은 더블클릭하면 편집기로 열 수 있으니 오른쪽 클릭 → '프로그램으로 실행'(Run as a Program)을 고릅니다. 터미널 없이 실행되면 설치 파일이 터미널 창을 열어 다시 실행하고, 끝나면 `Enter를 누르면 창을 닫습니다`에서 기다립니다. 편집기만 열리고 실행 메뉴가 없으면 9절을 봅니다.
  - 화면이 없는 Linux 서버(RunPod 등 SSH 접속)는 명령으로 실행합니다.

## 1. 권장 사양

| 항목 | 권장 | 설명 |
|---|---|---|
| GPU | NVIDIA, **GPU 메모리 24GB 이상** | 서버 LLM 3개(14.90GB)를 함께 올리고 답변 확인을 돌립니다. 24GB(24×10⁹바이트, `nvidia-smi`로 22,888MiB)보다 작거나 NVIDIA GPU가 없으면 설치 파일이 경고하고 계속할지 묻습니다(모델을 번갈아 올려 느려지거나 메모리가 모자랄 수 있음) |
| NVIDIA 드라이버 | 580 이상 | torch 2.15.0(CUDA 13.2)의 조건입니다. 낮으면 임베딩 모델만 CPU로 돌고(경고), Ollama는 자체 CUDA 12 라이브러리로 GPU를 씁니다 |
| 운영체제 | Windows 10 22H2 이상·Windows 11(x64), 또는 Linux x86_64(glibc 2.34 이상: Ubuntu 22.04·Debian 12 이상) | Windows 판 조건은 Ollama의 요구 사항입니다. glibc 조건은 잠금 파일의 wheel(manylinux_2_34) 때문입니다 |
| Python | **3.11~3.14** | 패키지 잠금 파일이 판마다 있고(`deploy/server/locks/<플랫폼>-py311.txt`~`-py314.txt`), 설치 파일이 `.venv`의 판에 맞는 것을 고릅니다. 3.10 이하·3.15 이상은 쓰지 않습니다. 없으면 설치 파일이 이 폴더 안에 Python 3.11을 받을 수 있습니다(3-1절) |
| 디스크 | 설치할 드라이브에 빈 공간 **Windows 27.24GB, Linux 30.36GB** | Python 3.11을 받는 경우이며 가장 큰 값입니다. 설치 후에는 Windows 23.12GB, Linux 25.39GB가 남습니다(2절. 3.12~3.14는 2-3절). 문서·DB(`var/`)는 등록하는 만큼 더 씁니다 |
| 메모리(RAM) | 16GB 이상 | 추정값입니다(실측 없음) |
| 네트워크 | 단말기와 같은 내부망 | 단말기가 서버의 HTTPS 포트(8443~8499 중 하나) 하나에 접속합니다 |

## 2. 필요한 용량

설치 파일이 내려받기 전에 보여 주는 값과 같습니다(항목별 크기는 [deploy/install-manifest.json](../install-manifest.json)).

- **받는 크기**: 내려받는 파일(압축 파일)의 크기입니다.
- **필요한 공간**: 압축 파일과 푼 결과가 함께 있는 동안 필요한 빈 공간입니다. 압축 파일은 풀고 나서 지웁니다. 합계는 모든 항목을 한꺼번에 받는다고 보고 넉넉하게 더한 값입니다.
- **설치 후 크기**: 설치가 끝난 뒤 남는 크기입니다.

2-1·2-2절 표는 **Python 3.11 기준**입니다(설치 파일이 Python 3.11을 받는 경우 포함). Python 3.12~3.14를 쓰면 패키지 크기만 조금 달라지며 2-3절에 있습니다.

### 2-1. Windows (x64)

| 항목 | 받는 크기(압축 파일) | 필요한 공간(압축 파일 + 압축 해제) | 설치 후 크기 |
|---|---:|---:|---:|
| Python 3.11.18 (없을 때만) | 49.1MB (49,086,960) | 206.1MB (206,066,160) | 157.0MB (156,979,200) |
| Python 3.11용 패키지 110개(torch 2.15.0+cu132) | 2.33GB (2,330,538,558) | 6.40GB (6,403,445,230) | 4.07GB (4,072,906,672) |
| 임베딩 모델 multilingual-e5-small | 492.8MB (492,795,290) | 492.8MB (492,795,290) | 492.8MB (492,795,290) |
| 토크나이저 Qwen2.5-1.5B-Instruct | 11.5MB (11,488,282) | 11.5MB (11,488,282) | 11.5MB (11,488,282) |
| Ollama 0.40.21 | 1.74GB (1,742,541,101) | 5.23GB (5,227,623,303) | 3.49GB (3,485,082,202) |
| 서버 LLM 3개 | 14.90GB (14,896,904,606) | 14.90GB (14,896,904,606) | 14.90GB (14,896,904,606) |
| **합계** | **19.52GB (19,523,354,797)** | **27.24GB (27,238,322,871)** | **23.12GB (23,116,156,252)** |
| 합계(Python을 받지 않을 때) | 19.47GB (19,474,267,837) | 27.03GB (27,032,256,711) | 22.96GB (22,959,177,052) |

**Windows 설치 후 디스크 용량은 23.12GB(23,116,156,252바이트)입니다**(Python 3.11을 받은 경우. 3.12~3.14는 2-3절). Ollama를 2배로 가정한 값이고, Ollama 압축을 실제로 풀면 2.40GB(2,398,723,599바이트)라 실제 값으로 계산하면 22.03GB(22,029,797,649바이트)입니다. 여기에 프로그램 파일(저장소, 약 6MB)과 운영 중 쌓이는 `var/`가 더해집니다.

### 2-2. Linux (x86_64)

| 항목 | 받는 크기(압축 파일) | 필요한 공간(압축 파일 + 압축 해제) | 설치 후 크기 |
|---|---:|---:|---:|
| Python 3.11.18 (없을 때만) | 49.3MB (49,285,206) | 202.9MB (202,883,670) | 153.6MB (153,598,464) |
| Python 3.11용 패키지 129개(torch 2.15.0, CUDA 13.2 라이브러리 포함) | 3.24GB (3,244,969,648) | 9.73GB (9,725,599,375) | 6.48GB (6,480,629,727) |
| 임베딩 모델 multilingual-e5-small | 492.8MB (492,795,290) | 492.8MB (492,795,290) | 492.8MB (492,795,290) |
| 토크나이저 Qwen2.5-1.5B-Instruct | 11.5MB (11,488,282) | 11.5MB (11,488,282) | 11.5MB (11,488,282) |
| Ollama 0.40.21 | 1.68GB (1,678,084,821) | 5.03GB (5,034,254,463) | 3.36GB (3,356,169,642) |
| 서버 LLM 3개 | 14.90GB (14,896,904,606) | 14.90GB (14,896,904,606) | 14.90GB (14,896,904,606) |
| **합계** | **20.37GB (20,373,527,853)** | **30.36GB (30,363,925,686)** | **25.39GB (25,391,586,011)** |
| 합계(Python을 받지 않을 때) | 20.32GB (20,324,242,647) | 30.16GB (30,161,042,016) | 25.24GB (25,237,987,547) |

### 2-3. Python 3.12~3.14를 쓸 때

설치 파일은 `.venv`(없으면 설치 파일을 실행한 Python)의 판에 맞는 잠금 파일(`deploy/server/locks/windows-amd64-py313.txt` 등)을 고릅니다. 판마다 wheel 파일이 달라 패키지 크기만 조금 다르고, 패키지 수(Windows 110개, Linux 129개)와 나머지 항목은 2-1·2-2절과 같습니다. 이 판들은 Python이 이미 있는 경우라(`[D]`로 받는 Python은 3.11) 합계에 Python 줄이 없습니다.

| 플랫폼, Python | 패키지: 받는 크기 | 패키지: 필요한 공간 | 패키지: 설치 후 크기 | 합계: 받는 크기 | 합계: 필요한 공간 | 합계: 설치 후 크기 |
|---|---:|---:|---:|---:|---:|---:|
| Windows, 3.12 | 2.33GB (2,330,130,943) | 6.40GB (6,401,911,494) | 4.07GB (4,071,780,551) | 19.47GB (19,473,860,222) | 27.03GB (27,030,722,975) | 22.96GB (22,958,050,931) |
| Windows, 3.13 | 2.33GB (2,330,034,335) | 6.40GB (6,401,649,978) | 4.07GB (4,071,615,643) | 19.47GB (19,473,763,614) | 27.03GB (27,030,461,459) | 22.96GB (22,957,886,023) |
| Windows, 3.14 | 2.34GB (2,339,053,997) | 6.41GB (6,411,117,448) | 4.07GB (4,072,063,451) | 19.48GB (19,482,783,276) | 27.04GB (27,039,928,929) | 22.96GB (22,958,333,831) |
| Linux, 3.12 | 3.24GB (3,244,963,274) | 9.73GB (9,728,178,268) | 6.48GB (6,483,214,994) | 20.32GB (20,324,236,273) | 30.16GB (30,163,620,909) | 25.24GB (25,240,572,814) |
| Linux, 3.13 | 3.24GB (3,244,763,009) | 9.73GB (9,727,440,887) | 6.48GB (6,482,677,878) | 20.32GB (20,324,036,008) | 30.16GB (30,162,883,528) | 25.24GB (25,240,035,698) |
| Linux, 3.14 | 3.24GB (3,244,769,473) | 9.73GB (9,727,226,895) | 6.48GB (6,482,457,422) | 20.32GB (20,324,042,472) | 30.16GB (30,162,669,536) | 25.24GB (25,239,815,242) |

3.12~3.14용 잠금 파일은 wheel이 모두 있는지와 의존성이 빠짐없는지만 확인했습니다(12-07). 이 설치 파일로 처음부터 끝까지 설치해 본 기록은 어느 판도 아직 없습니다(맨 위 표의 '상태').

### 2-4. 크기에 대한 설명

- 서버 LLM 3개: qwen2.5:7b 4.68GB(4,683,087,332), exaone3.5:7.8b 4.77GB(4,770,664,857), gemma2:9b 5.44GB(5,443,152,417). Ollama가 받은 그대로 저장하므로 세 값이 같습니다.
- Python 패키지의 설치 후 크기에는 Python이 처음 실행할 때 만드는 `.pyc`가 들어 있고, 이 부분(Python 3.11 기준 Windows 308.3MB(308,251,005), Linux 307.1MB(307,086,099). 3.12~3.14도 같은 방식)은 `.py` 파일 크기와 같다고 본 **추정값**입니다. 나머지는 wheel 안의 파일 크기를 더한 실제 값입니다.
- **Ollama의 설치 후 크기는 압축 파일의 2배로 가정한 값입니다**(12-07에 정함). 남는 만큼은 여유 공간으로 봅니다.
- 이미 설치된 Ollama를 쓰면 Ollama와 서버 LLM은 이 폴더가 아니라 그 Ollama의 모델 폴더(Windows 기본 `%USERPROFILE%\.ollama\models`, Linux 공식 설치 스크립트 기본 `/usr/share/ollama/.ollama/models`)에 있습니다. 이때는 그 드라이브에 서버 LLM 크기만큼 공간이 필요합니다.

받은 것이 놓이는 곳:

| 항목 | 위치(설치 폴더 기준) |
|---|---|
| Python(받은 경우) | `.prereq/python/` |
| Python 패키지 | `.venv/` |
| 임베딩 모델, 토크나이저 | `models/embedding/`, `models/tokenizer/` |
| Ollama(받은 경우)와 서버 LLM | `.prereq/ollama/`, `models/ollama/` |
| 받는 중인 파일·임시 파일 | `.prereq/downloads/`, `.prereq/tmp/` (끝나면 지움) |

## 3. 미리 설치할 것 (받는 쪽)

두 방법 중 하나를 씁니다. 섞어 써도 됩니다(있는 것은 건너뜁니다).

### 3-1. 내려받기 스크립트 (권장)

인터넷이 되는 상태에서 압축을 푼 폴더에서 실행합니다. 파일을 더블클릭해도 됩니다(0절).

```bat
deploy\server\windows\download.cmd
```

```bash
bash deploy/server/linux/download.sh
```

- 먼저 GPU를 확인하고(4-2절 2번과 같은 경고), 무엇이 빠졌는지 확인한 뒤 **빠진 항목만** 2절의 두 값(받는 크기, 필요한 공간)과 설치 드라이브의 남은 공간을 보여 주고 `위 항목을 내려받을까요? [y/N]`로 묻습니다. `y`를 넣어야 받습니다.
- 단말기로 쓰던 폴더이면 받지 않고 멈춥니다(두 쪽이 같은 `.venv`를 쓰므로). 받기를 확인하면 이 폴더를 서버용으로 상태 파일(`config/install-state.json`)에 적어 두어, 단말기 설치 파일도 이 폴더를 알아봅니다.
- Python 3.11~3.14가 없으면 그 전에 Python 3.11.18만 같은 방식(두 값을 보여 주고 확인)으로 묻습니다.
- 받은 파일은 SHA-256을 목록과 맞춰 봅니다. 중간에 끊기면 다시 실행해 이어 받습니다.
- Linux는 Python을 받을 때 `curl`, Ollama 압축(`.tar.zst`)을 풀 때 `zstd`가 필요합니다(`sudo apt install -y curl zstd`).
- 서버 LLM은 받은 Ollama를 켜서 Ollama 레지스트리에서 받습니다(`models/ollama/`).

### 3-2. Python 패키지를 직접 설치

Python 3.11~3.14 중 하나로 설치 폴더에 가상 환경(`.venv`)을 만들고 **그 판의** 잠금 파일 그대로 설치합니다. 잠금 파일은 판마다 있습니다(`-py311`~`-py314`). 아래는 3.11 예이고, 다른 판이면 Python을 고르는 부분과 잠금 파일 이름의 숫자를 함께 바꿉니다(예: 3.13이면 `py -3.13`과 `windows-amd64-py313.txt`, `python3.13`과 `linux-x86_64-py313.txt`). 잠금 파일에는 wheel 주소와 SHA-256이 모두 있어 판이 바뀌지 않습니다. Windows의 torch는 CUDA판(`+cu132`)이라 `pip install -r deploy/server/requirements.txt`로 PyPI에서 받으면(CPU판) 안 됩니다.

Windows(PowerShell, 설치 폴더에서):

```powershell
py -3.11 -m venv .venv
.venv\Scripts\python.exe -m pip install --no-cache-dir --no-deps --require-hashes --only-binary=:all: -r deploy\server\locks\windows-amd64-py311.txt
```

Linux:

```bash
python3.11 -m venv .venv
PIP_CONFIG_FILE=/dev/null .venv/bin/python -m pip install --no-cache-dir --no-deps --require-hashes --only-binary=:all: -r deploy/server/locks/linux-x86_64-py311.txt
```

이미 쓰던 Python 3.11~3.14 환경(가상 환경, conda)에 `deploy/server/requirements.txt`의 패키지와 **CUDA판 torch**가 모두 있으면 그 환경을 써도 됩니다. 그 환경을 켠(activate) 창에서 설치 파일을 실행하면, 설치 파일이 그 창의 `python`을 먼저 찾아 씁니다(설치 폴더에 받아 둔 `.prereq/python`이 있으면 그것이 가장 먼저입니다). 설치 파일은 지난번에 쓴 Python, `.venv`, 설치 파일을 실행한 Python 순서로 패키지를 확인하며, CPU판 torch는 빠진 것으로 봅니다.

### 3-3. 임베딩 모델·토크나이저를 직접 두기

아래 파일을 판(revision)까지 같게 받아 폴더에 둡니다. 주소는 `https://huggingface.co/<저장소>/resolve/<판>/<파일>`입니다. Hugging Face 캐시(`~/.cache/huggingface/hub`, Windows는 `%USERPROFILE%\.cache\huggingface\hub`)에 같은 판이 이미 있으면 그대로 씁니다(토크나이저는 판이 달라도 씀).

| 폴더 | 저장소와 판 | 파일 |
|---|---|---|
| `models/embedding/` | `intfloat/multilingual-e5-small` `614241f622f53c4eeff9890bdc4f31cfecc418b3` | `config.json`, `model.safetensors`, `modules.json`, `sentence_bert_config.json`, `1_Pooling/config.json`, `sentencepiece.bpe.model`, `special_tokens_map.json`, `tokenizer.json`, `tokenizer_config.json` |
| `models/tokenizer/` | `Qwen/Qwen2.5-1.5B-Instruct` `989aa7980e4cf806f80c7fef2b1adb7bc71aa306` | `config.json`, `merges.txt`, `tokenizer.json`, `tokenizer_config.json`, `vocab.json` |

3-2절의 가상 환경이 있으면 이렇게 받을 수 있습니다(Windows는 `.venv\Scripts\python.exe`).

```bash
.venv/bin/python -c "from huggingface_hub import snapshot_download as d; d('intfloat/multilingual-e5-small', revision='614241f622f53c4eeff9890bdc4f31cfecc418b3', local_dir='models/embedding', allow_patterns=['config.json','model.safetensors','modules.json','sentence_bert_config.json','1_Pooling/config.json','sentencepiece.bpe.model','special_tokens_map.json','tokenizer.json','tokenizer_config.json'])"
.venv/bin/python -c "from huggingface_hub import snapshot_download as d; d('Qwen/Qwen2.5-1.5B-Instruct', revision='989aa7980e4cf806f80c7fef2b1adb7bc71aa306', local_dir='models/tokenizer', allow_patterns=['config.json','merges.txt','tokenizer.json','tokenizer_config.json','vocab.json'])"
```

### 3-4. Ollama와 서버 LLM을 직접 설치

목록에 고정한 판은 Ollama 0.40.21입니다. 설치 파일은 `http://127.0.0.1:11434`에서 응답하는 Ollama에 연결합니다.

- Windows: [Ollama 0.40.21 릴리스](https://github.com/ollama/ollama/releases/tag/v0.40.21)의 `OllamaSetup.exe`로 설치합니다. 설치하면 알림 영역에서 켜져 있습니다.
- Linux: `curl -fsSL https://ollama.com/install.sh | OLLAMA_VERSION=0.40.21 sh` (systemd 서비스 `ollama`로 설치되고 켜집니다)

그다음 서버 LLM 3개를 받습니다.

```bash
ollama pull qwen2.5:7b
ollama pull exaone3.5:7.8b
ollama pull gemma2:9b
```

직접 설치한 Ollama에는 아래 두 값을 넣고 Ollama를 다시 켭니다(세 모델을 함께 올리고, 생성은 한 번에 하나). 설치 파일이 켜는 Ollama(3-1절로 받은 것)에는 설치 파일이 넣습니다.

Linux에서 Ollama를 systemd 서비스로 설치했다면 서비스가 켜져 있어야 합니다(`sudo systemctl start ollama`). 서비스가 꺼져 있으면 설치 파일은 다른 Ollama를 켜거나 내려받지 않고 서비스를 켜라고 알립니다(서비스 계정의 모델 폴더를 써야 하므로).

- Windows: `setx OLLAMA_MAX_LOADED_MODELS 3`, `setx OLLAMA_NUM_PARALLEL 1`을 실행한 뒤 알림 영역에서 Ollama를 끝내고 다시 켭니다.
- Linux: `sudo systemctl edit ollama`로 아래를 넣고 `sudo systemctl restart ollama`를 합니다.
  ```ini
  [Service]
  Environment="OLLAMA_MAX_LOADED_MODELS=3"
  Environment="OLLAMA_NUM_PARALLEL=1"
  ```

## 4. 설치

### 4-1. 실행

압축을 푼 폴더에서 실행합니다. 파일을 더블클릭해도 됩니다(0절). 3절을 마쳤다면 인터넷이 없어도 됩니다.

```bat
deploy\server\windows\install.cmd
```

```bash
bash deploy/server/linux/install.sh
```

옵션(두 운영체제 같음):

- `--extra-address <주소>`: 인증서에 더 넣을 주소입니다. 여러 번 쓸 수 있습니다(7절의 가상머신 NAT `10.0.2.2` 등). 옵션 없이 실행해도 설치 중에 묻습니다.
- `--yes`: 묻는 말에 모두 '예'로 답합니다(무인 실행). 빠진 항목이 있으면 한 번 내려받고, 그래도 빠지면 멈춥니다.

### 4-2. 설치 파일이 하는 일

1. **폴더 확인**: 단말기로 쓰던 폴더이면 멈춥니다(0절).
2. **GPU 확인**: 큰 내려받기 전에 확인합니다. GPU 메모리가 24GB보다 작거나 NVIDIA GPU가 없으면 경고하고 `그래도 계속할까요? [y/N]`로 묻습니다. 드라이버가 580보다 낮으면 알립니다.
3. **사전 설치 확인**: Python 3.11~3.14, 패키지(CUDA판 torch 포함. 받을 때는 `.venv`의 Python 판에 맞는 잠금 파일을 씀), 임베딩 모델, 토크나이저, Ollama, 서버 LLM 3개를 확인합니다. Ollama가 설치되어 있지만 꺼져 있으면 켭니다(Linux의 systemd `ollama` 서비스는 `sudo systemctl start ollama`를 안내).
   빠진 것이 있으면 멈추지 않고, 무엇을 어떻게 설치하면 되는지 보여 준 뒤 고르게 합니다.
   - `[R] 다시 확인`(기본): 다른 창에서 빠진 것을 설치한 뒤 누르면 처음부터 다시 확인하고 **그대로 이어서** 설치합니다.
   - `[D] 지금 내려받기`: 3-1절과 같습니다(두 값을 보여 주고 다시 묻습니다).
   - `[Q] 끝내기`: 나중에 다시 실행하면 이어서 합니다.

   이어서 torch가 GPU를 쓸 수 있는지 봅니다(못 쓰면 경고만 하고 계속합니다).
4. **포트**: 8443부터 8499까지 비어 있는 첫 포트를 HTTPS 포트로 정합니다. 다시 설치할 때는 같은 포트를 씁니다.
5. **서버 인증서**: 이 PC의 IPv4 주소 전부, `127.0.0.1`, 컴퓨터 이름, `이름.local`, `localhost`와 사용자가 더 넣은 주소를 SAN에 넣은 자체 서명 인증서(3650일)를 `certs/server/`에 만듭니다. 컴퓨터 이름이 한글 등 ASCII가 아니면 이름은 넣지 않습니다(주소로 접속하면 됩니다). 더 넣는 주소는 IP 주소나 영문 이름이어야 합니다. 다시 설치할 때 주소가 그대로면 기존 인증서를 씁니다. 바뀌었으면 새로 만들지 묻습니다(새로 만들면 단말기를 다시 연결합니다).
6. **설정 파일**: `config/config.local.yaml`을 씁니다. 내용이 다른 기존 파일은 `config/config.backup-<시각>.local.yaml`로 남깁니다.
7. **위험도 분류기**: 저장소의 학습 질문으로 학습해 `models/risk_classifier/`에 둡니다(1분 안팎).
8. **방화벽**: 단말기가 접속할 수 있게 포트를 엽니다.
   - Windows: `방화벽 규칙을 추가할까요?`에 답하면 Windows의 관리자 권한 요청 창(사용자 계정 컨트롤)이 뜹니다. `예`를 누르면 규칙 `OnDevice RAG Server TCP <포트>`(들어오는 TCP, 같은 서브넷만 허용)를 추가합니다.
   - Linux: `ufw`나 `firewalld`가 켜져 있을 때만 묻고 `sudo`로 엽니다(암호를 물을 수 있음).
9. **접속 정보**: 단말기에 입력할 주소·포트·확인 코드를 보여 주고 `server-connection.txt`에 남깁니다(5절).
10. `지금 서버를 시작할까요?`에 `y`면 바로 시작합니다(6절).

### 4-3. 방화벽을 직접 열 때

설치 파일이 규칙을 추가하지 못했으면(권한 요청을 거절한 경우 등) 직접 엽니다. `8443`은 접속 정보에 나온 포트로 바꿉니다.

Windows(관리자 PowerShell):

```powershell
New-NetFirewallRule -DisplayName 'OnDevice RAG Server TCP 8443' -Direction Inbound -Protocol TCP -LocalPort 8443 -Action Allow -Profile Any -RemoteAddress LocalSubnet
```

Linux:

```bash
sudo ufw allow 8443/tcp                                                          # ufw
sudo firewall-cmd --permanent --add-port=8443/tcp && sudo firewall-cmd --reload  # firewalld
```

## 5. 접속 정보 (단말기 연결)

설치가 끝나면 이런 화면이 나옵니다(값은 예시).

```text
  주소: 192.168.0.10
  다른 주소: 172.30.64.1, server-pc, server-pc.local  (단말기에서 닿는 주소 하나를 쓰면 됩니다)
  포트: 8443
  확인 코드: 1A2B-3C4D-5E6F-7A8B
  인증서 지문(SHA-256): 1A:2B:3C:...
  관리 화면: https://192.168.0.10:8443/admin  (브라우저의 인증서 경고는 '고급 → 계속')
```

- 단말기 설치 파일이 주소와 포트를 물으면 위 값을 넣고(`주소:포트`로 한 번에 넣어도 됨), 확인 코드를 물으면 위 코드를 넣습니다. 확인 코드는 서버 인증서 SHA-256 지문의 앞 16자리입니다. 단말기는 받은 인증서의 코드가 같을 때만 그 인증서를 고정합니다.
- 다시 보기: `deploy\server\windows\show-connection.cmd` / `bash deploy/server/linux/show-connection.sh`. 설치 폴더의 `server-connection.txt`에도 있습니다.
- 지금 주소가 인증서에 없으면(주소가 바뀐 경우) `[주의]`가 붙습니다. 설치 파일을 다시 실행해 인증서를 새로 만들고 단말기를 다시 연결합니다.

## 6. 시작·관리 화면

```bat
deploy\server\windows\start.cmd
```

```bash
bash deploy/server/linux/start.sh
```

- 설치 파일이 쓰던 Ollama가 꺼져 있으면 먼저 켭니다(Linux의 systemd `ollama` 서비스는 켜라고 알리고 멈춥니다). 모델 적재·예열에 1~3분 걸립니다.
- 인터넷을 쓰지 않도록(`HF_HUB_OFFLINE=1` 등) 설정해 켭니다.
- 이 창이 서버입니다. 끝내려면 `Ctrl+C`를 누릅니다. 창을 닫아도 서버가 꺼집니다. Linux에서 더블클릭으로 연 창은 `Ctrl+C` 뒤 Enter를 누르면 닫힙니다.
- 관리 화면은 서버 PC의 브라우저에서 `https://127.0.0.1:<포트>/admin`으로 엽니다. 자체 서명 인증서라 브라우저가 경고하면 '고급 → 계속'을 누릅니다.
- 관리 화면은 **로그인 없이** 열립니다. 기본 설정 `config/config.yaml`의 `admin.auth_enabled: false`(교수님 피드백) 때문이며 설치 파일은 이 값을 바꾸지 않습니다. 로그인을 쓰려면 `config/config.local.yaml`에 `admin:` 아래 `auth_enabled: true`를 넣고 서버를 다시 켭니다. 그러면 처음 열 때 관리자 암호를 정하는 화면이 나옵니다. 설치 파일을 다시 실행하면 `config/config.local.yaml`을 새로 쓰므로(이전 파일은 `config.backup-<시각>.local.yaml`로 남음) 이 줄을 다시 넣습니다.
- 단말기를 처음 연결하면 단말기 화면에 '승인 대기 중'이 뜹니다. 관리 화면의 단말기 목록에서 승인합니다.

## 7. 가상머신·네트워크

- 단말기를 같은 PC의 가상머신에서 돌릴 때:
  - 브리지 또는 호스트 전용 네트워크: 가상머신에서 닿는 서버 PC 주소(예: VirtualBox 호스트 전용 `192.168.56.1`)를 씁니다. 설치할 때 그 네트워크 어댑터가 있으면 인증서에 자동으로 들어갑니다.
  - NAT: 가상머신에서 서버 PC는 `10.0.2.2`(VirtualBox 기준)로 보입니다. 이 주소는 PC에 없으므로 설치할 때 `--extra-address 10.0.2.2`로 넣거나, 설치 중 질문에 적습니다.
- 서버 PC의 주소가 DHCP로 바뀌면 단말기가 접속하지 못합니다. 고정 IP를 쓰거나, 바뀌면 4절(설치)을 다시 하고 단말기를 다시 연결합니다.
- 상시 서비스(Linux systemd, `/opt/ondevice-rag`)로 돌리는 방법은 이 설치 파일의 범위 밖입니다. [deploy/README.md](../README.md) 2·5절과 [deploy/server/README.md](README.md)(영어)를 봅니다.

## 8. 라이선스 참고

받는 쪽이 직접 받는 모델과 패키지에는 각자의 조건이 있습니다. 이 프로젝트는 제출·시연(비상업) 용도로 씁니다.

- exaone3.5:7.8b: EXAONE AI Model License(비상업·연구 용도)
- gemma2:9b: Gemma 이용 약관
- qwen2.5:7b, Qwen2.5-1.5B-Instruct(토크나이저·단말기 sLLM): Apache-2.0
- multilingual-e5-small: MIT
- PyMuPDF: AGPL-3.0

## 9. 문제 해결

| 증상 | 확인할 것 |
|---|---|
| Linux에서 `.sh`를 더블클릭하면 편집기가 열리고 '프로그램으로 실행'이 없음 | `.sh`에 실행 권한이 없습니다(Windows 탐색기로 만든 압축 등). 파일 오른쪽 클릭 → 속성 → 권한에서 '프로그램으로 실행 허용'을 켜거나, 터미널에서 `bash deploy/server/linux/install.sh`로 실행합니다 |
| `Python 3.11~3.14를 찾지 못했습니다` | Python 3.11~3.14 중 하나를 설치하거나(Windows는 설치 화면에서 "Add python.exe to PATH") `[D]`로 이 폴더에 Python 3.11을 받습니다. 3.10 이하·3.15 이상은 쓰지 않습니다 |
| `.venv의 Python이 ...입니다` 또는 `.venv의 Python을 실행하지 못했습니다` | `.venv`를 지원하지 않는 판으로 만들었거나 그 Python이 지워졌습니다. `.venv` 폴더를 지우고 Python 3.11~3.14로 다시 실행합니다 |
| pip가 `is not a supported wheel`로 실패 | `.venv`의 Python 판과 잠금 파일의 판(`-py311` 등)이 다릅니다. 판에 맞는 잠금 파일을 씁니다(3-2절) |
| 패키지 확인에서 `torch ...가 CPU판입니다` | CPU판 torch가 깔린 환경입니다. 3-2절의 잠금 파일로 `.venv`에 설치하거나 `[D]`로 받습니다 |
| `torch ...: GPU를 쓸 수 없어` | NVIDIA GPU와 드라이버(580 이상)를 확인합니다. 동작은 하지만 문서 등록·검색이 느립니다 |
| `Ollama 서비스가 꺼져 있습니다` | `sudo systemctl start ollama`를 한 뒤 다시 시작합니다 |
| Ollama를 켰지만 응답하지 않음 | `var/logs/ollama.log`를 봅니다. 다른 Ollama가 11434 포트를 쓰고 있으면 그 Ollama에 연결됩니다(모델 폴더가 그쪽입니다) |
| 남은 공간이 필요한 공간보다 작다는 경고 | 공간을 비우거나 다른 드라이브에 압축을 풀어 다시 실행합니다 |
| 단말기가 접속하지 못함 | 서버가 켜져 있는지(6절), 주소·포트가 접속 정보와 같은지, 방화벽(4-3절)을 확인합니다 |
| 단말기에서 `인증서에 없습니다` | 그 주소가 인증서에 없습니다. 접속 정보에 나온 주소를 쓰거나, 서버 설치를 다시 해 인증서를 새로 만듭니다 |
