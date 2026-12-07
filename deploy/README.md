# 배포 안내 (서버·Raspberry Pi 설치 위치와 인증서)

| 항목 | 내용 |
|---|---|
| 체크리스트 | R-15 설치 경로 문서화 |
| 관련 | A-02~A-05(서버 주소·인증서·HTTPS·고정), R-07(폐쇄망 설치), R-13(단말기 서비스), R-14(키오스크), ISS-144 |
| 상태 | 경로는 **현재 기준**입니다. Q-13(var 이름)·Q-14(설치 위치)·Q-15(포트)를 팀이 확정하기 전이라, 바뀌면 이 문서와 서비스 파일을 함께 고칩니다. 설치 파일(0절)은 2026-12-07에 추가했습니다 |

상세 절차는 아래 문서에 있고, 이 문서는 **어디에 무엇을 두는지**와 **인증서를 어떻게 이어 주는지**만 모았습니다.

## 0. 설치 방법 고르기

| 방법 | 언제 | 안내 |
|---|---|---|
| **설치 파일** (권장) | 압축을 푼 폴더에 그대로 설치합니다. 제출물을 받은 PC, 시연 PC, 같은 PC의 가상머신 단말기 | 서버: [deploy/server/INSTALL.md](server/INSTALL.md) (Windows·Linux 중 선택), 단말기: [deploy/device/INSTALL.md](device/INSTALL.md) |
| 상시 서비스 | Linux 서버와 Raspberry Pi를 `/opt/ondevice-rag`에 두고 systemd로 돌립니다 | 이 문서 2~6절, [deploy/server/README.md](server/README.md), [pi-setup.md](device/pi-setup.md) |

설치 파일을 쓸 때:

- 제출물(저장소 압축 파일)에는 Python 패키지·모델·Ollama·서버 LLM이 없습니다. 받는 쪽에서 미리 설치하며, 필요한 용량은 각 안내서 2절에 있습니다(서버 받는 크기 약 19.5~20.4GB, 단말기 약 2.0~2.1GB). 미리 설치한 뒤에는 인터넷 없이 설치가 끝납니다.
- **서버와 단말기를 같은 폴더에 두지 않습니다.** 같은 PC에서도 압축을 따로 풀어 설치합니다.
- 설정 파일(`config/config.local.yaml`), 서버 인증서(`certs/server/`), 단말기의 고정 인증서(`certs/pinned/server.crt`)는 설치 파일이 만듭니다. 4절의 손 절차 대신 서버는 접속 정보(주소·포트·확인 코드)를 보여 주고, 단말기는 그 확인 코드로 서버 인증서를 확인해 고정합니다.
- 받을 파일의 주소·SHA-256·크기는 [deploy/install-manifest.json](install-manifest.json), 패키지 판은 잠금 파일(`deploy/server/locks/`, `deploy/device/locks/`)에 고정되어 있습니다.
- 설치 파일은 명령 없이 더블클릭으로도 실행합니다(각 안내서 0절). Linux에서 더블클릭하려면 `.sh`의 실행 권한이 압축에 남아 있어야 하므로, 제출 압축은 `git archive --format=zip -o <파일>.zip HEAD`처럼 권한이 남는 방법으로 만듭니다(`/docs`도 이때 빠집니다, `.gitattributes`). Windows 탐색기의 '압축(ZIP) 폴더'는 실행 권한을 남기지 않습니다.

## 1. 문서·파일 지도

| 무엇 | 저장소 파일 | 설치 위치 |
|---|---|---|
| 서버 설치 파일 안내(Windows·Linux) | [deploy/server/INSTALL.md](server/INSTALL.md) | 압축을 푼 폴더 |
| 단말기 설치 파일 안내 | [deploy/device/INSTALL.md](device/INSTALL.md) | 압축을 푼 폴더 |
| 설치 파일 | 서버 [Windows](server/windows/install.cmd)·[Linux](server/linux/install.sh), [단말기](device/install.sh) (본체 `ondevice_rag/install/`) | — |
| 받을 목록 | [install-manifest.json](install-manifest.json), 잠금 파일 `server/locks/`·`device/locks/` | — |
| 서버 서비스 등록, HTTPS, Ollama 서비스, 문서 이름 규칙 | [deploy/server/README.md](server/README.md) (영어) | — |
| Pi 구성, 서비스, 키오스크, 화면 | [deploy/device/pi-setup.md](device/pi-setup.md) | — |
| 서버 서비스 | [ondevice-rag-server.service](server/systemd/ondevice-rag-server.service) | `/etc/systemd/system/ondevice-rag-server.service` (root 0644) |
| 단말기 서비스 | [ondevice-rag-device.service](device/systemd/ondevice-rag-device.service) | `/etc/systemd/system/ondevice-rag-device.service` |
| Ollama 덮어쓰기 | [override.conf](server/ollama/override.conf) | `/etc/systemd/system/ollama.service.d/override.conf` |
| 키오스크 | [start-kiosk.sh](device/kiosk/start-kiosk.sh) | `~/.config/labwc/autostart`의 한 줄(데스크톱 자동 로그인 계정) |
| 서버 인증서 발급 | [generate-self-signed-cert.sh](server/scripts/generate-self-signed-cert.sh) | 서버에서 실행 |
| 의존성 | [서버](server/requirements.txt), [단말기](device/requirements.txt) | `.venv` |

## 2. 설치 위치 (R-15)

경로는 서버와 Pi 모두 `/opt/ondevice-rag` 기준입니다. 서버와 Pi는 **소유자와 권한이 다릅니다**.

| 항목 | 경로 | 서버 | Raspberry Pi | 커밋 |
|---|---|---|---|---|
| 서비스 계정 | `ondevice-rag`(로그인 불가) | `--gid ondevice-rag --home-dir /opt/ondevice-rag` | `--user-group --no-create-home --home-dir /nonexistent` | — |
| 프로그램 | `/opt/ondevice-rag` | `ondevice-rag` 소유(실행 중에는 `ProtectSystem=strict`라 읽기 전용) | root:root, 읽기만 | 저장소 |
| 가상 환경 | `/opt/ondevice-rag/.venv` | `ondevice-rag`(`sudo -u`로 생성) | root | 안 함 |
| 규칙 원본 | `rules/v*.json` | 시작할 때 가장 높은 판을 읽어 `var/rules/`에 게시(설치 묶음에 꼭 포함) | 쓰지 않음(서버에서 받아 `var/rules/`에 둠) | 커밋 |
| 기본 설정 | `config/config.yaml` | 읽기 | 읽기 | 커밋 |
| 환경 설정 | `config/config.local.yaml` (`config.local.example.yaml`을 복사) | `ondevice-rag:ondevice-rag` **0600** | root:root **0644**(서비스와 키오스크가 읽음. 비밀값은 없음) | 안 함 |
| 모델 | `models/` | `embedding/`(필수), `tokenizer/`(필수), `risk_classifier/`(선택), `ollama/`(`ollama.service` 계정이 씀) | `llm/`(.gguf, 필수), `embedding/`(필수), `risk_classifier/`(선택, .joblib 또는 .pkl 하나) | 안 함 |
| 인증서 | `certs/` | `certs/server/` 0700(`server.key` 0600, `server.crt` 0644), `certs/pinned/` 0700(`server.crt` 0644). 스크립트를 실행한 `ondevice-rag` 소유 | `certs/pinned/` root 0755(`server.crt` root 0644). **개인 키는 두지 않음** | 안 함 |
| 데이터 | `/opt/ondevice-rag/var` (`paths.data_root`, 기본 `var/`) | `ondevice-rag` 0700(시작할 때 하위 폴더도 0700) | `ondevice-rag` 0700(`install -m 700`), `UMask=0077` | 안 함 |
| 캐시 | `/var/cache/ondevice-rag` | systemd `CacheDirectory` | 같음 | — |
| 키오스크(Pi만) | 프로필 `~/.local/state/ondevice-rag/kiosk-profile`, 로그 `/tmp/start-kiosk.log` | — | 데스크톱 계정 | — |

`var/` 아래:

- 서버: `db/server.sqlite3`, `chroma/`, `originals/1/`·`originals/2/`·`originals/3/`, `rules/`, `logs/`(질의 처리 로그 `query-*.jsonl`), `logs/app/`(지금은 비어 있음. 서버 로그는 journald로만 나갑니다), `uploads_tmp/`
- Pi: `db/device.sqlite3`(+`-wal`·`-shm`), `chroma/`, `rules/`, `logs/query-YYYYMMDD.jsonl`, `logs/app/device.log`(5MB 파일 5개를 돌려 씀). 단말기는 chmod를 하지 않으므로 권한은 `install -m 700`과 `UMask=0077`이 맞춥니다

규칙:

- 설정의 상대 경로(`paths.data_root`, `models.*_path`, `tls.*_path`)는 **프로그램 폴더**가 기준이고 작업 폴더가 아닙니다.
- 단말기만 `--config-dir` 옵션이 있고, 이 옵션으로 설정 폴더를 옮겨도 데이터 폴더는 따라가지 않습니다. 서버는 `config/`가 고정입니다.
- `/home`·`/usr`·`/etc`·`/boot` 아래에는 설치하지 않습니다(서비스 파일의 `ProtectHome`·`ProtectSystem` 때문에 시작하지 못하거나 `var/`에 쓰지 못합니다).

경로를 바꿀 때 함께 고칠 곳:

- 서버 서비스 파일: `WorkingDirectory`, `PYTHONPATH`, `ExecStart`, `Documentation`, `ReadWritePaths`(`paths.data_root`를 바꿀 때)
- 단말기 서비스 파일: `WorkingDirectory`, `ExecStart`, `Documentation`
- 키오스크 autostart 줄의 두 경로(`ONDEVICE_RAG_PYTHON`, `start-kiosk.sh`)
- Ollama 덮어쓰기 파일의 `OLLAMA_MODELS`(`/opt/ondevice-rag/models/ollama`)
- 설정의 `paths`, `models`, `tls`

## 3. 설정 키 (어디서 읽나)

`config/config.yaml`(커밋, 기본값)과 `config/config.local.yaml`(환경별 값)을 섹션 안쪽까지 합쳐 읽습니다. 같은 키가 둘 다 있으면 local이 이깁니다. 예시는 [config.local.example.yaml](../config/config.local.example.yaml)입니다.

| 키 | 서버 | 단말기 | 값 |
|---|---|---|---|
| `paths.data_root` | ○ | ○ | `var/` |
| `models.embedding_path` | 필수 | 필수 | `models/embedding/` |
| `models.tokenizer_path` | 필수 | — | `models/tokenizer/` |
| `models.device_llm_path` | — | 필수 | `models/llm/` |
| `models.risk_classifier_path` | 선택 | 선택 | `models/risk_classifier/` |
| `tls.server_cert_path`, `tls.server_key_path` | 필수 | — | `certs/server/server.crt`, `certs/server/server.key` |
| `tls.pinned_cert_path` | — | 서버가 https면 필수 | `certs/pinned/server.crt` |
| `server.https_port` | 필수, 1024~65535 (Q-15) | — | |
| `server.ollama_url`, `server.ollama_timeout_s` | ○ | — | `http://127.0.0.1:11434`, `60` |
| `device.server_url` | — | 필수 | `https://<인증서 SAN과 같은 주소>:<https_port>` |
| `device.ui_port` | — | 필수, 1024 이상 (Q-15) | 키오스크도 읽음 |

- `server.host`(기본 `0.0.0.0`)와 `server.log_level`(기본 `info`)은 코드에 기본값만 있는 선택 키입니다.
- `device.server_url`이 http이면 `--allow-insecure-http` 없이는 시작하지 못합니다. IPv6 주소는 `https://[주소]:포트`로 씁니다.
- `device.ui_port`는 코드가 1~65535를 받지만, 서비스 계정이 1024보다 작은 포트를 열 수 없어 1024 이상으로 정합니다.

## 4. 서버 인증서와 단말기 고정 (A-03, A-05, ISS-144)

설치 파일(0절)을 쓰면 이 절의 일을 설치 파일이 합니다. 서버 설치 파일은 이 PC의 주소를 모두 SAN에 넣은 인증서를 만들고, 단말기 설치 파일은 서버 화면의 확인 코드(인증서 SHA-256 지문 앞 16자리)를 입력받아 맞을 때만 인증서를 고정합니다. 아래는 상시 서비스로 손으로 설치할 때의 절차입니다.

조건:

- 인증서 SAN에 단말기가 접속하는 주소가 **그대로** 있어야 합니다(IP면 `IP:`, 이름이면 `DNS:`). CN은 보지 않습니다.
- 단말기는 이 인증서 **파일 하나만** 신뢰합니다(`tls.pinned_cert_path`: 파일, 또는 .pem·.crt가 정확히 하나 든 폴더. PEM 형식). 서버 인증서를 다시 발급하면 단말기에도 다시 복사해야 합니다.
- 유효 기간은 3650일입니다. 교체·만료 관리는 범위 밖입니다(A-03).

절차:

1. 서버 주소(A-02)와 포트(Q-15)를 정합니다.
2. 서버에서 인증서를 만듭니다.
   ```bash
   sudo -u ondevice-rag env SERVER_ADDRESS=<IP 또는 이름> bash /opt/ondevice-rag/deploy/server/scripts/generate-self-signed-cert.sh
   ```
3. 만든 인증서의 SAN을 확인합니다. IP로 만들었다면 `IP Address:<IP>`가 나와야 합니다. `DNS:<IP>`면 잘못 만든 것입니다.
   ```bash
   openssl x509 -in /opt/ondevice-rag/certs/server/server.crt -noout -subject -enddate -ext subjectAltName,basicConstraints
   ```
4. 서버 `config.local.yaml`에 `tls.server_cert_path`·`tls.server_key_path`·`server.https_port`를 적고 서비스를 다시 시작합니다.
   ```bash
   sudo systemctl restart ondevice-rag-server
   ```
5. **공개 인증서만** Pi로 옮깁니다. 폴더째 복사하지 말고(서버의 `certs/pinned/`는 0700이라 Pi의 서비스 계정이 읽지 못합니다) 개인 키(`server.key`)는 옮기지 않습니다.
   ```bash
   sudo install -D -o root -g root -m 0644 server.crt /opt/ondevice-rag/certs/pinned/server.crt
   ```
6. Pi `config.local.yaml`에 `tls.pinned_cert_path: certs/pinned/server.crt`와 `device.server_url: https://<IP>:<포트>`를 적고 서비스를 다시 시작합니다.
   ```bash
   sudo systemctl restart ondevice-rag-device
   ```
7. Pi에서 확인합니다. `Verify return code: 0 (ok)`가 나와야 합니다. 그다음 화면의 연결 상태와 `journalctl -u ondevice-rag-device`를 봅니다. 이 확인이 Pi 실물의 Python·OpenSSL에서 고정 검증이 되는지 보는 A-05의 남은 일입니다.
   ```bash
   openssl s_client -connect <IP>:<포트> -CAfile /opt/ondevice-rag/certs/pinned/server.crt -verify_ip <IP> </dev/null | grep "Verify return code"
   ```

주의:

- Pi의 시계가 인증서 발급 시각보다 이르면 "아직 유효하지 않음"으로 검증이 실패합니다. RTC 배터리나 내부망 NTP를 정합니다(ISS-131).
- `basicConstraints`는 스크립트에 따로 넣지 않습니다. 기본 openssl 설정이 `CA:TRUE`(critical)를 넣고, 넣지 않아도 **인증서 한 장을 고정하는 검증**은 Python 3.13의 엄격 검사를 통과합니다(ISS-144 실험, `dev/tests/device/test_tls_pinning.py`). 엄격 검사는 체인 안의 CA 인증서에 걸리는 것이라 이 구조와 상관이 없습니다.
- 스크립트는 입력한 주소가 IPv4나 IPv6 형태면 `IP:`, 아니면 `DNS:` SAN을 만듭니다. 위 3번 확인을 건너뛰지 않습니다.

## 5. 실행 명령 (ISS-144)

- **단말기 서비스**: `sudo systemctl enable --now ondevice-rag-device`. 설정을 고친 뒤에는 `sudo systemctl restart ondevice-rag-device`. 서비스 파일은 직접 고치지 않습니다.
- **단말기를 손으로 실행**: 서비스를 멈추고 같은 계정·같은 폴더에서 돌립니다. root나 데스크톱 계정으로 돌리면 `var/` 안에 그 계정 소유의 파일이 생겨 서비스가 시작하지 못합니다.
  ```bash
  sudo systemctl stop ondevice-rag-device
  cd /opt/ondevice-rag && sudo -u ondevice-rag env HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 ANONYMIZED_TELEMETRY=False \
      XDG_CACHE_HOME=/var/cache/ondevice-rag .venv/bin/python -m ondevice_rag.device.main
  ```
- **개발용 옵션** `--allow-insecure-http`·`--allow-missing-core`: 서비스 파일과 설치 묶음에는 넣지 않습니다. 시연에 필요하면 `sudo systemctl edit ondevice-rag-device` 덮어쓰기로만 붙이고, 끝나면 `sudo systemctl revert ondevice-rag-device`와 `restart`를 합니다(자세한 순서는 [pi-setup.md](device/pi-setup.md) 1-1절).
- **서버 서비스**: `sudo systemctl enable --now ondevice-rag-server`
- **서버를 손으로 실행**: 서비스를 멈추고 같은 계정·같은 폴더에서 돌립니다.
  ```bash
  sudo systemctl stop ondevice-rag-server
  cd /opt/ondevice-rag && sudo -u ondevice-rag env PYTHONPATH=/opt/ondevice-rag HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
      ANONYMIZED_TELEMETRY=False XDG_CACHE_HOME=/var/cache/ondevice-rag .venv/bin/python -m ondevice_rag.server.run
  ```

## 6. 점검

| 확인 | 명령 |
|---|---|
| 서비스 상태 | `systemctl status ondevice-rag-server` / `systemctl status ondevice-rag-device` |
| 로그 | `journalctl -u ondevice-rag-server -f` / `journalctl -u ondevice-rag-device -f` |
| 단말기 화면 | `curl -fsS http://127.0.0.1:<device.ui_port>/` |
| 단말기 앱 로그 | `sudo tail /opt/ondevice-rag/var/logs/app/device.log` |
| TLS | 4절 7번 |
| 키오스크 로그 | `/tmp/start-kiosk.log` |
