#!/usr/bin/env bash
set -euo pipefail

# A-03: run after the server address is confirmed (A-02); the checklist excludes rotation/renewal.
# Usage: SERVER_ADDRESS=192.0.2.10 bash deploy/server/scripts/generate-self-signed-cert.sh
: "${SERVER_ADDRESS:?Set SERVER_ADDRESS to the server IP or DNS name first}"

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
SERVER_DIR="${SERVER_CERT_DIR:-${ROOT_DIR}/certs/server}"
PINNED_DIR="${PINNED_CERT_DIR:-${ROOT_DIR}/certs/pinned}"
mkdir -p "$SERVER_DIR" "$PINNED_DIR"
chmod 700 "$SERVER_DIR" "$PINNED_DIR"

# IPv4 (four numeric groups) or IPv6 (contains ':') gets an IP SAN, anything else a DNS SAN; openssl rejects a malformed IP.
# Do not detect this with python3: without python3 the script silently created DNS:<IP>, which devices always reject.
if [[ "$SERVER_ADDRESS" =~ ^[0-9]+(\.[0-9]+){3}$ || "$SERVER_ADDRESS" == *:* ]]; then
  SAN="IP:$SERVER_ADDRESS"
else
  SAN="DNS:$SERVER_ADDRESS"
fi

openssl req -x509 -newkey rsa:3072 -sha256 -nodes -days 3650 \
  -keyout "$SERVER_DIR/server.key" \
  -out "$SERVER_DIR/server.crt" \
  -subj "/CN=$SERVER_ADDRESS" \
  -addext "subjectAltName=$SAN"

chmod 600 "$SERVER_DIR/server.key"
chmod 644 "$SERVER_DIR/server.crt"
install -m 0644 "$SERVER_DIR/server.crt" "$PINNED_DIR/server.crt"
echo "Created $SERVER_DIR/server.crt and private key."
echo "Copied certificate to $PINNED_DIR/server.crt for device pinning."
openssl x509 -in "$SERVER_DIR/server.crt" -noout -ext subjectAltName
