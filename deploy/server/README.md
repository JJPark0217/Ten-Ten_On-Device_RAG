# Ten-Ten management server deployment

This folder documents the management-server runtime selected by the team checklist: Linux, Python 3.11, FastAPI/Uvicorn and a local Ollama service. Internal-network query service is intended for a GPU server; a 4-core CPU-only host is not the supported target for internal-network inference (R-09).

## Prepare the offline host

1. Install Python 3.11 and Ollama using the project's approved offline installation media.
2. Install the Python packages from \`deploy/server/requirements.txt\` using the offline wheelhouse.
3. Preload the configured primary Ollama model (default \`qwen2.5:7b\`) and the SentenceTransformer embedding model. The server never downloads models at startup.
4. Copy \`config/config.local.example.yaml\` to \`config/config.local.yaml\`, then set the embedding and tokenizer model paths, data root, certificate paths, final HTTPS port and device server URL.
5. The configured tokenizer must be present locally at \`models.tokenizer_path\`. The server fails startup when the model directory is missing rather than silently using the development whitespace fallback.

## Runtime data layout (T-07)

At startup the server creates these folders under \`paths.data_root\` (default \`var/\`): \`db/\`, \`chroma/\`, \`originals/1/\`, \`originals/2/\`, \`originals/3/\`, \`rules/\`, \`logs/\`, \`logs/app/\` and \`uploads_tmp/\`. POSIX directory permissions are restricted to the service owner (0700).

## Self-signed certificate (A-03)

The checklist leaves certificate infrastructure, rotation and expiry management out of scope. After the server IP/DNS name has been decided (A-02), run:

\`\`\`bash
SERVER_ADDRESS=192.0.2.10 bash deploy/server/scripts/generate-self-signed-cert.sh
\`\`\`

Replace the sample address with the actual server address. The script creates \`certs/server/server.crt\` and \`certs/server/server.key\`, uses an IP or DNS subjectAltName, and copies the public certificate to \`certs/pinned/server.crt\`. The private key is written with mode 0600. Do not commit \`certs/\`.

## HTTPS (A-04)

Set \`tls.server_cert_path\`, \`tls.server_key_path\` and the team-decided \`server.https_port\` in \`config/config.local.yaml\`. The runtime refuses to start if the port or TLS files are missing. It starts Uvicorn with TLS enabled and exactly one API worker.

The checklist does not yet specify the final port (Q-15); leave it unset until the team confirms it rather than guessing.

## Ollama service (R-02)

Create `/opt/ondevice-rag/models/ollama` and grant write access to the account running `ollama.service`. The drop-in sets `OLLAMA_MODELS`, `OLLAMA_MAX_LOADED_MODELS=3` and `OLLAMA_NUM_PARALLEL=1`.

Install \`deploy/server/ollama/override.conf\` as a systemd drop-in for \`ollama.service\`, then reload systemd and restart Ollama. It sets \`OLLAMA_NUM_PARALLEL=1\` and keeps the server's single primary model resident.

## Start order and service (R-01~R-03)

The server startup path loads the embedding/tokenizer and Ollama models before the HTTPS API opens, initializes SQLite, recovers PROCESSING/DELETING documents, returns interrupted verification rows from RUNNING to QUEUED, then starts the independent document-registration worker. The internal-network query pool has four threads; the Uvicorn API process has one worker.

\`\`\`bash
python -m ondevice_rag.server.run
\`\`\`

Install the application under `/opt/ondevice-rag` and create the `ondevice-rag` service account. Before starting the unit, create the writable path required by systemd's strict filesystem sandbox: `sudo install -d -o ondevice-rag -g ondevice-rag /opt/ondevice-rag/var`. The application creates the remaining `var/` subdirectories on startup. The systemd unit at `deploy/server/systemd/ondevice-rag-server.service` uses this fixed installation path.
