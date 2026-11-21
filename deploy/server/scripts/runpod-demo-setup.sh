#!/usr/bin/env bash
# RunPod 시연 서버 설치·실행 스크립트 (볼륨 디스크 없이 컨테이너 디스크에만 설치).
# Pod를 Stop/Migrate하면 모두 지워지므로, 새 Pod에서 이 스크립트를 다시 실행하면 처음부터 복구된다.
# 여러 번 실행해도 된다(이미 있는 것은 건너뛰고, 서버는 재시작한다).
#
# 사용 (Pod의 JupyterLab 터미널):
#   bash runpod-demo-setup.sh                      # 공인 IP·외부 포트는 RunPod 환경변수에서 자동으로 읽음
#   PUB_IP=1.2.3.4 EXT_PORT=12345 bash runpod-demo-setup.sh   # 자동 인식이 안 될 때 직접 지정
#   BRANCH=main REPO_URL=https://github.com/ruugskc/Ten-Ten_On-Device_RAG.git bash runpod-demo-setup.sh
#
# 끝나면 노트북 단말기에 필요한 값(고정 인증서, server_url)을 출력한다.
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/ruugskc/Ten-Ten_On-Device_RAG.git}"
BRANCH="${BRANCH:-main}"
BASE="${BASE:-/workspace}"
APP="$BASE/app"
INTERNAL_PORT=8443
OLLAMA_MODEL="${OLLAMA_MODEL:-qwen2.5:7b}"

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

step "2. 코드 ($BRANCH)"
mkdir -p "$BASE"
if [ -d "$APP/.git" ]; then
  git -C "$APP" fetch origin "$BRANCH" && git -C "$APP" checkout "$BRANCH" && git -C "$APP" pull --ff-only origin "$BRANCH"
else
  git clone --branch "$BRANCH" "$REPO_URL" "$APP"
fi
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

step "4. 모델 (임베딩, 토크나이저)"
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
ls models/embedding models/tokenizer | head -30

step "5. Ollama ($OLLAMA_MODEL)"
if ! command -v ollama >/dev/null; then
  curl -fsSL https://ollama.com/install.sh | sh
fi
export OLLAMA_MODELS="$BASE/ollama-models" OLLAMA_NUM_PARALLEL=1
mkdir -p "$OLLAMA_MODELS"
if ! curl -fs http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
  nohup ollama serve > "$BASE/ollama.log" 2>&1 &
  for _ in $(seq 1 30); do
    curl -fs http://127.0.0.1:11434/api/tags >/dev/null 2>&1 && break
    sleep 1
  done
fi
curl -fs http://127.0.0.1:11434/api/tags >/dev/null || { echo "Ollama가 뜨지 않았습니다. $BASE/ollama.log 확인" >&2; exit 1; }
ollama pull "$OLLAMA_MODEL"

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
EOF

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

step "완료: 노트북 단말기에 설정할 값"
echo "관리 화면:  https://$PUB_IP:$EXT_PORT/admin/setup   (인증서 경고는 '고급 → 계속')"
echo "단말기 config.local.yaml:"
echo "  device:  {server_url: \"https://$PUB_IP:$EXT_PORT\", ui_port: 8080}"
echo "  tls:     {pinned_cert_path: certs/pinned/server.crt}"
echo
echo "노트북의 certs/pinned/server.crt에 저장할 공개 인증서 (BEGIN~END 전체 복사):"
cat certs/pinned/server.crt
echo
echo "노트북에서 외부 접속 확인:  curl.exe -k https://$PUB_IP:$EXT_PORT/admin/login -I"
echo "이 Pod를 Stop/Migrate하면 모든 설치가 지워집니다. 시연이 끝날 때까지 유지하세요."
