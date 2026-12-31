# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Plan-Work-Verify engineering harness layered on top of `serve.Agent`.

Modes (controlled via `HARNESS_MODE` env var for clean ablations):
  - `single`: baseline single-agent loop (identical to `custom-openai`).
  - `plan_work`: read-only intake/planning pass + worker execution.
  - `plan_work_verify`: intake/plan + worker + fresh-context read-only
    verifier with up to `MAX_FIX_ROUNDS` targeted fix loops.
  - `intake_work_verify` (default, v2): zero-LLM-cost deterministic Python
    intake snapshot (tree + task.md + templates/README + SUPERSEDED warnings)
    injected directly into the worker, followed by fresh-context read-only
    verification and targeted fix rounds. Saves ~5-8 LLM turns per task.

The harness persists the extracted plan and checklist to `/tmp/_ple_plan.md`
inside the task container so requirements survive context compaction, and logs
per-phase timing and verdict telemetry for Stage 1 analysis.
"""

from __future__ import annotations

import os
import sys
import time
from typing import Any

import taskbridge

HARNESS_MODE = os.environ.get("HARNESS_MODE", "intake_work_verify").strip().lower()
MAX_FIX_ROUNDS = int(os.environ.get("MAX_FIX_ROUNDS", "2"))
PLAN_SHARE = float(os.environ.get("PLAN_SHARE", "0.10"))
PLAN_MAX_TURNS = int(os.environ.get("PLAN_MAX_TURNS", "12"))
VERIFY_RESERVE_SHARE = float(os.environ.get("VERIFY_RESERVE_SHARE", "0.20"))
MIN_STEP_SEC = float(os.environ.get("MIN_STEP_SEC", "120"))
FINISH_MARGIN_SEC = float(os.environ.get("FINISH_MARGIN_SEC", "180"))
PLAN_PATH = "/tmp/_ple_plan.md"
INTAKE_PATH = "/tmp/_ple_intake.txt"
MAX_INTAKE_CHARS = 18_000

READ_ONLY_TOOL_NAMES = {"bash", "read_file", "mcp_find", "mcp_call"}

PLANNER_PROMPT = """You are a senior engineering project lead planning a task in an offline Linux container.
Your working directory is {workdir}. Time remaining: {minutes} minutes.
{mcp}

Do NOT create, modify, or delete any project files during planning.
Use read-only inspection (`bash` with ls/find/cat/python one-liners, `read_file`, and MCP search/read tools) to:
1. Inventory all task files, directories, drawings/PDFs, spreadsheets, CAD/IFC models, and MCP data sources.
2. Extract every EXACT deliverable path, filename, file format, and archive/zip structure required by the prompt.
3. Extract all binding requirements, design criteria, governing codes/standards, units, tolerances, and review comments.
4. Identify the specific calculations, Python checks, or scripts needed to solve and verify every requirement.
5. Note any ambiguities, edge cases, or pitfalls (unit conversions, offset grids, revision dates, missing data). Ignore files marked `SUPERSEDED` or inside `90_archive/`/`archive/` unless the prompt or transmittal explicitly cites them.

Reply with a concise, structured markdown plan containing:
- **Deliverables & Exact Paths**
- **Input Inventory**
- **Binding Constraints & Units**
- **Step-by-Step Execution Plan**
- **Verification Checklist** (concrete checks a fresh reviewer can run in code)"""

WORKER_PROMPT = """You are an expert physical-engineering assistant working in an offline Linux container.
Your working directory is {workdir}. Time remaining: {minutes} minutes.
{mcp}

A structured intake plan follows the task prompt (also saved at `/tmp/_ple_plan.md`). Follow it, and update your approach immediately if you discover new facts in the files.

Engineering discipline rules:
1. **Never compute by hand.** Write and execute Python scripts for all arithmetic, unit conversions, load paths, sizing, cost rollups, and geometry checks. Put multi-line scripts in `.py` files with `write_file` instead of escaping them inside `bash` JSON strings. Print intermediate values with explicit units.
2. **Batch file inspection.** Combine reading multiple PDFs, CSVs, XLSX sheets, DXF layers, or IFC entities into ONE Python script instead of spending 5-10 turns running tiny greps on the same file.
3. **Verify source data.** Cross-check drawing callouts, PDF tables, spreadsheet formulas, emails, and spec clauses before applying them. Watch for revisions and conflicting documents.
4. **Checkpoint deliverables early.** Write a valid baseline deliverable at the EXACT requested path, filename, format, and zip structure as soon as your core model works, then refine and re-verify it. Avoid leaving stray temp files inside deliverable folders.
5. **Re-open and verify.** Before replying with your final summary, re-open every deliverable from disk using Python/bash (check file existence, non-zero size, valid ZIP/JSON/IFC/XLSX/DOCX/PDF structure, formulas/values, and every requirement).
6. **Ignore superseded revisions.** Skip files named `SUPERSEDED` or inside `90_archive/`/`archive/` unless the prompt or transmittal explicitly cites them.
7. **Time and turn awareness.** Keep track of remaining minutes shown in tool outputs. Be concise and decisive—avoid redundant re-reads so you leave plenty of headroom for verification.

When complete, reply without calling a tool: give a concise summary of each deliverable, its exact path, key quantitative results, and verification checks passed."""

VERIFIER_PROMPT = """You are an independent QA engineer reviewing completed work in an offline Linux container.
Your working directory is {workdir}. Time remaining: {minutes} minutes.
{mcp}

Do NOT modify any project files. Start skeptical—do NOT trust the worker's summary.
Open EVERY required deliverable directly from disk and verify:
1. **Exact Path & Format:** Every requested file exists at the exact path, is non-empty, and opens cleanly (valid ZIP entries, Python syntax/imports, XLSX sheets/values, DOCX/PDF text, IFC4 schema if applicable).
2. **Completeness:** Every single requirement, question, constraint, comment disposition, and checklist item in the task prompt and plan is addressed.
3. **Independent Numerical Check:** Recompute key numbers, unit conversions, sums, and pass/fail thresholds with Python. Flag any unit error, rounding mismatch, or contradiction.
4. **Cross-Document Consistency:** Numbers, assumptions, dates, and conclusions match across memos, spreadsheets, drawings, and final summary.

If everything passes with no material defects, reply with the single word:
PASS

Otherwise, reply with a concise numbered list of concrete, actionable gaps (citing exact file paths, values, and what must be fixed)."""


def _read_only_tools(agent: Any) -> list[dict[str, Any]]:
  """Returns read-only tool definitions from an initialized Agent."""
  return [
      t
      for t in agent.tools
      if t.get("function", {}).get("name") in READ_ONLY_TOOL_NAMES
  ]


def _margin(left: float | None, share: float) -> float:
  """Returns remaining-time stop threshold for a step."""
  if left is None:
    return 0.0
  return max(FINISH_MARGIN_SEC if left > FINISH_MARGIN_SEC * 2 else left / 4, left * share)


def _has_time(session: taskbridge.Session, stop_at: float) -> bool:
  left = session.time_left()
  return left is None or (left - stop_at) >= MIN_STEP_SEC


def _format_minutes(left: float | None) -> str:
  return str(int(left / 60)) if left is not None else "unlimited"


def _is_pass(verdict: str) -> bool:
  cleaned = verdict.strip("*_`. \r\n\t").upper()
  return cleaned in ("", "PASS")


async def _build_intake(session: taskbridge.Session) -> str:
  """Collects a zero-LLM-cost deterministic intake snapshot of the workspace."""
  workdir = session.workdir or "."
  cmd = f"""python3 - <<'PY'
import os, glob
root = {workdir!r}
if os.path.isdir(root):
    os.chdir(root)
else:
    root = os.getcwd()
print(f"=== WORKDIR: {{root}} ===")
files = []
superseded = []
for dirpath, dirnames, filenames in os.walk(root):
    dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
    rel_dir = os.path.relpath(dirpath, root)
    if rel_dir.count(os.sep) >= 5:
        continue
    for fn in sorted(filenames):
        if fn.startswith("."):
            continue
        full = os.path.join(dirpath, fn)
        rel = os.path.relpath(full, root)
        try:
            sz = os.path.getsize(full)
        except OSError:
            sz = -1
        files.append((rel, sz))
        up = rel.upper()
        if "SUPERSEDED" in up or "/90_ARCHIVE/" in f"/{{up}}/" or up.startswith("90_ARCHIVE/") or "/ARCHIVE/" in f"/{{up}}/":
            superseded.append(rel)

print(f"\\n=== FILES ({{len(files)}}) ===")
for rel, sz in files[:160]:
    tag = " [ARCHIVE/SUPERSEDED]" if rel in superseded else ""
    print(f"  {{rel}} ({{sz}} B){{tag}}")
if len(files) > 160:
    print(f"  ... ({{len(files) - 160}} more files omitted)")

if superseded:
    print(f"\\n=== WARNING: {{len(superseded)}} ARCHIVE/SUPERSEDED FILE(S) ===")
    print("Do NOT use these unless explicitly cited by task.md or a transmittal.")

for pat in ("task.md", "Task.md", "*/task.md", "*/Task.md", "templates/README.txt", "*/templates/README.txt", "README.txt", "*/README.txt"):
    for p in sorted(glob.glob(os.path.join(root, pat))):
        rel = os.path.relpath(p, root)
        print(f"\\n=== {{rel}} ===")
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                txt = f.read(6000)
            print(txt)
        except OSError as e:
            print(f"(could not read: {{e}})")
PY"""
  try:
    res = await session.exec(cmd, timeout_sec=30)
    out = (res.get("output") or "").strip()
    if len(out) > MAX_INTAKE_CHARS:
      out = out[:MAX_INTAKE_CHARS] + "\n[... intake truncated ...]"
    if out:
      try:
        await session.write_file(INTAKE_PATH, out)
      except Exception:
        pass
    print(
        f"harness[intake]: deterministic snapshot {len(out)} chars (0 LLM calls)",
        file=sys.stderr,
        flush=True,
    )
    await session.log(f"harness[intake]: {len(out)} chars")
    return out
  except Exception as exc:
    print(f"harness[intake]: skipped ({exc})", file=sys.stderr, flush=True)
    return ""


async def _run_phase(
    agent: Any,
    system_prompt: str,
    user_prompt: str,
    *,
    tools: list[dict[str, Any]] | None = None,
    stop_at: float = FINISH_MARGIN_SEC,
    final: bool = False,
    phase_name: str = "phase",
    keep_messages: bool = False,
    max_turns: int | None = None,
    require_file_edit: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
  """Runs a single tool-calling phase using `agent`'s resilient streaming loop."""
  session = agent.session
  orig_tools = agent.tools
  orig_margin = agent.finish_margin
  if tools is not None:
    agent.tools = tools
  agent.finish_margin = stop_at
  if not keep_messages:
    agent.messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    agent.prompt_tokens = 0
  else:
    agent.messages.append({"role": "user", "content": user_prompt})

  t0 = time.monotonic()
  nudges, head = 0, ""
  turns = 0
  edited_file = False
  edit_nudged = False
  result_text = ""
  print(f"harness[{phase_name}]: START (max_turns={max_turns or 'unlimited'})", file=sys.stderr, flush=True)
  try:
    while True:
      left = session.time_left()
      if (left is not None and left < agent.finish_margin) or (
          max_turns is not None and turns >= max_turns
      ):
        why = (
            f"Reached {max_turns}-turn cap for phase: {phase_name}."
            if (max_turns is not None and turns >= max_turns)
            else f"Time is up for phase: {phase_name}."
        )
        print(f"harness[{phase_name}]: WRAP_UP ({why})", file=sys.stderr, flush=True)
        result_text = await agent.finish(why)
        break
      try:
        reply = await agent.complete(head=head)
      except Exception as exc:
        if type(exc).__name__ in ("OutOfTime", "CutOff"):
          result_text = await agent.finish(f"Time is up for phase: {phase_name}.")
          break
        raise
      turns += 1
      # Parse tool calls using serve.parse_arguments via agent helper if present
      import serve  # local import avoids circular import at module load time

      arguments = [serve.parse_arguments(call) for call in reply.calls.values()]
      if reply.text or reply.calls:
        msg = reply.message()
        if msg.get("content") is None:
          msg["content"] = ""
        agent.messages.append(msg)
      text = serve.visible(head + reply.text)
      if final and text:
        session.final_message = text
      if not reply.calls:
        if serve.visible(reply.text) and reply.finish == "length":
          nudges, head = 0, head + reply.text
          agent.messages.append({
              "role": "user",
              "content": (
                  f"Your reply was cut off at the {agent.max_output}-token"
                  " output limit. Continue where it stopped, and put long"
                  " content in files with write_file rather than in a reply."
              ),
          })
          continue
        if serve.visible(reply.text) and require_file_edit and not edited_file and not edit_nudged:
          edit_nudged = True
          print(
              f"harness[{phase_name}] t{turns}: GUARD (replied without calling write_file/edit_file — nudging)",
              file=sys.stderr,
              flush=True,
          )
          agent.messages.append({
              "role": "user",
              "content": (
                  "You replied without calling write_file or edit_file to"
                  " actually modify the deliverable on disk. Apply the fixes"
                  " to the file(s) right now, verify them, then summarize."
              ),
          })
          continue
        if serve.visible(reply.text) or nudges >= 3:
          result_text = text or (session.final_message if final else "")
          print(
              f"harness[{phase_name}] t{turns}: REPLY ({len(result_text)} chars)"
              f" | {result_text[:160].replace(chr(10), ' ')}",
              file=sys.stderr,
              flush=True,
          )
          break
        nudges += 1
        nudge_msg = (
            "Your last response spent its output budget on hidden reasoning and"
            " produced no visible text or tool call. Stop overthinking: emit"
            " ONE concrete tool call right now (write your Python script with"
            " write_file, then run it with bash)."
            if not serve.visible(reply.text)
            else "Continue this phase and finish with your reply."
        )
        agent.messages.append({"role": "user", "content": nudge_msg})
        continue
      nudges, head = 0, ""
      for call, args in zip(reply.calls.values(), arguments):
        if call["name"] in ("write_file", "edit_file"):
          edited_file = True
        preview = str(args)[:180].replace("\n", " ")
        print(
            f"harness[{phase_name}] t{turns}: TOOL {call['name']} {preview}",
            file=sys.stderr,
            flush=True,
        )
        if isinstance(args, dict):
          if call["name"] == "edit_file":
            if "old_text" not in args and "old_string" in args:
              args = dict(args)
              args["old_text"] = args.pop("old_string")
            if "new_text" not in args and "new_string" in args:
              args = dict(args)
              args["new_text"] = args.pop("new_string")
          out = await agent.run_tool(call["name"], args)
        else:
          out = args
          if "not a valid JSON object" in str(out):
            out += (
                " Hint: put multi-line Python scripts in a .py file using"
                " write_file, then run `python3 file.py` via bash."
            )
        if reply.finish == "length" and isinstance(args, str):
          out += (
              f" Your reply hit the {agent.max_output}-token output limit; write"
              " large files in parts."
          )
        agent.messages.append(
            {"role": "tool", "tool_call_id": call["id"], "content": out}
        )
      left = session.time_left()
      if left is not None:
        agent.messages[-1]["content"] += f"\n[{int(left // 60)} minutes left]"
      if agent.prompt_tokens > agent.compact_at():
        await agent.compact()
  finally:
    elapsed = time.monotonic() - t0
    msg = (
        f"harness[{phase_name}]: turns={turns}, elapsed={elapsed:.1f}s,"
        f" est_prompt_tokens={agent.prompt_tokens}"
    )
    print(msg, file=sys.stderr, flush=True)
    await session.log(msg)
    agent.tools = orig_tools
    agent.finish_margin = orig_margin
  return result_text, agent.messages


async def run(session: taskbridge.Session, agent_cls: Any) -> str:
  """Executes the configured harness mode on `session`."""
  print(
      f"harness: mode={HARNESS_MODE}, max_fix_rounds={MAX_FIX_ROUNDS},"
      f" plan_share={PLAN_SHARE}, verify_reserve={VERIFY_RESERVE_SHARE}",
      file=sys.stderr,
  )
  await session.log(f"harness: mode={HARNESS_MODE}")

  if HARNESS_MODE == "single":
    return await agent_cls(session).run()

  # Phase 0: Initialize a shared agent instance & discover MCP tools once
  total_left = session.time_left()
  planner = agent_cls(session)
  mcp_desc = await planner.connect_mcp()

  # Phase 1: Zero-cost deterministic intake (and optional LLM Planner)
  intake = await _build_intake(session)
  plan_stop = _margin(total_left, 1.0 - PLAN_SHARE) if total_left else 0.0
  plan = ""
  if HARNESS_MODE in ("plan_work", "plan_work_verify") and (
      total_left is None or _has_time(session, plan_stop)
  ):
    plan_input = session.instruction
    if intake:
      plan_input += f"\n\n## Deterministic Workspace Intake (already collected)\n{intake}"
    plan, _ = await _run_phase(
        planner,
        PLANNER_PROMPT.format(
            workdir=session.workdir,
            mcp=mcp_desc,
            minutes=_format_minutes(session.time_left()),
        ),
        plan_input,
        tools=_read_only_tools(planner),
        stop_at=plan_stop,
        final=False,
        phase_name="planner",
        max_turns=PLAN_MAX_TURNS,
    )
    if plan.strip():
      try:
        await session.write_file(PLAN_PATH, plan)
      except Exception as exc:  # best-effort persistence inside container
        await session.log(f"harness: could not save plan to {PLAN_PATH}: {exc}")

  # Phase 2: Worker execution (fresh conversation seeded with task + intake + plan)
  worker = agent_cls(session)
  worker.tools = planner.tools
  worker.mcp = planner.mcp
  verify_enabled = HARNESS_MODE in ("plan_work_verify", "intake_work_verify")
  verify_stop = (
      _margin(total_left, VERIFY_RESERVE_SHARE)
      if (verify_enabled and total_left)
      else FINISH_MARGIN_SEC
  )
  worker_user = session.instruction
  if intake:
    worker_user += (
        "\n\n## Deterministic Workspace Intake (already collected — do NOT waste "
        f"turns re-running ls/find/cat task.md)\n{intake}"
    )
  if plan.strip():
    worker_user += f"\n\n## Intake Plan & Verification Checklist\n{plan}"
  summary, _ = await _run_phase(
      worker,
      WORKER_PROMPT.format(
          workdir=session.workdir,
          mcp=mcp_desc,
          minutes=_format_minutes(session.time_left()),
      ),
      worker_user,
      tools=worker.tools,
      stop_at=verify_stop,
      final=True,
      phase_name="worker",
  )

  if not verify_enabled:
    return summary or session.final_message

  # Phase 3 & 4: Fresh-context Verification + Targeted Fix Rounds
  for round_idx in range(1, MAX_FIX_ROUNDS + 1):
    left = session.time_left()
    verify_round_stop = _margin(total_left, VERIFY_RESERVE_SHARE / 2) if total_left else 0.0
    if not _has_time(session, verify_round_stop):
      await session.log(f"harness: skipping verify round {round_idx} (insufficient time)")
      break
    verifier = agent_cls(session)
    verifier.tools = worker.tools
    verifier.mcp = worker.mcp
    review_prompt = (
        f"## Task Prompt\n{session.instruction}\n\n"
        f"## Intake Plan\n{plan or '(none)'}\n\n"
        f"## Worker's Summary\n{summary or '(empty)'}"
    )
    verdict, _ = await _run_phase(
        verifier,
        VERIFIER_PROMPT.format(
            workdir=session.workdir,
            mcp=mcp_desc,
            minutes=_format_minutes(left),
        ),
        review_prompt,
        tools=_read_only_tools(verifier),
        stop_at=verify_round_stop,
        final=False,
        phase_name=f"verifier-{round_idx}",
    )
    await session.log(f"harness[verifier-{round_idx}] verdict: {verdict[:400]}")
    if _is_pass(verdict):
      await session.log(f"harness: verification PASSED on round {round_idx}")
      break
    fix_stop = FINISH_MARGIN_SEC if (total_left is None or total_left > FINISH_MARGIN_SEC * 2) else (total_left / 4)
    if not _has_time(session, fix_stop):
      await session.log(f"harness: skipping fix round {round_idx} (insufficient time)")
      break
    fix_prompt = (
        f"An independent QA reviewer checked your files on disk and found these "
        f"gaps (round {round_idx}/{MAX_FIX_ROUNDS}):\n\n{verdict}\n\n"
        "Fix every gap in the deliverable files, re-open and verify them in "
        "Python/bash, and reply with your updated summary."
    )
    updated, _ = await _run_phase(
        worker,
        "",  # unused because keep_messages=True
        fix_prompt,
        tools=worker.tools,
        stop_at=fix_stop,
        final=True,
        phase_name=f"fix-{round_idx}",
        keep_messages=True,
        require_file_edit=True,
    )
    if updated:
      summary = updated

  return summary or session.final_message
