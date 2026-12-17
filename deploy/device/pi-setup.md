# Raspberry Pi 5 단말기 구성 절차 (초안)

> **초안입니다.** Pi 5와 7인치 화면 실물이 오기 전에 썼습니다. 명령, 설정 파일 위치, 회전 방향은 실물에서 확인한 뒤 고칩니다. 확인한 단계는 ☐를 ☑로 바꾸고, 다르게 한 것은 그 자리에 적습니다. 실물 확인은 11-17에 0절(기준 환경), 1절 기본 패키지, 2절(R-18 화면 회전·터치 위치)을 했고, 11-21에 2절 4번 터치 설정(`mouseEmulation`)과 4절 가상 키보드 시험(E-26)을 했습니다. 3절에도 11-21에 확인한 내용을 본문에 적었습니다. 그 뒤 1절의 llama-cpp-python 빌드·가상 환경(11-23·11-27), 1-1절 서비스 등록(11-21), 3절 키오스크 자동 실행·OS 화면 키보드 끄기(11-21)를 확인했습니다. 1-1절 2번(데이터 폴더 소유), 1-2절 모델 파일 확인(SHA-256·파일 목록)은 아직입니다. 서버 승인 뒤 대화 화면 연동은 11-29에, 시계(NTP)는 12-01에 확인했습니다.

| 항목 | 내용 |
|---|---|
| 체크리스트 | R-08 Raspberry Pi 5 구성, R-13 단말기 systemd 서비스, R-14 키오스크 자동 실행, R-18 7인치 터치스크린 세로 구성, R-19 키오스크 실행 옵션, E-26 가상 키보드 실물 시험 |
| 참고 | R-18·R-19·E-26은 체크리스트 추가 항목(11-11)이라 v6 표에는 아직 없습니다. R-13·R-14는 역할분담안에 담당이 없어 단말기 화면 담당(R-05)이 맡았습니다(R-14는 11-14, R-13은 11-16) |
| 함께 맞출 항목 | R-15 설치 경로 문서([deploy/README.md](../README.md)) |
| 기준 | 상세설계서 1.4절(단말기 환경), 6.7절(단말기 화면) |

## 0. 기준 환경

- Raspberry Pi 5 (8GB), Raspberry Pi OS 64bit 데스크톱판 (Wayland)
- 7인치 IPS 터치스크린 1024×600. 화면은 HDMI, 터치는 USB로 연결합니다. 세로(600×1024)로 씁니다.
- Python 3.11 (설계서 기준)
  - Python 3.11이 기본으로 들어 있는 판은 Bookworm(Debian 12)입니다. 그 뒤 판(Trixie)은 3.13입니다.
  - ☑ 실물 확인(11-17): Raspberry Pi OS(Debian 12 Bookworm), Python 3.11.2, aarch64(64비트), 화면 관리자 labwc(`XDG_CURRENT_DESKTOP=labwc:wlroots`). 설계서 기준(Python 3.11)과 같아서 패키지 판을 따로 맞추지 않습니다.
- 화면 관리자(compositor)는 판과 업데이트에 따라 labwc 또는 Wayfire입니다. 아래 R-18 절차는 labwc 기준입니다.
  - 확인 명령: `echo $XDG_CURRENT_DESKTOP`, `ps -e | grep -E 'labwc|wayfire'`

## 1. R-08 기본 구성 (뼈대)

자세한 순서는 실물에서 채웁니다. 설치 위치(프로그램, `var/`, `models/`, `certs/`)는 [deploy/README.md](../README.md) 2절과 맞춥니다. 설치 파일(`deploy/device/install.sh`)로 압축을 푼 폴더에 설치할 때는 [INSTALL.md](INSTALL.md)를 따릅니다(이 문서는 Pi 5 실물 구성과 서비스·키오스크 기록입니다).

- ☑ Raspberry Pi Imager로 OS를 설치하고, 데스크톱 자동 로그인을 켭니다. 키오스크 화면이 로그인 없이 떠야 합니다. 로그인 없이 키오스크가 뜨는 것은 11-21 재부팅에서 확인했습니다(ISS-191). 자동 로그인은 이 결과로 판단했습니다(설정한 기록은 없음). OS는 0절에서 확인했고(11-17), Imager로 새로 설치했는지는 기록이 없습니다.
- ☑ 기본 패키지를 설치합니다(11-17). cmake와 컴파일러는 llama-cpp-python을 Pi에서 빌드하게 될 때 필요합니다.
  ```sh
  sudo apt install -y python3-venv python3-dev build-essential cmake git
  ```
- ☑ llama-cpp-python wheel을 Pi 5에서 dotprod를 켜고 소스 빌드합니다(11-23, 약 24분, root 불필요). 미리 빌드된 CPU wheel(abetlen, manylinux aarch64)은 dotprod를 쓰지 않아 프롬프트 처리가 약 4배 느리므로(12.4 대 53토큰/초, NORMAL 약 3분) 쓰지 않습니다(ISS-198).
  ```sh
  CMAKE_ARGS="-DGGML_NATIVE=ON" CMAKE_BUILD_PARALLEL_LEVEL=4 \
    pip wheel --no-binary llama-cpp-python --no-deps --no-cache-dir -w <wheel 폴더> llama-cpp-python==0.3.36
  ```
  - 결과는 `llama_cpp_python-0.3.36-py3-none-linux_aarch64.whl`이고, 설치 뒤 `python -c "import llama_cpp; print(llama_cpp.llama_print_system_info().decode())"`에 `DOTPROD = 1`이 보여야 합니다.
  - `GGML_NATIVE=ON`은 빌드한 CPU(Cortex-A76)에 맞춘 명령을 씁니다. Pi 5 말고 다른 보드에서는 돌지 않을 수 있습니다. 대상 CPU를 직접 적는 빌드(`-DGGML_NATIVE=OFF -DGGML_CPU_ARM_ARCH=armv8.2-a+dotprod+fp16`)는 프롬프트 처리가 약 12% 느렸습니다.
  - wheel은 시스템 `libgomp1`을 씁니다. `build-essential`을 지우고 `apt autoremove`를 하면 함께 지워질 수 있습니다.
  - 빌드가 바뀌면 같은 입력의 출력이 일부 달라지므로 재현성(NFR-10)과 정확도 평가 기준선을 다시 잡습니다.
  - 폐쇄망 설치(ISS-100, 11-27 Pi 5에서 확인): 인터넷이 되는 쪽에서 위 wheel과 의존성 wheel을 한 폴더에 모아 옮기고, 색인 없이 설치합니다. 의존성은 `typing-extensions`, `numpy`, `diskcache`, `jinja2`, `MarkupSafe` 다섯 개로 모두 약 37MB입니다. Raspberry Pi OS는 `/etc/pip.conf`에 piwheels가 들어 있으므로, 받을 때 `--only-binary=:all:`을 붙이고 설치할 때는 `PIP_CONFIG_FILE=/dev/null`로 설정을 끕니다.
    ```sh
    # 인터넷이 되는 aarch64·Python 3.11 쪽
    python -m pip download -d <wheel 폴더> --only-binary=:all: "typing-extensions>=4.5.0" "numpy>=1.20.0" "diskcache>=5.6.1" "jinja2>=2.11.3"
    # 폐쇄망 Pi
    PIP_CONFIG_FILE=/dev/null .venv/bin/python -m pip install --no-index --find-links <wheel 폴더> llama-cpp-python==0.3.36
    ```
    새 가상 환경에서 이 순서로 설치해 `DOTPROD = 1`과 모델 적재·생성이 되는 것을 확인했습니다. 나머지 패키지까지 한 번에 묶는 법과 네트워크를 끊고 확인한 결과는 아래 항목에 있습니다.
  - 배포에 쓰는 wheel은 위 NATIVE 빌드로 정했습니다(ISS-224 ①, 12-01). Pi 5 전용이지만 명시 옵션 빌드보다 약 12% 빠르고, 서비스·실측(6.8절)이 모두 이 빌드입니다. 다른 보드로 옮기게 되면 명시 옵션 빌드로 다시 만듭니다.
- ☑ Python 가상 환경을 만들고 `deploy/device/requirements.txt`를 `deploy/device/constraints-pi5.txt`(Pi 5에서 확인한 버전) 범위로 설치합니다(11-27, ISS-166). 단, scikit-learn·joblib은 서버에서 학습한 위험도 분류기 파일을 같은 판으로 열도록 서버·dev 판(1.8.0·1.5.3)에 맞췄고, 이 둘은 Pi 5 임시 venv에서 설치·`pip check`·분류기 저장·적재까지 따로 확인했습니다(ISS-027). Pi 서비스 venv도 이 두 판으로 내리고 위험도 분류기를 1.8.0으로 다시 학습했습니다(11-27, 되돌리는 법은 Pi `/opt/ondevice-rag-backup-1127/README.txt`). 아래 실측은 1.9.1·1.6.0일 때 값입니다. 폐쇄망이면 인터넷이 되는 aarch64·Python 3.11 쪽(다른 Pi 5 등)에서 wheel을 모두 받아 옮깁니다.
  ```sh
  # 인터넷이 되는 쪽: 고정 버전 wheel 받기(torch +cpu 판은 PyTorch CPU 색인에만 있음)
  python -m pip download -d <wheel 폴더> --no-deps -r deploy/device/constraints-pi5.txt \
    --extra-index-url https://download.pytorch.org/whl/cpu
  cp <llama-cpp-python 소스 빌드 wheel> <wheel 폴더>/
  # 폐쇄망 Pi: 색인 없이 설치
  python3 -m venv .venv
  PIP_CONFIG_FILE=/dev/null .venv/bin/python -m pip install --no-index --find-links <wheel 폴더> \
    -r deploy/device/requirements.txt -c deploy/device/constraints-pi5.txt
  .venv/bin/python -m pip check
  ```
  - 묶음은 wheel 98개, 약 350MB입니다(torch 163MB, scipy 32MB, onnxruntime 23MB, chromadb 22MB, llama-cpp-python 21MB 순). 12-01에 이 절차로 만든 묶음을 Pi의 `/home/pi/offline-bundle-1201/`(wheels, requirements·constraints, README.txt)에 보관했습니다(ISS-224 ②).
  - 12-01에 네트워크를 실제로 끊고 확인했습니다(ISS-224 ③). `sudo unshare -n`으로 네트워크 장치가 없는 공간(DNS·외부 연결 모두 실패 확인)을 만들고, 그 안에서 위 묶음으로 새 venv 설치(94초, `pip check` 통과), torch·chromadb·sentence-transformers·llama_cpp 가져오기(`DOTPROD = 1`), e5-small 적재·임베딩, 위험도 분류기 파일 적재, sLLM 생성, 단말기 App 기동(화면 응답 14초, 승인 전이라 PENDING·오프라인, SIGTERM에 정상 종료)까지 됐습니다. 이때 `rules/`(규칙 v1~v4)·`models/`·`certs/`는 설치 위치에 함께 있어야 합니다(저장소의 `rules/`에는 `.gitkeep`뿐이라 규칙 파일이 없으면 App이 2단계에서 멈춤). 모두 aarch64 wheel이 있어 Pi에서 빌드할 것은 llama-cpp-python 하나뿐입니다. 설치는 약 100초, venv는 약 1.7GB입니다.
  - `pip freeze`는 기본으로 setuptools를 빼는데 torch가 `setuptools>=77.0.3`을 실행 의존성으로 요구합니다. 버전을 다시 뽑을 때는 `pip freeze --all`을 씁니다(빠뜨리면 폐쇄망 설치가 `No matching distribution found for setuptools`로 멈춥니다).
  - 새 venv에서 torch·chromadb·sentence-transformers 가져오기, e5-small 적재·임베딩, chromadb 추가·검색, sLLM 적재·생성까지 확인했습니다. 첫 실행 기준 가져오기 약 8초, e5-small 적재 약 16초(두 번째부터 약 3초), 최대 RSS 약 3.0GB입니다. 서비스는 부팅 뒤 약 50초에 화면 응답을 시작했고(sLLM 적재 17.7초 포함) 서비스 프로세스 RSS는 약 3.2GB(모델 파일 매핑 포함), 시스템 전체 사용은 약 3.1GB/8GB입니다.
  - 기존 `/opt/ondevice-rag/.venv`의 wheel을 바꿀 때는 서비스를 멈추고 `sudo /opt/ondevice-rag/.venv/bin/python -m pip install --no-deps --force-reinstall <wheel>`로 설치합니다. 그 venv의 `pip` 스크립트는 첫 줄이 다른 venv를 가리킬 수 있어 `.venv/bin/pip`을 직접 부르지 않습니다. 되돌릴 이전 wheel도 보관합니다.
- ☑ 모델 파일을 `models/` 아래에 둡니다(아래 1-2). 11-21에 서비스가 모델을 적재해 화면을 돌려주는 것을 확인했습니다(ISS-181). 모델을 둔 것은 이 결과로 판단했고, 1-2절의 SHA-256·파일 확인은 기록이 없습니다.
- ☑ 실제 모델 시험(선택, 모델을 읽어 30초쯤 걸립니다). 기본 `pytest dev/tests`는 이 시험을 건너뜁니다. llama-cpp-python 버전이 바뀌거나 실물을 확인할 때 환경변수를 이 명령에만 붙여 따로 돌립니다(셸 설정에 영구히 넣지 않습니다). 11-25 Pi 5에서 llama-cpp-python 0.3.36·Qwen2.5-1.5B로 8개가 모두 통과했습니다(ISS-206 메모).
  ```sh
  ONDEVICE_RAG_TEST_GGUF=<GGUF 경로> .venv/bin/python -m pytest dev/tests/ragcore/test_llama_cpp_engine_real.py -v
  ```
- ☑ 시계(ISS-131, 12-01 확인·결정): NTP로 맞춥니다. 오래된 DB 경고 기간 계산이 이 시계를 씁니다.
  - 이 Pi에는 RTC 전지가 없습니다. 전원을 끊었다 켜면 RTC가 `1970-01-01`로 돌아가고(커널 로그 `rpi-rtc … setting system clock to 1970-01-01`), `fake-hwclock`이 마지막으로 저장한 시각으로 되돌린 뒤 NTP가 맞춥니다. 12-01 실측에서는 NTP 전까지 꺼져 있던 시간(약 8시간 46분)만큼 늦었습니다.
  - 기본으로 켜져 있는 `systemd-timesyncd`가 인터넷 NTP(`*.debian.pool.ntp.org`)로 맞춥니다. 시연·부스에서는 서버(RunPod)에 붙으려고 인터넷에 연결하므로 따로 설정하지 않습니다. 부팅 뒤 아래로 맞았는지 봅니다.

    ```sh
    timedatectl          # System clock synchronized: yes, NTP service: active
    journalctl -b -u systemd-timesyncd | grep -i synchroniz
    ```

  - 인터넷이 없는 폐쇄망에 둘 때는 내부망 NTP 서버를 `/etc/systemd/timesyncd.conf`의 `[Time]`에 `NTP=<서버 주소>`로 적고 `sudo systemctl restart systemd-timesyncd`를 합니다. 내부망 NTP도 없으면 시계가 꺼져 있던 시간만큼 늦고, 오래된 DB 경고도 그만큼 늦게 뜹니다(알려진 한계. 경고 기간 기본값 7일이라 짧은 시연에는 영향이 작습니다). RTC 전지(ML-2020 충전식, `config.txt`에 `dtparam=rtc_bbat_vchg=3000000`)를 달면 폐쇄망에서도 시각이 유지됩니다.
  - NTP가 맞추기 전에 들어온 질문의 오프라인 이력 시각(`asked_at`)도 늦은 시계로 적힙니다. `fake-hwclock` 덕분에 시계가 마지막 동기화보다 이르게 돌아가지는 않아, 화면의 '시계가 1일 넘게 이르면 경고' 판정은 거의 쓰이지 않습니다.
- ☑ 단말기 App을 systemd 서비스로 등록합니다(아래 1-1, 11-21, ISS-181).
- ☐ 아래 R-18 → R-19 순서로 화면을 맞춘 뒤 E-26을 합니다.

### 1-1. 단말기 App 서비스 (R-13)

`deploy/device/systemd/ondevice-rag-device.service`가 단말기 App(`python -m ondevice_rag.device.main`)을 부팅 때 띄우고, 비정상 종료되면 10초 뒤 다시 띄웁니다. 키오스크(3-1)는 이 App의 화면이 응답할 때까지 기다렸다가 엽니다.

- 서비스 계정 `ondevice-rag`로 돕니다(로그인 불가, 홈 폴더 없음). 이 계정은 데이터 폴더 `var/`만 씁니다.
- 경로는 `/opt/ondevice-rag`(프로그램)와 `/opt/ondevice-rag/.venv`(가상 환경)가 기준입니다. 다른 곳에 두면 서비스 파일의 `WorkingDirectory`와 `ExecStart`를 함께 고칩니다(R-15와 맞춤). `/home` 아래에 두면 서비스 파일의 `ProtectHome`이 `/home`을 가려 서비스가 시작하지 못하고, `/usr`·`/etc`·`/boot` 아래에 두면 `ProtectSystem` 때문에 `var/`에 쓰지 못합니다.
- 화면 포트 `device.ui_port`는 1024 이상으로 정합니다. 서비스 계정은 1024보다 작은 포트를 열 수 없습니다.
- 네트워크 연결도, 시계 동기화도 기다리지 않습니다. 폐쇄망이거나 서버가 꺼져 있어도 단말기 답변은 되어야 하기 때문입니다. 서버 연결은 App의 연결 모니터가 맡습니다. 시계 대책(ISS-131)으로 `systemd-time-wait-sync`를 켜더라도, 이 서비스에 `time-sync.target` 순서를 다시 넣지 않습니다(NTP가 없는 곳에서 App이 뜨지 않게 됩니다).
- 폐쇄망이므로 Hugging Face 허브에 접속하지 않게 `HF_HUB_OFFLINE=1`을, ChromaDB 사용 통계를 보내지 않게 `ANONYMIZED_TELEMETRY=False`를 둡니다. 라이브러리 캐시는 `/var/cache/ondevice-rag`에 생깁니다.
- `systemctl stop`이나 재부팅 때 App은 화면 서버를 닫고, 시작한 것을 거꾸로 멈춘 뒤 끝납니다.
- 5분 안에 5번 실패하면 다시 띄우기를 멈춥니다(설정 오류 등). 원인을 고친 뒤 `sudo systemctl reset-failed ondevice-rag-device`, `sudo systemctl restart ondevice-rag-device`를 합니다. App이 300초 넘게 뜨지 않았다면 키오스크가 Chromium 오류 화면에 머물러 있으므로, `pkill chromium`(키오스크 스크립트가 3초 뒤 다시 엶)이나 재부팅으로 화면을 다시 엽니다.

등록:

1. ☑ 서비스 계정을 만듭니다(11-21, ISS-181).
   ```sh
   sudo useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin ondevice-rag
   ```
2. ☐ 데이터 폴더를 이 계정의 것으로 만듭니다. 프로그램, `.venv/`, `models/`, `certs/`, `config/`는 root 소유로 두고 읽기만 열어 둡니다(키오스크 스크립트도 `config/`에서 화면 포트를 읽습니다).
   ```sh
   sudo install -d -o ondevice-rag -g ondevice-rag -m 700 /opt/ondevice-rag/var
   ```
   - 개발하면서 다른 계정으로 App을 돌려 `var/`가 이미 있으면 소유자를 바꿉니다: `sudo chown -R ondevice-rag:ondevice-rag /opt/ondevice-rag/var`
   - (선택) 프로그램 폴더는 root 소유라 App이 바이트코드(`__pycache__`)를 쓰지 못해 시작할 때마다 다시 컴파일합니다. 설치·업데이트 뒤 한 번 만들어 둡니다: `cd /opt/ondevice-rag && sudo .venv/bin/python -m compileall -q ondevice_rag`
3. ☑ 서비스 파일을 넣고 켭니다(11-21, ISS-181. 프로그램은 `/opt/ondevice-rag`에 복사했고 `.git`·`var`는 뺐습니다).
   ```sh
   sudo cp /opt/ondevice-rag/deploy/device/systemd/ondevice-rag-device.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now ondevice-rag-device
   ```
   - 저장소의 서비스 파일이 바뀌면 `/etc/systemd/system/`에 복사한 파일은 그대로이므로, 위 `cp`와 `daemon-reload`를 다시 하고 `sudo systemctl restart ondevice-rag-device`를 합니다.
4. ☑ 확인: `systemctl status ondevice-rag-device`가 `active (running)`입니다. 모델 적재에 수십 초가 걸리므로 잠시 기다린 뒤 `curl -fsS http://127.0.0.1:<device.ui_port>/`가 화면 HTML을 돌려주는지 봅니다(실패하면 오류를 출력합니다). 로그는 `journalctl -u ondevice-rag-device -f`로 봅니다. App 로그 파일(`var/logs/app/`)은 `var/`가 서비스 계정 전용이라 `sudo`로 봅니다. 11-21: `active (running)`, 모델 적재 뒤 `127.0.0.1:8080`이 HTTP 200으로 화면을 돌려줬습니다(ISS-181).
5. ☑ 확인: 재부팅한 뒤 로그인 전에도 App이 떠 있습니다(`systemctl is-active ondevice-rag-device`). 11-21 저녁 재부팅에서 부팅 2초 뒤 `active`였습니다(ISS-181·191).

App을 손으로 돌릴 때:

- 서비스를 멈추고, 같은 계정·같은 폴더에서 돌립니다. root나 데스크톱 계정으로 돌리면 `var/` 안에 그 계정 소유의 파일(DB의 `-wal`·`-shm`, 로그)이 생겨, 다음에 서비스가 시작하지 못하고 다시 띄우기를 되풀이합니다.
  ```sh
  sudo systemctl stop ondevice-rag-device
  cd /opt/ondevice-rag && sudo -u ondevice-rag env HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 ANONYMIZED_TELEMETRY=False \
      XDG_CACHE_HOME=/var/cache/ondevice-rag .venv/bin/python -m ondevice_rag.device.main
  ```
  - `python -m`은 작업 폴더에서 `ondevice_rag`를 찾으므로 `cd`가 필요합니다.
  - 환경 변수는 서비스 파일과 같게 둡니다(서비스 계정에는 홈 폴더가 없어 캐시 위치를 따로 줍니다). 캐시 폴더는 서비스를 한 번 띄우면 생깁니다.

개발용 옵션:

- 서버가 아직 http이거나(인증서 A-03·A-04 전), 공통 코어가 빠진 채 시연할 때만 개발용 옵션을 붙입니다. 서비스 파일은 고치지 않고 덮어쓰기 파일을 만듭니다.
  ```sh
  sudo systemctl edit ondevice-rag-device
  ```
  ```ini
  [Service]
  ExecStart=
  ExecStart=/opt/ondevice-rag/.venv/bin/python -m ondevice_rag.device.main --allow-insecure-http
  ```
  - 첫 줄 `ExecStart=`는 원래 명령을 지우는 줄입니다. 공통 코어 없이 띄울 때는 `--allow-missing-core`를 더합니다.
  - `edit`는 설정만 다시 읽고 돌고 있는 App을 다시 시작하지 않습니다. 저장한 뒤 `sudo systemctl reset-failed ondevice-rag-device`(다시 띄우기가 멈춘 경우)와 `sudo systemctl restart ondevice-rag-device`를 합니다.
  - 시연이 끝나면 덮어쓰기를 지우고 다시 시작합니다: `sudo systemctl revert ondevice-rag-device`, `sudo systemctl restart ondevice-rag-device`
- 개발 PC 시험: `dev/tests/device/test_device_systemd_unit.py`가 서비스 파일의 실행 명령, 계정, 다시 띄우기 설정, 폐쇄망 설정, 주석 형식, 이 문서·키오스크 스크립트와의 경로 일치를 확인합니다. 실제 systemd에서 도는지는 Pi에서 위 4·5번으로 확인합니다.

### 1-2. 단말기 모델 파일

모델 파일은 저장소에 넣지 않습니다(`.gitignore`의 `models/`, GitHub는 100MB가 넘는 파일을 받지 않음). 아래 목록대로 받아 `/opt/ondevice-rag/models/` 아래에 둡니다. 위치는 `config/config.local.yaml`의 `models.*_path`가 가리킵니다(`config/config.local.example.yaml` 기본값과 같음).

| 용도 | 받는 곳 | 둘 곳(`models.*_path`) | 크기 | 라이선스 |
|---|---|---|---|---|
| 단말기 sLLM(C-30) | Hugging Face `Qwen/Qwen2.5-1.5B-Instruct-GGUF`의 `qwen2.5-1.5b-instruct-q4_k_m.gguf` 한 파일 | `models/llm/` (`device_llm_path`. 폴더에는 `.gguf` 파일 하나만 둔다) | 1,117,320,736바이트(약 1.1GB) | Apache-2.0 |
| 임베딩(C-25, 서버와 같은 모델) | Hugging Face `intfloat/multilingual-e5-small`의 아래 파일들 | `models/embedding/` (`embedding_path`) | 가중치 `model.safetensors` 470,641,600바이트, 나머지 약 22MB | MIT |
| 위험도 분류기(C-34, 선택) | 받는 것이 아니라 학습해서 만든다(E-04, `dev/scripts/train_risk_classifier.py`) | `models/risk_classifier/` (`risk_classifier_path`) | — | — |

- 확인한 판(revision): Qwen GGUF `91cad51170dc346986eccefdc2dd33a9da36ead9`, e5-small `614241f622f53c4eeff9890bdc4f31cfecc418b3`(11-17 기준). 같은 판을 받으면 아래 SHA-256과 같아야 합니다.
  - `qwen2.5-1.5b-instruct-q4_k_m.gguf`: `6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e`
  - e5-small `model.safetensors`: `1a55775f53449dac10a2bcbc312469fac40b96d53198c407081a831f81c98477`
- e5-small에서 받을 파일: `config.json`, `model.safetensors`, `modules.json`, `sentence_bert_config.json`, `1_Pooling/config.json`, `sentencepiece.bpe.model`, `special_tokens_map.json`, `tokenizer.json`, `tokenizer_config.json`. `onnx/`, `openvino/`, `pytorch_model.bin`(같은 가중치의 다른 형식)은 받지 않습니다.
- 위험도 분류기 파일이 없으면 키워드 규칙만으로 위험도를 판정하고 시작은 멈추지 않습니다(설계 4.5절). 분류기는 위 임베딩 모델로 학습한 것이어야 합니다(다르면 시작할 때 '분류기 없음'으로 다룸).
- 설정의 모델 이름(`config/config.yaml`의 `models.device_llm: qwen2.5-1.5b-instruct-q4_k_m`, `models.embedding: multilingual-e5-small`)은 바꾸지 않습니다. 임베딩 모델 이름은 서버와 같아야 동기화 계획이 맞습니다.
- 서버의 Ollama 모델(주 모델·앙상블)은 서버 쪽 설치에서 다루며 이 문서의 범위가 아닙니다.

받기(인터넷이 되는 곳에서. 가상 환경의 `huggingface_hub`는 sentence-transformers와 함께 설치됨):

```sh
cd /opt/ondevice-rag
.venv/bin/python - <<'PY'
from huggingface_hub import hf_hub_download, snapshot_download
hf_hub_download("Qwen/Qwen2.5-1.5B-Instruct-GGUF", "qwen2.5-1.5b-instruct-q4_k_m.gguf",
                revision="91cad51170dc346986eccefdc2dd33a9da36ead9", local_dir="models/llm")
snapshot_download("intfloat/multilingual-e5-small", revision="614241f622f53c4eeff9890bdc4f31cfecc418b3",
                  local_dir="models/embedding",
                  allow_patterns=["config.json", "model.safetensors", "modules.json", "sentence_bert_config.json",
                                  "1_Pooling/config.json", "sentencepiece.bpe.model", "special_tokens_map.json",
                                  "tokenizer.json", "tokenizer_config.json"])
PY
sha256sum models/llm/qwen2.5-1.5b-instruct-q4_k_m.gguf models/embedding/model.safetensors
```

- ☐ 확인: 두 SHA-256이 위 값과 같습니다.
- ☐ 확인: `models/llm/`에 `.gguf` 파일이 하나만 있고(내려받기가 남긴 `.cache/` 폴더는 지워도 됨), `models/embedding/`에 위 9개 파일이 있습니다.
- 폐쇄망 설치(R-07)에서는 인터넷이 되는 곳에서 같은 명령으로 받은 `models/` 폴더를 그대로 옮깁니다.

## 2. R-18 화면·터치 세로 구성

화면만 돌리면 터치 좌표는 가로 그대로라서, 누른 곳과 반응하는 곳이 어긋납니다. 화면과 터치를 함께 돌려야 합니다.

실물 결과(11-17): 터미널 없이 데스크톱의 화면 설정 도구만으로 됐습니다(3번). 1·2번 명령은 방향을 시험해 볼 때만 씁니다.

1. ☐ 화면 출력 이름을 확인합니다.
   ```sh
   wlr-randr          # 예: HDMI-A-1 1024x600
   ```
2. ☐ 화면을 돌려 봅니다(재부팅하면 풀림).
   ```sh
   wlr-randr --output HDMI-A-1 --transform 90    # 반대 방향이면 270
   ```
   - 90과 270 중 어느 쪽인지는 거치대에 화면을 세운 방향(케이블 쪽)에 따라 정합니다.
3. ☑ 회전을 고정합니다.
   - 방법: 데스크톱의 화면 구성(Screen Configuration) 도구에서 해당 출력의 방향(Orientation)을 바꾸고 적용합니다.
   - 11-17: 기본 가로 화면에서 방향을 '오른쪽'(시계 방향 90°)으로 바꾸고 적용했습니다.
   - 확인할 것: labwc에서는 이 값이 `~/.config/kanshi/config`에 다음처럼 저장되는지 봅니다.
     ```
     output HDMI-A-1 mode 1024x600 transform 90
     ```
4. ☑ 터치를 화면에 묶습니다. 아래 둘 중 **하나만** 씁니다. 둘을 함께 쓰면 두 번 돌아갑니다.
   - 11-17: 화면을 돌린 뒤 터치 위치가 맞았습니다. 방법 B는 쓰지 않았습니다. 이때는 위치만 봤고, 앱에 들어가는 이벤트 종류는 11-21에 확인해서 방법 A에 `mouseEmulation="no"` 설정을 추가했습니다(아래).
   - 먼저 터치 장치 이름을 확인합니다.
     ```sh
     sudo apt install libinput-tools
     sudo libinput list-devices      # Capabilities에 touch가 있는 장치
     ```
   - **방법 A (먼저 시도):** 화면 구성 도구의 Touchscreen 메뉴에서 터치 장치를 HDMI-A-1에 연결합니다.
     - labwc에서는 `~/.config/labwc/rc.xml`에 다음과 같은 줄이 생기고, 터치가 그 출력의 회전을 따라갑니다.
       ```xml
       <touch deviceName="(장치 이름)" mapToOutput="HDMI-A-1" mouseEmulation="yes" />
       ```
     - **`mouseEmulation`을 `"no"`로 바꿉니다.** 화면 구성 도구는 `yes`로 만드는데, `yes`면 labwc가 터치를 마우스 클릭으로 바꿔 Chromium에 넘깁니다(`pointerType`이 `mouse`, `touchstart` 없음). 그러면 한 번에 손가락 하나만 인식해서 가상 키보드를 빠르게 치면 눌림이 버려지고(씹힘), 두 손가락 입력과 확대 막기(`--disable-pinch`)도 동작하지 않습니다. `no`로 바꾸면 진짜 터치 이벤트가 전달됩니다(11-21 확인: 반영 지연 90% 592ms → 80ms, 눌림 씹힘 없음, 두 키 동시 입력 정상).
       ```xml
       <touch deviceName="(장치 이름)" mapToOutput="HDMI-A-1" mouseEmulation="no" />
       ```
     - 파일을 고친 뒤 `kill -HUP $(pgrep -x labwc)`로 설정을 다시 읽히고, **Chromium을 다시 시작**합니다(키오스크는 `pkill chromium` 뒤 3초 안에 스크립트가 다시 엽니다). 이미 떠 있던 Chromium은 이전 설정으로 계속 동작할 수 있습니다. `labwc --reconfigure`는 `LABWC_PID` 환경 변수가 없는 셸에서는 실패합니다.
     - 확인: 개발자 도구나 시험 페이지에서 누른 이벤트의 `pointerType`이 `touch`이고 `touchstart`가 오는지 봅니다. 장치에 `Capabilities: touch`가 있어도 이 값이 `yes`면 앱에는 마우스로 들어옵니다.
   - **방법 B (A로 안 맞을 때):** udev 규칙으로 터치 좌표를 직접 돌립니다. `/etc/udev/rules.d/99-touch-rotate.rules`:
     ```
     ENV{ID_INPUT_TOUCHSCREEN}=="1", ENV{LIBINPUT_CALIBRATION_MATRIX}="0 -1 1 1 0 0"
     ```
     - 화면을 시계 방향 90°로 돌렸으면 `0 -1 1 1 0 0`, 270°로 돌렸으면 `0 1 0 -1 0 1`을 씁니다(libinput 회전 행렬).
     - 적용한 뒤 재부팅합니다.
5. ☐ (선택) 부팅 중 콘솔 글자도 세로로 보이게 하려면 `/boot/firmware/cmdline.txt` 한 줄 끝에 다음을 덧붙입니다. 데스크톱 화면에는 영향이 없습니다.
   - 11-17: 이 설정 없이 재부팅하면 처음 부팅 화면만 가로로 나오고, 바로 뒤 바탕화면은 세로로 나옵니다.
   ```
   video=HDMI-A-1:1024x600@60,rotate=90
   ```
6. ☐ 거치대가 세로로 세워지는지 확인합니다.
7. ☑ 확인: 재부팅한 뒤 화면 네 모서리와 가운데를 눌러, 누른 곳에서 반응하는지 봅니다.
   - 11-17: 재부팅한 뒤에도 바탕화면이 세로로 유지되고 터치 위치도 맞는 것을 확인했습니다.

## 3. R-14·R-19 키오스크 실행·OS 화면 키보드

### 3-1. 키오스크 실행 스크립트 (R-14)

`deploy/device/kiosk/start-kiosk.sh`가 Chromium을 키오스크(전체 화면, 주소창 없음)로 열어 단말기 화면 `http://127.0.0.1:<device.ui_port>/`를 띄웁니다.

- 화면이 응답할 때까지 최대 300초(실제 시간) 기다린 뒤 엽니다. 그래도 응답이 없으면 경고를 남기고 엽니다.
- 브라우저가 꺼지면 3초 뒤 다시 엽니다.
- 전원이 갑자기 꺼진 뒤에도 '페이지 복구' 안내가 뜨지 않게, 열기 전에 프로필의 종료 상태를 정상으로 고칩니다.
- 포트는 환경 변수 `ONDEVICE_RAG_UI_PORT`가 먼저이고, 없으면 앱과 같은 설정 로더로 `device.ui_port`(`config.local.yaml`)를 읽습니다. 설정을 읽으려면 `ONDEVICE_RAG_PYTHON`에 가상 환경의 python을 지정합니다.
- 다른 환경 변수(프로필 폴더, 기다릴 시간, 브라우저 이름 등)는 스크립트 머리 주석에 있습니다.

등록:

- ☑ 단말기 App(웹 서버)이 systemd 서비스(R-13, 1-1절)로 먼저 떠 있게 합니다(11-21, 1-1절 4·5번).
- ☑ labwc 자동 실행 파일 `~/.config/labwc/autostart`에 한 줄을 넣습니다(경로는 R-15 설치 위치에 맞춥니다). 11-21 저녁에 넣었습니다(ISS-191).
  ```sh
  ONDEVICE_RAG_PYTHON=/opt/ondevice-rag/.venv/bin/python /opt/ondevice-rag/deploy/device/kiosk/start-kiosk.sh >>/tmp/start-kiosk.log 2>&1 &
  ```
- ☑ 확인: 재부팅하면 로그인 없이 대화 화면이 전체 화면으로 뜹니다. 스크립트 로그는 위 줄대로 `/tmp/start-kiosk.log`에 덧붙습니다(브라우저 자체 출력은 남기지 않습니다). 11-21 저녁 재부팅에서 확인했습니다(서비스가 모델을 적재하는 동안 기다려 약 10초 뒤 표시, ISS-191). 서버 승인 전이라 '승인 대기 중인 단말기입니다' 안내와 비활성 입력창이 보였습니다(11-22, ISS-181).
- ☑ 확인: 사용자 autostart 파일을 만든 뒤에도 시스템 autostart(`/etc/xdg/labwc/autostart`)가 함께 도는지 봅니다. 재부팅 뒤 `pgrep kanshi`가 나오지 않으면 2절의 화면 회전이 풀린 것이므로, 시스템 파일의 줄을 사용자 파일에 복사합니다(시스템 파일은 고치지 않습니다). 11-21: 사용자 파일에 키오스크 줄만 두고 작업표시줄·`kanshi`가 각 1개인 것을 확인했습니다(ISS-191).
  - **먼저 복사하지 않습니다.** Pi 5·Pi OS bookworm·labwc 0.8.4에서는 사용자 파일을 만들어도 시스템 파일이 **함께** 돕니다(11-21 확인). 시스템 줄(`wf-panel-pi`, `pcmanfm`, `kanshi`)을 미리 복사하면 작업표시줄이 2개 뜨고 `kanshi`가 2개 떠서 화면 회전을 서로 덮어쓸 수 있습니다. 사용자 파일에는 키오스크 한 줄만 넣고, 재부팅한 뒤 `pgrep -c wf-panel-pi`와 `pgrep -c kanshi`가 각각 1인지 봅니다(2 이상이면 복사한 줄을 지웁니다).
- 같은 프로필로 스크립트가 두 번 돌지 않게 잠금(`flock`)을 겁니다. 이미 돌고 있으면 두 번째는 바로 끝납니다.

스크립트가 넣는 Chromium 옵션:

| 옵션 | 이유 | 넣는 때 |
|---|---|---|
| `--kiosk`, `--noerrdialogs`, `--disable-infobars`, `--no-first-run` | 전체 화면, 오류·안내 창 없이 | 늘 |
| `--disable-features=Translate,OverscrollHistoryNavigation` | 번역 안내 막대를 띄우지 않고, 화면을 옆으로 쓸면 뒤로 가기가 되는 것을 끕니다. 키보드 위를 쓸 때 화면이 넘어가지 않게 합니다(R-19, I-45). `--disable-features`는 여러 번 주면 마지막 것만 먹으므로 한 번에 넣습니다. 예전 스위치 `--overscroll-history-navigation=0`은 지금 Chromium에 없어 쓰지 않습니다 | 늘 |
| `--disable-pinch` | 두 손가락 확대를 끕니다(가상 키보드의 두 손가락 입력과 겹치지 않게) | 늘 |
| `--password-store=basic` | 자동 로그인 뒤 키링 잠금 해제 창을 띄우지 않습니다 | 늘 |
| `--user-data-dir=…` | 키오스크 전용 프로필(기본 `~/.local/state/ondevice-rag/kiosk-profile`) | 늘 |
| `--ozone-platform=wayland` | Wayland 화면에서 직접 그립니다 | `WAYLAND_DISPLAY`가 있을 때 |
| `--enable-wayland-ime --wayland-text-input-version=3` | Pi OS 입력기(fcitx5-hangul)로 한글을 넣을 때만 필요합니다 | `ONDEVICE_RAG_KIOSK_IME=1`일 때(E-26에서 OS 입력기를 쓰기로 정했을 때) |

- ☑ 실물에서 확인할 것: Chromium 실행 파일 이름(`chromium-browser` 또는 `chromium`, 스크립트가 차례로 찾음), `--disable-pinch`로 확대가 막히는지, 키링 창이 뜨지 않는지. 11-22: 스크립트가 `chromium-browser`(→ `/usr/bin/chromium`)를 골랐고, 키링 창은 여러 번 부팅해도 뜨지 않았습니다(ISS-181). 확대 막힘은 11-21에 확인했습니다(4절 표 아래. 시험 페이지였다는 기록은 ISS-181·ISS-192). 키오스크 대화 화면에서 직접 봤는지는 기록이 없습니다. 11-29: 서버 승인 뒤 키오스크 대화 화면에서 두 손가락 벌리기로 확대되지 않는 것을 확인했습니다(ISS-181).
- 개발 PC 시험: `dev/tests/device/test_start_kiosk_script.py`가 브라우저 없이 만들어질 명령(`ONDEVICE_RAG_KIOSK_DRY_RUN=1`)과, 가짜 브라우저로 기다리기, 브라우저가 오류로 끝난 뒤 다시 열기, 종료 상태 고치기, 포트 검사를 확인합니다. 중복 실행 잠금 시험은 Linux에서만 돕니다.

### 3-2. OS 화면 키보드(squeekboard) 끄기

우리 화면에는 가상 키보드(I-45)가 있으므로, 입력창을 눌렀을 때 OS 화면 키보드가 함께 뜨면 안 됩니다.

- ☑ Raspberry Pi 설정(Raspberry Pi Configuration) → Display 탭 → On-screen keyboard를 끕니다(Disabled). 11-21 저녁: 설정 화면이 아니라 `raspi-config`의 `S3 Always Off`로 껐습니다(ISS-191).
  - 또는 `sudo raspi-config` → Display Options에서 끕니다.
  - 메뉴 이름과 위치는 판에 따라 다를 수 있습니다.
  - `raspi-config`의 선택지는 `S1 Always On`, `S2 Autodetect`(터치 장치가 있으면 켬), `S3 Always Off`입니다. 터치스크린이 있으면 S2는 켜지므로 **S3 Always Off**를 고릅니다. 한 줄로는 `sudo raspi-config nonint do_squeekboard S3`입니다. 끈 뒤 `pgrep squeekboard`가 비어 있어야 합니다.
- ☑ 다른 OS 화면 키보드(`onboard`)도 떠 있지 않은지 봅니다(11-21 저녁: 아래 방법으로 숨긴 뒤 재부팅에서 뜨지 않음, ISS-191). `pgrep onboard`가 비어 있어야 합니다. 데스크톱 이미지나 이전 설정에 따라 `onboard`가 자동으로 뜨는 Pi가 있습니다(11-21: `~/.config/autostart/onboard.desktop`과 `/etc/xdg/autostart/onboard-autostart.desktop` 두 곳에서 시작). 끄는 법:
  ```sh
  # 사용자가 만든 항목은 지우고, 시스템 항목은 같은 이름의 파일로 숨깁니다(시스템 파일은 고치지 않습니다).
  rm -f ~/.config/autostart/onboard.desktop
  printf '[Desktop Entry]\nType=Application\nName=Onboard\nHidden=true\n' > ~/.config/autostart/onboard-autostart.desktop
  ```
  - 그래도 뜨면 `sudo mv /etc/xdg/autostart/onboard-autostart.desktop /etc/xdg/autostart/onboard-autostart.desktop.disabled`로 시스템 항목을 직접 치웁니다(`raspi-config`가 squeekboard를 끄는 방식과 같습니다).
- 화면 방식이 X11(Openbox·LXDE)인 Pi도 있습니다(`echo $XDG_SESSION_TYPE`이 `x11`, `raspi-config`의 Wayland 메뉴 `W1 X11`). 이 문서의 2·3절은 Wayland(labwc) 기준이라, X11에서는 터치 회전을 `xinput`으로 따로 하고(`xinput set-prop "<터치 장치 이름>" "Coordinate Transformation Matrix" …`) `--ozone-platform=wayland` 옵션이 붙지 않습니다. `~/.config/autostart/rotate-touch.desktop` 같은 X11용 `xinput` 스크립트는 Wayland로 바꾼 뒤에는 효과가 없으므로 지워도 됩니다.
- ☑ 확인: 키오스크 화면에서 입력창을 누르면 우리 가상 키보드만 올라옵니다. 11-29: 서버 승인 뒤 대화 화면에서 확인했습니다(ISS-181).

## 4. E-26 가상 키보드 실물 시험

R-18·R-19를 마친 Pi에서 합니다. 개발 시험은 헤드리스 브라우저의 터치 흉내라서, 실제 터치 인식(길게 누르기 기준 시간 등)과 다를 수 있습니다. 결과 칸을 채우고, 어긋난 것은 이슈로 남깁니다.

| 확인 | 기대 동작 | 결과 |
|---|---|---|
| 입력창 누르기 | 손가락을 뗀 뒤 키보드가 아래에서 올라오고, 화면을 밀어 올립니다(덮지 않음) | ☑ 올라옴(11-21, 시험 페이지). 마지막 메시지 일부(16~19)가 가려졌으나 스크롤하면 보임. 시험 페이지에는 chat.js가 없어서이고, 11-29 대화 화면에서는 키보드가 올라와도 마지막 답변이 보임(ISS-181) |
| 키보드 밖 누르기 | 누른 버튼의 동작이 끝난 뒤 키보드가 내려갑니다 | ☑ 정상(11-29, 대화 화면) |
| 다른 입력창 누르기 | 키보드가 그쪽으로 옮겨 갑니다 | 해당 없음: 대화 화면에는 입력창이 하나뿐(11-29) |
| 대화 스크롤 | 키보드가 그대로 있습니다 | ☑ 정상(11-29, 대화 화면) |
| 길게 누르기 | 브라우저 메뉴가 뜨지 않습니다 | ☑ 메뉴 안 뜸, 지우기 키 반복 정상(11-29, 대화 화면). 기준 시간(ms)은 재지 않음 |
| 두 손가락 겹쳐 누르기 | 두 키가 누른 순서대로 들어갑니다 | ☑ 두 키 동시 입력 정상(11-21, `mouseEmulation="no"` 뒤. `yes`에서는 불가) |
| 두 번 누르기 | 화면이 확대되지 않습니다 | ☑ 확대 안 됨. 입력창 빠르게 두 번 누르기 10회에 이상 입력 없음(11-29, Wayland 대화 화면, ISS-188) |
| 키보드 위 옆으로 쓸기 | 뒤로 가기가 되지 않습니다(R-19 옵션) | ☑ 정상(11-29, 대화 화면) |
| 키 크기 | 모든 키 48px 이상, 손가락으로 오타 없이 누를 수 있습니다 | ☑ 누르기 편함, OS 기본 키보드보다 낫다(11-21). 키 크기(px)는 재지 않음 |
| 한글 조합 | 받침 옮기기(닭 + ㅏ → 달가), 겹받침, 지우기가 맞게 됩니다(I-46) | ☑ 정상(11-21, X11·Wayland 모두) |
| OS 키보드 | squeekboard가 함께 뜨지 않습니다(R-19) | ☑ squeekboard·onboard 모두 안 뜸(11-21 재부팅 뒤, 3-2절 `S3`과 onboard 숨김) |
| 대화 화면 전송 | 조합 중인 글자까지 '확인' 키와 보내기 버튼 모두로 전송되고 키보드가 닫힙니다 | ☑ '온도'를 친 채 '확인'·보내기 모두 '온도'로 전송(11-29, ISS-181) |

- OS 입력기(wvkbd + fcitx5-hangul) 비교는 하지 않습니다(ISS-106, 12-01 결정: 물리 키보드를 쓰지 않음). `fcitx5`가 떠 있어도 대화 화면의 터치 입력에 끼어들지 않았습니다(12-01, ISS-191).
- 두 손가락 벌리기: 확대되지 않습니다(`--disable-pinch`, 11-21 확인, 확대 배율 1.00 유지). 단, 2절 4번의 `mouseEmulation="no"`일 때만 의미가 있습니다(`yes`에서는 두 번째 손가락이 앱에 전달되지 않아 시험이 되지 않습니다).
- 가상 키보드 PR(#15)은 11-21에 Pi 자동 시험을 거쳐 머지됐고, 이 표는 그 뒤 실물 터치로 확인한 결과입니다. 아직 칸이 빈 항목은 확인 전입니다. 입력창을 빠르게 두 번 눌러도 이상 입력이 들어가지 않는지(ISS-188)는 11-21 X11에서 확인했고 Wayland에서는 다시 보지 않았습니다. 11-29에 서버 승인 뒤 Wayland 키오스크 대화 화면에서 빈 칸을 모두 확인했습니다(ISS-181).

## 5. 관련 이슈

| 이슈 | 내용 |
|---|---|
| ISS-100 | 폐쇄망 설치용 llama-cpp-python aarch64 wheel |
| ISS-102 | 세로 화면의 화면·터치 회전 |
| ISS-105 | 가상 키보드의 남은 제한, 쓸어서 뒤로 가기 끄기(Chromium 기능 OverscrollHistoryNavigation) |
| ISS-106 | OS 입력기(fcitx5-hangul)와 가상 키보드 비교. 12-01 결정: 부스·시연 모두 Pi와 터치스크린만 쓰고 USB 키보드는 쓰지 않아 닫음 |
| ISS-131 | Pi 5 시계(RTC·NTP)와 오래된 DB 경고 |
