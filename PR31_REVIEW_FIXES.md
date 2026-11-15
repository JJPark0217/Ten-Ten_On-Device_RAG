# PR #31 review fixes (2026-11-15)

This source package preserves the team's server and device files from the uploaded main ZIP. Only C-area, related evaluation/config files and tests were added or changed. It is **not a GitHub push or a merge**.

## Items addressed

- H1: Include nonempty `ProcessingModeSelector` (C-10) and `PassThroughAnswerChecker` (C-19); test that the full pipeline can import and run.
- H2: Replace byte-length/2 Korean token guess with a development-only Korean-aware estimate; honor a model-provided `count_tokens()` if available, and trim the lowest-priority evidence chunks while updating the answer's actual evidence and sources. Inject a model tokenizer for final production verification.
- M1: Distinguish normal/alarm/setpoint measurement contexts when comparing numeric facts across documents; still reject different values for the same measurement context.
- M2: Remove pre-retrieval rejection; preserve design 4.7 SAFE consistency checks; do not confuse AC/DC voltage, IP ratings, versions or bare '2호기' with equipment models.
- T: Include the three previously local C-area test modules and the additional PR review regression module under `dev/tests/ragcore/`.
- I1: Per-invocation `on_stage` and `cancel_requested` keyword arguments; no job-specific state stored on the shared pipeline. A model's in-progress generation requires its own token-level cancellation support.
- I2: Pass `operating_mode`, `switched_to_offline`, `asked_at`, and `device_id`; accept optional `query_id` and derive server/device prefix.
- L1-L10: Isolate log writing errors, fix default data-root handling and LF writes, log cancellations, permit explicit query IDs, sample per-question RSS during stages, avoid exporting every Chroma vector on each page, declare developer dependencies, ignore D-39 network-summary rows in query metrics.
- Config: Missing mode-specific `k`/`max_tokens` settings inherit defaults rather than raising a `KeyError`.

## Verification

```
python -m pytest -q
```

Test results (local source package): see `PR31_TEST_RESULTS.txt` included in this ZIP.

## Out-of-scope / unverified

- I3/I4 are assigned to the device team. PR #34 must be merged before PR #31 as requested by the reviewer; this package does not alter the device team's integration tests.
- A real on-device GGUF tokenizer and ChromaDB integration were not run in this environment. ChromaDB could not be installed because external Python package index DNS access was unavailable. The Chroma export paging unit test uses a protocol-compatible fake collection.
- The user's uploaded main ZIP was used as the team main baseline. The latest remote GitHub main/PR #34 state could not be confirmed from this package.
- Cancellation between stages is covered by new tests. Token-level cancellation during blocking Ollama generation must be handled by its engine/calling job implementation.
- RSS `peak_rss_mb` is the maximum of periodic 20ms resident-memory samples during stages, not a guaranteed physical memory peak.

## GitHub submission

Apply the files in `PR31_Changed_Files_2026-11-15.zip` to the existing `feature/c-pipeline-final` branch, adding all `dev/tests/ragcore/test_*.py` files from this patch. Commit and push the same branch to update PR #31. **Do not upload the full project ZIP onto main.**
