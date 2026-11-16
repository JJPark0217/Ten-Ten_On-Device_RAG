# Management server deployment (A-03/A-04, R-01~R-03, R-09, T-07)

## Supported server environment
The checklist specifies Linux, Python 3.11, FastAPI/Uvicorn and Ollama. The internal-network query server is expected to be a GPU server; a 4-core CPU-only server is not the target runtime for internal-network queries (R-09).

Create an isolated Python 3.11 environment and install \`deploy/server/requirements.txt\`. Install Ollama and preload the configured primary model. The server checks that the model is already present in the offline Ollama service; it does not download models at startup.

## Configuration
1. Copy \`config/config.local.example.yaml\` to \`config/config.local.yaml\`.
2. Set \`paths.data_root\`, \`models.embedding_path\`, \`models.tokenizer_path\`, and the local model paths.
3. Set \`server.https_port\` after the team agrees the port (Q-15 is still a team decision). Do not expose the server on a guessed port.
4. Set \`device.server_url\` to the final HTTPS address after deployment (A-02).

The server creates \`db/\`, \`chroma/\`, \`originals/1..3/\`, \`rules/\`, \`logs/app/\`, and \`uploads_tmp/\` beneath \`paths.data_root\` with owner-only permissions on POSIX systems (T-07).

## Self-signed certificate
After deciding the server address, run:

\`\`\`bash
SERVER_ADDRESS=192.0.2.10 bash deploy/server/scripts/generate-self-signed-cert.sh
\`\`\`

Replace the sample IP with the real server IP or DNS name. The script writes \`certs/server/server.crt\` and \`certs/server/server.key\`, and copies the public certificate to \`certs/pinned/server.crt\`. If clients connect by IP, that IP is placed in the certificate SAN. Certificate renewal and expiry management are outside A-03.

The runner reads \`tls.server_cert_path\` and \`tls.server_key_path\`, then starts Uvicorn with TLS (A-04).

## Ollama service
Install \`deploy/server/ollama/override.conf\` as a systemd drop-in for the Ollama service, reload systemd, and restart Ollama. It sets \`OLLAMA_NUM_PARALLEL=1\` as required by R-02.

## Start
The runtime has one Uvicorn worker, one document-ingestion worker and a four-thread query pool (R-01). The runner loads/warms the embedding and Ollama models before opening the HTTPS API. The app runs document recovery before starting the ingestion worker (R-03).

\`\`\`bash
python -m ondevice_rag.server.run
\`\`\`

Create a service account named \`ondevice-rag\` and adapt \`deploy/server/systemd/ondevice-rag-server.service\` paths to the final installation directory before enabling the unit.
