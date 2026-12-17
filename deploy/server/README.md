# Ten-Ten management server deployment

This deployment runs the FastAPI/Uvicorn management API on Linux with Python 3.11 and a local Ollama service. The server uses a single Uvicorn worker. Internal-network inference is intended for a GPU server; a 4-core CPU-only host is not the supported target (R-09).

**Installing from the submitted archive (Windows or Linux):** use the installer described in [INSTALL.md](INSTALL.md) (Korean). It installs into the unpacked folder, checks the prerequisites (Python 3.11–3.14, packages with CUDA torch, embedding model, tokenizer, Ollama and the three server LLMs), creates the certificate and `config/config.local.yaml`, and shows the address, port and confirmation code that the device installer asks for. The recommended GPU memory is 24GB or more. The rest of this document covers the permanent Linux systemd deployment under `/opt/ondevice-rag`.

## Prepare the offline host

1. Install Python 3.11, its venv support, systemd and Ollama using the project's approved offline installation media.
2. Create the service account and install the application under the fixed systemd path:

   ```bash
   sudo groupadd --system ondevice-rag 2>/dev/null || true
   sudo useradd --system --gid ondevice-rag --home-dir /opt/ondevice-rag --shell /usr/sbin/nologin ondevice-rag 2>/dev/null || true
   sudo install -d -o ondevice-rag -g ondevice-rag /opt/ondevice-rag
   sudo install -d -o ondevice-rag -g ondevice-rag /opt/ondevice-rag/var
   ```

   Copy the repository contents to `/opt/ondevice-rag`. Keep the code and model files readable by the service account. Runtime data remains writable only under `/opt/ondevice-rag/var`.

3. Create the Python virtual environment and install from the approved offline wheelhouse (replace the example wheelhouse path with the mounted location supplied for the deployment):

   ```bash
   sudo -u ondevice-rag python3.11 -m venv /opt/ondevice-rag/.venv
   sudo -u ondevice-rag /opt/ondevice-rag/.venv/bin/pip install --no-index --find-links /path/to/offline-wheelhouse -r /opt/ondevice-rag/deploy/server/requirements.txt
   ```

   Do not run pip against the public internet on the closed network. The exact package versions, wheel URLs and SHA-256 hashes used by the installer (including the CUDA build of torch) are pinned in `deploy/server/locks/linux-x86_64-py311.txt` (one lock file per Python version, `-py311` to `-py314`; the installer picks the one matching the venv's Python); build the wheelhouse from the file for the Python you use so that the service and the installer use the same packages.

4. Create the local configuration and set the embedding/tokenizer model paths, data root, certificate paths, final HTTPS port and device server URL:

   ```bash
   sudo install -o ondevice-rag -g ondevice-rag -m 0600 /opt/ondevice-rag/config/config.local.example.yaml /opt/ondevice-rag/config/config.local.yaml
   ```

   The configured tokenizer must exist locally at `models.tokenizer_path`. The server fails startup if the tokenizer or embedding model directory is missing rather than downloading files.

## Runtime data layout (T-07)

At startup the server creates `db/`, `chroma/`, `originals/1/`, `originals/2/`, `originals/3/`, `rules/`, `logs/`, `logs/app/` and `uploads_tmp/` under `paths.data_root` (default `/opt/ondevice-rag/var/`). POSIX directory permissions are restricted to the service owner (0700). The systemd unit grants write access to this default data root. When changing `paths.data_root`, update `ReadWritePaths=` in the unit as well.

## Equipment identification in document filenames

The server checks the parsed document name before falling back to extracted PDF text. Uploaded PDF filenames must always follow `<문서명>_v<판>.pdf` (the version may contain dot-separated numbers, such as `v1` or `v1.2`). The upload parser removes the final `_v<판>.pdf` suffix before equipment identification.

Use examples that follow the upload rule:

- `MEP-803A_v1.pdf`
- `MEP-803A_1호기_v1.pdf`
- `정비-MEP-803A_v1.pdf`
- `MEP-803A-정비_v1.pdf`
- `MEP-803A_PUMP-01_v1.pdf` (more than one equipment code is detected, so the document is classified as `공통`)

Keep hyphens that are part of an official equipment code, such as `MEP-803A` and `PUMP-01`. Use an underscore or whitespace to separate a code from a version label, unit label, or another equipment code. A Korean descriptor may be hyphenated next to the code, as in `정비-MEP-803A_v1.pdf` or `MEP-803A-정비_v1.pdf`.

The filename matcher does not treat an ASCII-alphanumeric prefix joined to the equipment code by a hyphen as a separator. For example, `maintenance-MEP-803A_v1.pdf` and `2026-11-17-MEP-803A_v1.pdf` do not identify `MEP-803A` from the filename; use `maintenance_MEP-803A_v1.pdf` or `2026-11-17_MEP-803A_v1.pdf` instead. This avoids treating arbitrary identifier suffixes as equipment aliases.

Do not join a unit number, a version-like label, or a second equipment code to the code with an ASCII hyphen. `MEP-803A-1호기_v1.pdf`, `MEP-803A-v2_v1.pdf` and `MEP-803A-PUMP-01_v1.pdf` do not identify `MEP-803A` from the filename, so the PDF body decides instead: a body that mentions only `PUMP-01` registers the document as `PUMP-01`, and a body without equipment codes registers it as `공통`. Use `MEP-803A_1호기_v1.pdf` (identified as `MEP-803A`) or `MEP-803A_PUMP-01_v1.pdf` (two codes, `공통`) instead.

Filename and PDF-body matching intentionally use different boundaries. In a parsed filename, an underscore separates tokens, so `SN_803A_v1.pdf` can be identified as `MEP-803A` through the `803A` alias. In PDF text, identifiers such as `SN_803A` and `TAG_PUMP-01` remain intact and are not treated as equipment names.

## Self-signed certificate (A-03)

The checklist leaves certificate infrastructure, rotation and expiry management out of scope. After the server IP/DNS name has been decided (A-02), run the script as the service account:

```bash
sudo -u ondevice-rag env SERVER_ADDRESS=192.0.2.10 bash /opt/ondevice-rag/deploy/server/scripts/generate-self-signed-cert.sh
```

Replace the sample address with the actual server address. The script creates `certs/server/server.crt` and `certs/server/server.key`, uses an IP or DNS subjectAltName, and copies the public certificate to `certs/pinned/server.crt`. The private key is created with mode 0600 and owned by `ondevice-rag`, so the service can read it. If created by root, set its owner to `ondevice-rag:ondevice-rag` and keep mode 0600. Do not commit `certs/`. The script prints the certificate's subjectAltName at the end: it must read `IP Address:<address>` for an IP address (or `DNS:<name>` for a name). For pinning the certificate on the devices, see `deploy/README.md` section 4.

## HTTPS (A-04)

Set `tls.server_cert_path`, `tls.server_key_path` and the team-decided `server.https_port` in `config/config.local.yaml`. The runtime refuses to start if the port or TLS files are missing. Use a port between 1024 and 65535 for the unprivileged `ondevice-rag` account. The included unit does not grant `CAP_NET_BIND_SERVICE`, and the application rejects lower ports.

## Ollama service (R-02)

Create `/opt/ondevice-rag/models/ollama` and grant write access to the account running `ollama.service`. Install `deploy/server/ollama/override.conf` as a systemd drop-in for `ollama.service` (`/etc/systemd/system/ollama.service.d/override.conf`), then reload systemd and restart Ollama. The drop-in sets `OLLAMA_MODELS`, allows up to three loaded models with `OLLAMA_MAX_LOADED_MODELS=3`, and limits generation concurrency to one with `OLLAMA_NUM_PARALLEL=1`.

The management server declares Ollama with `Wants=`, not `Requires=`: the HTTPS API can start when Ollama is unavailable. At server startup, the primary model readiness/warm-up check retries up to five times with a two-second delay. If Ollama is still unavailable, the server logs a warning and continues starting; internal-network inference becomes available after Ollama is restored.

## Start order and systemd service (R-01~R-03)

The server startup path loads the embedding model and tokenizer, initializes SQLite, recovers PROCESSING/DELETING documents, returns interrupted verification rows from RUNNING to QUEUED, then starts the independent document-registration worker. The internal-network query pool has four threads. The ensemble verifier pool is sized for query concurrency and secondary-model count; Ollama may still serialize generation when `OLLAMA_NUM_PARALLEL=1`, and incomplete verification is recorded in answer-check metadata.

Install the unit included in this PR, reload systemd, and enable/start the service:

```bash
sudo install -o root -g root -m 0644 /opt/ondevice-rag/deploy/server/systemd/ondevice-rag-server.service /etc/systemd/system/ondevice-rag-server.service
sudo systemctl daemon-reload
sudo systemctl enable --now ondevice-rag-server.service
sudo systemctl status ondevice-rag-server.service
```

View logs with:

```bash
sudo journalctl -u ondevice-rag-server.service -f
```

The unit uses `Type=exec`, `RestartSec=10`, a five-start limit within five minutes, offline Hugging Face/Transformers settings and a private writable data directory. It uses the fixed installation path `/opt/ondevice-rag`; change `WorkingDirectory`, `PYTHONPATH`, `ExecStart`, `Documentation` and writable paths together when deploying elsewhere.
