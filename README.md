# ple-eng-harness (`intake_work_verify` v4.4)

Open-source autonomous agent harness for **Google — Agent Harness on Physical-Engineering's Last Exam (PLE)**.

Built on top of the competition's `custom-openai` WebSocket server (`serve.py`), `ple-eng-harness` adds a modular orchestration and cross-provider compatibility layer (`harness.py`) focused on eliminating overhead, preventing tool-schema failures, and verifying deliverables independently from disk.

- **Target Stage 2 model (`submission.yaml`):** `google-cloud/claude-opus-5-5` (maximum reasoning strength for top mean score on the Stage 2 Pareto frontier; zero forbidden parameters, native `cache_control` prompt caching and signed thinking block preservation in `serve.py`)
- **License:** Apache-2.0 (`LICENSE`) for code/harness; CC BY 4.0 for Writeup and documentation

## Repository Structure

| Path | Purpose |
|---|---|
| `harness.py` | Orchestration (`intake_work_verify`, `plan_work_verify`, `plan_work`, `single`), zero-cost deterministic Python intake, fresh-context read-only verifier, compatibility shims, and live per-tool telemetry |
| `serve.py` | WebSocket protocol server, streaming, MCP discovery, retries, and context compaction |
| `taskbridge.py` | Serve protocol implementation (from the PLE kit) |
| `submission.yaml` | Official model declaration (`google-cloud/claude-opus-5-5`), build command, and harness environment settings |
| `requirements.txt` | Pinned Python dependencies (`openai`, `websockets`) |
| `artifacts/` | Validated dev outputs for `data-center-site-model` and `wind-diaphragm-shear` |
| `LICENSE` | Apache-2.0 license |

## How It Works (`v4.4`)

1. **Deterministic Intake (0 LLM calls, ~0.1 s):** Runs one read-only Python snapshot from `session.workdir` (`os.chdir(session.workdir)`), lists files and byte sizes, reads `task.md`/`Task.md` and `templates/README.txt`, flags `90_archive/` and `SUPERSEDED` revisions, and persists `/tmp/_ple_intake.txt` so constraints survive context compaction.
2. **Worker Agent (full tools + MCP):** Seeded with the task prompt and intake snapshot. Enforces code-first calculations (`.py` files via `write_file`), batched PDF/DXF/IFC inspection, and early deliverable checkpointing.
3. **Fresh-Context Verifier (read-only):** Starts a clean conversation without the worker's confirmation bias, re-opens deliverables directly from disk, checks paths/formats/completeness, and returns `PASS` or a numbered gap list.
4. **Targeted Fix Loop:** Resumes the worker with exact verifier gaps (up to `MAX_FIX_ROUNDS=2`), deadline-gated so every task ends cleanly with a `done` frame.

### Cross-Provider Compatibility & Reliability Shims
- **`edit_file` arg aliasing:** Maps `old_string`/`new_string` → `old_text`/`new_text` (saved 16+ retries on `nvidia/nemotron-3.5-super-vl:free`).
- **Null-content coercion:** Converts `content: None` → `""` on tool-call-only assistant messages (eliminates strict-schema HTTP `400` errors on Cloudflare Workers AI).
- **JSON error hinting:** When inline `bash` arguments fail JSON parsing, nudges the model to write `.py` files with `write_file`.
- **Hidden-reasoning burnout guard:** Nudges empty tool-less turns (`0` visible chars + `0` tool calls) to immediately emit a concrete tool call.
- **Hallucinated-fix completion guard:** Tracks whether `write_file` or `edit_file` ran during each `fix-N` round and nudges once if the model claims completion with zero edits.

## Configuration (`env:` in `submission.yaml`)

| Variable | Default | Description |
|---|---|---|
| `HARNESS_MODE` | `intake_work_verify` | Ablation mode: `single`, `plan_work`, `plan_work_verify`, or `intake_work_verify` |
| `MAX_FIX_ROUNDS` | `2` | Maximum fresh-context verify → fix rounds |
| `COMPACT_AT_TOKENS` | `150000` | Prompt token threshold that triggers context compaction |
| `MAX_OUTPUT_TOKENS` | `32000` | Max completion tokens per call (inherited from `serve.py`) |
| `PLAN_SHARE` | `0.10` | Max fraction of task time for optional LLM planner mode |
| `VERIFY_RESERVE_SHARE` | `0.20` | Fraction of task time reserved for verification and fix rounds |
| `REASONING_EFFORT` | unset (uses `serve.py` default) | Optional override (`low`, `medium`, `high`, etc.) |

## Local Dev Models Tested

Because Stage 1 local dev runs without sponsored proxy credits, experiments used free-tier APIs and self-hosted Kaggle T4×2 GPUs (Stage 2 runs exclusively on the declared `google-cloud/*` model via Google's proxy):

| Model | Provider | Key Finding |
|---|---|---|
| `gemini-3.8-flash` | Google AI Studio (free, 20 req/d) | Slow TTFT (>20 s); `plan_work_verify` duplicated discovery |
| `nvidia/nemotron-3.5-super-vl:free` | OpenRouter (free, 50 req/d) | Built VE-1 FEA engine; v4.2 cut runtime **35%** (`48.3 → 31.4 min`), **85–89% cache hit** |
| `@cf/openai/gpt-oss-120b` | Cloudflare Workers AI (free, 10K neurons/d) | Exported `submission/model.ifc` in 15.3 min; fixed `content: null` HTTP `400` |
| `gpt-oss:20b` | Kaggle T4×2 (Ollama, self-hosted) | **`97.7%` cache hit**, 62 turns at `medium` vs. refusal (`low`) & 98K burnout (`high`); verifier caught stub deliverables in 23–48 s |

## Reproduce & Validate

From the root of `google-research/ple`:

```bash
uv run python -m kit check ../ple-eng-harness
uv run python -m kit artifacts ../ple-eng-harness
```

To run `serve.py` directly on your host:

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
MODEL_BASE_URL=http://localhost:4000/v1 MODEL_API_KEY=$MODEL_PROXY_KEY MODEL_NAME=claude-opus-5-5 PORT=8765 \
  .venv/bin/python serve.py
```
