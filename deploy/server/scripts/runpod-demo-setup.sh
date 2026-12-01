#!/usr/bin/env bash
# RunPod 시연 서버 설치·실행 스크립트 (볼륨 디스크 없이 컨테이너 디스크에만 설치).
# Pod를 Stop/Migrate하면 모두 지워지므로, 새 Pod에서 이 스크립트를 다시 실행하면 처음부터 복구된다.
# 여러 번 실행해도 된다(이미 있는 것은 건너뛰고, 서버는 재시작한다).
#
# 사용 (Pod의 JupyterLab 터미널):
#   git clone <저장소 URL> /workspace/app        # 코드는 먼저 직접 받아 둔다(비공개면 토큰 포함 URL)
#   bash /workspace/app/deploy/server/scripts/runpod-demo-setup.sh   # 공인 IP·외부 포트는 RunPod 환경변수에서 자동으로 읽음
#   PUB_IP=1.2.3.4 EXT_PORT=12345 bash /workspace/app/deploy/server/scripts/runpod-demo-setup.sh   # 자동 인식이 안 될 때 직접 지정
#   ENSEMBLE=0 bash /workspace/app/deploy/server/scripts/runpod-demo-setup.sh   # 앙상블 끄기(주 생성 모델만 받음)
# 이 스크립트는 코드를 내려받거나 갱신하지 않는다. 스크립트가 있는 저장소 폴더를 기준으로 동작한다.
#
# 끝나면 노트북 단말기에 필요한 값(고정 인증서, server_url)을 출력한다.
set -euo pipefail

BASE="${BASE:-/workspace}"
APP="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"   # 이 스크립트(deploy/server/scripts/) 기준 저장소 루트
INTERNAL_PORT=8443
OLLAMA_MODEL="${OLLAMA_MODEL:-qwen2.5:7b}"
# 앙상블 모델(config.yaml ensemble.models와 같게 유지). 주 생성 모델 OLLAMA_MODEL도 포함한다.
ENSEMBLE_MODELS="${ENSEMBLE_MODELS:-qwen2.5:7b exaone3.5:7.8b gemma2:9b}"
# ENSEMBLE=0이면 앙상블을 끄고(answer_check.server: NONE) 주 생성 모델만 받는다.
ENSEMBLE="${ENSEMBLE:-1}"
if [ "$ENSEMBLE" = "1" ]; then
  PULL_MODELS="$(printf '%s\n' $OLLAMA_MODEL $ENSEMBLE_MODELS | awk '!seen[$0]++' | tr '\n' ' ')"
  ANSWER_CHECK_SERVER=ENSEMBLE
else
  PULL_MODELS="$OLLAMA_MODEL"
  ANSWER_CHECK_SERVER=NONE
fi

# RunPod가 TCP 노출 포트에 대해 넣어 주는 환경변수(미확인: 이름이 다르면 직접 지정).
PUB_IP="${PUB_IP:-${RUNPOD_PUBLIC_IP:-}}"
EXT_PORT="${EXT_PORT:-${RUNPOD_TCP_PORT_8443:-}}"

step() { printf '\n==== %s ====\n' "$*"; }

if [ -z "$PUB_IP" ] || [ -z "$EXT_PORT" ]; then
  echo "공인 IP/외부 포트를 자동으로 찾지 못했습니다. Connect 화면의 Direct TCP Ports에서 8443 줄을 보고" >&2
  echo "  PUB_IP=<IP> EXT_PORT=<외부포트> bash $0   로 다시 실행하세요." >&2
  echo "(환경변수 확인: env | grep -i RUNPOD)" >&2
  exit 1
fi
echo "공인 IP=$PUB_IP  외부 포트=$EXT_PORT  내부 포트=$INTERNAL_PORT"

step "1. 시스템 패키지"
need_apt=""
command -v openssl >/dev/null || need_apt="$need_apt openssl"
command -v zstd >/dev/null || need_apt="$need_apt zstd"
command -v curl >/dev/null || need_apt="$need_apt curl"
command -v git >/dev/null || need_apt="$need_apt git"
if [ -n "$need_apt" ]; then
  apt-get update -y && apt-get install -y $need_apt
fi

step "2. 코드 위치 ($APP)"
# 코드는 이미 받아 둔 것을 쓴다. 실행 중에 pull/checkout으로 이 스크립트 파일이 바뀌지 않게 갱신하지 않는다.
mkdir -p "$BASE"
cd "$APP"
git log -1 --oneline

step "3. Python 환경 (템플릿의 CUDA torch 재사용)"
python3 --version
if [ ! -d .venv ]; then
  python3 -m venv --system-site-packages .venv || { apt-get install -y python3-venv && python3 -m venv --system-site-packages .venv; }
fi
# shellcheck disable=SC1091
source .venv/bin/activate
pip install -q -r deploy/server/requirements.txt huggingface_hub

step "4. 모델 (임베딩, 토크나이저, 위험도 분류기)"
mkdir -p models/embedding models/tokenizer models/risk_classifier
if [ ! -f models/embedding/config.json ]; then
  python - <<'EOF'
from huggingface_hub import snapshot_download
snapshot_download("intfloat/multilingual-e5-small", local_dir="models/embedding")
EOF
fi
if [ ! -f models/tokenizer/tokenizer.json ] && [ ! -f models/tokenizer/vocab.json ]; then
  python - <<'EOF'
from huggingface_hub import snapshot_download
snapshot_download("Qwen/Qwen2.5-1.5B-Instruct", local_dir="models/tokenizer",
                  allow_patterns=["tokenizer*", "vocab.json", "merges.txt", "special_tokens_map.json", "config.json"])
EOF
fi
# 위험도 분류기(C-34, ISS-179): models/는 저장소에 없으므로 저장소의 학습 질문셋으로 여기서 학습한다.
# 검증 결과는 저장소 파일(dev/eval/runs/)을 덮어쓰지 않게 $BASE에 쓴다.
if ! ls models/risk_classifier/*.joblib >/dev/null 2>&1; then
  PYTHONPATH="$APP" python dev/scripts/train_risk_classifier.py \
    --embedding-path models/embedding/ \
    --eval-data dev/eval/classifier_train/eval_questions.jsonl \
    --report "$BASE/risk_classifier_validation.json"
fi
ls models/embedding models/tokenizer models/risk_classifier | head -30

step "5. Ollama (받을 모델: $PULL_MODELS)"
if [ "$ENSEMBLE" = "1" ] && command -v nvidia-smi >/dev/null; then
  gpu_mib="$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits | head -n1 | tr -d ' ' || true)"
  if [ -n "$gpu_mib" ] && [ "$gpu_mib" -lt 24000 ]; then
    echo "경고: GPU 메모리 ${gpu_mib}MiB. 앙상블 모델 3개를 함께 올리려면 약 15GB가 필요해 24GB 이상 GPU를 권장합니다." >&2
  fi
fi
if ! command -v ollama >/dev/null; then
  curl -fsSL https://ollama.com/install.sh | sh
fi
export OLLAMA_MODELS="$BASE/ollama-models" OLLAMA_NUM_PARALLEL=1 OLLAMA_KEEP_ALIVE=-1   # KEEP_ALIVE는 여기서 ollama serve를 띄울 때만 적용(서버도 요청마다 keep_alive=-1을 보냄)
mkdir -p "$OLLAMA_MODELS"
if ! curl -fs http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
  nohup ollama serve > "$BASE/ollama.log" 2>&1 &
  for _ in $(seq 1 30); do
    curl -fs http://127.0.0.1:11434/api/tags >/dev/null 2>&1 && break
    sleep 1
  done
fi
curl -fs http://127.0.0.1:11434/api/tags >/dev/null || { echo "Ollama가 뜨지 않았습니다. $BASE/ollama.log 확인" >&2; exit 1; }
for m in $PULL_MODELS; do
  ollama pull "$m"
done
ollama list

step "6. 인증서 (공인 IP $PUB_IP)"
if [ -f certs/server/server.crt ] && [ "$(cat certs/.ip 2>/dev/null || true)" = "$PUB_IP" ]; then
  echo "같은 IP의 인증서가 이미 있어 재사용합니다."
else
  rm -rf certs/server certs/pinned
  SERVER_ADDRESS="$PUB_IP" bash deploy/server/scripts/generate-self-signed-cert.sh
  echo "$PUB_IP" > certs/.ip
fi
openssl x509 -in certs/server/server.crt -noout -ext subjectAltName

step "7. 설정 (config/config.local.yaml)"
cat > config/config.local.yaml <<EOF
paths:
  data_root: var/
models:
  embedding_path: models/embedding/
  tokenizer_path: models/tokenizer/
  risk_classifier_path: models/risk_classifier/
tls:
  server_cert_path: certs/server/server.crt
  server_key_path: certs/server/server.key
server:
  ollama_url: http://127.0.0.1:11434
  ollama_timeout_s: 60
  num_ctx: 4096
  https_port: $INTERNAL_PORT
answer_check:
  server: $ANSWER_CHECK_SERVER
ensemble:
  models: [$(echo $ENSEMBLE_MODELS | sed 's/ /, /g')]
  primary: $OLLAMA_MODEL
EOF
cat config/config.local.yaml

step "8. 서버 실행"
pkill -f "ondevice_rag.server.run" 2>/dev/null || true
sleep 1
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 PYTHONPATH="$APP"
nohup python -m ondevice_rag.server.run > "$BASE/server.log" 2>&1 &
echo "서버 로그: tail -f $BASE/server.log"
ok=""
for _ in $(seq 1 120); do
  if curl -ks "https://127.0.0.1:$INTERNAL_PORT/admin/login" -o /dev/null; then ok=1; break; fi
  sleep 2
done
if [ -z "$ok" ]; then
  echo "서버가 4분 안에 열리지 않았습니다. 마지막 로그:" >&2
  tail -n 40 "$BASE/server.log" >&2
  exit 1
fi
echo "서버 정상 응답 (Pod 내부 https://127.0.0.1:$INTERNAL_PORT)"

step "9. 모델 예열 ($PULL_MODELS)"
# 서버 재시작 뒤 첫 질문이 느린 것(약 22초, 보조 모델 20초 시간 초과)을 줄이려고 질문과 비슷한 길이의
# 프롬프트를 모든 모델에 동시에 보낸다. 앙상블이 보조 모델을 동시에 부르는 것과 같은 조건이다.
# 실제 질의 경로(검색·판정)는 거치지 않으므로, 시연 직전에 단말기에서 질문 한 번을 더 해 두는 것이 안전하다.
python - $PULL_MODELS <<'EOF' || echo "예열 중 오류가 있었습니다. 시연 전에 단말기에서 질문을 한 번 해 두세요." >&2
import json, sys, threading, time, urllib.request
prompt = "다음 점검 절차를 읽고 요약하세요. " + "펌프 정지 후 차단기를 내리고 잔압을 확인한 뒤 배관 밸브를 잠근다. " * 120
def warm(model, out):
    body = json.dumps({"model": model, "stream": False, "keep_alive": -1,
                       "messages": [{"role": "user", "content": prompt}],
                       "options": {"num_ctx": 4096, "num_predict": 32, "temperature": 0}}).encode()
    req = urllib.request.Request("http://127.0.0.1:11434/api/chat", data=body,
                                 headers={"Content-Type": "application/json"})
    t = time.perf_counter()
    try:
        urllib.request.urlopen(req, timeout=180).read()
        out[model] = f"{time.perf_counter() - t:.1f}초"
    except Exception as exc:
        out[model] = f"실패: {exc}"
for round_no in (1, 2):
    out = {}
    threads = [threading.Thread(target=warm, args=(m, out)) for m in sys.argv[1:]]
    for th in threads: th.start()
    for th in threads: th.join()
    print(f"예열 {round_no}회차:", ", ".join(f"{m} {out[m]}" for m in sys.argv[1:]))
sys.exit(1 if any(v.startswith("실패") for v in out.values()) else 0)
EOF
ollama ps

step "완료: 노트북 단말기에 설정할 값"
echo "관리 화면:  https://$PUB_IP:$EXT_PORT/admin   (인증서 경고는 '고급 → 계속')"
echo "단말기 config.local.yaml:"
echo "  device:  {server_url: \"https://$PUB_IP:$EXT_PORT\", ui_port: 8080}"
echo "  tls:     {pinned_cert_path: certs/pinned/server.crt}"
echo
echo "노트북의 certs/pinned/server.crt에 저장할 공개 인증서 (BEGIN~END 전체 복사):"
cat certs/pinned/server.crt
echo
echo "노트북에서 외부 접속 확인:  curl.exe -k https://$PUB_IP:$EXT_PORT/admin/login -I"
echo "이 Pod를 Stop/Migrate하면 모든 설치가 지워집니다. 시연이 끝날 때까지 유지하세요."
