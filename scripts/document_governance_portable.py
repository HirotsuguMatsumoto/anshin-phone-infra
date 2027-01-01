#!/usr/bin/env python3
"""Network-free, stdlib-only document governance contract for one Git repository.

This file is the canonical source for generated repository-local distributions.
Run scripts/sync_document_governance_distribution.py to update copies.
"""

from __future__ import annotations

import argparse
import ast
import base64
import fnmatch
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import unquote


def _timing_emit(value: dict[str, Any]) -> None:
    """Best-effort observations in the owner's log, never qualification evidence."""
    try:
        try:
            metadata = json.loads(
                (Path(__file__).parent / "document_governance_contract.json").read_text(
                    encoding="utf-8"
                )
            )
            owner = next(
                item["id"]
                for item in metadata["roots"]
                if item["documents_path"] == "documents"
            )
            if re.fullmatch(r"[a-z0-9][a-z0-9-]{0,99}", owner):
                value = {**value, "owner_root_id": owner}
        except (OSError, ValueError, KeyError, TypeError, StopIteration):
            pass
        line = json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n"
        try:
            descriptor = sys.stderr.fileno()
        except (AttributeError, OSError, ValueError):
            descriptor = None
        if descriptor is None:
            sys.stderr.write(line)
            sys.stderr.flush()
        else:
            os.write(descriptor, line.encode("utf-8"))
    except Exception:
        pass


def timing_start(phase: str, check_ids: list[str], *, context=None):
    """A small token for native shell owners which already capture command rc."""
    try:
        identity = {
            "event": "execution-timing.v1",
            "span_id": uuid.uuid4().hex,
            "phase": (
                phase if re.fullmatch(r"[a-zA-Z0-9:_.-]{1,120}", phase) else "unknown"
            ),
            "check_ids": [
                value
                for value in check_ids
                if re.fullmatch(r"[a-zA-Z0-9:_.-]{1,160}", value)
            ],
            "pid": os.getpid(),
        }
        if isinstance(context, dict):
            for name in ("plan_sha256", "tree", "release_id", "parent_span_id"):
                value = context.get(name)
                if isinstance(value, str) and re.fullmatch(
                    r"(?:release-)?[a-f0-9]{24,64}", value
                ):
                    identity[name] = value
        token = {"identity": identity, "started_ns": time.monotonic_ns()}
        _timing_emit(
            {**identity, "state": "start", "at": datetime.now(timezone.utc).isoformat()}
        )
        return token
    except Exception:
        return None


def timing_end(token, outcome):
    try:
        if token is not None:
            duration_ms = round(
                (time.monotonic_ns() - token["started_ns"]) / 1_000_000, 3
            )
            _timing_emit(
                {
                    **token["identity"],
                    **outcome,
                    "state": "end",
                    "at": datetime.now(timezone.utc).isoformat(),
                    "duration_ms": duration_ms,
                }
            )
            return duration_ms
    except Exception:
        pass


@contextmanager
def execution_timing(phase: str, check_ids: list[str], *, context=None):
    """Observe one boundary without changing command behavior or qualification.

    Logs contain no argv, environment, paths or exception messages. Missing end
    events remain incomplete. Do not sum nested/batch spans as elapsed time.
    """
    token = timing_start(phase, check_ids, context=context)
    outcome = {"status": "incomplete", "returncode": None}
    if token is not None:
        outcome["span_id"] = token["identity"]["span_id"]
    try:
        yield outcome
    except BaseException as exc:
        outcome.update(
            status="interrupted" if isinstance(exc, KeyboardInterrupt) else "failed"
        )
        if isinstance(exc, subprocess.CalledProcessError):
            outcome["returncode"] = exc.returncode
            if exc.returncode < 0:
                outcome["status"] = "signalled"
        elif isinstance(exc, SystemExit) and isinstance(exc.code, int):
            outcome["returncode"] = exc.code
        raise
    finally:
        timing_end(token, outcome)


def observed_run(command, *, check_ids, phase="build.check", context=None, **kwargs):
    with execution_timing(phase, check_ids, context=context) as outcome:
        completed = subprocess.run(command, **kwargs)
        outcome.update(
            returncode=completed.returncode,
            status=(
                "passed"
                if completed.returncode == 0
                else "signalled" if completed.returncode < 0 else "failed"
            ),
        )
        return completed


def timing_context_from_files(plan_path=None, parent=None):
    context = {}
    if plan_path:
        try:
            value = json.loads(Path(plan_path).read_text(encoding="utf-8"))
            if isinstance(value, dict):
                context = value
        except (OSError, ValueError):
            pass
    if parent:
        try:
            context = {
                **context,
                "parent_span_id": json.loads(base64.urlsafe_b64decode(parent))[
                    "identity"
                ]["span_id"],
            }
        except (ValueError, KeyError, TypeError):
            pass
    return context


def timing_reuse(selection, *, context=None, phase="build.check"):
    """Reuse is a provenance decision, not a newly executed zero-second check."""
    try:
        assignments = selection.get("reuse_assignments", [])
        if assignments:
            _timing_emit(
                {
                    "event": "execution-timing.v1",
                    "state": "reused",
                    "phase": phase,
                    "plan_sha256": (context or {}).get("plan_sha256"),
                    "checks": [
                        {
                            key: item[key]
                            for key in ("name", "source_result_sha256")
                            if key in item
                        }
                        for item in assignments
                    ],
                }
            )
    except Exception:
        pass


def timing_not_run(phase, check_ids, *, reason, context=None):
    try:
        record = {
            "event": "execution-timing.v1",
            "state": "not_run",
            "phase": phase,
            "check_ids": check_ids,
            "reason": reason,
            "at": datetime.now(timezone.utc).isoformat(),
        }
        for key in ("plan_sha256", "release_id", "parent_span_id"):
            value = (context or {}).get(key)
            if isinstance(value, str) and re.fullmatch(
                r"(?:release-)?[a-f0-9]{24,64}", value
            ):
                record[key] = value
        _timing_emit(record)
    except Exception:
        pass


def timing_result_rows(result, spans, decisions, not_run, attempts):
    # Read only the owner's typed ledger. This report cannot authorize reuse.
    if result.get("schema") != "anshin.check-results.v2":
        raise ValueError("expected a v2 check result")
    unsigned = dict(result)
    expected = unsigned.pop("result_sha256", None)
    if expected != hashlib.sha256(_quality_plan_json(unsigned)).hexdigest():
        raise ValueError("inconsistent result contents")
    plan = result["check_plan_sha256"]
    if (
        not re.fullmatch("[a-f0-9]{64}", plan)
        or plan != result["identities"]["plan_sha256"]
    ):
        raise ValueError("inconsistent result plan")
    executed = set(result["execution"]["run_checks"])
    reused = {
        item["name"]: item["source_result_sha256"]
        for item in result["execution"]["reuse_assignments"]
    }
    names = [check["name"] for check in result["checks"]]
    if (
        executed.intersection(reused)
        or set(names) != executed.union(reused)
        or len(names) != len(set(names))
        or len(executed) != len(result["execution"]["run_checks"])
        or len(reused) != len(result["execution"]["reuse_assignments"])
        or any(not re.fullmatch("[0-9a-f]{64}", source) for source in reused.values())
    ):
        raise ValueError("inconsistent result assignments")
    # A result identifies a plan, not a particular invocation. Never
    # attribute another attempt's duration or decisions to the supplied result.
    tokens = attempts.get(plan, set())
    linked = len(tokens) == 1 and None not in tokens
    rows = []
    for check in result["checks"]:
        name = check["name"]
        status = check["status"]
        matches = [
            s
            for s in spans
            if linked
            and s.get("parent_span_id") in tokens
            and s.get("plan_sha256") == plan
            and s.get("check_ids") == [name]
            and s.get("phase")
            not in {"build.canonical", "build.inputs", "build.change-plan"}
        ]
        source = reused.get(name)
        if source:
            state = "reused"
        elif status in ("not_run", "not-run", "skipped") or name not in executed:
            state = "not_run"
        else:
            state = "executed" if len(matches) == 1 else "no_unique_measurement"
        observations = {
            item.get("source_result_sha256")
            for observation in decisions
            if linked
            and observation.get("parent_span_id") in tokens
            and observation.get("plan_sha256") == plan
            for item in observation["checks"]
            if item.get("name") == name
        }
        inputs = result["identities"].get("check_inputs", {}).get(name, {})
        rows.append(
            {
                "name": name,
                "status": status,
                "state": state,
                "duration_ms": (
                    matches[0].get("duration_ms") if state == "executed" else None
                ),
                "source_result_sha256": source,
                "reuse_log_matches": (
                    observations == ({source} if source else set()) if linked else None
                ),
                "eligible": inputs.get("reusable") is True,
                "not_run_observed": any(
                    linked
                    and d.get("parent_span_id") in tokens
                    and d.get("plan_sha256") == plan
                    and name in d.get("check_ids", [])
                    for d in not_run
                ),
            }
        )
    return rows


def summarize_timing_logs(paths, *, result=None):
    """Read observations without deriving success, critical path or missing time."""
    starts, ends, reused, not_run = {}, {}, [], []
    seen, reasons, selections, attempts = set(), {}, [], {}
    fields = {
        "span_id",
        "parent_span_id",
        "phase",
        "check_ids",
        "at",
        "duration_ms",
        "status",
        "returncode",
        "signal",
        "plan_sha256",
        "tree",
        "release_id",
        "pid",
        "mode",
        "owner_root_id",
        "inputs_sha256",
    }
    for path in paths:
        active = {}
        with Path(path).open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if (
                    not isinstance(row, dict)
                    or row.get("event") != "execution-timing.v1"
                ):
                    continue
                owner = row.get("owner_root_id")
                plan = row.get("plan_sha256")
                scope = (
                    (owner, plan)
                    if isinstance(owner, str) and isinstance(plan, str)
                    else None
                )
                # Keep explicit parentage or a single live owner. Some native
                # owners begin their canonical span before they know the plan.
                candidates = (
                    active.get(owner, set()) if isinstance(owner, str) else set()
                )
                parent = row.get("parent_span_id")
                if not isinstance(parent, str) or not re.fullmatch(
                    r"[a-f0-9]{32}", parent
                ):
                    parent = next(iter(candidates)) if len(candidates) == 1 else None
                state = row.get("state")
                if (
                    scope
                    and row.get("phase") == "build.canonical"
                    and state in ("start", "end")
                ):
                    token = row.get("span_id")
                    if isinstance(token, str):
                        attempts.setdefault(plan, set()).add(token)
                elif scope and (
                    state in ("selection", "reused", "not_run")
                    or row.get("phase") == "build.check"
                ):
                    attempts.setdefault(plan, set()).add(parent)
                if state == "selection" and scope:
                    if isinstance(row.get("reasons"), dict):
                        values = {
                            key: value
                            for key, value in row["reasons"].items()
                            if isinstance(value, str)
                            and re.fullmatch("[a-z-]{1,50}", value)
                        }
                        selections.append(
                            dict(
                                owner_root_id=owner,
                                plan_sha256=plan,
                                parent_span_id=parent,
                                reasons=values,
                            )
                        )
                        reasons.setdefault(plan, {}).update(values)
                if state == "reused":
                    checks = []
                    for item in (
                        row["checks"] if isinstance(row.get("checks"), list) else []
                    ):
                        if not isinstance(item, dict):
                            continue
                        name, source = item.get("name"), item.get(
                            "source_result_sha256"
                        )
                        if (
                            not isinstance(name, str)
                            or not isinstance(source, str)
                            or not re.fullmatch("[0-9a-f]{64}", source)
                        ):
                            continue
                        key = (scope, parent, name, source)
                        if parent and key in seen:
                            continue
                        seen.add(key)
                        checks.append({"name": name, "source_result_sha256": source})
                    if checks:
                        reused.append(
                            {
                                "phase": row.get("phase"),
                                "owner_root_id": owner,
                                "plan_sha256": plan,
                                "parent_span_id": parent,
                                "checks": checks,
                            }
                        )
                elif row.get("state") == "not_run":
                    row["parent_span_id"] = parent
                    not_run.append(
                        {
                            key: row[key]
                            for key in (
                                "phase",
                                "check_ids",
                                "reason",
                                "at",
                                "owner_root_id",
                                "plan_sha256",
                                "release_id",
                                "parent_span_id",
                            )
                            if key in row
                        }
                    )
                elif isinstance(row.get("span_id"), str) and re.fullmatch(
                    r"[a-f0-9]{32}", row["span_id"]
                ):
                    if isinstance(owner, str) and row.get("phase") == "build.canonical":
                        spans = active.setdefault(owner, set())
                        if row.get("state") == "start":
                            spans.add(row["span_id"])
                        elif row.get("state") == "end":
                            spans.discard(row["span_id"])
                    if row.get("state") == "start":
                        starts[row["span_id"]] = {
                            key: value for key, value in row.items() if key in fields
                        }
                    elif row.get("state") == "end":
                        ends[row["span_id"]] = {
                            key: value for key, value in row.items() if key in fields
                        }
    completed = [ends[key] for key in starts if key in ends]
    return {
        "observation_only": True,
        "selection_reasons": {
            plan: values
            for plan, values in reasons.items()
            if len(attempts[plan]) == 1 and None not in attempts[plan]
        },
        "selection_observations": selections,
        "result_checks": (
            timing_result_rows(result, completed, reused, not_run, attempts)
            if result is not None
            else []
        ),
        "nested_intervals_are_not_additive": True,
        "completed_spans": completed,
        "incomplete_spans": [starts[key] for key in starts if key not in ends],
        "orphan_end_count": len(set(ends) - set(starts)),
        "reuse_decisions": reused,
        "not_run_decisions": not_run,
    }


CONTRACT_VERSION = "2026-09-03.1"
BUILD_CHECK_MARKER = "anshin-document-governance-build-check:v1"
BUILD_CHECK_COMMAND = "bash scripts/run_document_governance_guard.sh"
QUALITY_PLAN_MARKER = "anshin-quality-plan-handoff:v1"
QUALITY_PLAN_SCHEMA = "anshin.repository-quality-plan.v1"
CHECK_INPUT_MARKER = b"\n# anshin-check-inputs:v1\n"
AI_POLICY_MARKER = "anshin-ai-driven-development-policy:v1"
AI_POLICY_DOC_ID = "anshin.governance.ai-driven-development"
DISTRIBUTION_PATHS = frozenset(
    {
        "scripts/document_governance_portable.py",
        "scripts/run_document_governance_guard.sh",
        "scripts/test_document_governance_guard.sh",
        "scripts/document_governance_contract.json",
    }
)
DISTRIBUTION_BUILD_ADAPTER_TEMPLATE = """
# anshin-quality-plan-handoff:v1
# anshin-quality-plan-producer:v1
{adapter_metadata}
# anshin-quality-plan-dependency: scripts/document_governance_contract.json
# anshin-quality-plan-dependency: scripts/document_governance_portable.py
# anshin-quality-plan-dependency: scripts/run_document_governance_guard.sh
# anshin-quality-plan-dependency: scripts/test_document_governance_guard.sh
{native_dependencies}
{internal_guard}
if [[ $# -eq 3 && "$1" == --auto && "$2" == --plan &&
      -n "${ANSHIN_GOVERNANCE_ROOT:-}" && -z "${ANSHIN_BUILD_CHECK_RESULT_PATH:-}" &&
      -z "${ANSHIN_BUILD_CHECK_PRIOR_RESULT_PATH+x}" && -z "${ANSHIN_BUILD_CHECK_CALLER:-}" &&
      -f "$ANSHIN_GOVERNANCE_ROOT/sh/change_check.py" && -f "$ANSHIN_GOVERNANCE_ROOT/sh/release_bundle.py" ]]; then
  exec python3 -B "$ROOT_DIR/scripts/document_governance_portable.py" --repository-root "$ROOT_DIR" --automatic-check "$@"
fi
if [[ "${1:-}" == "--print-plan" ]]; then
  shift
  [[ "${1:-}" == "--" ]] && shift
  python3 scripts/document_governance_portable.py \
    --repository-root "$ROOT_DIR" --build-check-plan -- "$@"
  exit $?
fi
if [[ "${1:-}" == "--auto" && "${2:-}" == "--plan" ]]; then
  [[ $# -eq 3 || ( $# -eq 5 && "${4:-}" == "--result" ) ]] || {
    echo "[build_check] ERROR: --auto --plan requires a plan and optional result path" >&2
    exit 2
  }
  DISTRIBUTION_PLAN_PATH="$3"
  DISTRIBUTION_RESULT_PATH="${5:-${ANSHIN_BUILD_CHECK_RESULT_PATH:-}}"
  DISTRIBUTION_RESULT_WRITTEN=0
  DISTRIBUTION_RESULT_ATTEMPTED=0
  DISTRIBUTION_FAILED_CHECK_IDS=()
  DISTRIBUTION_TIMING_TOKEN="$(python3 scripts/document_governance_portable.py --repository-root "$ROOT_DIR" --timing-plan "$DISTRIBUTION_PLAN_PATH" --timing-start build.canonical)" || true
  # Match Core native: the repository-owned Poetry carrier intentionally uses
  # interpreter word splitting; all plan/result/data arguments remain quoted.
  verify_core_execution_inputs() {
    local final_selection
    if [[ "$1" == "0" ]]; then
      CORE_TERMINAL_ARGS=(--repository-root "$ROOT_DIR" --build-check-execution-selection "$DISTRIBUTION_PLAN_PATH" --expected-check-inputs-sha256 "$DISTRIBUTION_CHECK_INPUTS_SHA256")
      for completed_id in "${DISTRIBUTION_COMPLETED_CHECK_IDS[@]:-}"; do
        [[ -n "$completed_id" ]] && CORE_TERMINAL_ARGS+=(--completed-check "$completed_id")
      done
      ${PYTHON_BIN:-python3} scripts/document_governance_portable.py "${CORE_TERMINAL_ARGS[@]}" >/dev/null
      return $?
    fi
    final_selection="$(${PYTHON_BIN:-python3} scripts/document_governance_portable.py --repository-root "$ROOT_DIR" --build-check-execution-selection "$DISTRIBUTION_PLAN_PATH")" || return $?
    ${PYTHON_BIN:-python3} -c 'import json,sys; current=json.loads(sys.argv[1])["inputs_sha256"]; sys.exit(0 if current == sys.argv[2] else "[build_check:auto] ERROR: quality execution inputs changed during verification")' "$final_selection" "$DISTRIBUTION_CHECK_INPUTS_SHA256"
  }
  write_distribution_failure_result() {
    local distribution_rc=$?
    local distribution_result_attempted="${DISTRIBUTION_RESULT_ATTEMPTED:-0}"
    if [[ "${DISTRIBUTION_CORE_STORED_PLAN:-0}" == "1" && -z "${DISTRIBUTION_CHECK_INPUTS_SHA256:-}" ]]; then
      printf '%s\\n' "[build_check:auto] ERROR: execution inputs were not captured before verification" >&2
      [[ $distribution_rc -ne 0 ]] || distribution_rc=1
    fi
    if [[ "${DISTRIBUTION_CORE_STORED_PLAN:-0}" == "1" && -n "${DISTRIBUTION_CHECK_INPUTS_SHA256:-}" && -z "${DISTRIBUTION_RESULT_PATH:-}" ]]; then
      verify_core_execution_inputs "$distribution_rc" || {
        local input_rc=$?
        [[ $distribution_rc -ne 0 ]] || distribution_rc=$input_rc
      }
    fi
    if [[ $distribution_rc -eq 0 && "${DISTRIBUTION_CORE_STORED_PLAN:-0}" == "1" && "$DISTRIBUTION_RESULT_WRITTEN" -eq 0 ]]; then
      if [[ "$(git write-tree)" != "$AUTO_INDEX_TREE" ]] || ! git diff --quiet -- || [[ -n "$(git ls-files --others --exclude-standard)" ]]; then
        distribution_rc=1
      elif [[ -n "${DISTRIBUTION_RESULT_PATH:-}" ]]; then
        distribution_result_attempted=1
        DISTRIBUTION_SUCCESS_ARGS=(--repository-root "$ROOT_DIR")
        for completed_id in "${DISTRIBUTION_COMPLETED_CHECK_IDS[@]:-}"; do
          [[ -n "$completed_id" ]] && DISTRIBUTION_SUCCESS_ARGS+=(--completed-check "$completed_id")
        done
        ${PYTHON_BIN:-python3} scripts/document_governance_portable.py \
          "${DISTRIBUTION_SUCCESS_ARGS[@]}" \
          --expected-check-inputs-sha256 "$DISTRIBUTION_CHECK_INPUTS_SHA256" \
          --write-build-check-result "$DISTRIBUTION_PLAN_PATH" "$DISTRIBUTION_RESULT_PATH" passed || distribution_rc=$?
        [[ $distribution_rc -ne 0 ]] || DISTRIBUTION_RESULT_WRITTEN=1
      fi
    fi
    if [[ $distribution_rc -ne 0 && -n "${DISTRIBUTION_RESULT_PATH:-}" && "$DISTRIBUTION_RESULT_WRITTEN" -eq 0 && "$distribution_result_attempted" -eq 0 ]]; then
      # Keep the argv non-empty so Bash 3 with nounset can expand it safely
      # even when no optional completed/failed check arguments exist.
      DISTRIBUTION_FAILURE_ARGS=(--repository-root "$ROOT_DIR")
      for completed_id in "${DISTRIBUTION_COMPLETED_CHECK_IDS[@]:-}"; do
        [[ -n "$completed_id" ]] && DISTRIBUTION_FAILURE_ARGS+=(--completed-check "$completed_id")
      done
      if [[ ${#DISTRIBUTION_FAILED_CHECK_IDS[@]} -gt 0 ]]; then
        for failed_id in "${DISTRIBUTION_FAILED_CHECK_IDS[@]}"; do DISTRIBUTION_FAILURE_ARGS+=(--failed-check "$failed_id"); done
      elif [[ -n "${DISTRIBUTION_CURRENT_CHECK_ID:-}" ]]; then DISTRIBUTION_FAILURE_ARGS+=(--failed-check "$DISTRIBUTION_CURRENT_CHECK_ID"); fi
      if [[ "${DISTRIBUTION_CORE_STORED_PLAN:-0}" == "1" ]]; then
        if [[ -n "${DISTRIBUTION_CHECK_INPUTS_SHA256:-}" ]]; then
          DISTRIBUTION_FAILURE_ARGS+=(--expected-check-inputs-sha256 "$DISTRIBUTION_CHECK_INPUTS_SHA256")
          ${PYTHON_BIN:-python3} scripts/document_governance_portable.py "${DISTRIBUTION_FAILURE_ARGS[@]}" --write-build-check-result "$DISTRIBUTION_PLAN_PATH" "$DISTRIBUTION_RESULT_PATH" failed || true
        fi
      else
        if [[ -n "${DISTRIBUTION_EXECUTION_SELECTION:-}" ]]; then
          DISTRIBUTION_FAILURE_ARGS+=(--expected-check-inputs-sha256 "$(node -e 'console.log(JSON.parse(process.argv[1]).inputs_sha256 || "")' "$DISTRIBUTION_EXECUTION_SELECTION")")
        fi
        python3 scripts/document_governance_portable.py \
          "${DISTRIBUTION_FAILURE_ARGS[@]}" \
          --write-build-check-result "$DISTRIBUTION_PLAN_PATH" "$DISTRIBUTION_RESULT_PATH" failed \
          >/dev/null 2>&1 || true
      fi
    fi
    if [[ $distribution_rc -eq 0 && "${DISTRIBUTION_CORE_STORED_PLAN:-0}" == "1" ]]; then
      printf '%s\\n' "[build_check] OK mode=--auto"
    fi
    python3 scripts/document_governance_portable.py --repository-root "$ROOT_DIR" --timing-end "${DISTRIBUTION_CHECK_TOKEN:-}" "$distribution_rc" || true
    python3 scripts/document_governance_portable.py --repository-root "$ROOT_DIR" --timing-end "${DISTRIBUTION_TIMING_TOKEN:-}" "$distribution_rc" || true
    exit "$distribution_rc"
  }
  trap write_distribution_failure_result EXIT
  DISTRIBUTION_PROFILE="$(python3 scripts/document_governance_portable.py \
    --repository-root "$ROOT_DIR" --build-check-plan-profile "$3")"
  if [[ "$DISTRIBUTION_PROFILE" == "document-distribution" ]]; then
{distribution_candidate_start}    set -- --document-distribution
{native_plan_branch}
  else
    DISTRIBUTION_EXECUTOR_ARGS=(--repository-root "$ROOT_DIR" --timing-parent "${DISTRIBUTION_TIMING_TOKEN:-}" --execute-build-check-plan "$3")
    if [[ -n "${DISTRIBUTION_RESULT_PATH:-}" ]]; then
      # The executor owns actual completion/failure evidence in this process.
      # Do not synthesize another result if it rejects drift or is interrupted.
      DISTRIBUTION_RESULT_ATTEMPTED=1
      DISTRIBUTION_EXECUTOR_ARGS+=(--execution-result "$DISTRIBUTION_RESULT_PATH")
    fi
    python3 scripts/document_governance_portable.py "${DISTRIBUTION_EXECUTOR_ARGS[@]}"
    [[ -z "${DISTRIBUTION_RESULT_PATH:-}" ]] || DISTRIBUTION_RESULT_WRITTEN=1
    python3 scripts/document_governance_portable.py --repository-root "$ROOT_DIR" --timing-end "${DISTRIBUTION_TIMING_TOKEN:-}" 0 || true
    trap - EXIT
    echo "[build_check] OK profile=$DISTRIBUTION_PROFILE"
    exit 0
  fi
fi
# /anshin-quality-plan-handoff:v1
# anshin-document-distribution-profile:v1
if [[ "${1:-}" == "--document-distribution" ]]; then
  [[ $# -eq 1 ]] || { echo "[build_check] ERROR: distribution mode accepts no paths" >&2; exit 2; }
  DISTRIBUTION_SELECTION="$(bash scripts/run_document_governance_guard.sh --build-check-profile)"
  read -r DISTRIBUTION_PROFILE DISTRIBUTION_BASE DISTRIBUTION_TARGET DISTRIBUTION_HEAD DISTRIBUTION_INPUT <<< "$DISTRIBUTION_SELECTION"
  [[ "$DISTRIBUTION_PROFILE" == "document-distribution" ]] || {
    echo "[build_check] ERROR: actual changes require the normal repository profile" >&2
    exit 2
  }
  git diff --no-ext-diff --no-textconv --check "$DISTRIBUTION_BASE...HEAD" --
  git diff --no-ext-diff --no-textconv --cached --check --
  git diff --no-ext-diff --no-textconv --check --
  for script in scripts/build_check.sh scripts/run_document_governance_guard.sh scripts/test_document_governance_guard.sh; do
    bash -n "$script" || exit $?
  done
  bash scripts/run_document_governance_guard.sh --with-portable-self-test
  [[ "$(bash scripts/run_document_governance_guard.sh --build-check-profile)" == "$DISTRIBUTION_SELECTION" ]] || {
    echo "[build_check] ERROR: distribution inputs changed during verification" >&2
    exit 1
  }
{distribution_candidate_finish}  if [[ -n "${DISTRIBUTION_RESULT_PATH:-}" ]]; then
    python3 scripts/document_governance_portable.py \
      --repository-root "$ROOT_DIR" \
      --write-build-check-result "$DISTRIBUTION_PLAN_PATH" "$DISTRIBUTION_RESULT_PATH" passed
    DISTRIBUTION_RESULT_WRITTEN=1
  fi
  python3 scripts/document_governance_portable.py --repository-root "$ROOT_DIR" --timing-end "${DISTRIBUTION_TIMING_TOKEN:-}" 0 || true
  trap - EXIT
  echo "[build_check] OK profile=document-distribution"
  exit 0
fi
# /anshin-document-distribution-profile:v1
"""
DISTRIBUTION_AGENTS_ADAPTER = """
## Checker配布の限定検査

文書checkerの配布と定型adapterだけの変更は、`anshin.governance.document-management`の10.2に従い、repository-local planを一度生成し、`bash scripts/build_check.sh --auto --plan <path>`へ渡す。それ以外の変更ではrepository固有の通常selectorを維持する。専用profileが不適格を返した場合は検査を省略せず、通常の変更範囲検査へ戻す。
"""
LEGACY_DISTRIBUTION_AGENTS_ADAPTER = """
## Checker配布の限定検査

文書checkerの配布と定型adapterだけの変更は、`anshin.governance.document-management`の10.2に従い、`bash scripts/build_check.sh --document-distribution`をcanonical検査とする。それ以外の変更では本書の通常fast/full条件を維持する。専用profileが不適格を返した場合は検査を省略せず、通常の変更範囲検査へ戻す。
"""
WORKSPACE_ROOT_EXPLANATION = "本書のcommand例で使う`WORKSPACE_ROOT`は、対象repositoryを置く親directoryとして利用環境で設定する。repository名付きのcommand pathはこのrootから解決し、実行directoryに依存しない。"
DISTRIBUTION_HOOK_PATH = ".githooks/pre-commit"
DISTRIBUTION_HOOK_ADAPTER = """
# anshin-document-distribution-hook:v1
distribution_repo_root="$(git rev-parse --show-toplevel)"
distribution_selection="$(bash scripts/run_document_governance_guard.sh --build-check-profile)"
if [[ "$distribution_selection" == document-distribution\\ * ]]; then
  distribution_plan="$(mktemp "${TMPDIR:-/tmp}/anshin-document-plan.XXXXXX")"
  python3 scripts/document_governance_portable.py \
    --repository-root "$distribution_repo_root" --build-check-plan > "$distribution_plan"
  chmod 600 "$distribution_plan"
  if bash scripts/build_check.sh --auto --plan "$distribution_plan"; then
    rm -f "$distribution_plan"
    exit 0
  else
    distribution_rc=$?
    rm -f "$distribution_plan"
    exit "$distribution_rc"
  fi
fi
# /anshin-document-distribution-hook:v1
"""
AI_POLICY_REQUIRED_TEXT = (
    AI_POLICY_DOC_ID,
    "実際の業務経路による結合テスト",
    "自動回帰テストへ固定",
    "独立AI review",
    "prompt injection",
)
DOC_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]+$")
DOMAIN_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
MARKDOWN_LINK_PATTERN = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")

# Inspect source text, including code fences and reference-style links.
# Runtime server paths and HTTP routes are not repository references.
ABSOLUTE_SOURCE_PATH_PATTERN = re.compile(
    r"""(?<![A-Za-z0-9_./>~])(?:[A-Za-z]:[\\/]|\\\\|/)[^\s`<>\[\]()"'、。）」|]*"""
)
FILE_URI_PATTERN = re.compile(
    r"""file://[^\s`<>\[\]()"'、。）」|]+""",
    re.IGNORECASE,
)
QUOTED_FILE_URI_PATTERN = re.compile(
    r"""(?P<quote>[`"'])(?P<path>file://.*?)(?P=quote)""",
    re.IGNORECASE,
)
QUOTED_ABSOLUTE_PATH_PATTERN = re.compile(
    r"""(?P<quote>[`"'])(?P<path>(?:file://)?(?:[A-Za-z]:[\\/]|\\\\|/).*?)(?P=quote)""",
    re.IGNORECASE,
)
REPOSITORY_NAMES = (
    "anshin",
    "anshin-ads-monorepo",
    "anshin-attendance-kiosk",
    "anshin-auth",
    "anshin-backend",
    "anshin-corporate-strategy",
    "anshin-customer-mobile",
    "anshin-docs",
    "anshin-frontend-mobile",
    "anshin-frontend-monorepo",
    "anshin-helper-service",
    "anshin-operations-platform",
    "anshin-phone-backend",
    "anshin-phone-infra",
    "anshin-study-backend",
    "anshin-study-infra",
    "anshin-vulnediag-backend",
    "anshin-vulnediag-infra",
    "anshin-www",
    "anshin.care",
)
REPOSITORY_COMPONENT_PATTERN = re.compile(
    r"(?:^|/)(?:"
    + "|".join(map(re.escape, REPOSITORY_NAMES))
    + r"|anshin[a-z0-9_.-]*worktree[a-z0-9_.-]*)(?:/|$)",
    re.IGNORECASE,
)
WINDOWS_UNC_REPOSITORY_PATH_PATTERN = re.compile(
    r"""(?<![A-Za-z0-9_.])(?:[A-Za-z]:[\\/]|\\\\)"""
    r"""(?:[^\\/`<>\[\]()"'、。）」|\r\n]+[\\/])*"""
    r"""(?:"""
    + "|".join(map(re.escape, REPOSITORY_NAMES))
    + r"""|anshin[a-z0-9_.-]*worktree[a-z0-9_.-]*)(?=[\\/]|$)""",
    re.IGNORECASE,
)
POSIX_SPACED_REPOSITORY_PATH_PATTERN = re.compile(
    r"""(?<![A-Za-z0-9_./>~])/(?=[^=`<>\[\]()"'、。）」|,\r\n]*[ \t])"""
    r"""(?:[^/=`<>\[\]()"'、。）」|,\r\n]*[^\s/=`<>\[\]()"'、。）」|,\r\n]/)*"""
    r"""(?:"""
    + "|".join(map(re.escape, REPOSITORY_NAMES))
    + r"""|anshin[a-z0-9_.-]*worktree[a-z0-9_.-]*)(?=/|[ =\t`<>\[\]()"'、。）」|,]|$)"""
    r"""(?:/[^ =\t`<>\[\]()"'、。）」|,\r\n]+)*""",
    re.IGNORECASE,
)
SPACED_FILE_URI_REPOSITORY_PATH_PATTERN = re.compile(
    r"""file://(?=[^`<>\[\]()"'、。）」|,\r\n]*[ \t])"""
    r"""[^`<>\[\]()"'、。）」|,\r\n]*?"""
    r"""(?:"""
    + "|".join(map(re.escape, REPOSITORY_NAMES))
    + r"""|anshin[a-z0-9_.-]*worktree[a-z0-9_.-]*)(?=[/\\]|[ =\t`<>\[\]()"'、。）」|,]|$)"""
    r"""(?:[/\\][^ =\t`<>\[\]()"'、。）」|,\r\n]+)*""",
    re.IGNORECASE,
)
# Fixed server installation namespaces; nested clone/checkouts remain forbidden.
DEPLOYMENT_ROOT_PREFIXES = tuple(
    namespace + name + "/"
    for namespace in ("/etc/", "/var/lib/", "/var/log/", "/opt/", "/ops/")
    for name in REPOSITORY_NAMES
)
FIXED_RUNTIME_PREFIXES = (
    "/etc/anshin/",
    "/var/lib/anshin/",
    "/var/log/anshin/",
    "/opt/anshin/",
    "/opt/anshin-auth/",
    "/opt/anshin-vulnediag-infra/",
    "/usr/local/libexec/anshin/",
    "/opt/keycloak/themes/",
    "/srv/anshin-auth/postgres/",
    "/srv/anshin-backups/",
    "/srv/anshin-container-runtime/",
    "/mnt/anshin-auth-offhost/",
)
SERVER_HOME_RUNTIME_PREFIXES = ("/home/ubuntu/logs/", "/home/ubuntu/dump/")

WEB_ROUTE_PREFIXES = (
    "/login/",
    "/realms/",
    "/api/",
    "/docs/",
    "/assets/",
    "/static/",
    "/healthz",
    "/readyz",
    "/dependencyz",
)
KEYCLOAK_ASSET_ROUTE_PATTERN = re.compile(
    r"^/resources/(?:<cache-key>|[a-z0-9._-]+)/login/[a-z0-9._-]+(?:/|$)",
    re.IGNORECASE,
)
HTTP_OPERATION_PATTERN = r"GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS|TRACE"
HTTP_METHOD_ROUTE_CONTEXT = re.compile(
    rf"""(?:^|[\s|])[`"']?(?:{HTTP_OPERATION_PATTERN})[`"']?"""
    r"""\s+(?:[`"']\s*)?$""",
    re.IGNORECASE,
)
HTTP_METHOD_TABLE_BEFORE_ROUTE_CONTEXT = re.compile(
    rf"""(?:^|\|)\s*[`"']?(?:{HTTP_OPERATION_PATTERN})[`"']?"""
    r"""\s*\|\s*(?:[`"']\s*)?$""",
    re.IGNORECASE,
)
HTTP_METHOD_TABLE_AFTER_ROUTE_CONTEXT = re.compile(
    rf"""^[`"']?\s*\|\s*[`"']?(?:{HTTP_OPERATION_PATTERN})""" r"""[`"']?\s*(?:\||$)""",
    re.IGNORECASE,
)
API_PATH_KEY_PATTERN = re.compile(
    r"""^\s*(?P<quote>["']?)(?P<path>/[^\s`"']+?)(?P=quote)\s*:\s*(?:\{\s*)?(?:#.*)?$"""
)
INLINE_API_OPERATION_PATH_PATTERN = re.compile(
    r"""^\s*(?P<quote>["']?)(?P<path>/[^\s`"']+?)(?P=quote)\s*:\s*\{\s*"""
    rf"""(?P<operation_quote>["']?)(?:{HTTP_OPERATION_PATTERN})(?P=operation_quote)\s*:""",
    re.IGNORECASE,
)
API_OPERATION_KEY_PATTERN = re.compile(
    rf"""^(?P<indent>[ \t]+)(?P<quote>["']?)(?:{HTTP_OPERATION_PATTERN})"""
    r"""(?P=quote)\s*:(?:\s|$)""",
    re.IGNORECASE,
)


def _normalized_source_path(value: str) -> str:
    path = unquote(value)
    path = re.sub(r"^file://(?:[^/\s]+)?(?=/)", "", path, flags=re.IGNORECASE)
    path = path.replace("\\", "/")
    if re.match(r"^/[A-Za-z]:/", path):
        path = path[1:]
    return path


def _is_fixed_runtime_path(path: str) -> bool:
    lower = path.lower()
    for prefix in sorted(
        FIXED_RUNTIME_PREFIXES + DEPLOYMENT_ROOT_PREFIXES,
        key=len,
        reverse=True,
    ):
        root = prefix.rstrip("/")
        if lower == root:
            return True
        if not lower.startswith(prefix):
            continue
        remainder = path[len(prefix) :]
        if prefix == "/opt/keycloak/themes/":
            owner, separator, nested = remainder.partition("/")
            if owner.lower() == "anshin":
                return (
                    not separator
                    or REPOSITORY_COMPONENT_PATTERN.search(f"/{nested}") is None
                )
        return REPOSITORY_COMPONENT_PATTERN.search(f"/{remainder}") is None
    return False


def _is_http_method_route(source: str, start: int, end: int) -> bool:
    return (
        HTTP_METHOD_ROUTE_CONTEXT.search(source[:start]) is not None
        or HTTP_METHOD_TABLE_BEFORE_ROUTE_CONTEXT.search(source[:start]) is not None
        or HTTP_METHOD_TABLE_AFTER_ROUTE_CONTEXT.search(source[end:]) is not None
    )


def _is_route_candidate(value: str, path: str) -> bool:
    return value.startswith("/") and not value.startswith("//") and path.startswith("/")


def _is_api_operation_path(source_lines: list[str], index: int, path: str) -> bool:
    inline_path = INLINE_API_OPERATION_PATH_PATTERN.match(source_lines[index])
    if inline_path is not None and path.rstrip(":") == inline_path.group("path"):
        return True
    path_key = API_PATH_KEY_PATTERN.match(source_lines[index])
    if path_key is None or path.rstrip(":") != path_key.group("path"):
        return False
    path_indent = len(source_lines[index]) - len(source_lines[index].lstrip(" \t"))
    for following in source_lines[index + 1 :]:
        if not following.strip() or following.lstrip().startswith("#"):
            continue
        operation = API_OPERATION_KEY_PATTERN.match(following)
        return operation is not None and len(operation.group("indent")) > path_indent
    return False


def _is_explicit_web_route(path: str) -> bool:
    return path.lower().startswith(WEB_ROUTE_PREFIXES) or (
        KEYCLOAK_ASSET_ROUTE_PATTERN.match(path) is not None
    )


def nonportable_markdown_path_lines(text: str) -> list[int]:
    lines = []
    source_lines = text.splitlines()
    for index, line in enumerate(source_lines):
        number = index + 1
        source = re.sub(r"https?://[^\s<>`]+", "", line, flags=re.IGNORECASE)
        extracted_paths: list[tuple[str, int, int]] = []

        def remember_quoted_path(
            match: re.Match[str], paths: list[tuple[str, int, int]] = extracted_paths
        ) -> str:
            paths.append((match.group("path"), match.start("path"), match.end("path")))
            return " " * len(match.group())

        def remember_unquoted_path(
            match: re.Match[str], paths: list[tuple[str, int, int]] = extracted_paths
        ) -> str:
            paths.append((match.group(), match.start(), match.end()))
            return " " * len(match.group())

        source = QUOTED_FILE_URI_PATTERN.sub(remember_quoted_path, source)
        source = SPACED_FILE_URI_REPOSITORY_PATH_PATTERN.sub(
            remember_unquoted_path, source
        )
        source = FILE_URI_PATTERN.sub(remember_unquoted_path, source)
        source = unquote(source)
        source = re.sub(
            r"""\$(?:\{[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z_][A-Za-z0-9_]*)["']?(?=/)""",
            "PORTABLE_ROOT",
            source,
        )
        source = QUOTED_ABSOLUTE_PATH_PATTERN.sub(remember_quoted_path, source)
        if WINDOWS_UNC_REPOSITORY_PATH_PATTERN.search(source):
            lines.append(number)
            continue
        candidates = (
            extracted_paths
            + [
                (match.group(), match.start(), match.end())
                for match in POSIX_SPACED_REPOSITORY_PATH_PATTERN.finditer(source)
                if re.search(r"[ \t]", match.group())
            ]
            + [
                (match.group(), match.start(), match.end())
                for match in ABSOLUTE_SOURCE_PATH_PATTERN.finditer(source)
            ]
        )
        for value, start, end in candidates:
            path = _normalized_source_path(value)
            lower = path.lower()
            route_candidate = _is_route_candidate(value, path)
            if route_candidate and (
                _is_http_method_route(source, start, end)
                or _is_api_operation_path(source_lines, index, path)
            ):
                continue
            if (
                _is_fixed_runtime_path(path)
                or (route_candidate and _is_explicit_web_route(path))
                or re.match(r"^[a-z]:/(?:windows|runtime)/", lower)
            ):
                continue
            personal_root = path.startswith("/Users/") or lower.startswith(
                ("/srv/codex/", "/workspace/", "/workspaces/")
            )
            personal_home = (
                lower.startswith("/home/")
                and lower not in {"/home/", "/home/ms-a2-1"}
                and not any(
                    lower == prefix.rstrip("/") or lower.startswith(prefix)
                    for prefix in SERVER_HOME_RUNTIME_PREFIXES
                )
            )
            if lower.startswith("/home/ubuntu/dump_"):
                personal_home = False
            windows_home = bool(re.match(r"^[a-z]:/users/", lower))
            repository_path = bool(REPOSITORY_COMPONENT_PATTERN.search(path))
            if personal_root or personal_home or windows_home or repository_path:
                lines.append(number)
                break
    return lines


def validate_repository_markdown_paths(
    repository_root: Path, errors: list[str]
) -> None:
    result = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--"],
        cwd=repository_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        errors.append("cannot enumerate repository Markdown paths")
        return
    for name in sorted(set(result.stdout.split("\0")) - {""}):
        path = repository_root / name
        if path.suffix.lower() not in {".md", ".markdown", ".mdx"}:
            continue
        if not path.is_symlink() and not path.is_file():
            continue
        try:
            # Check a symlink target reference without following it outside Git.
            source = (
                str(path.readlink())
                if path.is_symlink()
                else path.read_text(encoding="utf-8")
            )
        except (OSError, UnicodeError) as exc:
            errors.append(f"{name}: cannot read Markdown: {exc}")
            continue
        for number in nonportable_markdown_path_lines(source):
            errors.append(
                f"{name}:{number}: local absolute repository path is forbidden; "
                "use a repository-prefixed path or a runtime root variable"
            )


SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"),
)
RETIRED_SOURCE_DOCS_LITERAL_PATTERN = re.compile(r"(?m)^[ \t]*source_docs[ \t]*:")
SOURCE_TEMPLATE_SUFFIXES = {".cjs", ".js", ".mjs", ".py", ".sh", ".ts", ".tsx"}
REQUIRED_METADATA = {
    "schema_version",
    "doc_id",
    "title",
    "domain",
    "document_kind",
    "scope",
    "product",
    "owner",
    "authority",
    "status",
    "risk_level",
    "source_doc_ids",
    "consumers",
    "code_paths",
    "contract_paths",
    "test_paths",
    "last_reviewed",
    "review_interval_days",
    "sensitivity",
}
LIST_METADATA = {
    "source_doc_ids",
    "consumers",
    "code_paths",
    "contract_paths",
    "test_paths",
    "generated_artifacts",
    "reviewed_by",
    "approved_by",
}
ALLOWED_KINDS = {
    "spec",
    "index",
    "template",
    "decision",
    "runbook",
    "plan",
    "status",
    "evidence",
    "reference",
    "generated",
}
ALLOWED_SCOPES = {"organization", "repository", "product", "app", "component"}
ALLOWED_AUTHORITIES = {"canonical", "reference", "generated", "derived", "evidence"}
ALLOWED_STATUSES = {"inventory", "draft", "review", "active", "deprecated", "retired"}
ALLOWED_PLAN_STATES = {
    "needs-review",
    "proposed",
    "approved",
    "in-progress",
    "completed",
    "cancelled",
}
ALLOWED_RISKS = {"low", "normal", "high", "critical"}
ALLOWED_SENSITIVITY = {"public", "internal", "restricted"}
FORBIDDEN_GITHUB_ACTIONS_QUALITY_COMMANDS = (
    "build_check.sh",
    "run_document_governance_guard.sh",
)
ALLOWED_GITHUB_ACTIONS_WORKFLOWS = {
    "backend-image.yml": "docker/build-push-action@",
    "backend-image.yaml": "docker/build-push-action@",
    "deploy-production.yml": "sh/release_workflow.py run",
    "deploy-production.yaml": "sh/release_workflow.py run",
    "production-image.yml": "docker/build-push-action@",
    "production-image.yaml": "docker/build-push-action@",
}


def validate_ai_policy_contract(
    repository_root: Path, metadata: dict[str, Any], errors: list[str]
) -> None:
    if metadata.get("required_ai_policy_marker") != AI_POLICY_MARKER:
        errors.append("contract metadata has an invalid AI policy marker")
    if metadata.get("required_ai_policy_doc_id") != AI_POLICY_DOC_ID:
        errors.append("contract metadata has an invalid AI policy doc_id")

    candidates = {repository_root / "AGENTS.md"}
    completed = subprocess.run(
        ["git", "ls-files", "*AGENTS.md"],
        cwd=repository_root,
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        errors.append("cannot discover tracked AGENTS.md files")
        return
    candidates.update(repository_root / line for line in completed.stdout.splitlines())
    opening = f"<!-- {AI_POLICY_MARKER} -->"
    closing = f"<!-- /{AI_POLICY_MARKER} -->"
    for path in sorted(candidates):
        relative = path.relative_to(repository_root)
        if not path.is_file():
            errors.append(f"{relative}: required AI agent entry is missing")
            continue
        text = path.read_text(encoding="utf-8")
        if text.count(opening) != 1 or text.count(closing) != 1:
            errors.append(
                f"{relative}: AI-driven development policy marker is missing "
                "or duplicated"
            )
            continue
        block = text.split(opening, 1)[1].split(closing, 1)[0]
        expected_hash = metadata.get("ai_policy_block_sha256")
        if (
            expected_hash is not None
            and hashlib.sha256(block.encode("utf-8")).hexdigest() != expected_hash
        ):
            errors.append(
                f"{relative}: AI policy differs from the common canonical distribution"
            )
        missing = [value for value in AI_POLICY_REQUIRED_TEXT if value not in block]
        if missing:
            errors.append(
                f"{relative}: AI-driven development policy block is incomplete: "
                + ", ".join(missing)
            )


def validate_build_check_contract(
    repository_root: Path, metadata: dict[str, Any], errors: list[str]
) -> None:
    if metadata.get("required_build_check_marker") != BUILD_CHECK_MARKER:
        errors.append("contract metadata has an invalid build check marker")
    if metadata.get("required_build_check_command") != BUILD_CHECK_COMMAND:
        errors.append("contract metadata has an invalid document guard command")

    build_check = repository_root / "scripts/build_check.sh"
    if not build_check.is_file():
        errors.append("repository has no scripts/build_check.sh")
        return
    text = build_check.read_text(encoding="utf-8")
    if BUILD_CHECK_MARKER not in text:
        errors.append(
            "scripts/build_check.sh is missing the document governance marker"
        )
    executable_lines = {
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    guard_commands = {
        BUILD_CHECK_COMMAND,
        f"{BUILD_CHECK_COMMAND} --with-portable-self-test",
    }
    if executable_lines.isdisjoint(guard_commands):
        errors.append(
            "scripts/build_check.sh does not invoke the document governance guard"
        )
    if QUALITY_PLAN_MARKER not in text or "--auto" not in text or "--plan" not in text:
        errors.append(
            "scripts/build_check.sh does not expose the required quality plan handoff"
        )


def validate_github_actions_usage(repository_root: Path, errors: list[str]) -> None:
    """Keep repository quality checks local and outside GitHub-hosted runners."""
    workflows = repository_root / ".github/workflows"
    if not workflows.is_dir():
        return
    for path in sorted((*workflows.glob("*.yml"), *workflows.glob("*.yaml"))):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        required_signature = ALLOWED_GITHUB_ACTIONS_WORKFLOWS.get(path.name)
        relative = path.relative_to(repository_root)
        if required_signature is None:
            errors.append(
                f"{relative}: GitHub Actions workflow is outside the absolute "
                "production image/deploy allowlist"
            )
        elif required_signature not in text.lower():
            errors.append(
                f"{relative}: allowed GitHub Actions workflow is missing its "
                f"production release signature: {required_signature}"
            )
        if re.search(r"(?m)^\s+(?:pull_request|schedule):", text):
            errors.append(
                f"{relative}: pull_request/schedule GitHub Actions triggers "
                "are forbidden"
            )
        lines = text.splitlines()
        for line_number, line in enumerate(lines, start=1):
            stripped = line.lstrip()
            if not stripped or stripped.startswith("#"):
                continue
            command = next(
                (
                    value
                    for value in FORBIDDEN_GITHUB_ACTIONS_QUALITY_COMMANDS
                    if value in line
                ),
                None,
            )
            if command is None:
                continue
            errors.append(
                f"{relative}:{line_number}: GitHub Actions must not invoke {command}; "
                "run repository quality checks locally before commit/push"
            )


def validate_retired_metadata_templates(
    repository_root: Path, errors: list[str]
) -> None:
    """Reject retired frontmatter literals before a generator can recreate them."""
    excluded_parts = {
        ".git",
        ".next",
        "build",
        "coverage",
        "dist",
        "node_modules",
        "vendor",
    }
    for path in repository_root.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(repository_root)
        if excluded_parts.intersection(relative.parts):
            continue
        is_agent_instruction = path.name == "AGENTS.md"
        is_root_readme = relative == Path("README.md")
        is_source_template = (
            "scripts" in relative.parts
            and path.suffix.lower() in SOURCE_TEMPLATE_SUFFIXES
        )
        if not (is_agent_instruction or is_root_readme or is_source_template):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        if is_agent_instruction:
            match = re.search(r"\bsource_docs\b", text)
        else:
            match = RETIRED_SOURCE_DOCS_LITERAL_PATTERN.search(text)
        if match is None:
            continue
        line = text.count("\n", 0, match.start()) + 1
        errors.append(
            f"{relative}:{line}: retired source_docs metadata template/instruction; "
            "use source_doc_ids and store referenced frontmatter doc_id values only"
        )


ALLOWED_TOP_LEVEL = {
    "_governance",
    "changes",
    "decisions",
    "evidence",
    "generated",
    "plans",
    "references",
    "runbooks",
    "specs",
    "status",
    "templates",
}
KIND_DIRECTORIES = {
    "decision": "decisions",
    "evidence": "evidence",
    "generated": "generated",
    "plan": "plans",
    "reference": "references",
    "runbook": "runbooks",
    "spec": "specs",
    "status": "status",
    "template": "templates",
}
FORBIDDEN_NAMES = {".DS_Store"}
FORBIDDEN_SUFFIXES = {
    ".bak",
    ".env",
    ".key",
    ".old",
    ".orig",
    ".p12",
    ".pem",
    ".pfx",
    ".sql",
}
SKIP_PARTS = {".git", ".venv", "node_modules", "vendor"}


class ContractError(Exception):
    pass


def distribution_git(repository_root: Path, *arguments: str) -> bytes:
    # Production callers only inspect Git. Use the same system Git as lifecycle
    # checks; write authority and integration remain with the guarded runner.
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    if os.environ.get("GIT_INDEX_FILE"):
        environment["GIT_INDEX_FILE"] = os.environ["GIT_INDEX_FILE"]
    result = subprocess.run(
        ["/usr/bin/git", "-C", str(repository_root), *arguments],
        env=environment,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise ContractError("cannot determine distribution profile from Git")
    return result.stdout


ADAPTER_SPEC_PREFIX = "# anshin-quality-plan-adapter-spec: "
GENERATED_HANDOFF_RE = re.compile(
    rb"\n?# anshin-quality-plan-handoff:v1\n.*?# /anshin-quality-plan-handoff:v1\n",
    re.DOTALL,
)
GENERATED_DISTRIBUTION_RE = re.compile(
    rb"\n?# anshin-document-distribution-profile:v1\n.*?# /anshin-document-distribution-profile:v1\n",
    re.DOTALL,
)
GENERATED_BUILD_BLOCKS_RE = re.compile(
    rb"\n?# anshin-quality-plan-handoff:v1\n.*?# /anshin-quality-plan-handoff:v1\n"
    rb"# anshin-document-distribution-profile:v1\n.*?# /anshin-document-distribution-profile:v1\n",
    re.DOTALL,
)
CORE_NATIVE_INIT_RE = re.compile(
    rb"# anshin-core-stored-plan-init:v1\n.*?# /anshin-core-stored-plan-init:v1\n",
    re.DOTALL,
)
CORE_NATIVE_COMPLETION_RE = re.compile(
    rb"# anshin-core-stored-plan-completion:v1\n.*?# /anshin-core-stored-plan-completion:v1\n",
    re.DOTALL,
)
CORE_NATIVE_EXECUTION_RE = re.compile(
    rb"# anshin-core-stored-plan-execution:v1\n.*?# /anshin-core-stored-plan-execution:v1\n",
    re.DOTALL,
)
CORE_NATIVE_SUCCESS_RE = re.compile(
    rb"# anshin-core-stored-plan-success:v1\n.*?# /anshin-core-stored-plan-success:v1\n",
    re.DOTALL,
)


def _strip_generated_build_blocks(base: bytes) -> bytes:
    base = GENERATED_BUILD_BLOCKS_RE.sub(b"\n", base)
    base = GENERATED_HANDOFF_RE.sub(b"\n", base)
    return GENERATED_DISTRIBUTION_RE.sub(b"\n", base)


def _strip_core_native_handoff(base: bytes) -> bytes:
    base = base.replace(
        b'--execute-business "${BUSINESS_CHECK_IDS[@]}" --timing-plan "${DISTRIBUTION_PLAN_PATH:-/dev/null}" --timing-parent "${DISTRIBUTION_TIMING_TOKEN:-}"',
        b'--execute-business "${BUSINESS_CHECK_IDS[@]}"',
    )
    # Frontend stored-plan shims retain the existing native commands as anchors.
    base = re.sub(
        rb"(?ms)^check_is_pending\(\) \{\n.*?^\}\n\n",
        b"",
        base,
    )
    base = base.replace(
        b"if check_is_pending root-local-quality-policy; then\n"
        b'  if [[ "${DISTRIBUTION_FRONTEND_STORED_PLAN:-0}" == "1" ]]; then DISTRIBUTION_CURRENT_CHECK_ID="root-local-quality-policy"; fi\n',
        b"",
    ).replace(
        b"PY\nfi\n\n# anshin-frontend-stored-plan-policy:v1\n",
        b"PY\n\n# anshin-frontend-stored-plan-policy:v1\n",
    )
    base = base.replace(b'    check_is_pending "$selected_id" || continue\n', b"")
    base = (
        base.replace(
            b"const selection = JSON.parse(process.argv[2]);\n"
            b"const completed = process.argv.slice(3).filter(Boolean);\n"
            b"const reused = selection.reuse_assignments.map(({ name }) => name);\n"
            b"const covered = [...completed, ...reused];\n"
            b"if (covered.length !== selected.length || new Set(covered).size !== covered.length ||\n"
            b"    !selected.every((id) => covered.includes(id)) ||\n"
            b"    completed.length !== selection.run_checks.length ||\n"
            b"    !selection.run_checks.every((id) => completed.includes(id))) {",
            b"const completed = process.argv.slice(2);\n"
            b"if (completed.length !== selected.length || new Set(completed).size !== completed.length ||\n"
            b"    !selected.every((id) => completed.includes(id))) {",
        )
        .replace(
            b'console.log(JSON.stringify({event: "build-check-coverage", selected, executed: completed, completed, reused}));',
            b'console.log(JSON.stringify({event: "build-check-coverage", selected, completed}));',
        )
        .replace(
            b'\' "$AUTO_PLAN_FILE" "$DISTRIBUTION_EXECUTION_SELECTION" "${DISTRIBUTION_COMPLETED_CHECK_IDS[@]:-}"',
            b'\' "$AUTO_PLAN_FILE" "${DISTRIBUTION_COMPLETED_CHECK_IDS[@]}"',
        )
    )
    front_init = b"""    AUTO_PLAN_FILE="$(mktemp)"
    trap 'rm -f "${AUTO_PLAN_FILE:-}"' EXIT
    node apps/anshin-frontend/scripts/select-build-check.js --root-quality-plan > "$AUTO_PLAN_FILE"
"""
    base = re.sub(
        rb"(?ms)^# anshin-frontend-stored-plan-init:v1\n.*?^# /anshin-frontend-stored-plan-init:v1\n",
        lambda _m: front_init,
        base,
    )

    def original_frontend_execution(match: re.Match[bytes]) -> bytes:
        if b"$selected_id" in match[0]:
            return b'      *) node apps/anshin-frontend/scripts/select-build-check.js --execute-root "$selected_id" ;;\n'
        command = re.search(
            rb'(?m)^( *)(?:node apps/anshin-frontend/scripts/select-build-check.js --execute-root|run_root_check) "\$root_check"\n',
            match[0],
        )
        if command is None:
            raise ContractError("Frontend native execution context anchor differs")
        return (
            command[1]
            + b'node apps/anshin-frontend/scripts/select-build-check.js --execute-root "$root_check"\n'
        )

    base = re.sub(
        rb"(?ms)^# anshin-frontend-stored-plan-execution:v1\n.*?^# /anshin-frontend-stored-plan-execution:v1\n",
        original_frontend_execution,
        base,
    )
    base = re.sub(
        rb"(?ms)^# anshin-frontend-stored-plan-(?:policy|success):v1\n.*?^# /anshin-frontend-stored-plan-(?:policy|success):v1\n",
        b"",
        base,
    )
    aggregates = base.count(b"# anshin-core-stored-plan-aggregate:v1")
    aggregate_ends = base.count(b"# /anshin-core-stored-plan-aggregate:v1")
    if aggregates or aggregate_ends:
        if aggregates != 2 or aggregate_ends != 2:
            raise ContractError("generated Core aggregate block count differs")
        base = re.sub(
            rb'(?ms)^# anshin-core-stored-plan-aggregate:v1\n.*?^  (run_(?:fast|full_static)_check "\$@")\n.*?^# /anshin-core-stored-plan-aggregate:v1\n',
            lambda match: b"  " + match[1] + b"\n",
            base,
        )
    marker_counts = {
        "initialization": (
            base.count(b"# anshin-core-stored-plan-init:v1"),
            base.count(b"# /anshin-core-stored-plan-init:v1"),
            1,
        ),
        "completion": (
            base.count(b"# anshin-core-stored-plan-completion:v1"),
            base.count(b"# /anshin-core-stored-plan-completion:v1"),
            0 if aggregates else 2,
        ),
        "execution": (
            base.count(b"# anshin-core-stored-plan-execution:v1"),
            base.count(b"# /anshin-core-stored-plan-execution:v1"),
            2,
        ),
        "success": (
            base.count(b"# anshin-core-stored-plan-success:v1"),
            base.count(b"# /anshin-core-stored-plan-success:v1"),
            1,
        ),
    }
    if any(begin or end for begin, end, _expected in marker_counts.values()):
        for name, (begin, end, expected) in marker_counts.items():
            if begin != expected or end != expected:
                raise ContractError(f"generated Core {name} block count differs")
    initialization = b'MODE="full"\nAUTO_ACTIVE=0\nAUTO_CHECK_IDS=()\n'
    execution = b'        "$PREFLIGHT_PYTHON" scripts/select_ai_targeted_tests.py --execution "$check_id"\n'
    success = b"printf '%s\\n' \"[build_check] OK\"\n"
    base = CORE_NATIVE_INIT_RE.sub(lambda _match: initialization, base)
    base = CORE_NATIVE_COMPLETION_RE.sub(lambda _match: b"", base)
    base = CORE_NATIVE_EXECUTION_RE.sub(lambda _match: execution, base)
    return CORE_NATIVE_SUCCESS_RE.sub(lambda _match: success, base)


def _adapter_spec_bytes(spec: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(_quality_plan_json(spec)).decode("ascii")


def _adapter_spec_from_build(build: bytes) -> dict[str, Any]:
    lines = build.decode("utf-8", errors="strict").splitlines()
    if sum(line.startswith(ADAPTER_SPEC_PREFIX) for line in lines) > 1:
        raise ContractError("build-check adapter metadata is duplicated")
    for raw_line in lines:
        if raw_line.startswith(ADAPTER_SPEC_PREFIX):
            try:
                value = json.loads(
                    base64.urlsafe_b64decode(
                        raw_line[len(ADAPTER_SPEC_PREFIX) :].encode("ascii")
                    )
                )
            except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
                raise ContractError("build-check adapter metadata is invalid") from exc
            legacy_keys = {
                "kind",
                "invocation",
                "selector",
                "plan_args",
                "execution_args",
            }
            if not isinstance(value, dict) or set(value) not in {
                frozenset(legacy_keys),
                frozenset(legacy_keys | {"dependencies"}),
            }:
                raise ContractError("build-check adapter metadata is invalid")
            if "dependencies" not in value:
                value["dependencies"] = [value["selector"]] if value["selector"] else []
            if value["dependencies"] != sorted(set(value["dependencies"])) or any(
                not isinstance(path, str)
                or not path
                or Path(path).is_absolute()
                or ".." in Path(path).parts
                for path in value["dependencies"]
            ):
                raise ContractError("build-check adapter metadata is invalid")
            return value
    raise ContractError("build-check adapter metadata is missing")


def _legacy_invocation(base_hook: bytes | None) -> list[str]:
    if base_hook is None:
        return []
    invocations: list[list[str]] = []
    for raw_line in base_hook.decode("utf-8", errors="strict").splitlines():
        line = raw_line.strip()
        if "scripts/build_check.sh" not in line or line.startswith("#"):
            continue
        try:
            words = shlex.split(line)
        except ValueError as exc:
            raise ContractError(
                "pre-commit build-check invocation is ambiguous"
            ) from exc
        if "--documents-only" in words or "--auto" in words:
            continue
        try:
            index = words.index("scripts/build_check.sh")
        except ValueError as exc:
            raise ContractError(
                "pre-commit build-check invocation is ambiguous"
            ) from exc
        if index == 0 or words[index - 1] != "bash":
            raise ContractError("pre-commit build-check invocation is ambiguous")
        argv = words[index + 1 :]
        if argv and argv[-1] == ";;":
            argv = argv[:-1]
        if argv not in invocations:
            invocations.append(argv)
    if len(invocations) > 1:
        raise ContractError("pre-commit build-check invocation is ambiguous")
    return invocations[0] if invocations else []


OPERATIONS_CATALOG = "config/quality_gate/test_ownership.json"
OPERATIONS_FAST_SELECTOR = (
    'python3 scripts/select_build_check.py --profile fast "$@" >/dev/null'
)


def repository_adapter_spec(
    base: bytes, base_hook: bytes | None = None
) -> dict[str, Any]:
    """Describe the exact existing selector/executor without inventing a new one."""
    text = base.decode("utf-8", errors="strict")
    candidates: list[dict[str, Any]] = []
    core_selector = "scripts/select_ai_targeted_tests.py" in text
    if core_selector:
        if "--execution" not in text:
            raise ContractError("build-check native selector signature is partial")
        candidates.append(
            {
                "kind": "core-native",
                "invocation": [],
                "selector": "scripts/select_ai_targeted_tests.py",
                "dependencies": [
                    "config/quality_gate/heavy_test_inventory.json",
                    "scripts/select_ai_targeted_tests.py",
                ],
                "plan_args": ["--quality-plan", "auto"],
                "execution_args": ["--execution"],
            }
        )
    infrastructure_selector = "scripts/select_build_check.py --mode" in text
    python_selector = "scripts/select_build_check.py" in text
    operations_selector = OPERATIONS_FAST_SELECTOR in {
        line.strip() for line in text.splitlines()
    }
    if infrastructure_selector:
        candidates.append(
            {
                "kind": "legacy",
                "invocation": ["--auto"],
                "selector": "",
                "dependencies": [],
                "plan_args": [],
                "execution_args": [],
            }
        )
    elif python_selector:
        if "--execution" not in text and not operations_selector:
            raise ContractError("build-check native selector signature is partial")
        adapter_marker = "adapter_" in text
        execution_kind_marker = "--execution-kind" in text
        if adapter_marker != execution_kind_marker:
            raise ContractError("build-check native selector signature is partial")
        dependencies = ["scripts/select_build_check.py"]
        if operations_selector:
            dependencies.insert(0, OPERATIONS_CATALOG)
        candidates.append(
            {
                "kind": "build-focus" if adapter_marker else "selector-direct",
                "invocation": [],
                "selector": "scripts/select_build_check.py",
                "dependencies": dependencies,
                "plan_args": ["--profile", "auto"],
                "execution_args": ["--execution"],
            }
        )
    javascript_selector_paths: dict[str, list[list[str]]] = {
        "scripts/select-build-check.js": [],
        "apps/anshin-frontend/scripts/select-build-check.js": [],
    }
    for line in text.splitlines():
        if "select-build-check.js" not in line:
            continue
        try:
            words = shlex.split(line, comments=True)
        except ValueError as exc:
            raise ContractError(
                "build-check native selector signature is partial"
            ) from exc
        matches = [
            (index, word)
            for index, word in enumerate(words)
            if word in javascript_selector_paths
        ]
        if not words:
            continue
        if len(matches) != 1:
            raise ContractError("build-check native selector signature is partial")
        index, selector_path = matches[0]
        prefix = words[:index]
        is_syntax_check = len(prefix) >= 2 and prefix[-2:] == ["node", "--check"]
        if not prefix or not (prefix[-1] == "node" or is_syntax_check):
            raise ContractError("build-check native selector signature is partial")
        argv = words[index + 1 :]
        if is_syntax_check:
            if argv:
                raise ContractError("build-check native selector signature is partial")
            continue
        if argv and argv[-1] == ";;":
            argv = argv[:-1]
        if (
            len(argv) >= 2
            and argv[-2] == ">"
            and argv[-1]
            in {
                "$AUTO_PLAN_FILE",
                "/dev/null",
            }
        ):
            argv = argv[:-2]
        elif argv and argv[-1] == ">/dev/null":
            argv = argv[:-1]
        javascript_selector_paths[selector_path].append(argv)

    def validate_javascript_invocations(invocations: list[list[str]]) -> None:
        # Generated observation context does not change the native selector
        # signature or command identity. Keep unknown/partial flags rejected.
        invocations = [
            (
                argv[:-4]
                if argv
                and argv[0] in {"--execute-root", "--execute-business"}
                and argv[-4:]
                in (
                    [
                        "--timing-plan",
                        "$DISTRIBUTION_PLAN_PATH",
                        "--timing-parent",
                        "${DISTRIBUTION_TIMING_TOKEN:-}",
                    ],
                    [
                        "--timing-plan",
                        "${DISTRIBUTION_PLAN_PATH:-/dev/null}",
                        "--timing-parent",
                        "${DISTRIBUTION_TIMING_TOKEN:-}",
                    ],
                )
                else argv
            )
            for argv in invocations
        ]
        planner = [argv for argv in invocations if argv == ["--root-quality-plan"]]
        executor = [
            argv
            for argv in invocations
            if len(argv) == 2
            and argv[0] == "--execute-root"
            and argv[1]
            and not argv[1].startswith("--")
        ]
        diagnostic = [argv for argv in invocations if argv == ["--preflight-tools"]]
        batches = [
            argv
            for argv in invocations
            if argv == ["--execute-business", "${BUSINESS_CHECK_IDS[@]}"]
        ]
        if (
            len(planner) + len(executor) + len(diagnostic) + len(batches)
            != len(invocations)
            or not planner
            or not executor
        ):
            raise ContractError("build-check native selector signature is partial")

    root_javascript_invocations = javascript_selector_paths[
        "scripts/select-build-check.js"
    ]
    if root_javascript_invocations:
        validate_javascript_invocations(root_javascript_invocations)
        candidates.append(
            {
                "kind": "build-focus",
                "invocation": [],
                "selector": "scripts/select-build-check.js",
                "dependencies": ["scripts/select-build-check.js"],
                "plan_args": ["--root-quality-plan", "--"],
                "execution_args": ["--execute-root"],
            }
        )
    if "scripts/build-check-plan.mjs" in text:
        candidates.append(
            {
                "kind": "legacy",
                "invocation": ["--fast"],
                "selector": "",
                "dependencies": [],
                "plan_args": [],
                "execution_args": [],
            }
        )
    frontend_markers = (
        'elif [[ "$file" == apps/anshin-frontend/* ]]',
        "cd apps/anshin-frontend",
        'bash scripts/build_check.sh --fast "${APP_FILES[@]}"',
        "pnpm --dir apps/anshin-frontend run -s guard:build-check-references",
    )
    frontend_marker_presence = [marker in text for marker in frontend_markers]
    frontend_invocations = javascript_selector_paths[
        "apps/anshin-frontend/scripts/select-build-check.js"
    ]
    if frontend_invocations:
        validate_javascript_invocations(frontend_invocations)
    frontend_root = all(frontend_marker_presence)
    if (frontend_invocations and not frontend_root) or (
        any(frontend_marker_presence) and not frontend_root
    ):
        raise ContractError("build-check native selector signature is partial")
    if frontend_root:
        candidates.append(
            {
                "kind": "frontend-root",
                "invocation": [],
                "selector": "apps/anshin-frontend/scripts/select-build-check.js",
                "dependencies": sorted(
                    [
                        "apps/anshin-frontend/scripts/build_check.sh",
                        "apps/anshin-frontend/scripts/select-build-check.js",
                    ]
                    + (
                        [
                            "apps/anshin-frontend/scripts/build-check.config.json",
                            "apps/anshin-frontend/scripts/build-check-plan.js",
                            *(
                                ["apps/anshin-frontend/scripts/pre-commit-plan.js"]
                                if "--workspace-analysis" in text
                                else []
                            ),
                            *(
                                [
                                    "apps/anshin-frontend/scripts/run-team-care-proxy-business.js",
                                    "config/release-impact.json",
                                    "scripts/vercel-release-plan.mjs",
                                    *[
                                        f"apps/anshin-{app}/package.json"
                                        for app in (
                                            "frontend",
                                            "study",
                                            "vulne",
                                            "admin",
                                            "customer",
                                            "phone",
                                            "reserve",
                                            "services",
                                        )
                                    ],
                                    *[
                                        f"{package}/package.json"
                                        for package in (
                                            "packages/ui",
                                            "app-platform",
                                            "domain",
                                            "design-tokens",
                                        )
                                    ],
                                ]
                                if "--execute-business" in text
                                else []
                            ),
                        ]
                        if frontend_invocations
                        else []
                    )
                ),
                "plan_args": ["--root-quality-plan"] if frontend_invocations else [],
                "execution_args": [],
            }
        )
    if len(candidates) > 1:
        raise ContractError("build-check native selector signature is ambiguous")
    if candidates:
        return candidates[0]
    return {
        "kind": "legacy",
        "invocation": _legacy_invocation(base_hook),
        "selector": "",
        "dependencies": [],
        "plan_args": [],
        "execution_args": [],
    }


def _frontend_stored_plan_adapter(generated: bytes) -> bytes:
    def replace_once(anchor: bytes, replacement: bytes) -> None:
        nonlocal generated
        if generated.count(anchor) != 1:
            raise ContractError("Frontend native stored-plan anchor differs")
        generated = generated.replace(anchor, replacement, 1)

    replace_once(
        b"    local distribution_rc=$?\n",
        b'    local distribution_rc="${1:-$?}"\n',
    )
    initialization = b"""    AUTO_PLAN_FILE="$(mktemp)"
    trap 'rm -f "${AUTO_PLAN_FILE:-}"' EXIT
    node apps/anshin-frontend/scripts/select-build-check.js --root-quality-plan > "$AUTO_PLAN_FILE"
"""
    replacement = rb"""# anshin-frontend-stored-plan-init:v1
    AUTO_PLAN_FILE="$(mktemp)"
    if [[ "${DISTRIBUTION_FRONTEND_STORED_PLAN:-0}" == "1" ]]; then
      trap 'frontend_rc=$?; rm -f "${AUTO_PLAN_FILE:-}"; write_distribution_failure_result "$frontend_rc"' EXIT
      python3 - "$DISTRIBUTION_PLAN_PATH" > "$AUTO_PLAN_FILE" <<'PY'
import json,os,subprocess,sys
from pathlib import Path
sys.dont_write_bytecode=True
sys.path.insert(0,str(Path.cwd()/"scripts"))
from document_governance_portable import canonical_execution_base
p=json.load(open(sys.argv[1],encoding="utf-8"))
tree=subprocess.check_output(["git","write-tree"],text=True).strip()
clean=subprocess.run(["git","diff","--quiet","--"],check=False).returncode==0 and not subprocess.check_output(["git","ls-files","--others","--exclude-standard","-z"])
prior=os.environ.get("ANSHIN_BUILD_CHECK_PRIOR_RESULT_PATH")
prior_data=json.load(open(prior,encoding="utf-8")) if prior else None
staged=os.environ.get("ANSHIN_BUILD_CHECK_CALLER")=="pre-commit" and os.environ.get("ANSHIN_BUILD_CHECK_CHANGE_SCOPE")=="staged"
base=canonical_execution_base(Path.cwd(),prior_data,staged=staged) if prior_data is not None else subprocess.check_output(["git","merge-base","HEAD","origin/main"],text=True).strip()
app_mode="full" if any(check in p["selected_checks"] for check in ("frontend:app-full","frontend:app-static-full")) else "fast"
print(json.dumps({"checks":p["selected_checks"],"files":p["paths"],"base":base,"changeScope":os.environ.get("ANSHIN_BUILD_CHECK_CHANGE_SCOPE","branch"),"appMode":app_mode,"rootFullRisk":p["requires_full"],"candidate":{"exactCandidate":clean,"executableTree":tree if clean else None,"qualification":False}}))
PY
      DISTRIBUTION_COMPLETED_CHECK_IDS=()
      DISTRIBUTION_CURRENT_CHECK_ID=""
    else
      trap 'rm -f "${AUTO_PLAN_FILE:-}"' EXIT
      node apps/anshin-frontend/scripts/select-build-check.js --root-quality-plan > "$AUTO_PLAN_FILE"
    fi
# /anshin-frontend-stored-plan-init:v1
"""
    replace_once(initialization, replacement)
    pending_helper = rb"""check_is_pending() {
  [[ "${DISTRIBUTION_FRONTEND_STORED_PLAN:-0}" != "1" ]] ||
    [[ $'\n'"${DISTRIBUTION_RUN_CHECK_IDS:-}"$'\n' == *$'\n'"$1"$'\n'* ]]
}

"""
    replace_once(
        b"# anshin-local-quality-check-contract:v1\n",
        pending_helper
        + b"# anshin-local-quality-check-contract:v1\n"
        + b"if check_is_pending root-local-quality-policy; then\n"
        + b'  if [[ "${DISTRIBUTION_FRONTEND_STORED_PLAN:-0}" == "1" ]]; then DISTRIBUTION_CURRENT_CHECK_ID="root-local-quality-policy"; fi\n',
    )
    policy_end = b"PY\n\nfor root_check in root-workflow-policy"
    policy_state = rb"""# anshin-frontend-stored-plan-policy:v1
run_root_check() {
  if [[ "${DISTRIBUTION_FRONTEND_STORED_PLAN:-0}" == "1" ]]; then
    ANSHIN_BUILD_CHECK_EXECUTION_CONTEXT="$AUTO_PLAN_FILE" node apps/anshin-frontend/scripts/select-build-check.js --execute-root "$1" --timing-plan "$DISTRIBUTION_PLAN_PATH" --timing-parent "${DISTRIBUTION_TIMING_TOKEN:-}"
  else
    env -u ANSHIN_BUILD_CHECK_EXECUTION_CONTEXT node apps/anshin-frontend/scripts/select-build-check.js --execute-root "$1"
  fi
}
if [[ "${DISTRIBUTION_FRONTEND_STORED_PLAN:-0}" == "1" ]] && check_is_pending root-local-quality-policy; then
  DISTRIBUTION_COMPLETED_CHECK_IDS+=("root-local-quality-policy")
  DISTRIBUTION_CURRENT_CHECK_ID=""
fi
# /anshin-frontend-stored-plan-policy:v1
"""
    replace_once(
        policy_end,
        b"PY\nfi\n\n" + policy_state + b"for root_check in root-workflow-policy",
    )
    execution = rb'(?m)^([ ]*)node apps/anshin-frontend/scripts/select-build-check.js --execute-root "\$(root_check)"\n'

    def execution_state(match: re.Match[bytes]) -> bytes:
        indent, variable = match[1], match[2]
        return (
            b"# anshin-frontend-stored-plan-execution:v1\n"
            + indent
            + b'check_is_pending "$root_check" || continue\n'
            + indent
            + b'if [[ "${DISTRIBUTION_FRONTEND_STORED_PLAN:-0}" == "1" ]]; then DISTRIBUTION_CURRENT_CHECK_ID="$'
            + variable
            + b'"; fi\n'
            + indent
            + b'run_root_check "$'
            + variable
            + b'"\n'
            + indent
            + b'if [[ "${DISTRIBUTION_FRONTEND_STORED_PLAN:-0}" == "1" ]]; then DISTRIBUTION_COMPLETED_CHECK_IDS+=("$'
            + variable
            + b'"); DISTRIBUTION_CURRENT_CHECK_ID=""; fi\n'
            + b"# /anshin-frontend-stored-plan-execution:v1\n"
        )

    generated, count = re.subn(execution, execution_state, generated)
    if count != 2:
        raise ContractError("Frontend native execution anchors differ")
    selected = b'      *) node apps/anshin-frontend/scripts/select-build-check.js --execute-root "$selected_id" ;;\n'
    selected_state = b"""# anshin-frontend-stored-plan-execution:v1
      *) if [[ "${DISTRIBUTION_FRONTEND_STORED_PLAN:-0}" == "1" ]]; then DISTRIBUTION_CURRENT_CHECK_ID="$selected_id"; fi;
         run_root_check "$selected_id";
         if [[ "${DISTRIBUTION_FRONTEND_STORED_PLAN:-0}" == "1" ]]; then DISTRIBUTION_COMPLETED_CHECK_IDS+=("$selected_id"); DISTRIBUTION_CURRENT_CHECK_ID=""; fi ;;
# /anshin-frontend-stored-plan-execution:v1
"""
    replace_once(selected, selected_state)
    replace_once(
        b"  while IFS= read -r selected_id; do\n",
        b"  while IFS= read -r selected_id; do\n"
        b'    check_is_pending "$selected_id" || continue\n',
    )
    # Older native adapters use only the writer's coverage validation.
    if b"const completed = process.argv.slice(2);\n" in generated:
        replace_once(
            b"const completed = process.argv.slice(2);\n"
            b"if (completed.length !== selected.length || new Set(completed).size !== completed.length ||\n"
            b"    !selected.every((id) => completed.includes(id))) {",
            b"const selection = JSON.parse(process.argv[2]);\n"
            b"const completed = process.argv.slice(3).filter(Boolean);\n"
            b"const reused = selection.reuse_assignments.map(({ name }) => name);\n"
            b"const covered = [...completed, ...reused];\n"
            b"if (covered.length !== selected.length || new Set(covered).size !== covered.length ||\n"
            b"    !selected.every((id) => covered.includes(id)) ||\n"
            b"    completed.length !== selection.run_checks.length ||\n"
            b"    !selection.run_checks.every((id) => completed.includes(id))) {",
        )
        replace_once(
            b'console.log(JSON.stringify({event: "build-check-coverage", selected, completed}));',
            b'console.log(JSON.stringify({event: "build-check-coverage", selected, executed: completed, completed, reused}));',
        )
        replace_once(
            b'\' "$AUTO_PLAN_FILE" "${DISTRIBUTION_COMPLETED_CHECK_IDS[@]}"',
            b'\' "$AUTO_PLAN_FILE" "$DISTRIBUTION_EXECUTION_SELECTION" "${DISTRIBUTION_COMPLETED_CHECK_IDS[@]:-}"',
        )
    success = rb"""# anshin-frontend-stored-plan-success:v1
  if [[ "${DISTRIBUTION_FRONTEND_STORED_PLAN:-0}" == "1" ]]; then
    DISTRIBUTION_SUCCESS_ARGS=(--repository-root "$ROOT_DIR")
    for completed_id in "${DISTRIBUTION_COMPLETED_CHECK_IDS[@]:-}"; do
      [[ -n "$completed_id" ]] && DISTRIBUTION_SUCCESS_ARGS+=(--completed-check "$completed_id")
    done
    DISTRIBUTION_SUCCESS_ARGS+=(--expected-check-inputs-sha256 "$(node -e 'console.log(JSON.parse(process.argv[1]).inputs_sha256 || "")' "$DISTRIBUTION_EXECUTION_SELECTION")")
    if [[ -n "${DISTRIBUTION_RESULT_PATH:-}" ]]; then
      DISTRIBUTION_RESULT_ATTEMPTED=1
      python3 scripts/document_governance_portable.py "${DISTRIBUTION_SUCCESS_ARGS[@]}" --write-build-check-result "$DISTRIBUTION_PLAN_PATH" "$DISTRIBUTION_RESULT_PATH" passed
      DISTRIBUTION_RESULT_WRITTEN=1
    else
      python3 scripts/document_governance_portable.py "${DISTRIBUTION_SUCCESS_ARGS[@]}" --build-check-execution-selection "$DISTRIBUTION_PLAN_PATH" >/dev/null
    fi
    rm -f "${AUTO_PLAN_FILE:-}"
    python3 scripts/document_governance_portable.py --repository-root "$ROOT_DIR" --timing-end "${DISTRIBUTION_TIMING_TOKEN:-}" 0 || true
  trap - EXIT
  fi
# /anshin-frontend-stored-plan-success:v1
"""
    for mode in (b"--full", b"--auto"):
        anchor = b'  echo "[build_check] OK mode=' + mode + b'"\n'
        replace_once(anchor, success + anchor)
    return generated


def distribution_adapter(base: bytes, base_hook: bytes | None = None) -> bytes:
    handoff_count = base.count(b"# anshin-quality-plan-handoff:v1")
    handoff_end_count = base.count(b"# /anshin-quality-plan-handoff:v1")
    distribution_count = base.count(b"# anshin-document-distribution-profile:v1")
    distribution_end_count = base.count(b"# /anshin-document-distribution-profile:v1")
    if (
        handoff_count != handoff_end_count
        or distribution_count != distribution_end_count
    ):
        raise ContractError("generated build-check block is incomplete")
    stored_spec = (
        _adapter_spec_from_build(base)
        if base_hook is None and ADAPTER_SPEC_PREFIX.encode() in base
        else None
    )
    base = _strip_core_native_handoff(_strip_generated_build_blocks(base))
    anchor = b'\ncd "$ROOT_DIR"\n'
    if base.count(anchor) != 1:
        raise ContractError("build check has no unique repository-root entry")
    spec = repository_adapter_spec(base, base_hook)
    if stored_spec and stored_spec["kind"] == spec["kind"] == "legacy":
        spec["invocation"] = stored_spec["invocation"]
    dependencies = spec["dependencies"]
    native_branch = ""
    internal_guard = ""
    if spec["kind"] == "frontend-root" and spec["plan_args"] == ["--root-quality-plan"]:
        internal_guard = """if [[ -n "${DISTRIBUTION_FRONTEND_STORED_PLAN+x}${DISTRIBUTION_PLAN_PATH+x}${DISTRIBUTION_COMPLETED_CHECK_IDS+x}${DISTRIBUTION_CURRENT_CHECK_ID+x}${DISTRIBUTION_EXECUTION_SELECTION+x}${DISTRIBUTION_RUN_CHECK_IDS+x}" ]]; then
  printf '%s\\n' "[build_check:auto] ERROR: internal stored-plan state was supplied by the caller" >&2
  exit 2
fi
"""
        native_branch = """  elif [[ "$DISTRIBUTION_PROFILE" == "repository-native" ]]; then
    DISTRIBUTION_EXECUTION_SELECTION="$(python3 scripts/document_governance_portable.py --repository-root "$ROOT_DIR" --build-check-execution-selection "$DISTRIBUTION_PLAN_PATH")"
    DISTRIBUTION_RUN_CHECK_IDS="$(node -e 'for(const id of JSON.parse(process.argv[1]).run_checks) console.log(id)' "$DISTRIBUTION_EXECUTION_SELECTION")"
    DISTRIBUTION_FRONTEND_STORED_PLAN=1
    set -- --auto
"""
    elif spec["kind"] == "core-native":
        internal_guard = """if [[ -n "${DISTRIBUTION_CORE_STORED_PLAN+x}${DISTRIBUTION_PLAN_PATH+x}${DISTRIBUTION_COMPLETED_CHECK_IDS+x}${DISTRIBUTION_CURRENT_CHECK_ID+x}${DISTRIBUTION_EXECUTION_SELECTION+x}${DISTRIBUTION_CHECK_INPUTS_SHA256+x}" ]]; then
  printf '%s\\n' "[build_check:auto] ERROR: internal stored-plan state was supplied by the caller" >&2
  exit 2
fi
"""
        native_branch = """  elif [[ "$DISTRIBUTION_PROFILE" == "repository-native" ]]; then
    DISTRIBUTION_CORE_STORED_PLAN=1
"""
    candidate_start = candidate_finish = ""
    if OPERATIONS_CATALOG in dependencies:
        internal_guard = 'DISTRIBUTION_OPERATIONS_CANDIDATE=""'
        candidate_start = """    DISTRIBUTION_OPERATIONS_CANDIDATE="$(python3 scripts/select_build_check.py --candidate)"
    python3 -c 'import json,sys; sys.exit(0 if json.loads(sys.argv[1]).get("exact_candidate") is True else 2)' "$DISTRIBUTION_OPERATIONS_CANDIDATE" || {
      echo "[build_check] ERROR: working tree must match the full candidate index" >&2
      exit 2
    }
"""
        candidate_finish = """  if [[ -n "$DISTRIBUTION_OPERATIONS_CANDIDATE" ]]; then
    [[ "$(python3 scripts/select_build_check.py --candidate)" == "$DISTRIBUTION_OPERATIONS_CANDIDATE" ]] || {
      echo "[build_check] ERROR: Operations candidate changed during verification" >&2
      exit 1
    }
  fi
"""
    adapter = (
        DISTRIBUTION_BUILD_ADAPTER_TEMPLATE.replace(
            "{adapter_metadata}", ADAPTER_SPEC_PREFIX + _adapter_spec_bytes(spec)
        )
        .replace("{native_plan_branch}", native_branch)
        .replace("{internal_guard}", internal_guard)
        .replace("{distribution_candidate_start}", candidate_start)
        .replace("{distribution_candidate_finish}", candidate_finish)
        .replace(
            "{native_dependencies}",
            "\n".join(
                f"# anshin-quality-plan-dependency: {path}" for path in dependencies
            ),
        )
        .encode()
        .lstrip(b"\n")
    )
    generated = base.replace(anchor, anchor + adapter, 1)
    if spec["kind"] == "core-native":
        modern_core = all(
            generated.count(call) == 1
            for call in (b'  run_fast_check "$@"\n', b'  run_full_static_check "$@"\n')
        )
        initialization = b'MODE="full"\nAUTO_ACTIVE=0\nAUTO_CHECK_IDS=()\n'
        aggregate_requirement = (
            b""
            if modern_core
            else b' && ( " ${AUTO_CHECK_IDS[*]} " == *" core-full-static "* || " ${AUTO_CHECK_IDS[*]} " == *" core-fast "* )'
        )
        replacement = (
            b"# anshin-core-stored-plan-init:v1\n"
            + initialization
            + rb"""if [[ "${DISTRIBUTION_CORE_STORED_PLAN:-0}" == "1" ]]; then
  AUTO_PLAN="$(cat -- "$DISTRIBUTION_PLAN_PATH")"
  AUTO_INDEX_TREE="$(git write-tree)"
  while IFS= read -r check_id; do AUTO_CHECK_IDS+=("$check_id"); done < <(python3 -c 'import json,sys;[print(v) for v in json.load(open(sys.argv[1],encoding="utf-8"))["selected_checks"]]' "$DISTRIBUTION_PLAN_PATH")
  AUTO_PATHS=()
  while IFS= read -r -d '' path_arg; do AUTO_PATHS+=("$path_arg"); done < <(python3 -c 'import json,sys;[sys.stdout.buffer.write(v.encode()+b"\0") for v in json.load(open(sys.argv[1],encoding="utf-8"))["paths"]]' "$DISTRIBUTION_PLAN_PATH")
  [[ ${#AUTO_CHECK_IDS[@]} -gt 0"""
            + aggregate_requirement
            + rb""" ]] || { printf '%s\n' "[build_check:auto] ERROR: stored Core plan is incomplete" >&2; exit 2; }
  if [[ " ${AUTO_CHECK_IDS[*]} " == *" core-full-static "* ]]; then MODE="full-static"; else MODE="fast"; fi
  AUTO_ACTIVE=1
  DISTRIBUTION_COMPLETED_CHECK_IDS=()
  DISTRIBUTION_CURRENT_CHECK_ID=""
  DISTRIBUTION_CHECK_TOKEN=""
  # Keep the native argument parser from reclassifying full-static as fast.
  if [[ "$MODE" == "fast" ]]; then set -- "${AUTO_PATHS[@]}"; else set --; fi
fi
"""
            + b"# /anshin-core-stored-plan-init:v1\n"
        )
        if not modern_core:
            replacement = replacement.replace(
                b'  DISTRIBUTION_CURRENT_CHECK_ID=""\n  DISTRIBUTION_CHECK_TOKEN=""\n',
                b'  if [[ "$MODE" == "fast" ]]; then\n'
                b'    DISTRIBUTION_CURRENT_CHECK_ID="core-fast"\n'
                b"  else\n"
                b'    DISTRIBUTION_CURRENT_CHECK_ID="core-full-static"\n'
                b"  fi\n"
                b'  DISTRIBUTION_CHECK_TOKEN="$(python3 scripts/document_governance_portable.py --repository-root "$ROOT_DIR" --timing-plan "$DISTRIBUTION_PLAN_PATH" --timing-parent "${DISTRIBUTION_TIMING_TOKEN:-}" --timing-start "$DISTRIBUTION_CURRENT_CHECK_ID")" || true\n',
                1,
            )
        if generated.count(initialization) != 1:
            raise ContractError("Core build-check initialization anchor differs")
        generated = generated.replace(initialization, replacement, 1)
        aggregate_calls = (
            (b'  run_fast_check "$@"\n', b"core-fast"),
            (b'  run_full_static_check "$@"\n', b"core-full-static"),
        )
        if modern_core:
            for call, check_id in aggregate_calls:
                wrapper = (
                    b"# anshin-core-stored-plan-aggregate:v1\n"
                    + b'  if [[ "${DISTRIBUTION_CORE_STORED_PLAN:-0}" == "1" ]]; then\n'
                    + b'    DISTRIBUTION_CURRENT_CHECK_ID="'
                    + check_id
                    + b'"\n'
                    + b'    DISTRIBUTION_CHECK_TOKEN="$(python3 scripts/document_governance_portable.py --repository-root "$ROOT_DIR" --timing-plan "$DISTRIBUTION_PLAN_PATH" --timing-parent "${DISTRIBUTION_TIMING_TOKEN:-}" --timing-start "$DISTRIBUTION_CURRENT_CHECK_ID")" || true\n'
                    + call.replace(b'"$@"', b'"${AUTO_PATHS[@]}"')
                    + b"  else\n"
                    + call
                    + b"  fi\n"
                    + b'  if [[ "${DISTRIBUTION_CORE_STORED_PLAN:-0}" == "1" ]]; then\n'
                    + b'    DISTRIBUTION_COMPLETED_CHECK_IDS+=("'
                    + check_id
                    + b'")\n'
                    + b'    python3 scripts/document_governance_portable.py --repository-root "$ROOT_DIR" --timing-end "${DISTRIBUTION_CHECK_TOKEN:-}" 0 || true\n'
                    + b'    DISTRIBUTION_CHECK_TOKEN=""\n'
                    + b'    DISTRIBUTION_CURRENT_CHECK_ID=""\n'
                    + b"  fi\n# /anshin-core-stored-plan-aggregate:v1\n"
                )
                generated = generated.replace(call, wrapper, 1)
        else:
            # Existing distributions retain their native body anchors. Their
            # actual completion ledger must still close exactly before success.
            for aggregate, check_id in (
                (b"  printf '%s\\n' \"[build_check:fast] OK\"\n", b"core-fast"),
                (b"printf '%s\\n' \"[build_check] OK\"\n", b"core-full-static"),
            ):
                if generated.count(aggregate) != 1:
                    raise ContractError("Core aggregate completion anchor differs")
                completion = (
                    b"# anshin-core-stored-plan-completion:v1\n"
                    + b'  if [[ " ${AUTO_CHECK_IDS[*]} " == *" '
                    + check_id
                    + b' "* ]]; then\n'
                    + b'    DISTRIBUTION_COMPLETED_CHECK_IDS+=("'
                    + check_id
                    + b'")\n'
                    + b'    python3 scripts/document_governance_portable.py --repository-root "$ROOT_DIR" --timing-end "${DISTRIBUTION_CHECK_TOKEN:-}" 0 || true\n'
                    + b'    DISTRIBUTION_CHECK_TOKEN=""\n'
                    + b'    DISTRIBUTION_CURRENT_CHECK_ID=""\n'
                    + b"  fi\n# /anshin-core-stored-plan-completion:v1\n"
                )
                # A legacy full body owns trailing API/log smoke as well.
                # Its completion precedes only the final native success anchor.
                replacement = (
                    completion + aggregate
                    if check_id == b"core-full-static"
                    else aggregate + completion
                )
                generated = generated.replace(aggregate, replacement, 1)
        execution = b'        "$PREFLIGHT_PYTHON" scripts/select_ai_targeted_tests.py --execution "$check_id"\n'
        execution_with_state = (
            b"# anshin-core-stored-plan-execution:v1\n"
            + b'        DISTRIBUTION_CURRENT_CHECK_ID="$check_id"\n'
            + b'        "$PREFLIGHT_PYTHON" scripts/select_ai_targeted_tests.py --timing-plan "$DISTRIBUTION_PLAN_PATH" --timing-parent "${DISTRIBUTION_TIMING_TOKEN:-}" --execution "$check_id"\n'
            + b'        DISTRIBUTION_COMPLETED_CHECK_IDS+=("$check_id")\n'
            + b'        DISTRIBUTION_CURRENT_CHECK_ID=""\n'
            + b"# /anshin-core-stored-plan-execution:v1\n"
        )
        if not modern_core:
            execution_with_state = execution_with_state.replace(
                b'        DISTRIBUTION_CURRENT_CHECK_ID=""\n',
                b'        if [[ "$MODE" == "full-static" ]]; then DISTRIBUTION_CURRENT_CHECK_ID="core-full-static"; else DISTRIBUTION_CURRENT_CHECK_ID=""; fi\n',
            )
        if generated.count(execution) != 2:
            raise ContractError("Core selected-check execution anchor differs")
        generated = generated.replace(execution, execution_with_state)
        success = b"printf '%s\\n' \"[build_check] OK\"\n"
        success_replacement = rb"""# anshin-core-stored-plan-success:v1
if [[ "${DISTRIBUTION_CORE_STORED_PLAN:-0}" == "1" ]]; then
  # The existing EXIT owner validates source/index and closes the same input
  # snapshot for success, failure and invocations without a result path.
  exit 0
else
  printf '%s\n' "[build_check] OK"
fi
# /anshin-core-stored-plan-success:v1
"""
        if generated.count(success) != 1:
            raise ContractError("Core build-check success anchor differs")
        generated = generated.replace(success, success_replacement, 1)
    if spec["kind"] == "frontend-root" and spec["plan_args"] == ["--root-quality-plan"]:
        generated = _frontend_stored_plan_adapter(generated)
        generated = generated.replace(
            b'--execute-business "${BUSINESS_CHECK_IDS[@]}"',
            b'--execute-business "${BUSINESS_CHECK_IDS[@]}" --timing-plan "${DISTRIBUTION_PLAN_PATH:-/dev/null}" --timing-parent "${DISTRIBUTION_TIMING_TOKEN:-}"',
        )
    return generated


DISTRIBUTION_BROWSER_LINES = [
    [
        "- headless / 別 profile / in-app browser / token 注入だけで完全準拠確認済みと報告してはいけない。",
        "- headless / 別 profile / token 注入だけで完全準拠確認済みと報告してはいけない。",
    ],
    [
        "## Chrome ChatGPT 拡張による画面確認",
        "## 右サイドのin-app browserによる画面確認",
    ],
    [
        "## Google Drive / Google Docs / Google Sheets の Chrome 正本tab",
        "## Google Drive / Google Docs / Google Sheets の in-app browser正本tab",
    ],
    ["### Anshin app の Chrome 正本tab", "### Anshin app の in-app browser正本tab"],
    ["### Chrome 比較確認", "### in-app browser比較確認"],
    [
        "- ChatGPT 拡張が使えない、対象 URL を開けない、ログイン状態が確認できない場合は、代替手段へ切り替えず停止して報告する。",
        "- 右サイドのin-app browserが使えない、対象 URL を開けない、ログイン状態が確認できない場合は、代替手段へ切り替えず停止して報告する。",
    ],
    ["- Chrome 比較確認の結果", "- in-app browser比較確認の結果"],
    [
        "- Google Drive、Google Docs又はGoogle SheetsをChromeで扱う前に、全live Chrome extension instanceと、各instanceの全`browser.user.openTabs()`を確認する。最初の1instance又は`browser.tabs.list()`だけで全Chromeを確認済みと判定してはいけない。",
        "- Google Drive、Google Docs又はGoogle Sheetsをブラウザで扱う前に、右サイドのin-app browserの全open tabを確認する。一部のtabだけで全体を確認済みと判定してはいけない。",
    ],
    [
        "- OAuth connectorとChrome loginを混同しない。回答には確認したinstance数、候補tab数、対象ID、画面上のaccountメール及び4段階の結果を区別して記載する。",
        "- OAuth connectorとin-app browser loginを混同しない。回答には確認したinstance数、候補tab数、対象ID、画面上のaccountメール及び4段階の結果を区別して記載する。",
    ],
    [
        "- `auth.anshin.care` のKeycloak画面、Chromeのprofile名・avatar、URL一致、ChatGPT拡張の接続状態だけでは `h@anshin.care` の正本証明にならない。",
        "- `auth.anshin.care` のKeycloak画面、ブラウザの表示名・avatar、URL一致、ブラウザの接続状態だけでは `h@anshin.care` の正本証明にならない。",
    ],
    [
        "- `https://app.anshin.care/...` または `http://localhost:3010/...` の画面確認を始める前に、Chrome ChatGPT拡張で確認できる全接続instance・全open tabを列挙し、対象hostが一致し、かつ画面内に `h@anshin.care` が表示されているtabを正本候補にする。",
        "- `https://app.anshin.care/...` または `http://localhost:3010/...` の画面確認を始める前に、右サイドのin-app browserで確認できる全open tabを列挙し、対象hostが一致し、かつ画面内に `h@anshin.care` が表示されているtabを正本候補にする。",
    ],
    [
        "- localhost の画面確認・画面テスト・スクリーンショット確認は、必ず app-local rule に従い、ユーザーが起動している Chrome の ChatGPT 拡張を使う。Playwright / CDP / headless / 別 profile / in-app browser / token 注入 / 認証 state 生成だけで確認済みにしない。",
        "- localhost の画面確認・画面テスト・スクリーンショット確認は、必ず app-local rule に従い、右サイドのin-app browserを使う。Playwright / CDP / headless / 別 profile / token 注入 / 認証 state 生成だけで確認済みにしない。",
    ],
    [
        "- ユーザーが `pnpm dev` などで起動した Chrome・localhost を正本にする。画面確認では Chrome の ChatGPT 拡張を使い、ユーザー指定の URL と port をそのまま開く。`127.0.0.1`、別 port、別 Chrome profile、Playwright / CDP / headless browser、in-app browser、token 注入へ置き換えない。",
        "- ユーザーが `pnpm dev` などで起動した localhost を正本にする。画面確認では右サイドのin-app browserを使い、ユーザー指定の URL と port をそのまま開く。`127.0.0.1`、別 port、別 browser profile、Playwright / CDP / headless browser、token 注入へ置き換えない。",
    ],
    [
        "- ユーザー指定 URL と port をそのまま開く。`localhost` を `127.0.0.1` に変えない。別 port、別 Chrome profile、Playwright / CDP / headless browser、in-app browser、token 注入へ置き換えない。",
        "- ユーザー指定 URL と port をそのまま開く。`localhost` を `127.0.0.1` に変えない。別 port、別 browser profile、Playwright / CDP / headless browser、token 注入へ置き換えない。",
    ],
    [
        "- 値はtool出力、ログ、スクリーンショット、報告、test fixture、生成物へ表示・転記せず、Chrome ChatGPT拡張の対象フォームへ直接入力する用途だけに使う。`.env` 自体は編集・生成・commitしてはいけない。",
        "- 値はtool出力、ログ、スクリーンショット、報告、test fixture、生成物へ表示・転記せず、右サイドのin-app browserの対象フォームへ直接入力する用途だけに使う。`.env` 自体は編集・生成・commitしてはいけない。",
    ],
    [
        "- 既存production app tabが0件でもlive extension instanceが一意なら、そのinstanceで`app.anshin.care`を開いてよい。sign-inへ到達した場合は同じtabでGoogle loginを開始し、`h@anshin.care`を選択する。callback後に画面内`h@anshin.care`を再確認して正本tabを確定し、依頼済み本番確認を続行する。別accountが表示された場合だけ停止する。",
        "- 既存production app tabが0件でもin-app browser sessionが一意なら、そのsessionで`app.anshin.care`を開いてよい。sign-inへ到達した場合は同じtabでGoogle loginを開始し、`h@anshin.care`を選択する。callback後に画面内`h@anshin.care`を再確認して正本tabを確定し、依頼済み本番確認を続行する。別accountが表示された場合だけ停止する。",
    ],
    [
        "- 正本tabを特定する前に、新しいChrome window / tabを作成したり、別profileへ切り替えたり、対象tabを遷移・reload・ログアウト・ログインしたりしてはいけない。別profile・別accountのtabを代用しない。",
        "- 正本tabを特定する前に、新しいbrowser tabを作成したり、別profileへ切り替えたり、対象tabを遷移・reload・ログアウト・ログインしたりしてはいけない。別profile・別accountのtabを代用しない。",
    ],
    [
        "- 画面確認・画面テスト・スクリーンショット確認の正本は、ユーザーが起動している Chrome の ChatGPT 拡張である。",
        "- 画面確認・画面テスト・スクリーンショット確認の正本は、右サイドのin-app browserである。",
    ],
    [
        "10. focused test、guard、実画面確認の手順と残リスク。Anshin frontend / customerの画面確認はChrome ChatGPT拡張を正本にする。",
        "10. focused test、guard、実画面確認の手順と残リスク。Anshin frontend / customerの画面確認は右サイドのin-app browserを正本にする。",
    ],
    [
        "backend source、generated、Python library、Docker runtimeの変更をアンシンアプリ実画面で確認する場合は、focused checkと必要なlocal migrationの後、Chrome確認より先にinfra正本 `/Users/matsumotoyuuji/dev/anshin/sh/rebuild_local.sh` を実行する。",
        "backend source、generated、Python library、Docker runtimeの変更をアンシンアプリ実画面で確認する場合は、focused checkと必要なlocal migrationの後、in-app browser確認より先にinfra正本 `/Users/matsumotoyuuji/dev/anshin/sh/rebuild_local.sh` を実行する。",
    ],
    [
        "実装後は `差分・mode選択 → focused check / migration → rebuild → /healthz log確認 → Chrome ChatGPT拡張で画面確認 → 原因層を切り分けて根本修正 → focused checkから再実行` を1サイクルとする。API 5xx、backend log、migration head、OpenAPI / generated同期、library反映を確認せずUIだけを修正しない。正本の詳細手順は `/Users/matsumotoyuuji/dev/anshin/AGENTS.md` の `anshin-local-screen-pdca:v1` とする。",
        "実装後は `差分・mode選択 → focused check / migration → rebuild → /healthz log確認 → 右サイドのin-app browserで画面確認 → 原因層を切り分けて根本修正 → focused checkから再実行` を1サイクルとする。API 5xx、backend log、migration head、OpenAPI / generated同期、library反映を確認せずUIだけを修正しない。正本の詳細手順は `/Users/matsumotoyuuji/dev/anshin/AGENTS.md` の `anshin-local-screen-pdca:v1` とする。",
    ],
    [
        "画面確認が必要な場合は、Chrome ChatGPT 拡張で次を確認する。",
        "画面確認が必要な場合は、右サイドのin-app browserで次を確認する。",
    ],
]

RELEASE_PLAN_ROUTING_BLOCK = """<!-- anshin-release-plan-gate:v2 -->

## Production Release routing

Production releaseの正本はcanonical doc_id `anshin.release.contract`及び対象repositoryのrunbookとする。本書へ運用本文を複製せず、`NOOP / CONTROL_PLANE_ONLY / DEPLOY / BLOCK`、fixed artifact、owner acceptance、rollback及び既存registered ownerを正本から適用する。

"""

INVESTIGATION_REPORTING_BLOCK = """<!-- anshin-investigation-result-gate:v1 -->

## 調査結果の報告

調査はcanonical doc_id `anshin.governance.ai-driven-development`に従い、結論、証拠、影響、未確認事項及び次actionを通常の回答で返す。既存`investigation_report_gate.py`は明示されたmachine-readable成果物の検査にだけ使い、通常回答の必須JSON gate又は不存在のguideを要求しない。

"""

CURRENT_AGENT_MODEL_RULE = "- 利用者がmodelを明示した場合、primary writerとhigh又はcritical変更の独立reviewはその指定を使用する。指定がない場合は利用可能な現行Sol系modelを`high`で使用する。実model labelは証跡へそのまま記録し、point releaseを推測しない。"

ACTIVE_AGENT_LITERAL_REPLACEMENTS = (
    (
        "- Lunaを唯一のwriterとし、Solは複雑設計と独立reviewに限定する。",
        CURRENT_AGENT_MODEL_RULE,
    ),
    (
        "- primary writerはGPT-5.6 Sol `high`とし、high又はcritical変更の独立reviewは別sessionのSol `high`が担当する。",
        CURRENT_AGENT_MODEL_RULE,
    ),
    (
        "最優先: `high`又は`critical`変更は、ownerの仕様承認、change contract及び独立AI reviewを必須とし、重大指摘が解消又はowner判断されるまで完了としてはいけない。",
        "最優先: `high`又は`critical`変更は、change contract及び独立AI reviewを必須とし、重大指摘が解消されるまで完了としてはいけない。通常開発の事前owner承認はUI/UX詳細設計だけに限定する。",
    ),
    (
        "最優先: `.env` 系ファイルは全て Git ignore 対象にする。各 repo の `.gitignore` には少なくとも `*.env*` と `.env*` を含め、不足している場合は `.env` 本体ではなく ignore 設定を修正する。`.env` 系ファイルを新規 tracking してはいけない。既に tracked されている場合は commit / push 前に secret を表示せず停止し、ユーザーへ除外方針を確認する。",
        "最優先: secretを含むruntimeの`.env`及び`.env.*`はGit ignoreを維持し、値を表示又は追跡しない。repositoryが正本とする既知の`.env.example`、`.env.*.example`又は`.env*.sample`はsecret-freeを確認した場合だけ追跡できる。",
    ),
    (
        "- `.env*`は作成・編集・追跡しない。`.gitignore`の`.env*`と`*.env*`を維持する。",
        "- secretを含むruntimeの`.env`及び`.env.*`は作成・追跡せずGit ignoreを維持する。repository正本の既知のexample/sampleはsecret-freeを確認した場合だけ追跡できる。",
    ),
    (
        "- `.env*` は作成・編集・追跡しない。`.gitignore` の `.env*` と `*.env*` を維持する。",
        "- secretを含むruntimeの`.env`及び`.env.*`は作成・追跡せずGit ignoreを維持する。repository正本の既知のexample/sampleはsecret-freeを確認した場合だけ追跡できる。",
    ),
    (
        "| E2E / Playwright / ブラウザ確認 / API smoke を行う | 10秒 timeout |",
        "| E2E / Playwright / ブラウザ確認 / API smoke を行う | 既存operation又はtest ownerのtimeoutとreadiness契約 |",
    ),
    (
        "単一の API 応答、health check、URL 遷移、ボタン有効化、dashboard 表示、メール到着待ちの上限を10秒にする。10秒で反応が無ければバグ・環境不全・前提未達として停止し、ユーザーから「失敗したらすぐ言え」と指示されたテストでは追加調査せず「失敗した / 失敗箇所 / 理由 / 次に直す対象」だけ報告する。",
        "API応答、health check、URL遷移、UI readiness及び外部待機は、実consumerを所有する既存operation又はtestのtimeoutを使う。一律10秒へ上書きせず、失敗時は実測した失敗箇所、理由及び次に直す対象を報告する。",
    ),
)


def migrate_active_agent_policy(text: str) -> str:
    for old, new in ACTIVE_AGENT_LITERAL_REPLACEMENTS:
        text = text.replace(old, new)
    for old, new in (
        ("Chrome ChatGPT 拡張", "右サイドのin-app browser"),
        ("Chrome ChatGPT拡張", "右サイドのin-app browser"),
        ("Chrome の ChatGPT 拡張", "右サイドのin-app browser"),
        ("ChromeのChatGPT拡張", "右サイドのin-app browser"),
        ("Chrome extension instance", "in-app browser session"),
        ("Chrome profile", "browser profile"),
        (
            "開いた後は全live in-app browser sessionの`browser.user.openTabs()`を再取得し、完全一致tabを直前の結果からclaimして、account、権限及び編集モードを再確認する。",
            "開いた後は右サイドin-app browserのopen tabを再確認し、完全一致tabのaccount、権限及び編集モードを確認する。",
        ),
        (
            "候補tabは直前の`openTabs()`結果からclaimし、",
            "候補tabは右サイドin-app browserのopen tabから選び、",
        ),
    ):
        text = text.replace(old, new)
    text = re.sub(
        r"(?s)<!-- anshin-investigation-result-gate:v1 -->.*?(?=<!-- anshin-release-plan-gate:v2 -->)",
        INVESTIGATION_REPORTING_BLOCK,
        text,
    )
    text = re.sub(
        r"(?s)<!-- anshin-release-plan-gate:v2 -->.*?(?=<!-- anshin-document-governance:v2 -->)",
        RELEASE_PLAN_ROUTING_BLOCK,
        text,
    )
    return text


def distribution_agents_adapter(base: bytes) -> bytes:
    replacements = {
        old.encode(): new.encode() for old, new in DISTRIBUTION_BROWSER_LINES
    }
    fixed = b"".join(
        replacements.get(line.rstrip(b"\n"), line.rstrip(b"\n"))
        + (b"\n" if line.endswith(b"\n") else b"")
        for line in base.splitlines(keepends=True)
    )
    migrated_text = migrate_active_agent_policy(fixed.decode("utf-8"))
    migrated_text = re.sub(
        r"(?m)^## 専門用語一覧\n\n(?:\|[^\n]*\n)+\n?", "", migrated_text, count=1
    )
    existing_adapter = DISTRIBUTION_AGENTS_ADAPTER.strip() + "\n"
    migrated_text = migrated_text.replace(
        LEGACY_DISTRIBUTION_AGENTS_ADAPTER.strip() + "\n", ""
    )
    migrated_text = migrated_text.replace(existing_adapter, "")
    migrated = migrated_text.rstrip().encode("utf-8") + b"\n"
    return migrated + DISTRIBUTION_AGENTS_ADAPTER.encode()


def distribution_hook_adapter(base: bytes) -> bytes:
    supported = (
        (b"#!/usr/bin/bash\n", b'\ncd "$repo_root"\n', b"#!/bin/bash\n"),
        (b"#!/usr/bin/env bash\n", b'\ncd "$ROOT_DIR"\n', b"#!/usr/bin/env bash\n"),
    )
    matches = [
        item
        for item in supported
        if base.startswith(item[0]) and base.count(item[1]) == 1
    ]
    if len(matches) != 1:
        raise ContractError("pre-commit hook has no unique supported entry")
    shebang, anchor, replacement = matches[0]
    fixed = replacement + base[len(shebang) :]
    return fixed.replace(anchor, anchor + DISTRIBUTION_HOOK_ADAPTER.encode(), 1)


def common_policy_agents_update(
    base: bytes, current: bytes, expected_hash: str
) -> bool:
    """Recognize only the centrally distributed block and known routing update."""
    opening = f"<!-- {AI_POLICY_MARKER} -->".encode()
    closing = f"<!-- /{AI_POLICY_MARKER} -->".encode()
    if any(
        value.count(opening) != 1 or value.count(closing) != 1
        for value in (base, current)
    ):
        return False
    before, rest = current.split(opening, 1)
    block, after = rest.split(closing, 1)
    if hashlib.sha256(block).hexdigest() != expected_hash:
        return False
    old_before, rest = base.split(opening, 1)
    _, old_after = rest.split(closing, 1)
    old_outside = (old_before + old_after).decode("utf-8")
    new_outside = (before + after).decode("utf-8")
    for old, new in (
        (
            "Production releaseの正本はcanonical doc_id `anshin.release.contract`及び対象repositoryのrunbookとする。本書へ運用本文を複製せず、`NOOP / CONTROL_PLANE_ONLY / DEPLOY / BLOCK`、fixed artifact、owner acceptance、rollback及び既存registered ownerを正本から適用する。",
            "Production releaseはcanonical doc_id `anshin.release.contract`と共通AI規程を参照する。リポジトリ固有のrelease許可記録や追加停止条件を定義しない。実artifact、必要な業務検証とrollbackは既存ownerの手順に従う。",
        ),
        (
            "repository固有規程が本書より強い場合はそちらを守る。矛盾する場合はcanonical policyを確認する。",
            "repository固有規程で共通のリモートmain優先規則を変更したり、統合記録、deployment plan又はacceptance記録を追加停止条件にしてはならない。",
        ),
        (
            "owner承認を求めるのはUI/UX詳細設計だけとする。",
            "新規案件の本人開始確認は共通正本§3.1に従い、確認済みscopeのUI/UX詳細設計以外へ追加承認を要求しない。",
        ),
        (
            "明示依頼scope内で判断できる通常実装を追加承認待ちにせず、",
            "共通正本§3.1で開始確認済みのscope内で判断できる通常実装へ追加承認を要求せず、",
        ),
        (
            "追加費用のない非UI/UX実装に独自の事前承認を加えず、",
            "共通正本§3.1の本人開始確認後は、追加費用のない非UI/UX実装に独自の追加承認を加えず、",
        ),
        (
            "UI/UX詳細設計以外で実装承認を求めてはいけない。",
            "共通正本§3.1の本人開始確認後は、UI/UX詳細設計以外で追加の実装承認を求めてはいけない。",
        ),
        (
            "追加費用のない通常実装は依頼scope内で正本・change contract・必要なreviewとtestに従って進める。",
            "共通正本§3.1の本人開始確認後、追加費用のない通常実装は確認済みscope内で正本・change contract・必要なreviewとtestに従って進める。",
        ),
    ):
        old_outside = old_outside.replace(old, new)
    if old_outside == new_outside:
        return True
    old_outside = re.sub(
        r"(?m)^## 専門用語一覧\n\n(?:\|[^\n]*\n)+\n?", "", old_outside, count=1
    )
    return old_outside == new_outside


def distribution_paths_eligible(
    paths: set[str],
    *,
    base_build: bytes | None = None,
    current_build: bytes | None = None,
    base_agents: bytes | None = None,
    current_agents: bytes | None = None,
    base_hook: bytes | None = None,
    current_hook: bytes | None = None,
    policy_agents: dict[str, tuple[bytes, bytes]] | None = None,
    policy_hash: str = "",
) -> bool:
    if not paths.intersection(DISTRIBUTION_PATHS):
        return False
    if not paths.issubset(
        DISTRIBUTION_PATHS
        | {"scripts/build_check.sh", "AGENTS.md", DISTRIBUTION_HOOK_PATH}
        | set(policy_agents or {})
    ):
        return False
    common_update = bool(policy_agents) and bool(
        re.fullmatch(r"[a-f0-9]{64}", policy_hash)
    )
    if policy_agents and not all(
        common_policy_agents_update(old, new, policy_hash)
        for old, new in policy_agents.values()
    ):
        return False
    migration = paths.intersection({"scripts/build_check.sh", "AGENTS.md"})
    if "AGENTS.md" in migration:
        if base_build is None or base_agents is None:
            return False
        if "scripts/build_check.sh" in migration:
            try:
                expected_build = distribution_adapter(base_build, base_hook)
            except ContractError:
                return False
            if current_build != expected_build:
                return False
        elif current_build != base_build or (
            not common_update
            and base_build.count(b"# anshin-document-distribution-profile:v1") != 1
        ):
            return False
        if not common_update and current_agents != distribution_agents_adapter(
            base_agents
        ):
            return False
    elif "scripts/build_check.sh" in migration:
        if base_build is None:
            return False
        try:
            _adapter_spec_from_build(base_build)
            if current_build != distribution_adapter(base_build, base_hook):
                return False
        except ContractError:
            return False
    if DISTRIBUTION_HOOK_PATH in paths:
        if migration != {"scripts/build_check.sh", "AGENTS.md"} or base_hook is None:
            return False
        try:
            if current_hook != distribution_hook_adapter(base_hook):
                return False
        except ContractError:
            return False
    return True


def distribution_selection(repository_root: Path) -> str:
    target = (
        distribution_git(repository_root, "rev-parse", "--verify", "origin/main")
        .strip()
        .decode("ascii")
    )
    head = (
        distribution_git(repository_root, "rev-parse", "HEAD").strip().decode("ascii")
    )
    base = (
        distribution_git(repository_root, "merge-base", target, head)
        .strip()
        .decode("ascii")
    )
    common_diff = ("diff", "--no-ext-diff", "--no-textconv", "--no-renames")
    path_commands = (
        (*common_diff, "--name-only", "-z", f"{base}...{head}", "--"),
        (*common_diff, "--name-only", "-z", "--cached", "--"),
        (*common_diff, "--name-only", "-z", "--"),
        ("ls-files", "--others", "--exclude-standard", "-z"),
    )
    paths: set[str] = set()
    for command in path_commands:
        for raw in distribution_git(repository_root, *command).split(b"\0"):
            if raw:
                paths.add(os.fsdecode(raw))
    extra: dict[str, bytes] = {}
    if "scripts/build_check.sh" in paths or "AGENTS.md" in paths:
        for name, path in (
            ("build", "scripts/build_check.sh"),
            ("agents", "AGENTS.md"),
        ):
            current = repository_root / path
            if not current.is_file() or current.is_symlink():
                return f"repository-fast {base} {target} {head} -"
            extra[f"current_{name}"] = current.read_bytes()
            extra[f"base_{name}"] = distribution_git(
                repository_root, "show", f"{base}:{path}"
            )
    if DISTRIBUTION_HOOK_PATH in paths:
        hook = repository_root / DISTRIBUTION_HOOK_PATH
        if not hook.is_file() or hook.is_symlink():
            return f"repository-fast {base} {target} {head} -"
        extra["current_hook"] = hook.read_bytes()
        extra["base_hook"] = distribution_git(
            repository_root, "show", f"{base}:{DISTRIBUTION_HOOK_PATH}"
        )
    agent_paths = {path for path in paths if Path(path).name == "AGENTS.md"}
    if agent_paths:
        try:
            contract = json.loads(
                (
                    repository_root / "scripts/document_governance_contract.json"
                ).read_text()
            )
            policy_hash = str(contract.get("ai_policy_block_sha256") or "")
            if policy_hash:
                policy_agents = {}
                for path in agent_paths:
                    current = repository_root / path
                    if current.is_symlink() or not current.is_file():
                        return f"repository-fast {base} {target} {head} -"
                    policy_agents[path] = (
                        distribution_git(repository_root, "show", f"{base}:{path}"),
                        current.read_bytes(),
                    )
                extra.update(policy_hash=policy_hash, policy_agents=policy_agents)
        except (OSError, UnicodeError, json.JSONDecodeError):
            return f"repository-fast {base} {target} {head} -"
    if not distribution_paths_eligible(paths, **extra):
        return f"repository-fast {base} {target} {head} -"
    # Fingerprinting an arbitrary index only proves it did not change, not that
    # its payload was verified. Every layer must contain the old or new asset.
    trees = []
    for revision in (base, head):
        entries = {}
        for row in distribution_git(
            repository_root, "ls-tree", "-z", revision, "--", *sorted(paths)
        ).split(b"\0"):
            if row:
                metadata, name = row.split(b"\t", 1)
                mode, kind, oid = metadata.split()
                entries[os.fsdecode(name)] = (mode, kind, oid)
        trees.append(entries)
    index = {}
    for row in distribution_git(
        repository_root, "ls-files", "--stage", "-z", "--", *sorted(paths)
    ).split(b"\0"):
        if row:
            metadata, name = row.split(b"\t", 1)
            mode, oid, stage = metadata.split()
            if stage != b"0":
                raise ContractError("distribution index has unresolved entries")
            index[os.fsdecode(name)] = (mode, b"blob", oid)
    digest = hashlib.sha256()
    for path in sorted(paths):
        current = repository_root / path
        if not current.is_file() or current.is_symlink():
            raise ContractError(
                "distribution asset is missing or is not a regular file"
            )
        previous = trees[0].get(path)
        if (
            previous is None
            or previous[0] not in {b"100644", b"100755"}
            or previous[1] != b"blob"
        ):
            raise ContractError("distribution baseline is not a regular tracked asset")
        allowed = {
            distribution_git(
                repository_root, "cat-file", "blob", previous[2].decode("ascii")
            ),
            current.read_bytes(),
        }
        for layer in (trees[1], index):
            entry = layer.get(path)
            if entry is None or entry[:2] != previous[:2]:
                raise ContractError("distribution asset mode or presence changed")
            if (
                distribution_git(
                    repository_root, "cat-file", "blob", entry[2].decode("ascii")
                )
                not in allowed
            ):
                raise ContractError(
                    "distribution commit/index contains unverified bytes"
                )
        digest.update(os.fsencode(path) + b"\0")
        digest.update(hashlib.sha256(current.read_bytes()).digest())
    for arguments in (
        (*common_diff, "--raw", "-z", "--cached", "--"),
        (*common_diff, "--raw", "-z", "--"),
        ("ls-files", "--stage", "-z", "--", *sorted(paths)),
    ):
        digest.update(distribution_git(repository_root, *arguments))
    return f"document-distribution {base} {target} {head} {digest.hexdigest()}"


def _quality_plan_json(value: dict[str, Any]) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def canonical_execution_base(
    repository_root: Path,
    prior: dict[str, Any],
    *,
    staged: bool = False,
    head: str | None = None,
) -> str:
    """Resolve current scope only; recorded historical source bases stay exact."""
    candidate = head or "HEAD"
    aware = bool(prior.get("identities", {}).get("check_inputs"))
    if not aware:
        try:
            blob = distribution_git(
                repository_root,
                "show",
                (
                    ":scripts/document_governance_portable.py"
                    if staged
                    else f"{candidate}:scripts/document_governance_portable.py"
                ),
            )
            aware = CHECK_INPUT_MARKER in blob
        except ContractError:
            pass  # Legacy producers need not distribute this optional contract.
    base = (
        distribution_git(repository_root, "merge-base", candidate, "origin/main")
        .decode()
        .strip()
        if aware
        else prior.get("revision")
    )
    if not isinstance(base, str) or re.fullmatch(r"[0-9a-f]{40}", base) is None:
        raise ContractError("current execution base is invalid")
    return base


def _validated_prior_view(
    repository_root: Path,
    *,
    authority: Path | None = None,
    prior_state: dict[str, Any] | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Share one validated immutable prior only within its caller's CLI scope."""
    import importlib.util

    authority = authority or Path(
        os.environ.get("ANSHIN_GOVERNANCE_ROOT", str(repository_root))
    )
    supplied = Path(os.environ["ANSHIN_BUILD_CHECK_PRIOR_RESULT_PATH"])
    identity = (repository_root.resolve(), authority.resolve(), supplied.resolve())
    if prior_state is not None and "view" in prior_state:
        prior_identity, module, prior = prior_state["view"]
        if prior_identity != identity:
            raise ContractError("prior validation scope changed within invocation")
        return module, prior
    spec = importlib.util.spec_from_file_location(
        "_check_reuse_authority", authority / "sh/change_check.py"
    )
    if spec is None or spec.loader is None:
        raise ContractError("check reuse authority is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    prior = module.load_prior_result(repository_root, supplied)
    if prior_state is not None:
        prior_state["view"] = identity, module, prior
    return module, prior


def prior_quality_scope(
    repository_root: Path,
    *,
    governance_root: Path | None = None,
    _prior_state: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """Use the existing prior-result verifier before accepting a delta scope."""
    supplied = os.environ.get("ANSHIN_BUILD_CHECK_PRIOR_RESULT_PATH")
    if not supplied:
        return None
    authority = governance_root or (
        Path(os.environ["ANSHIN_GOVERNANCE_ROOT"])
        if os.environ.get("ANSHIN_GOVERNANCE_ROOT")
        else None
    )
    if authority is None:
        raise ContractError("prior-result validation requires ANSHIN_GOVERNANCE_ROOT")
    selector = authority / "sh/change_check.py"
    if not selector.is_file() or selector.is_symlink():
        raise ContractError("prior-result verifier is unavailable")
    try:
        module, prior = _validated_prior_view(
            repository_root, authority=authority, prior_state=_prior_state
        )
        staged = (
            os.environ.get("ANSHIN_BUILD_CHECK_CALLER") == "pre-commit"
            and os.environ.get("ANSHIN_BUILD_CHECK_CHANGE_SCOPE") == "staged"
        )
        head = distribution_git(repository_root, "rev-parse", "HEAD").decode().strip()
        base = canonical_execution_base(
            repository_root, prior, staged=staged, head=head
        )
        scope_key = (base, head, staged)
        if _prior_state is not None and _prior_state.get("scope_key") == scope_key:
            return base, _prior_state["plan"]
        value = (
            module.build_staged_execution_plan(repository_root, base=base)
            if staged
            else module.build_plan(repository_root, base, head)
        )
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        raise ContractError(str(exc) or "prior check result was rejected") from exc
    try:
        plan = value if staged else value["execution_plan"]
        paths = plan["paths"]
        if (
            not isinstance(paths, list)
            or paths != sorted(set(paths))
            or any(not isinstance(path, str) for path in paths)
            or not staged
            and (value["base_revision"] != base or value["revision"] != head)
        ):
            raise ValueError("invalid prior scope")
    except (ValueError, KeyError, TypeError) as exc:
        raise ContractError("prior-result verifier returned an invalid scope") from exc
    if _prior_state is not None:
        _prior_state.update(scope_key=scope_key, plan=plan)
    return base, plan


def _distribution_changed_paths(
    repository_root: Path, *, accepted_base: str | None = None
) -> list[str]:
    # The native commit hook has already rejected partial staging and emits
    # exact index paths. Its stored plan must be validated against that same
    # index, including GIT_INDEX_FILE, rather than earlier branch commits or
    # unrelated working files. Direct/branch qualification keeps all inputs.
    if accepted_base is None and (
        os.environ.get("ANSHIN_BUILD_CHECK_CALLER") == "pre-commit"
        and os.environ.get("ANSHIN_BUILD_CHECK_CHANGE_SCOPE") == "staged"
    ):
        reader = repository_root / "scripts/pre_commit_plan.py"
        if not reader.is_file() or reader.is_symlink():
            raise ContractError("native staged-path reader is unavailable")
        completed = subprocess.run(
            [sys.executable, "-I", str(reader), "--staged-paths"],
            cwd=repository_root,
            capture_output=True,
            check=False,
        )
        if completed.returncode:
            raise ContractError("native staged-path reader rejected repository input")
        return sorted(
            {
                path.decode("utf-8", errors="surrogateescape")
                for path in completed.stdout.split(b"\0")
                if path
            }
        )
    target = accepted_base or (
        distribution_git(repository_root, "rev-parse", "--verify", "origin/main")
        .strip()
        .decode("ascii")
    )
    if accepted_base is not None and (
        os.environ.get("ANSHIN_BUILD_CHECK_CALLER") == "pre-commit"
        and os.environ.get("ANSHIN_BUILD_CHECK_CHANGE_SCOPE") == "staged"
    ):
        return sorted(
            {
                os.fsdecode(path)
                for path in distribution_git(
                    repository_root,
                    "diff",
                    "--cached",
                    "--name-only",
                    "--no-renames",
                    "-z",
                    accepted_base,
                    "--",
                ).split(b"\0")
                if path
            }
        )
    head = (
        distribution_git(repository_root, "rev-parse", "HEAD").strip().decode("ascii")
    )
    base = accepted_base or (
        distribution_git(repository_root, "merge-base", target, head)
        .strip()
        .decode("ascii")
    )
    values: set[str] = set()
    for arguments in (
        ("diff", "--name-only", "--no-renames", "-z", base, head, "--"),
        ("diff", "--cached", "--name-only", "--no-renames", "-z", "--"),
        ("diff", "--name-only", "--no-renames", "-z", "--"),
        ("ls-files", "--others", "--exclude-standard", "-z"),
    ):
        values.update(
            path.decode("utf-8", errors="surrogateescape")
            for path in distribution_git(repository_root, *arguments).split(b"\0")
            if path
        )
    return sorted(values)


def _adapter_spec(repository_root: Path) -> dict[str, Any]:
    build = repository_root / "scripts/build_check.sh"
    if not build.is_file() or build.is_symlink():
        raise ContractError("build-check adapter is missing")
    return _adapter_spec_from_build(build.read_bytes())


def _frontend_removed_projects(
    repository_root: Path,
    *,
    base: str,
    tree: str,
    module_source: bytes | None = None,
    config_source: bytes | None = None,
) -> dict[str, Any]:
    """Reuse the repository's release owner for an exact Git deletion proof."""
    config_source = (
        config_source
        if config_source is not None
        else (repository_root / "config/release-impact.json").read_bytes()
    )
    previous = json.loads(
        distribution_git(repository_root, "show", f"{base}:config/release-impact.json")
    )
    candidate = json.loads(config_source)
    if not (set(previous.get("projects", {})) - set(candidate.get("projects", {}))):
        return {"files": [], "units": []}
    module_source = (
        module_source
        if module_source is not None
        else (repository_root / "scripts/vercel-release-plan.mjs").read_bytes()
    )
    with tempfile.TemporaryDirectory(
        prefix="anshin-removed-project-plan-"
    ) as directory:
        module = Path(directory) / "vercel-release-plan.mjs"
        module.write_bytes(module_source)
        command = [
            "node",
            "--input-type=module",
            "-e",
            """
import { pathToFileURL } from 'node:url';
const owner = await import(pathToFileURL(process.argv[1]).href);
if (typeof owner.removedProjectsFromGit !== 'function') throw new Error('removed project native owner unavailable');
const proof = owner.removedProjectsFromGit({ cwd: process.argv[2], baseSha: process.argv[3],
  currentSha: process.argv[4], config: JSON.parse(process.argv[5]) });
console.log(JSON.stringify(proof));
""",
            str(module),
            str(repository_root),
            base,
            tree,
            config_source.decode("utf-8"),
        ]
        completed = subprocess.run(command, check=False, text=True, capture_output=True)
    if completed.returncode:
        raise ContractError(
            completed.stderr.strip() or "removed project native proof failed"
        )
    value = json.loads(completed.stdout)
    if (
        not isinstance(value, dict)
        or set(value) != {"files", "units"}
        or any(
            not isinstance(value[key], list)
            or any(not isinstance(item, str) for item in value[key])
            for key in ("files", "units")
        )
    ):
        raise ContractError("removed project native proof is invalid")
    return value


def _native_selected_checks(
    repository_root: Path,
    spec: dict[str, Any],
    paths: list[str],
    *,
    removed_projects: dict[str, Any] | None = None,
) -> tuple[list[str], str, bool]:
    selector = spec["selector"]
    selector_paths = paths
    modern_frontend = spec["kind"] == "frontend-root" and spec["plan_args"] == [
        "--root-quality-plan"
    ]
    if spec["kind"] == "frontend-root" and not modern_frontend:
        prefix = "apps/anshin-frontend/"
        if not all(path.startswith(prefix) for path in paths):
            return ["frontend-root-full"], "high", True
        selector_paths = [path[len(prefix) :] for path in paths]
    if spec["kind"] == "core-native":
        wrapper = """import importlib.util,json,sys
from pathlib import Path
sys.dont_write_bytecode=True
root=Path.cwd().resolve(); selector=(root/sys.argv[1]).resolve()
if root not in selector.parents: raise SystemExit('selector escaped snapshot')
spec=importlib.util.spec_from_file_location('_anshin_exact_selector',selector)
if spec is None or spec.loader is None: raise SystemExit('selector import failed')
module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
if not callable(getattr(module,'quality_plan',None)) or not callable(getattr(module,'_quality_candidate_identity',None)): raise SystemExit('selector pure planner is unavailable')
module._quality_candidate_identity=lambda:{'qualification':False}
try: plan=module.quality_plan(sys.argv[2:],profile='auto')
except module.SelectionError as exc: print(str(exc),file=sys.stderr); raise SystemExit(2)
print(json.dumps(plan,sort_keys=True))
"""
        command = [sys.executable, "-I", "-c", wrapper, selector, *selector_paths]
    elif modern_frontend:
        if removed_projects is None:
            removed_projects = {"files": [], "units": []}
            if (
                "config/release-impact.json" in paths
                and (repository_root / ".git").exists()
            ):
                base = (
                    distribution_git(
                        repository_root, "merge-base", "HEAD", "origin/main"
                    )
                    .strip()
                    .decode("ascii")
                )
                tree = (
                    distribution_git(repository_root, "write-tree")
                    .strip()
                    .decode("ascii")
                )
                removed_projects = _frontend_removed_projects(
                    repository_root, base=base, tree=tree
                )
        wrapper = """const path=require('node:path');
const selector=path.resolve(process.argv[1]);
// Historical native selectors read Git identity at module load and planning.
// Supply nonqualification identity only; evaluate owners/checks from source.
const cp=require('node:child_process');
cp.execFileSync=(command,args,options={})=>{
 if(command!=='git') throw new Error('snapshot process launch is forbidden');
 let value;
 if(args[0]==='rev-parse' && args[1]==='--show-toplevel') value=process.cwd()+'\\n';
 else if(args[0]==='rev-parse' && args[1]==='--show-object-format') value='sha1\\n';
 else if((args[0]==='rev-parse' && ['HEAD','HEAD^{tree}'].includes(args[1])) ||
         (args[0]==='merge-base' && args.join(' ')==='merge-base HEAD origin/main')) value='0'.repeat(40)+'\\n';
 else if([
  ['diff','--cached','--binary','--no-ext-diff'],
  ['diff','--name-only','-z','--no-renames','--'],
  ['diff','--name-only','-z','--no-renames','0'.repeat(40),'HEAD','--'],
  ['ls-files','--stage','-z'],
  ['ls-files','-z','--others','--exclude-standard'],
 ].some(allowed=>JSON.stringify(allowed)===JSON.stringify(args))) value='';
 else throw new Error('snapshot Git command is not identity-only');
 return options.encoding ? value : Buffer.from(value);
};
const modulePlan=require(selector);
if(typeof modulePlan.rootQualityPlan!=='function') throw new Error('root pure planner unavailable');
const plan=modulePlan.rootQualityPlan(process.argv.slice(3),{identity:()=>({qualification:false}),removedProjects:JSON.parse(process.argv[2])});
console.log(JSON.stringify(plan));
"""
        command = [
            "node",
            "-e",
            wrapper,
            selector,
            json.dumps(removed_projects),
            *selector_paths,
        ]
    else:
        command = [
            "node" if selector.endswith(".js") else sys.executable,
            selector,
            *spec["plan_args"],
            *selector_paths,
        ]
    completed = subprocess.run(
        command,
        cwd=repository_root,
        check=False,
        text=True,
        capture_output=True,
    )
    if completed.returncode != 0:
        raise ContractError(
            completed.stderr.strip() or "repository-native quality plan failed"
        )
    if spec["kind"] == "frontend-root" and not modern_frontend:
        lines = completed.stdout.splitlines()
        modes = [
            line.removeprefix("mode: ") for line in lines if line.startswith("mode: ")
        ]
        command_markers = [
            index for index, line in enumerate(lines) if line == "commands:"
        ]
        if (
            len(modes) != 1
            or modes[0] not in {"fast", "full"}
            or len(command_markers) != 1
        ):
            raise ContractError("repository-native quality plan is invalid")
        marker = command_markers[0]
        command_lines = [
            line.strip() for line in lines[marker + 1 :] if line.startswith("  ")
        ]
        if len(command_lines) != 1:
            raise ContractError("repository-native quality plan is invalid")
        try:
            native_argv = shlex.split(command_lines[0])
        except ValueError as exc:
            raise ContractError("repository-native quality plan is invalid") from exc
        expected = (
            ["./scripts/build_check.sh", "--fast", *selector_paths]
            if modes[0] == "fast"
            else ["./scripts/build_check.sh"]
        )
        if native_argv != expected:
            raise ContractError("repository-native quality plan command differs")
        if modes[0] == "fast":
            return ["frontend-root-fast"], "normal", False
        return ["frontend-root-full"], "high", True
    try:
        native = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise ContractError("repository-native quality plan is not JSON") from exc
    if modern_frontend:
        if (
            not isinstance(native, dict)
            or not isinstance(native.get("rootFullRisk"), bool)
            or native.get("files") != paths
        ):
            raise ContractError("repository-native root quality plan is invalid")
        checks = native.get("checks")
        if (
            not isinstance(checks, list)
            or not checks
            or any(not isinstance(check, str) or not check for check in checks)
            or len(set(checks)) != len(checks)
        ):
            raise ContractError(
                "repository-native root quality plan has invalid check IDs"
            )
        return (
            sorted(checks),
            (
                "high"
                if native["rootFullRisk"] or native.get("appMode") == "full"
                else "normal"
            ),
            native["rootFullRisk"],
        )
    candidate = native.get("candidate", native) if isinstance(native, dict) else None
    if not isinstance(candidate, dict):
        raise ContractError("repository-native quality plan is invalid")
    raw_checks = candidate.get("checks", native.get("checks", []))
    if not isinstance(raw_checks, list):
        raise ContractError("repository-native quality plan is invalid")
    checks: list[str] = []
    for item in raw_checks:
        name = item.get("id") if isinstance(item, dict) else item
        if not isinstance(name, str) or not name or name in checks:
            raise ContractError("repository-native quality plan has invalid check IDs")
        checks.append(name)
    checks.sort()
    if not checks:
        raise ContractError("repository-native quality plan selected no checks")
    native_paths = candidate.get("paths", native.get("paths"))
    if native_paths is not None and sorted(native_paths) != paths:
        raise ContractError("repository-native quality plan paths differ")
    full = bool(
        candidate.get("full_risk", candidate.get("requires_full", False))
        or native.get("full_risk", native.get("requires_full", False))
    )
    risk = "high" if full else "normal"
    return checks, risk, full


def _plan_dependencies(repository_root: Path, spec: dict[str, Any]) -> list[str]:
    dependencies = sorted(set(DISTRIBUTION_PATHS) | set(spec["dependencies"]))
    for relative in dependencies:
        target = repository_root / relative
        if not target.is_file() or target.is_symlink():
            raise ContractError(f"quality-plan dependency is unavailable: {relative}")
    return dependencies


def _document_distribution_eligible(repository_root: Path, paths: list[str]) -> bool:
    allowed = set(DISTRIBUTION_PATHS) | {
        "AGENTS.md",
        "scripts/build_check.sh",
        DISTRIBUTION_HOOK_PATH,
    }
    allowed.update(path for path in paths if Path(path).name == "AGENTS.md")
    if not set(paths).issubset(allowed):
        return False
    try:
        contract = json.loads(
            (repository_root / "scripts/document_governance_contract.json").read_text(
                encoding="utf-8"
            )
        )
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    expected_hashes = {
        "checker_sha256": "scripts/document_governance_portable.py",
        "runner_sha256": "scripts/run_document_governance_guard.sh",
        "guard_test_sha256": "scripts/test_document_governance_guard.sh",
    }
    for key, relative in expected_hashes.items():
        target = repository_root / relative
        if (
            not target.is_file()
            or target.is_symlink()
            or contract.get(key) != hashlib.sha256(target.read_bytes()).hexdigest()
        ):
            return False
    if (repository_root / ".git").exists():
        try:
            return distribution_selection(repository_root).startswith(
                "document-distribution "
            )
        except ContractError:
            return False
    expected_modes = {
        "scripts/document_governance_portable.py": 0o755,
        "scripts/run_document_governance_guard.sh": 0o755,
        "scripts/test_document_governance_guard.sh": 0o755,
        "scripts/document_governance_contract.json": 0o644,
    }
    return all(
        stat.S_IMODE((repository_root / relative).stat().st_mode) == mode
        for relative, mode in expected_modes.items()
    )


def explain_quality_plan(repository_root, plan, change_id=None):
    """Read-only view. Keep this object distinct from an executable plan."""
    view = {
        key: plan.get(key)
        for key in (
            "profile",
            "risk",
            "owner_ids",
            "selected_checks",
            "reasons",
            "requires_full",
            "requires_fixed_sha",
            "paths",
        )
    }
    view.update(
        qualification=False,
        reuse="decided-at-execution",
        integration="explicit-instruction-required",
        release="anshin.release.impact-gate",
    )
    if change_id:
        if not re.fullmatch("[a-zA-Z0-9_-]+", change_id):
            raise ContractError("invalid change contract name")
        root = Path(
            os.environ.get("ANSHIN_GOVERNANCE_ROOT") or repository_root
        ).resolve()
        contract = root / "documents/specs/changes" / (change_id + ".change.yaml")
        if contract.resolve() != contract or not contract.is_file():
            raise ContractError("change contract is missing or redirected")
        # The repository stores change contracts as JSON-compatible YAML.
        data = json.loads(contract.read_text(encoding="utf-8"))
        view.update(
            change_id=data["change_id"],
            owner=data["owner"],
            base_commits=data["concurrency"]["base_commits"],
            change_risk=data["risk_level"],
            production_change=data["production_change"],
            monitoring_owner=data["monitoring"]["owner"],
        )
    return view


def distribution_quality_plan(
    repository_root: Path, paths: list[str] | None = None
) -> dict[str, Any]:
    """Return the exact local plan for the existing distribution profile."""
    prior_scope = prior_quality_scope(repository_root) if paths is None else None
    if prior_scope:
        if prior_scope[1]["paths"] != _distribution_changed_paths(
            repository_root, accepted_base=prior_scope[0]
        ):
            raise ContractError("prior quality plan does not match current paths")
        return prior_scope[1]
    selected_paths = (
        _distribution_changed_paths(
            repository_root, accepted_base=prior_scope[0] if prior_scope else None
        )
        if paths is None
        else sorted(set(paths))
    )
    if not selected_paths:
        raise ContractError("quality plan requires changed paths")
    # The Gitless producer can prove the immutable common bundle only. Build,
    # hook, and AGENTS normalizations are accepted by bootstrap after their
    # exact base-derived bytes are checked; arbitrary edits take the native gate.
    document_only = _document_distribution_eligible(repository_root, selected_paths)
    spec = _adapter_spec(repository_root)
    if document_only:
        checks = ["document-governance-distribution"]
        profile = "document-distribution"
        risk = "normal"
        requires_full = False
        reasons = ["SELECTED_DOCUMENT_DISTRIBUTION"]
        deferred = ["repository-runtime", "business-test"]
    elif spec["kind"] == "legacy":
        checks = ["repository-canonical"]
        profile = "repository-canonical"
        risk, requires_full = "normal", False
        reasons = ["SELECTED_REPOSITORY_CANONICAL"]
        deferred = []
    else:
        checks, risk, requires_full = _native_selected_checks(
            repository_root, spec, selected_paths
        )
        profile = "repository-native"
        reasons = ["SELECTED_REPOSITORY_NATIVE"]
        deferred = []
    dependencies = _plan_dependencies(repository_root, spec)
    dependency = hashlib.sha256()
    for relative in dependencies:
        dependency.update(relative.encode() + b"\0")
        dependency.update((repository_root / relative).read_bytes())
    value: dict[str, Any] = {
        "schema": QUALITY_PLAN_SCHEMA,
        "profile": profile,
        "risk": risk,
        "reasons": reasons,
        "paths": selected_paths,
        "deferred": deferred,
        "owner_ids": checks,
        "selected_tests": [],
        "selected_checks": checks,
        "requires_fixed_sha": True,
        "requires_full": requires_full,
        "producer_command": ["bash", "scripts/build_check.sh", "--print-plan"],
        "producer_dependencies": dependencies,
        "command_sha256": hashlib.sha256(
            (repository_root / "scripts/build_check.sh").read_bytes()
        ).hexdigest(),
        "dependency_sha256": dependency.hexdigest(),
    }
    value["plan_sha256"] = hashlib.sha256(_quality_plan_json(value)).hexdigest()
    return value


def execute_distribution_quality_plan(
    repository_root: Path,
    plan_path: Path,
    *,
    timing_parent=None,
    result_path: Path | None = None,
    _prior_state: dict[str, Any] | None = None,
) -> None:
    prior_state = _prior_state if _prior_state is not None else {}
    validate_distribution_quality_plan(
        repository_root, plan_path, _prior_state=prior_state
    )
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    if plan["profile"] == "document-distribution":
        raise ContractError("document-distribution is executed by the shell adapter")
    spec = _adapter_spec(repository_root)

    def operations_candidate() -> dict[str, Any]:
        candidate = json.loads(
            subprocess.check_output(
                [sys.executable, spec["selector"], "--candidate"],
                cwd=repository_root,
            )
        )
        if (
            not isinstance(candidate, dict)
            or candidate.get("exact_candidate") is not True
        ):
            raise ContractError(
                "Operations working tree must match the full candidate index"
            )
        return candidate

    operations_input = (
        operations_candidate() if OPERATIONS_CATALOG in spec["dependencies"] else None
    )
    timing_context = {**plan, "parent_span_id": timing_parent}
    started = check_execution_start(repository_root, plan, _prior_state=prior_state)
    selection = started["execution"]
    inputs_sha256 = hashlib.sha256(
        _quality_plan_json(started["runtime_inputs"])
    ).hexdigest()
    completed_checks: list[str] = []

    def finish(status: str, failed: list[str]) -> None:
        if operations_input is not None and operations_candidate() != operations_input:
            raise ContractError("Operations candidate changed during verification")
        if result_path is not None:
            write_distribution_check_result(
                repository_root,
                plan_path,
                result_path,
                status,
                completed_checks=completed_checks,
                failed_check=failed,
                expected_check_inputs_sha256=inputs_sha256,
                _prior_state=prior_state,
            )
        else:
            validate_distribution_quality_plan(
                repository_root, plan_path, _prior_state=prior_state
            )
            current = check_runtime_inputs(repository_root, plan)
            if hashlib.sha256(_quality_plan_json(current)).hexdigest() != inputs_sha256:
                raise ContractError(
                    "quality execution inputs changed during verification"
                )
            if status == "passed":
                validate_completed_check_coverage(plan, selection, completed_checks)

    def run(command: list[str], names: list[str]) -> None:
        try:
            completed = observed_run(
                command,
                check_ids=names,
                context=timing_context,
                cwd=repository_root,
                check=False,
            )
        except BaseException:
            finish("failed", names)
            raise
        if completed.returncode:
            finish("failed", names)
            raise ContractError("repository-native check failed: " + ", ".join(names))
        completed_checks.extend(names)

    if plan["profile"] == "repository-canonical":
        if spec["kind"] != "legacy" or plan["selected_checks"] != [
            "repository-canonical"
        ]:
            raise ContractError("repository canonical plan does not match its adapter")
        command = ["bash", "scripts/build_check.sh", *spec["invocation"]]
        if selection["run_checks"]:
            run(command, selection["run_checks"])
        finish("passed", [])
        return
    if plan["profile"] != "repository-native" or spec["kind"] == "legacy":
        raise ContractError("repository-native plan does not match its adapter")
    if spec["kind"] == "frontend-root" and spec["plan_args"] == ["--root-quality-plan"]:
        raise ContractError("Frontend stored plans execute in the native shell")
    if spec["kind"] == "frontend-root":
        selected = set(plan["selected_checks"])
        if (
            not selected
            or not selected.issubset({"frontend-root-fast", "frontend-root-full"})
            or plan["requires_full"] != ("frontend-root-full" in selected)
        ):
            raise ContractError("repository-native frontend plan is invalid")
    if spec["kind"] == "core-native":
        raise ContractError("Core stored plans execute in the native shell")
    for check_id in selection["run_checks"]:
        if spec["kind"] == "selector-direct":
            command = [
                sys.executable,
                spec["selector"],
                *spec["execution_args"],
                check_id,
            ]
        elif spec["kind"] == "build-focus":
            command = ["bash", "scripts/build_check.sh", "--focus", check_id]
        elif spec["kind"] == "core-native":
            if check_id == "core-fast":
                command = ["bash", "scripts/build_check.sh", "--fast", *plan["paths"]]
            else:
                command = [
                    sys.executable,
                    spec["selector"],
                    *spec["execution_args"],
                    check_id,
                ]
        elif spec["kind"] == "frontend-root":
            if check_id == "frontend-root-fast":
                command = ["bash", "scripts/build_check.sh", "--fast", *plan["paths"]]
            elif check_id == "frontend-root-full":
                command = ["bash", "scripts/build_check.sh", "--full"]
            else:
                raise ContractError(f"repository-native check is unknown: {check_id}")
        else:
            raise ContractError("repository-native execution kind is unsupported")
        run(command, [check_id])
    finish("passed", [])


def validate_distribution_quality_plan(
    repository_root: Path,
    plan_path: Path,
    *,
    _prior_state: dict[str, Any] | None = None,
) -> str | None:
    if not plan_path.is_file() or plan_path.is_symlink():
        raise ContractError("quality plan is missing or is not a regular file")
    if stat.S_IMODE(plan_path.stat().st_mode) != 0o600:
        raise ContractError("quality plan mode must be 0600")
    try:
        actual = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ContractError("quality plan is not valid JSON") from exc
    prior_scope = prior_quality_scope(repository_root, _prior_state=_prior_state)
    accepted_base = prior_scope[0] if prior_scope else None
    required_keys = {
        "schema",
        "profile",
        "risk",
        "reasons",
        "paths",
        "deferred",
        "owner_ids",
        "selected_tests",
        "selected_checks",
        "requires_fixed_sha",
        "requires_full",
        "producer_command",
        "producer_dependencies",
        "command_sha256",
        "dependency_sha256",
        "plan_sha256",
    }
    unsigned = dict(actual) if isinstance(actual, dict) else {}
    actual_hash = unsigned.pop("plan_sha256", None)
    if (
        set(actual) != required_keys
        or actual.get("schema") != QUALITY_PLAN_SCHEMA
        or actual_hash != hashlib.sha256(_quality_plan_json(unsigned)).hexdigest()
        or (prior_scope is not None and actual != prior_scope[1])
        or actual.get("paths")
        != _distribution_changed_paths(repository_root, accepted_base=accepted_base)
        or actual.get("selected_checks")
        != sorted(set(actual.get("selected_checks", [])))
        or not actual.get("selected_checks")
        or actual.get("owner_ids") != actual.get("selected_checks")
        or actual.get("producer_command")
        != ["bash", "scripts/build_check.sh", "--print-plan"]
        or actual.get("risk") not in {"low", "normal", "high", "critical"}
        or not isinstance(actual.get("requires_fixed_sha"), bool)
        or not isinstance(actual.get("requires_full"), bool)
    ):
        raise ContractError("quality plan does not match the current repository input")

    spec = _adapter_spec(repository_root)
    dependencies = _plan_dependencies(repository_root, spec)
    digest = hashlib.sha256()
    for relative in dependencies:
        digest.update(relative.encode() + b"\0")
        digest.update((repository_root / relative).read_bytes())
    document_only = _document_distribution_eligible(repository_root, actual["paths"])
    if (
        actual.get("producer_dependencies") != dependencies
        or actual.get("command_sha256")
        != hashlib.sha256(
            (repository_root / "scripts/build_check.sh").read_bytes()
        ).hexdigest()
        or actual.get("dependency_sha256") != digest.hexdigest()
        or (actual.get("profile") == "document-distribution") != document_only
        or (
            actual.get("profile") == "repository-canonical"
            and (
                spec["kind"] != "legacy"
                or actual.get("selected_checks") != ["repository-canonical"]
            )
        )
        or (actual.get("profile") == "repository-native" and spec["kind"] == "legacy")
        or actual.get("profile")
        not in {
            "document-distribution",
            "repository-canonical",
            "repository-native",
        }
    ):
        raise ContractError("quality plan does not match the current repository input")

    return accepted_base


# anshin-check-inputs:v1
def _runtime_read_declaration(value: Any) -> dict[str, list[str]] | None:
    """Use one owner declaration for tracked and actual filesystem reads."""
    if not isinstance(value, dict) or set(value) != {"paths", "globs"}:
        return None
    for kind, items in value.items():
        if not isinstance(items, list) or any(
            not isinstance(item, str)
            or not item
            or Path(item).is_absolute()
            or ".." in Path(item).parts
            or "\\" in item
            or "\x00" in item
            or (kind == "paths" and any(char in item for char in "*?[]"))
            or (
                kind == "globs"
                and any("**" in part and part != "**" for part in Path(item).parts)
            )
            for item in items
        ):
            return None
    return value


def _runtime_glob_paths(directory: Path, parts: tuple[str, ...]) -> set[Path]:
    """Expand only the declared glob, propagating filesystem read failures."""
    if not parts:
        return {directory}
    component, remaining = parts[0], parts[1:]
    if "**" in component and component != "**":
        raise ValueError("recursive wildcard must be a complete path component")
    if not any(character in component for character in "*?["):
        # Native glob resolves literal components through the filesystem. On
        # case-insensitive Mac volumes a differently cased alias can still read
        # a file; case-sensitive fnmatch alone would miss that actual input.
        source = directory / component
        try:
            mode = source.lstat().st_mode
        except FileNotFoundError:
            return set()
        if stat.S_ISLNK(mode):
            raise OSError("unresolved runtime glob branch")
        if not remaining:
            return {source}
        return _runtime_glob_paths(source, remaining) if stat.S_ISDIR(mode) else set()
    # Path.glob can suppress scandir errors. An unreadable branch must not be
    # mistaken for an empty read inventory that would authorize reuse.
    with os.scandir(directory) as iterator:
        entries = list(iterator)
    matches: set[Path] = set()
    if component == "**":
        matches.update(_runtime_glob_paths(directory, remaining))
        for entry in entries:
            if entry.is_symlink():
                raise OSError("unresolved runtime glob branch")
            if entry.is_dir(follow_symlinks=False):
                matches.update(_runtime_glob_paths(Path(entry.path), parts))
    else:
        for entry in entries:
            if not fnmatch.fnmatchcase(entry.name, component):
                continue
            source = Path(entry.path)
            if entry.is_symlink():
                raise OSError("unresolved runtime glob branch")
            if not remaining:
                matches.add(source)
            elif entry.is_dir(follow_symlinks=False):
                matches.update(_runtime_glob_paths(source, remaining))
    return matches


def _runtime_read_inventory(repository_root: Path, declaration: Any) -> str | None:
    reads = _runtime_read_declaration(declaration)
    if reads is None:
        return None
    try:
        files = {repository_root / relative for relative in reads["paths"]}
        for pattern in reads["globs"]:
            files.update(_runtime_glob_paths(repository_root, Path(pattern).parts))
        digest = {}
        for source in sorted(files):
            relative = source.relative_to(repository_root)
            current = repository_root
            for part in relative.parts:
                current /= part
                if stat.S_ISLNK(current.lstat().st_mode):
                    raise OSError("unresolved runtime read")
            source.resolve().relative_to(repository_root.resolve())
            if not source.is_file():
                raise OSError("unresolved runtime read")
            digest[relative.as_posix()] = hashlib.sha256(
                source.read_bytes()
            ).hexdigest()
        return hashlib.sha256(_quality_plan_json(digest)).hexdigest()
    except (OSError, ValueError, TypeError):
        return None


def check_input_definitions(
    repository_root: Path,
    checks: list[str],
    paths: list[str],
    *,
    revision: str | None = None,
) -> dict[str, dict[str, str]]:
    """Fingerprint existing owners' exact source, without changing selection.

    Git mode/blob records include additions and deletions. Undeclared owners
    conservatively depend on the complete tree; aggregates keep their original
    granularity. No historical producer is assigned new evidence retroactively.
    """

    def git(*args: str) -> bytes:
        return distribution_git(repository_root, *args)

    records: dict[str, tuple[str, str]] = {}
    raw = (
        git("ls-tree", "-rz", revision)
        if revision
        else git("ls-files", "--stage", "-z")
    )
    for item in raw.split(b"\0"):
        if not item:
            continue
        meta, name = item.split(b"\t", 1)
        mode, middle, last = meta.decode().split()
        if revision:
            oid = last
            regular = middle == "blob"
        else:
            oid = middle
            regular = last == "0"
        if not regular or mode not in {"100644", "100755"}:
            return {}
        records[os.fsdecode(name)] = (mode, oid)

    # Only this records snapshot is shared. Index/revision paths are never used
    # as mutable cache keys, and a later observer obtains fresh records again.
    blobs: dict[str, bytes] = {}
    syntax_trees: dict[tuple[str, str], ast.Module] = {}

    def read(relative: str) -> bytes:
        oid = records[relative][1]
        if oid not in blobs:
            blobs[oid] = git("cat-file", "blob", oid)
        return blobs[oid]

    def syntax_tree(relative: str) -> ast.Module:
        key = (relative, records[relative][1])
        if key not in syntax_trees:
            syntax_trees[key] = ast.parse(read(relative), filename=relative)
        return syntax_trees[key]

    portable = "scripts/document_governance_portable.py"
    if portable not in records or CHECK_INPUT_MARKER not in read(portable):
        return {}
    common = {
        p
        for p in records
        if p
        in {
            "scripts/build_check.sh",
            portable,
            "scripts/quality_gate_plan.py",
            "scripts/run_unittest_shards.py",
            "config/quality-gate-test-ownership.json",
            "pnpm-lock.yaml",
            "package-lock.json",
            "uv.lock",
            "pyproject.toml",
            ".node-version",
            ".python-version",
            "apps/anshin-frontend/scripts/select-build-check.js",
            "apps/anshin-frontend/scripts/build-check-plan.js",
            "apps/anshin-frontend/scripts/build-check.config.json",
        }
    }
    owned: dict[str, set[str]] = {}
    runtime_reads: dict[str, Any] = {}
    catalog = "config/quality-gate-test-ownership.json"
    core_catalog = "config/quality_gate/heavy_test_inventory.json"
    core_checks = {}
    core_reuse_runtime = {}
    if catalog in records:
        ownership = json.loads(read(catalog))
        domains = ownership["domains"]
        runtime_reads = ownership.get("runtime_reads", {})
        if not isinstance(runtime_reads, dict):
            runtime_reads = {}
        # This is the same impact owner catalogue used by the canonical selector.
        # Unowned support code remains common rather than being silently omitted.
        for relative in records:
            owners = [
                d
                for d in domains
                if relative in d["exact_paths"]
                or relative.startswith(tuple(d["prefix_paths"]))
            ]
            if owners:
                for domain in owners:
                    for test in domain["tests"]:
                        owned.setdefault(test, set()).add(relative)
            elif (
                not relative.startswith("tests/test_")
                and (
                    "/" not in relative
                    or relative.startswith(("scripts/", "sh/", "config/", "deploy/"))
                )
                and Path(relative).suffix
                in {".py", ".sh", ".json", ".yaml", ".yml", ".toml", ".lock"}
            ):
                common.add(relative)
    elif core_catalog in records:
        # Core's existing execution catalog owns these declarations too. Change
        # owners alone are not a read closure; only declared consumer reads can
        # narrow a check's source inputs. Unknown checks retain the whole tree.
        inventory = json.loads(read(core_catalog))
        # Historical Core sources have neither declaration key. Preserve their
        # exact whole-tree and legacy command protocol when reconstructing raw
        # results; new catalog metadata must never be assigned retroactively.
        if "reuse_runtime" in inventory or "runtime_reads" in inventory:
            core_checks = inventory.get("checks", {})
            core_reuse_runtime = inventory.get("reuse_runtime", {})
            if not isinstance(core_reuse_runtime, dict):
                core_reuse_runtime = {}
            runtime_reads = inventory.get("runtime_reads", {})
            if not isinstance(core_checks, dict):
                core_checks = {}
            if not isinstance(runtime_reads, dict):
                runtime_reads = {}
            common.update(
                p
                for p in records
                if p
                in {
                    "scripts/select_ai_targeted_tests.py",
                    "poetry.lock",
                    "pytest.ini",
                }
            )
    else:
        selector = "apps/anshin-frontend/scripts/select-build-check.js"
        if selector in records and b"--check-input-owners" in read(selector):
            # The existing pure selector runs once from exact declared blobs.
            with tempfile.TemporaryDirectory(prefix="anshin-check-owners-") as tmp:
                root = Path(tmp)
                spec = repository_adapter_spec(read("scripts/build_check.sh"))
                dependencies = set(spec.get("dependencies", [])) | {selector}
                for relative in dependencies:
                    if relative in records:
                        target = root / relative
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(read(relative))
                completed = subprocess.run(
                    ["node", str(root / selector), "--check-input-owners"],
                    input=json.dumps(sorted(records)),
                    text=True,
                    capture_output=True,
                    cwd=root,
                    check=False,
                )
                if completed.returncode:
                    raise ContractError("check input owner metadata failed")
                metadata = json.loads(completed.stdout)
                owned = {name: set(items) for name, items in metadata["checks"].items()}
                complete = set(metadata.get("complete_checks", []))
                # Change ownership is not a proof of a leaf's dependencies.
                # Only complete consumer declarations may narrow the closure.
                owned = {
                    name: items for name, items in owned.items() if name in complete
                }
    definitions = {}
    dependency_digests: dict[tuple[Any, ...], str] = {}

    def imported_sources(sources: set[str]) -> set[str]:
        # Dependency fingerprinting only: no AST rule, new gate or code execution.
        # Dynamic imports cannot prove a narrow closure and retain the whole tree.
        pending = [p for p in sources if p.endswith(".py")]
        seen: set[str] = set()
        while pending:
            relative = pending.pop()
            if relative in seen:
                continue
            seen.add(relative)
            try:
                tree = syntax_tree(relative)
            except (SyntaxError, UnicodeError):
                return set(records)
            for node in ast.walk(tree):
                # Loader references may be aliased before they are called.
                # Their unresolved source closure stays conservative as well.
                if (
                    isinstance(node, ast.Import)
                    and any(
                        item.name.split(".")[0] in {"importlib", "runpy"}
                        for item in node.names
                    )
                    or isinstance(node, ast.ImportFrom)
                    and (
                        (node.module or "").split(".")[0] in {"importlib", "runpy"}
                        or any(
                            item.name in {"__import__", "exec", "eval"}
                            for item in node.names
                        )
                    )
                    or isinstance(node, ast.Name)
                    and node.id in {"__import__", "exec", "eval"}
                    or isinstance(node, ast.Attribute)
                    and node.attr
                    in {
                        "import_module",
                        "spec_from_file_location",
                        "run_path",
                        "run_module",
                        "SourceFileLoader",
                    }
                ):
                    return set(records)
                modules: list[str] = []
                if isinstance(node, ast.Import):
                    modules = [item.name for item in node.names]
                elif isinstance(node, ast.ImportFrom):
                    base = node.module or ""
                    if node.level:
                        parent = relative.split("/")[: -node.level]
                        base = ".".join([*parent, *([base] if base else [])])
                    modules = [
                        base,
                        *(
                            base + "." + item.name
                            for item in node.names
                            if item.name != "*"
                        ),
                    ]
                for module in modules:
                    pieces = module.split(".")
                    candidates = ["/".join(pieces) + ".py"] + [
                        "/".join(pieces[:length]) + "/__init__.py"
                        for length in range(1, len(pieces) + 1)
                    ]
                    candidates += [
                        str(Path(relative).parent / ("/".join(pieces) + ".py"))
                    ]
                    for dependency in candidates:
                        if dependency in records and dependency not in sources:
                            sources.add(dependency)
                            pending.append(dependency)
        return sources

    for name in checks:
        module = (
            "/".join(name.split(".")[:2]) + ".py" if name.startswith("tests.") else ""
        )
        sources = {
            p
            for owner, items in owned.items()
            if owner == name
            or owner.startswith(name + ".")
            or name.startswith(owner + ".")
            for p in items
        }
        if module in records:
            sources.add(module)
        reads = _runtime_read_declaration(runtime_reads.get(name))
        if reads is not None:
            sources.update(
                relative
                for relative in records
                if relative in reads["paths"]
                or any(Path(relative).match(pattern) for pattern in reads["globs"])
            )
        if name in {"repository-static", "root-diff"}:
            # Whitespace/document/static scanners must inspect the current scope.
            sources = set(records)
        elif (
            not sources
            or name
            in {"frontend:app-full", "frontend:app-fast", "root-workspace-analysis"}
            or name.startswith("frontend:business:")
            or name == "frontend:test:team-care-proxy-business"
            or name == "source-contract-regressions"
        ):
            sources = set(records)
        if name.startswith("tests."):
            roots = {module} if module in records else set(sources)
            roots.update(
                str(parent / "__init__.py")
                for parent in Path(module).parents
                if str(parent) != "." and str(parent / "__init__.py") in records
            )
            sources |= imported_sources(roots)
        elif (
            name in core_checks
            and reads is not None
            and name != "source-contract-regressions"
        ):
            if not (
                name == "openapi-contract-regressions"
                and core_reuse_runtime.get(name) == "local-process"
            ):
                sources |= imported_sources(set(sources))
            # This one supported consumer resolves its production dynamic/source
            # reads through its existing real OpenAPI fingerprint at runtime.
            # Every other unresolved dynamic owner retains whole-tree fallback.
        selected = sorted(sources | common)
        command = {
            "check": name,
            "runner": {
                p: records[p]
                for p in sorted(common)
                if p
                in {
                    "scripts/build_check.sh",
                    portable,
                    "scripts/quality_gate_plan.py",
                    "scripts/run_unittest_shards.py",
                    "apps/anshin-frontend/scripts/select-build-check.js",
                }
            },
        }
        if name in core_checks:
            # Other checks' argv/declarations are tracking data, not this
            # consumer's command. The selector itself remains a common input.
            command["catalog_check"] = core_checks[name]
        context_paths = (
            name in {"repository-static", "root-diff"}
            or "affected" in name
            or "app-" in name
        )
        tracked_paths = name == "root-vercel-release-plan"
        dependency_key = (tuple(selected), tracked_paths, context_paths)
        if dependency_key not in dependency_digests:
            dependency: dict[str, Any] = {p: records[p] for p in selected}
            if tracked_paths:
                dependency["$tracked_paths"] = {
                    p: records[p][0] for p in sorted(records)
                }
            if context_paths:
                dependency["$context_paths"] = paths
            dependency_digests[dependency_key] = hashlib.sha256(
                _quality_plan_json(dependency)
            ).hexdigest()
        definitions[name] = {
            "command_sha256": hashlib.sha256(_quality_plan_json(command)).hexdigest(),
            "dependency_sha256": dependency_digests[dependency_key],
        }
    return definitions


def operations_probe_source(
    repository_root: Path,
) -> tuple[Path, bytes, dict[str, str]]:
    """Read the actual Operations carrier from the registered fixed common checkout."""
    import types

    configured = os.environ.get("ANSHIN_GOVERNANCE_ROOT", "")
    workspace_setting = os.environ.get("ANSHIN_WORKSPACE_ROOT", "")
    if not configured:
        raise ContractError(
            "Operations client contract requires ANSHIN_GOVERNANCE_ROOT"
        )
    supplied = Path(configured).expanduser().absolute()
    root = supplied.resolve()
    if supplied != root:
        raise ContractError("Operations probe common checkout is not physical")
    # Bootstrap only from the existing canonical workspace's Git registration.
    # Unknown Root code and its status/config helpers must never run first.
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    environment["GIT_OPTIONAL_LOCKS"] = "0"

    def git(at: Path, *arguments: str) -> bytes:
        result = subprocess.run(
            [
                "/usr/bin/git",
                "--no-replace-objects",
                "-c",
                "core.fsmonitor=false",
                "-C",
                str(at),
                *arguments,
            ],
            env=environment,
            capture_output=True,
            check=False,
        )
        if result.returncode:
            raise ContractError("Operations probe common checkout cannot be inspected")
        return result.stdout

    # Use the same primary-clone layouts as Core's existing pre-push entry.
    # Never infer a workspace from the parent of an isolated worktree.
    if workspace_setting:
        workspace = Path(workspace_setting).expanduser().resolve()
    else:
        common = Path(
            os.fsdecode(
                git(
                    repository_root,
                    "rev-parse",
                    "--path-format=absolute",
                    "--git-common-dir",
                )
            ).strip()
        ).resolve()
        primary = common.parent
        if common.name != ".git":
            raise ContractError(
                "Operations client candidate has no canonical primary checkout"
            )
        if primary.name == "backend" and primary.parent.name == "anshin":
            workspace = primary.parent.parent
        elif primary.name == "anshin-backend":
            workspace = primary.parent
        else:
            raise ContractError(
                "Operations client candidate is outside the canonical workspace layout"
            )
    anchor = workspace / "anshin"
    if anchor.resolve() != anchor:
        raise ContractError("Operations probe common checkout is not physical")
    # Same Infra repository identity required by Core's existing local_runtime.
    if (
        git(anchor, "remote", "get-url", "origin").decode().strip()
        != "git@github.com:HirotsuguMatsumoto/anshin-infra.git"
    ):
        raise ContractError("Operations probe common repository identity differs")
    registered = {
        Path(os.fsdecode(field[len(b"worktree ") :]))
        for field in git(anchor, "worktree", "list", "--porcelain", "-z").split(b"\0")
        if field.startswith(b"worktree ")
    }
    if root not in registered:
        raise ContractError("Operations probe common worktree is not registered")
    if not root.is_dir() or (root / ".git").is_symlink():
        raise ContractError("Operations probe common checkout is not physical")
    if Path(
        os.fsdecode(git(root, "rev-parse", "--show-toplevel")).strip()
    ).resolve() != root or git(
        root, "rev-parse", "--path-format=absolute", "--git-common-dir"
    ) != git(
        anchor, "rev-parse", "--path-format=absolute", "--git-common-dir"
    ):
        raise ContractError("Operations probe common worktree identity differs")
    if git(root, "status", "--porcelain", "--untracked-files=all"):
        raise ContractError("Operations probe common checkout must be clean and fixed")

    helper_inputs = {}

    def common_helper(name: str) -> Any:
        path = root / "scripts" / (name + ".py")
        if path.is_symlink() or not path.is_file() or path.resolve() != path:
            raise ContractError("Operations probe common helper is not a regular file")
        source = path.read_bytes()
        helper_inputs[path.relative_to(root).as_posix()] = hashlib.sha256(
            source
        ).hexdigest()
        module = types.ModuleType("_operations_probe_" + name)
        module.__file__ = str(path)
        exec(compile(source, str(path), "exec"), module.__dict__)
        # Bind helper Git reads to the same isolated snapshot without changing
        # Core's process environment or its `scripts` package/module inventory.
        module.os = types.SimpleNamespace(**{**vars(os), "environ": environment})
        return module

    try:
        runner = common_helper("run_document_governance_build_check")
        paths = common_helper("workspace_paths")
        workspace = paths.resolve_workspace_root(repository_root=root)
        registry = runner.load_registry(root)
        registry_path = root / "documents/_governance/repository-registry.json"
        helper_inputs[registry_path.relative_to(root).as_posix()] = hashlib.sha256(
            registry_path.read_bytes()
        ).hexdigest()
        entries = [
            item for item in registry["document_roots"] if item.get("id") == "anshin"
        ]
        if len(entries) != 1:
            raise ContractError(
                "Operations probe common root registration is ambiguous"
            )
        primary = paths.resolve_repository_path(
            workspace, "anshin", [entries[0]["repository_path"]]
        )
        registered = runner.roots_for_repository(
            workspace_root=workspace,
            repository_root=root,
            registry=registry,
        )
        if (
            "anshin",
            (root / entries[0]["documents_path"]).resolve(),
        ) not in registered:
            raise ContractError("Operations probe common checkout is not registered")
        if primary != anchor:
            raise ContractError(
                "Operations probe common root registration differs from workspace"
            )
        if not runner.roots_for_repository(
            workspace_root=workspace,
            repository_root=repository_root,
            registry=registry,
        ):
            raise ContractError(
                "Operations client candidate repository is not registered"
            )
    except ContractError:
        raise
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        raise ContractError(
            "Operations probe common inputs cannot be resolved"
        ) from exc
    relative = "scripts/repair_worker_operations_endpoint.py"
    path = root / relative
    if path.is_symlink() or not path.is_file() or path.resolve() != path:
        raise ContractError("Operations probe source is not a regular file")
    revision = git(root, "rev-parse", "HEAD").decode().strip()
    tree = git(root, "rev-parse", "HEAD^{tree}").decode().strip()
    source = path.read_bytes()
    if source != git(root, "show", revision + ":" + relative):
        raise ContractError("Operations probe source differs from its fixed revision")
    return (
        path,
        source,
        {
            "root_id": "anshin",
            "revision": revision,
            "tree": tree,
            "path": relative,
            "source_sha256": hashlib.sha256(source).hexdigest(),
            "resolver_sha256": hashlib.sha256(
                _quality_plan_json(helper_inputs)
            ).hexdigest(),
        },
    )


def check_runtime_inputs(
    repository_root: Path,
    plan: dict[str, Any],
    *,
    toolchain: dict[str, str] | None = None,
) -> dict[str, Any]:
    with execution_timing(
        "build.inputs", plan["selected_checks"], context=plan
    ) as observation:
        result = _check_runtime_inputs(repository_root, plan, toolchain=toolchain)
        observation.update(status="returned", returncode=None)
        try:
            observation["inputs_sha256"] = hashlib.sha256(
                _quality_plan_json(result)
            ).hexdigest()
        except Exception:
            pass  # Missing measurement cannot change the input observer's result.
        return result


def _core_openapi_pytest_inputs_known(repository_root: Path, *, extra=()) -> bool:
    """Unknown pytest loaders/configuration disable reuse, never execution."""

    def durations_only(value: Any) -> bool:
        if not isinstance(value, str):
            return False
        arguments = shlex.split(value)
        while arguments:
            argument = arguments.pop(0)
            if argument == "--durations" and arguments and arguments[0].isdigit():
                arguments.pop(0)
            elif re.fullmatch(r"--durations=\d+", argument) is None:
                return False
        return True

    try:
        if os.environ.get("PYTEST_PLUGINS", "").strip() or not durations_only(
            os.environ.get("PYTEST_ADDOPTS", "")
        ):
            return False
        # The actual command's targets search these directories before root.
        # Root's explicit pytest section also stops ancestor configuration search.
        for directory in (
            repository_root,
            repository_root / "tests",
            repository_root / "tests/scripts",
            *extra,
        ):
            for name in (
                "pytest.toml",
                ".pytest.toml",
                "pytest.ini",
                ".pytest.ini",
                "tox.ini",
                "setup.cfg",
                "pyproject.toml",
            ):
                path = directory / name
                if path.exists() or path.is_symlink():
                    if path != repository_root / "pyproject.toml" or path.is_symlink():
                        return False
        from _pytest.config.findpaths import load_config_dict_from_file

        configuration = load_config_dict_from_file(repository_root / "pyproject.toml")
        if configuration is None:
            return False
        for name, entry in configuration.items():
            value = getattr(entry, "value", entry)
            if name == "addopts":
                if not durations_only(value):
                    return False
            elif name not in {
                "asyncio_mode",
                "asyncio_default_fixture_loop_scope",
                "asyncio_default_test_loop_scope",
            } or not isinstance(value, str):
                return False
        return True
    except Exception:
        return False  # Missing/malformed parser input is not a proof of reuse.


def _core_openapi_input_fingerprint(
    repository_root: Path, routing: set[str]
) -> str | None:
    """Observe the existing producer without importing or mutating this process."""
    if not _core_openapi_pytest_inputs_known(repository_root):
        return None
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in routing and key != "CORE_STUDY_EXPECTED_INDEX_TREE"
    }
    try:
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                "from scripts.openapi_contract import "
                "openapi_contract_fingerprint; print(openapi_contract_fingerprint() or '')",
            ],
            cwd=repository_root,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            check=False,
            timeout=30,
        )
        value = completed.stdout.strip()
        if completed.returncode == 0 and re.fullmatch(r"[0-9a-f]{64}", value):
            return value
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def _frontend_wsl_relay(value: str) -> bool:
    """Recognize only the current WSL launcher's transient routing socket."""
    match = re.fullmatch(r"/run/WSL/([1-9][0-9]*)_interop", value)
    if (
        not match
        or sys.platform != "linux"
        or "microsoft" not in os.uname().release.lower()
    ):
        return False
    try:
        info = Path(value).lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0:
            return False
        pid = os.getppid()
        for _ in range(64):
            if pid <= 1:
                break
            process = Path("/proc") / str(pid)
            if str(pid) == match[1]:
                return process.stat().st_uid == 0 and (
                    process / "comm"
                ).read_text().startswith("Relay(")
            pid = int((process / "stat").read_bytes().rsplit(b") ", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return False
    return False


def _workspace_analysis_inputs(root: Path) -> str | None:
    """Bind the installed local tool tree. Unknown ambient files prevent reuse."""
    try:
        root = root.resolve(strict=True)
        modules = root / "node_modules"
        if not (modules / ".modules.yaml").is_file() or modules.is_symlink():
            return None
        # Tracked sources are already bound to the entire Git tree. Only
        # generated TypeScript and Vitest caches may vary independently.
        ignored = distribution_git(
            root,
            "ls-files",
            "--others",
            "--ignored",
            "--exclude-standard",
            "--directory",
            "-z",
        )
        # Output-only paths of the existing compiler, generator, Vite,
        # Storybook and browser steps. Their creation during the run is
        # not input drift. Never accept a redirected or unknown path.
        generated_files = {
            "apps/anshin-frontend/tsconfig.tsbuildinfo",
            "apps/anshin-frontend/.tsbuildinfo_precommit",
            "apps/anshin-frontend/.model-gen-cache.json",
        }
        generated_dirs = {
            "apps/anshin-frontend/build",
            "apps/anshin-study/dist",
            "apps/anshin-frontend/storybook-static",
            "apps/anshin-study/test-results",
            "apps/anshin-services/test-results",
        }
        trees = []
        for name in filter(None, ignored.split(b"\0")):
            relative = Path(os.fsdecode(name))
            path = root / relative
            if relative.as_posix() == "apps/anshin-frontend/tmp":
                # Only an empty, ordinary coordination lock can be ignored.
                if path.resolve(strict=True) != path or not path.is_dir():
                    return None
                for entry in path.iterdir():
                    if (
                        entry.name != "compiled-business-build.lock"
                        or entry.is_symlink()
                        or not entry.is_file()
                        or entry.stat().st_size
                    ):
                        return None
                continue
            if relative.name == ".vercel" and relative.parent == Path("."):
                if (
                    path.resolve(strict=True) != path
                    or not path.is_dir()
                    or any(path.iterdir())
                ):
                    return None
                continue
            if relative.as_posix() in generated_files:
                if path.resolve(strict=True) != path or not path.is_file():
                    return None
                continue
            if relative.as_posix() in generated_dirs:
                if path.resolve(strict=True) != path or not path.is_dir():
                    return None
                continue
            if (
                relative.name != "node_modules"
                or (root / relative).resolve() != root / relative
            ):
                return None
            trees.append(root / relative)
        if modules not in trees:
            return None
        digest = hashlib.sha256()
        # The action-button guard reads the branch delta, not only HEAD files.
        # Bind that input even when the Git trees on two branches are equal.
        for args in (
            ("diff", "--name-only", "--diff-filter=ACMR", "origin/main...HEAD"),
            ("diff", "--name-only", "--diff-filter=ACMR"),
            ("diff", "--cached", "--name-only", "--diff-filter=ACMR"),
            ("ls-files", "--others", "--exclude-standard"),
        ):
            digest.update(hashlib.sha256(distribution_git(root, *args, "-z")).digest())
        bases = {str(tree) for tree in trees}
        pending = sorted(bases)
        prefix = len(str(root)) + 1
        while pending:
            directory = pending.pop()
            with os.scandir(directory) as entries:
                for entry in sorted(entries, key=lambda item: item.name):
                    # Only the published, non-executable tutorial in the
                    # package store is outside the application environment.
                    if entry.name == ".env" or entry.name.startswith(".env."):
                        if (
                            entry.name == ".env"
                            and entry.is_file(follow_symlinks=False)
                            and Path(directory).is_relative_to(modules / ".pnpm")
                            and Path(directory).parts[-4:]
                            == (
                                "style-dictionary",
                                "examples",
                                "advanced",
                                "create-react-app",
                            )
                        ):
                            continue
                        return None
                    if (
                        directory in bases
                        and entry.name in {".vite", ".vite-temp"}
                        and entry.is_dir(follow_symlinks=False)
                    ):
                        continue
                    info = entry.stat(follow_symlinks=False)
                    digest.update(os.fsencode(entry.path[prefix:]) + b"\0")
                    digest.update(str(info.st_mode).encode() + b"\0")
                    if entry.is_symlink():
                        target = Path(entry.path).resolve(strict=True)
                        if not target.is_relative_to(root) or ".git" in target.parts:
                            return None
                        digest.update(os.fsencode(os.readlink(entry.path)) + b"\0")
                    elif stat.S_ISDIR(info.st_mode):
                        pending.append(entry.path)
                    elif stat.S_ISREG(info.st_mode):
                        with open(entry.path, "rb", buffering=0) as stream:
                            if not os.path.samestat(info, os.fstat(stream.fileno())):
                                return None
                            if info.st_size <= 1048576:
                                digest.update(hashlib.sha256(stream.read()).digest())
                            else:
                                digest.update(
                                    hashlib.file_digest(stream, "sha256").digest()
                                )
                    else:
                        return None
        return digest.hexdigest()
    except (OSError, RuntimeError, ValueError, ContractError, AttributeError):
        return None


def _frontend_business_inputs(repository_root: Path, names: set[str]) -> str | None:
    return _frontend_runtime_digest(repository_root, names, "business-inputs")


def _frontend_runtime_digest(repository_root, names, operation):
    """One fresh, owner-observed runtime for the complete selected set."""
    if not names:
        return None
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "apps/anshin-frontend/scripts/team-care-proxy-runtime/run.py",
                operation,
            ],
            cwd=repository_root,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=120,
        )
        digest = result.stdout.strip()
        return digest if re.fullmatch("[0-9a-f]{64}", digest) else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _check_runtime_inputs(
    repository_root: Path,
    plan: dict[str, Any],
    *,
    toolchain: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Observe current inputs; missing external closure never enables reuse."""
    import importlib.metadata

    definitions = check_input_definitions(
        repository_root, plan["selected_checks"], plan["paths"]
    )
    tools = dict(toolchain or {"python": platform.python_version()})
    if not definitions:
        return {
            "policy_revision": "AI-DD-20261101.1",
            "toolchain": tools,
            "image": "none",
            "environment": platform.system().lower(),
            "command_sha256": plan["command_sha256"],
            "dependency_sha256": plan["dependency_sha256"],
        }
    frontend = (
        repository_root / "apps/anshin-frontend/scripts/select-build-check.js"
    ).is_file()
    if frontend:
        for tool in ("node", "pnpm"):
            try:
                tools[tool] = subprocess.check_output(
                    [tool, "--version"], text=True, stderr=subprocess.DEVNULL
                ).strip()
                executable = shutil.which(tool)
                tools[tool + "_executable"] = (
                    hashlib.sha256(Path(executable).resolve().read_bytes()).hexdigest()
                    if executable
                    else "unknown"
                )
            except (OSError, subprocess.CalledProcessError):
                tools[tool] = "unknown"
    else:
        for package in ("jsonschema", "PyYAML", "cryptography"):
            try:
                tools[package] = importlib.metadata.version(package)
            except importlib.metadata.PackageNotFoundError:
                tools[package] = "not-installed"
    try:
        # Include transitive packages as well as direct imports. A new/missing
        # distribution is an input change, even when its parent version is fixed.
        packages = sorted(
            (distribution.metadata["Name"], distribution.version)
            for distribution in importlib.metadata.distributions()
        )
        tools["python_packages"] = (
            hashlib.sha256(_quality_plan_json(packages)).hexdigest()
            if all(name and version for name, version in packages)
            else "unknown"
        )
    except (OSError, ValueError, TypeError, KeyError):
        tools["python_packages"] = "unknown"
    for tool in ("git", "bash"):
        executable = shutil.which(tool)
        try:
            tools[tool] = (
                hashlib.sha256(Path(executable).resolve().read_bytes()).hexdigest()
                if executable
                else "unknown"
            )
        except OSError:
            tools[tool] = "unknown"
    try:
        tools["git_version"] = subprocess.check_output(
            ["git", "--version"], text=True, stderr=subprocess.DEVNULL
        ).strip()
        if platform.system() == "Darwin":
            # Apple's /usr/bin/git is a launcher; xcode-select chooses its backend.
            backend = subprocess.check_output(
                ["/usr/bin/xcrun", "--find", "git"],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
            tools["effective_git_executable"] = hashlib.sha256(
                Path(backend).resolve().read_bytes()
            ).hexdigest()
    except (OSError, subprocess.CalledProcessError):
        tools["effective_git_executable"] = "unknown"
    tools["os_release"] = platform.platform()
    tools["python_executable"] = hashlib.sha256(
        Path(sys.executable).resolve().read_bytes()
    ).hexdigest()
    if Path("/usr/bin/git").is_file():
        tools["system_git_executable"] = hashlib.sha256(
            Path("/usr/bin/git").read_bytes()
        ).hexdigest()
    runtime_declarations = {}
    declarations = {}
    ownership = repository_root / "config/quality-gate-test-ownership.json"
    if not ownership.is_file():
        ownership = repository_root / "config/quality_gate/heavy_test_inventory.json"
    auth_catalog = repository_root / "config/quality_gate/test_ownership.json"
    if not ownership.is_file() and auth_catalog.is_file():
        ownership = auth_catalog
    if ownership.is_file():
        catalog = json.loads(ownership.read_text())
        runtime_declarations = catalog.get("reuse_runtime", {})
        declarations = catalog.get("runtime_reads", {})
        if not isinstance(runtime_declarations, dict):
            runtime_declarations = {}
        if not isinstance(declarations, dict):
            declarations = {}
        if ownership == auth_catalog:
            runtime_declarations = {
                name: kind
                for name, kind in runtime_declarations.items()
                if name in ("python-compile", "shell-syntax")
            }
    business = set()
    suites = set()
    analysis = "root-workspace-analysis"
    analysis_input = None
    if frontend and any(
        name.startswith(("frontend:business:", "root-workspace-"))
        or name
        in {"root-local-quality-policy", "root-generated-url-glossary", analysis}
        for name in definitions
    ):
        try:
            owners = json.loads(
                subprocess.check_output(
                    [
                        "node",
                        "apps/anshin-frontend/scripts/select-build-check.js",
                        "--check-input-owners",
                    ],
                    input="[]",
                    text=True,
                    cwd=repository_root,
                    stderr=subprocess.DEVNULL,
                )
            )
            frontend_reads = owners.get("runtime_reads", {})
            runtime = owners.get("reuse_runtime")
            if isinstance(runtime, dict):
                suites = {
                    name
                    for name in definitions
                    if name.startswith("root-workspace-")
                    and runtime.get(name) == "workspace-suite-v1"
                }
            if suites or (
                analysis in definitions
                and isinstance(runtime, dict)
                and runtime.get(analysis) == "local-static-v1"
            ):
                analysis_input = _workspace_analysis_inputs(repository_root)
            if (
                isinstance(runtime, dict)
                and "frontend:test:team-care-proxy-business" not in definitions
            ):
                business = {
                    name
                    for name in definitions
                    if name.startswith("frontend:business:")
                    and runtime.get(name) == "synthetic-proxy-v1"
                }
            if not isinstance(frontend_reads, dict):
                frontend_reads = {}
            declarations = {
                **declarations,
                **{
                    name: frontend_reads.get(name)
                    for name in (
                        "root-local-quality-policy",
                        "root-generated-url-glossary",
                    )
                },
            }
        except (OSError, ValueError, TypeError, subprocess.CalledProcessError):
            pass  # Unknown reads leave only their own owner non-reusable.
    read_inputs = {}
    for name in definitions:
        digest = _runtime_read_inventory(repository_root, declarations.get(name))
        if digest is not None:
            read_inputs[name] = digest
    # Hash inherited controls, including unknown ambient overrides. Only
    # canonical routing/output and process-location values are excluded;
    # source/tree/scope and result provenance bind those separately.
    routing = {
        "ANSHIN_BUILD_CHECK_PRIOR_RESULT_PATH",
        "ANSHIN_BUILD_CHECK_RESULT_PATH",
        "ANSHIN_BUILD_CHECK_CALLER",
        "ANSHIN_BUILD_CHECK_CHANGE_SCOPE",
        "ANSHIN_BUILD_CHECK_EXPECTED_PROFILE",
        "GIT_INDEX_FILE",
        "GIT_PREFIX",
        "PWD",
        "OLDPWD",
        "SHLVL",
        "_",
        "PYTHONPYCACHEPREFIX",
        "PYTHONDONTWRITEBYTECODE",
        "CODEX_TOOL_CALL_ID",
        # macOS launchd resets this app/process identity in native children.
        "XPC_SERVICE_NAME",
    }
    ambient_environment = {
        k: hashlib.sha256(v.encode()).hexdigest()
        for k, v in os.environ.items()
        if k not in routing
    }
    if frontend and _frontend_wsl_relay(os.environ.get("WSL_INTEROP", "")):
        # Distinct from missing, foreign and overridden sockets. Keep WSLENV,
        # PATH, distribution and every other inherited input unchanged.
        ambient_environment["WSL_INTEROP"] = "local-wsl-relay-v1"
    openapi_input = None
    if (
        "openapi-contract-regressions" in definitions
        and runtime_declarations.get("openapi-contract-regressions") == "local-process"
        and "openapi-contract-regressions" in read_inputs
    ):
        openapi_input = _core_openapi_input_fingerprint(repository_root, routing)
    browser_suites = {
        name for name in suites if name.startswith("root-workspace-screen-")
    }
    browser_input = (
        _frontend_runtime_digest(repository_root, browser_suites, "screen-inputs")
        if browser_suites
        else None
    )
    business_input = _frontend_business_inputs(repository_root, business)
    observed = {}
    diagnostics = {}
    for name, definition in definitions.items():
        env = dict(ambient_environment)
        reusable = (
            "unknown" not in tools.values()
            and name in read_inputs
            and (
                runtime_declarations.get(name) == "local-process"
                or frontend
                and name in {"root-local-quality-policy", "root-generated-url-glossary"}
            )
        )
        if name == "source-contract-regressions" and reusable:
            tests = catalog.get("checks", {}).get(name, {}).get("argv", [])
            parents = {
                parent
                for test in tests
                if test.endswith(".py")
                for parent in (repository_root / test).parents
                if parent.is_relative_to(repository_root)
            }
            reusable = (
                "--noconftest" in tests
                and _core_openapi_pytest_inputs_known(repository_root, extra=parents)
                and not any(repository_root.glob(".env*"))
            )
        if name in suites or name == analysis:
            reusable = analysis_input is not None and "unknown" not in tools.values()
            env["workspace_analysis"] = analysis_input
            if name in browser_suites:
                env["playwright"] = browser_input
                reusable = reusable and browser_input is not None
            if name in suites and name != "root-workspace-openapi":
                from datetime import datetime, timedelta, timezone

                now = datetime.now(timezone.utc)
                env["suite_days"] = [
                    now.date().isoformat(),
                    now.astimezone(timezone(timedelta(hours=9))).date().isoformat(),
                    now.astimezone().date().isoformat(),
                ]
        if name == "openapi-contract-regressions":
            # This Core/Study tree carrier is not read by this OpenAPI consumer.
            # Other controls retain the existing ambient environment binding.
            env.pop("CORE_STUDY_EXPECTED_INDEX_TREE", None)
            env["openapi_contract_input"] = openapi_input
            reusable = reusable and openapi_input is not None
        # Business owners keep the full tracked tree in their definition.
        # Never upgrade a legacy batch, unknown runtime or non-synthetic run.
        if (
            name.startswith("frontend:business:")
            or name == "frontend:test:team-care-proxy-business"
        ):
            reusable = (
                name in business
                and business_input is not None
                and "unknown" not in tools.values()
            )
            if reusable:
                env["synthetic_proxy_runtime"] = business_input
        if name in {"root-document-governance", "document-governance-distribution"}:
            reusable = False  # foreign live document inputs are a separate owner
        if name in read_inputs:
            env["owner_read_inputs"] = read_inputs[name]
        if name == "systemslack-http-delivery":
            _, _, common = operations_probe_source(repository_root)
            # SHA/tree are provenance, not content invalidation. The consumer
            # obtains the same exact source through this helper.
            env["operations_probe_source"] = {
                key: common[key]
                for key in ("root_id", "path", "source_sha256", "resolver_sha256")
            }
        if name == "repository-static" and plan.get("document_repository_inputs"):
            # The native static owner also consumes foreign document snapshots.
            env["document_repository_inputs"] = hashlib.sha256(
                _quality_plan_json(plan["document_repository_inputs"])
            ).hexdigest()
        if not reusable:
            if "unknown" in tools.values():
                reason = "unknown-toolchain"
            elif name in browser_suites and browser_input is None:
                reason = "browser-input-unresolved"
            elif name in suites or name == analysis:
                reason = "workspace-input-unresolved"
            elif name in business:
                reason = "synthetic-input-unresolved"
            elif name in declarations and name not in read_inputs:
                reason = "declared-reads-unresolved"
            elif name in runtime_declarations:
                reason = "runtime-configuration-unresolved"
            else:
                reason = "requires-execution"
            diagnostics[name] = reason
        observed[name] = dict(
            definition,
            toolchain=tools,
            image="none",
            environment=hashlib.sha256(
                _quality_plan_json({"os": platform.system(), "env": env})
            ).hexdigest(),
            reusable=reusable,
        )
    value = {
        "policy_revision": "AI-DD-20261101.1",
        "toolchain": tools,
        "image": "none",
        "environment": platform.system().lower(),
        "command_sha256": plan["command_sha256"],
        "dependency_sha256": plan["dependency_sha256"],
    }
    if diagnostics and plan.get("plan_sha256"):
        _timing_emit(
            {
                "event": "execution-timing.v1",
                "state": "selection",
                "plan_sha256": plan["plan_sha256"],
                "reasons": diagnostics,
            }
        )
    if observed:
        value["check_inputs"] = observed
    return value


def check_execution_start(
    repository_root: Path,
    plan: dict[str, Any],
    *,
    toolchain: dict[str, str] | None = None,
    _prior_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Observe fresh execution inputs once and select checks from that snapshot."""
    current_inputs = check_runtime_inputs(repository_root, plan, toolchain=toolchain)
    selection = _check_execution_selection(
        repository_root, plan, current_inputs, _prior_state=_prior_state
    )
    timing_reuse(selection, context=plan)
    if plan.get("plan_sha256"):
        reused = {entry["name"] for entry in selection.get("reuse_assignments", [])}
        reasons = {}
        for name, value in current_inputs.get("check_inputs", {}).items():
            if name in reused:
                reason = "matched-prior-result"
            elif "unknown" in value.get("toolchain", {}).values():
                reason = "unknown-toolchain"
            elif not value.get("reusable"):
                continue  # The input observer emitted the specific cause.
            elif not os.environ.get("ANSHIN_BUILD_CHECK_PRIOR_RESULT_PATH"):
                reason = "no-prior-result"
            else:
                reason = "no-matching-passed-inputs"
            reasons[name] = reason
        _timing_emit(
            {
                "event": "execution-timing.v1",
                "state": "selection",
                "plan_sha256": plan["plan_sha256"],
                "reasons": reasons,
            }
        )
    return {"runtime_inputs": current_inputs, "execution": selection}


def check_execution_selection(
    repository_root: Path,
    plan: dict[str, Any],
    *,
    toolchain: dict[str, str] | None = None,
) -> dict[str, Any]:
    # Retain the selection-only API used by portable/distribution consumers.
    if not os.environ.get("ANSHIN_BUILD_CHECK_PRIOR_RESULT_PATH"):
        return {"run_checks": plan["selected_checks"], "reuse_assignments": []}
    return check_execution_start(repository_root, plan, toolchain=toolchain)[
        "execution"
    ]


def _check_execution_selection(
    repository_root: Path,
    plan: dict[str, Any],
    current_inputs: dict[str, Any],
    *,
    _prior_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    supplied = os.environ.get("ANSHIN_BUILD_CHECK_PRIOR_RESULT_PATH")
    if not supplied:
        return {"run_checks": plan["selected_checks"], "reuse_assignments": []}
    module, prior = _validated_prior_view(repository_root, prior_state=_prior_state)
    return module.gateway_evidence.select_check_reuse(
        prior,
        current_inputs=current_inputs,
        required_checks=plan["selected_checks"],
    )


def validate_completed_check_coverage(
    plan: dict[str, Any], selection: dict[str, Any], completed: list[str]
) -> None:
    executed = set(completed)
    reused = [item["name"] for item in selection["reuse_assignments"]]
    covered = [*completed, *reused]
    if (
        len(completed) != len(executed)
        or executed != set(selection["run_checks"])
        or len(covered) != len(set(covered))
        or set(covered) != set(plan["selected_checks"])
    ):
        raise ContractError("quality result check coverage is incomplete")


def write_distribution_check_result(
    repository_root: Path,
    plan_path: Path,
    result_path: Path,
    status: str,
    *,
    completed_checks: list[str] | None = None,
    failed_check: str | list[str] | None = None,
    expected_check_inputs_sha256: str | None = None,
    _prior_state: dict[str, Any] | None = None,
) -> None:
    """Write the existing v2 check-result family for one direct or staged run."""
    if status not in {"passed", "failed"}:
        raise ContractError("quality result status is invalid")
    prior_state = _prior_state if _prior_state is not None else {}
    accepted_base = validate_distribution_quality_plan(
        repository_root, plan_path, _prior_state=prior_state
    )
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    revision = distribution_git(repository_root, "rev-parse", "HEAD").decode().strip()
    tree = distribution_git(repository_root, "write-tree").decode().strip()
    staged = subprocess.run(
        ["git", "-C", str(repository_root), "diff", "--cached", "--quiet", "--"],
        check=False,
    )
    if staged.returncode not in {0, 1}:
        raise ContractError("unable to inspect staged distribution input")
    base_revision = accepted_base or revision
    if accepted_base is None and staged.returncode == 0:
        base_revision = (
            distribution_git(repository_root, "merge-base", "HEAD", "origin/main")
            .decode()
            .strip()
        )
    completed = completed_checks or []
    failed = ([failed_check] if isinstance(failed_check, str) else failed_check) or []
    if (
        len(completed) != len(set(completed))
        or not set(completed).issubset(plan["selected_checks"])
        or len(failed) != len(set(failed))
        or set(failed).intersection(completed)
        or not set(failed).issubset(plan["selected_checks"])
    ):
        raise ContractError("quality result check status is invalid")
    started = check_execution_start(repository_root, plan, _prior_state=prior_state)
    selection, current_inputs = started["execution"], started["runtime_inputs"]
    if (
        expected_check_inputs_sha256
        and expected_check_inputs_sha256
        != hashlib.sha256(_quality_plan_json(current_inputs)).hexdigest()
    ):
        raise ContractError("quality execution inputs changed during verification")
    run_checks = set(selection["run_checks"])
    if not set(completed).issubset(run_checks) or not set(failed).issubset(run_checks):
        raise ContractError("quality result includes a reused check as executed")
    if status == "passed" and completed_checks is not None:
        validate_completed_check_coverage(plan, selection, completed)
    statuses = []
    for name in plan["selected_checks"]:
        check_status = status
        if name not in run_checks:
            check_status = "not_run"
        elif status == "failed" and completed_checks is not None:
            check_status = (
                "passed"
                if name in completed
                else "failed" if name in failed else "not_run"
            )
        statuses.append({"name": name, "status": check_status})
    result: dict[str, Any] = {
        "schema": "anshin.check-results.v2",
        "kind": "check-results",
        "revision": revision,
        "check_plan_sha256": plan["plan_sha256"],
        "checks": statuses,
        "status": status,
        "identities": {
            "base_revision": base_revision,
            "tree": tree,
            "paths": plan["paths"],
            "policy_revision": "AI-DD-20261101.1",
            "plan_sha256": plan["plan_sha256"],
            "command_sha256": plan["command_sha256"],
            "dependency_sha256": plan["dependency_sha256"],
            "toolchain": {"python": platform.python_version()},
            "image": "none",
            "environment": platform.system().lower(),
        },
    }
    if current_inputs.get("check_inputs"):
        result["identities"].update(current_inputs)
        result["execution"] = selection
        if (
            os.environ.get("ANSHIN_BUILD_CHECK_CALLER") == "pre-commit"
            or staged.returncode == 1
        ):
            result["identities"]["source_kind"] = "index"
    result["result_sha256"] = hashlib.sha256(
        json.dumps(
            result, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()
    descriptor = os.open(result_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(
            json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True).encode()
        )
        stream.write(b"\n")


def test_distribution_profile() -> None:
    base = b'#!/usr/bin/env bash\ncd "$ROOT_DIR"\nlegacy\n'
    agents = b"existing policy\n"
    migration = set(DISTRIBUTION_PATHS) | {"scripts/build_check.sh", "AGENTS.md"}
    values = {
        "base_build": base,
        "current_build": distribution_adapter(base),
        "base_agents": agents,
        "current_agents": agents + DISTRIBUTION_AGENTS_ADAPTER.encode(),
    }
    cases = [
        (set(DISTRIBUTION_PATHS), {}, True),
        (set(), {}, False),
        ({"AGENTS.md"}, {}, False),
        (set(DISTRIBUTION_PATHS) | {"app/business.py"}, {}, False),
        (set(DISTRIBUTION_PATHS) | {"docs/日本語\n境界.md"}, {}, False),
        (migration, values, True),
        (
            migration,
            {**values, "current_build": values["current_build"] + b"extra\n"},
            False,
        ),
        (migration, {**values, "current_agents": b"arbitrary policy\n"}, False),
    ]
    for paths, kwargs, expected in cases:
        if distribution_paths_eligible(paths, **kwargs) != expected:
            raise ContractError("distribution profile regression failed")
    print("[document-governance-distribution-profile-test] OK cases=8")


def scalar(value: str) -> Any:
    value = value.strip()
    if not value or value in {"null", "~"}:
        return None
    if value == "[]":
        return []
    if value == "{}":
        return {}
    if value.lower() in {"true", "false"}:
        return value.lower() == "true"
    if value.startswith("[") and value.endswith("]"):
        try:
            parsed = ast.literal_eval(value)
        except (SyntaxError, ValueError):
            parsed = [scalar(item) for item in value[1:-1].split(",") if item.strip()]
        return parsed
    if (value.startswith("'") and value.endswith("'")) or (
        value.startswith('"') and value.endswith('"')
    ):
        return value[1:-1]
    if re.fullmatch(r"-?[0-9]+", value):
        return int(value)
    return value


def parse_top_level_yaml(text: str) -> dict[str, Any]:
    result: dict[str, Any] = {}
    current_list: str | None = None
    for raw_line in text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        if current_list and raw_line.strip().startswith("- "):
            result.setdefault(current_list, []).append(scalar(raw_line.strip()[2:]))
            continue
        if raw_line.startswith((" ", "\t")):
            continue
        match = re.match(r"^([A-Za-z0-9_]+):(?:\s*(.*))?$", raw_line)
        if not match:
            current_list = None
            continue
        key, raw_value = match.group(1), match.group(2) or ""
        if raw_value.strip():
            result[key] = scalar(raw_value)
            current_list = None
        else:
            result[key] = []
            current_list = key
    return result


def frontmatter(path: Path, *, text: str | None = None) -> dict[str, Any]:
    if text is None:
        text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ContractError("metadata v2 frontmatter is missing")
    try:
        end = next(
            index for index, line in enumerate(lines[1:], 1) if line.strip() == "---"
        )
    except StopIteration as exc:
        raise ContractError("metadata frontmatter is not terminated") from exc
    return parse_top_level_yaml("\n".join(lines[1:end]))


def iter_files(root: Path):
    for path in sorted(root.rglob("*")):
        if path.is_file() and not any(part in SKIP_PARTS for part in path.parts):
            yield path


def git_changed_paths(repository_root: Path) -> set[Path]:
    commands = (
        ["git", "-c", "core.quotePath=false", "diff", "--name-only"],
        ["git", "-c", "core.quotePath=false", "diff", "--cached", "--name-only"],
        ["git", "ls-files", "--others", "--exclude-standard"],
    )
    changed: set[Path] = set()
    for command in commands:
        completed = subprocess.run(
            command,
            cwd=repository_root,
            check=False,
            capture_output=True,
            text=True,
        )
        if completed.returncode != 0:
            raise ContractError(f"cannot discover changed paths: {' '.join(command)}")
        changed.update(
            (repository_root / line).resolve()
            for line in completed.stdout.splitlines()
            if line.strip()
        )
    return changed


def ignored_document_artifact_summary(
    repository_root: Path, documents_root: Path
) -> tuple[int, int]:
    """Return count/bytes without exposing names or reading ignored content."""
    try:
        relative_root = (
            documents_root.resolve().relative_to(repository_root.resolve()).as_posix()
        )
    except ValueError as exc:
        raise ContractError(
            f"documents root escapes repository: {documents_root}"
        ) from exc
    completed = subprocess.run(
        [
            "git",
            "ls-files",
            "-z",
            "--others",
            "--ignored",
            "--exclude-standard",
            "--",
            relative_root,
        ],
        cwd=repository_root,
        check=False,
        capture_output=True,
    )
    if completed.returncode != 0:
        raise ContractError(
            f"cannot inspect Git-ignored document artifacts: {documents_root}"
        )
    count = 0
    total_bytes = 0
    for raw_path in completed.stdout.split(b"\0"):
        if not raw_path:
            continue
        path = repository_root / raw_path.decode(errors="surrogateescape")
        try:
            stat = path.lstat()
        except OSError:
            continue
        if path.is_dir():
            continue
        count += 1
        total_bytes += stat.st_size
    return count, total_bytes


def validate_manifest(
    documents_root: Path, root_id: str, errors: list[str]
) -> set[Path]:
    manifest_path = documents_root / "manifest.yaml"
    readme_path = documents_root / "README.md"
    if not manifest_path.is_file():
        errors.append(f"{root_id}: missing documents/manifest.yaml")
        return set()
    if not readme_path.is_file():
        errors.append(f"{root_id}: missing documents/README.md")
    manifest = parse_top_level_yaml(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema_version") != 2:
        errors.append(f"{root_id}: manifest schema_version must be 2")
    if manifest.get("root_id") != root_id:
        errors.append(f"{root_id}: manifest root_id is {manifest.get('root_id')!r}")
    if manifest.get("enforcement") != "required":
        errors.append(f"{root_id}: manifest enforcement must be required")
    canonical = manifest.get("canonical_documents", [])
    if not isinstance(canonical, list):
        errors.append(f"{root_id}: canonical_documents must be a list")
        return set()
    result: set[Path] = set()
    for item in canonical:
        if not isinstance(item, str) or not item:
            errors.append(f"{root_id}: invalid canonical document path {item!r}")
            continue
        target = (documents_root / item).resolve()
        try:
            target.relative_to(documents_root.resolve())
        except ValueError:
            errors.append(f"{root_id}: canonical path escapes documents root: {item}")
            continue
        if not target.is_file():
            errors.append(f"{root_id}: canonical document does not exist: {item}")
        result.add(target)
    return result


def validate_metadata(
    path: Path,
    canonical: bool,
    errors: list[str],
    *,
    metadata: dict[str, Any] | None = None,
) -> str | None:
    try:
        data = frontmatter(path) if metadata is None else metadata
    except (OSError, UnicodeError, ContractError) as exc:
        errors.append(f"{path}: {exc}")
        return None
    if "source_docs" in data:
        errors.append(
            f"{path}: source_docs is retired; use source_doc_ids with doc_id values "
            "only (filesystem paths and URLs are forbidden)"
        )
    missing = sorted(REQUIRED_METADATA - data.keys())
    if missing:
        errors.append(f"{path}: missing metadata keys: {', '.join(missing)}")
    if data.get("schema_version") != 2:
        errors.append(f"{path}: schema_version must be 2")
    doc_id = data.get("doc_id")
    if not isinstance(doc_id, str) or not DOC_ID_PATTERN.fullmatch(doc_id):
        errors.append(f"{path}: invalid doc_id {doc_id!r}")
        doc_id = None
    domain = data.get("domain")
    if not isinstance(domain, str) or not DOMAIN_PATTERN.fullmatch(domain):
        errors.append(f"{path}: invalid domain {domain!r}")
    enums = (
        ("document_kind", ALLOWED_KINDS),
        ("scope", ALLOWED_SCOPES),
        ("authority", ALLOWED_AUTHORITIES),
        ("status", ALLOWED_STATUSES),
        ("risk_level", ALLOWED_RISKS),
        ("sensitivity", ALLOWED_SENSITIVITY),
    )
    for key, allowed in enums:
        if data.get(key) not in allowed:
            errors.append(f"{path}: invalid {key} {data.get(key)!r}")
    plan_state = data.get("plan_state")
    if data.get("document_kind") == "plan":
        if plan_state not in ALLOWED_PLAN_STATES:
            errors.append(f"{path}: plan document requires a valid plan_state")
    elif plan_state is not None:
        errors.append(f"{path}: plan_state is only valid for document_kind=plan")
    for key in LIST_METADATA:
        if key in data and not isinstance(data[key], list):
            errors.append(f"{path}: {key} must be a list")
    source_doc_ids = data.get("source_doc_ids")
    if isinstance(source_doc_ids, list):
        for index, source_doc in enumerate(source_doc_ids):
            if not isinstance(source_doc, str) or not DOC_ID_PATTERN.fullmatch(
                source_doc
            ):
                errors.append(
                    f"{path}: source_doc_ids[{index}] must be a doc_id such as "
                    "anshin.domain.document; filesystem paths and URLs are forbidden"
                )
        if len(source_doc_ids) != len(set(map(str, source_doc_ids))):
            errors.append(f"{path}: source_doc_ids must not contain duplicates")
    successor = data.get("successor")
    if successor is not None and (
        not isinstance(successor, str) or not DOC_ID_PATTERN.fullmatch(successor)
    ):
        errors.append(f"{path}: successor must be a portable doc_id")
    interval = data.get("review_interval_days")
    if not isinstance(interval, int) or interval <= 0:
        errors.append(f"{path}: review_interval_days must be a positive integer")
    if canonical and data.get("authority") != "canonical":
        errors.append(
            f"{path}: manifest canonical document must use authority=canonical"
        )
    if data.get("status") == "active" and data.get("authority") == "canonical":
        for key in (
            "last_reviewed",
            "reviewed_by",
            "approved_by",
            "approved_at",
            "approval_ref",
        ):
            if data.get(key) in (None, "", []):
                errors.append(f"{path}: active canonical document requires {key}")
    return doc_id


def validate_links(
    path: Path,
    repository_root: Path,
    errors: list[str],
    *,
    enforce_missing: bool = True,
    changed_paths: set[Path] | None = None,
    text: str | None = None,
) -> None:
    repository_root = repository_root.resolve()
    try:
        if text is None:
            text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        errors.append(f"{path}: cannot read Markdown: {exc}")
        return
    for raw_target in MARKDOWN_LINK_PATTERN.findall(text):
        target = raw_target.strip().strip("<>").split("#", 1)[0].split("?", 1)[0]
        if (
            not target
            or "http" in target
            or re.match(r"^(?:artifact:|doc:|mailto:|tel:|data:)", target)
        ):
            continue
        target = unquote(target)
        if nonportable_markdown_path_lines(target):
            errors.append(
                f"{path}: local absolute Markdown link is forbidden: {target}"
            )
            continue
        if target.startswith("/"):
            continue
        resolved = (path.parent / target).resolve()
        if resolved.exists():
            continue
        try:
            resolved.relative_to(repository_root)
        except ValueError:
            # This is a sibling-repository link. A single clone cannot prove it;
            # the mandatory workspace aggregate owns that coverage.
            continue
        if not enforce_missing and resolved not in (changed_paths or set()):
            # Existing links may point to nested sibling repositories or
            # intentionally untracked restricted assets that are unavailable in
            # a standalone clone. The full 23-root workspace aggregate owns
            # existing-link coverage; this clone still fails for a changed
            # Markdown file or a deleted target.
            continue
        errors.append(f"{path}: broken relative Markdown link: {target}")


def validate_root(
    repository_root: Path,
    root_id: str,
    documents_root: Path,
    errors: list[str],
    ids: dict[str, list[Path]],
    hashes: dict[str, list[Path]],
    changed_paths: set[Path],
) -> int:
    if not documents_root.is_dir():
        errors.append(f"{root_id}: documents root does not exist: {documents_root}")
        return 0
    canonical = validate_manifest(documents_root, root_id, errors)
    count = 0
    for path in iter_files(documents_root):
        relative = path.relative_to(documents_root)
        is_changed = path.resolve() in changed_paths
        is_canonical = path.resolve() in canonical
        has_metadata = False
        content: bytes | None = None
        text: str | None = None
        read_error: OSError | UnicodeError | None = None
        if path.suffix.lower() in {
            ".md",
            ".txt",
            ".json",
            ".yaml",
            ".yml",
            ".xml",
            ".svg",
            ".csv",
        }:
            try:
                content = path.read_bytes()
                if path.suffix.lower() == ".md":
                    has_metadata = (
                        content.split(b"\n", 1)[0].decode("utf-8").strip() == "---"
                    )
                text = content.decode("utf-8")
            except (OSError, UnicodeError) as exc:
                read_error = exc
        root_control = relative.as_posix() in {"README.md", "manifest.yaml"}
        if (
            not root_control
            and relative.parts
            and relative.parts[0] not in ALLOWED_TOP_LEVEL
        ):
            errors.append(f"{root_id}: non-canonical top-level path: {relative}")
        lower_name = path.name.lower()
        if is_changed and (
            path.name in FORBIDDEN_NAMES
            or lower_name.startswith(".env")
            or path.suffix.lower() in FORBIDDEN_SUFFIXES
        ):
            errors.append(f"{root_id}: forbidden document artifact: {relative}")
        if path.suffix.lower() == ".md" and (
            has_metadata or is_changed or is_canonical
        ):
            try:
                if read_error is not None:
                    raise read_error
                metadata = frontmatter(path, text=text)
            except (OSError, UnicodeError, ContractError) as exc:
                errors.append(f"{path}: {exc}")
                metadata = {}
                doc_id = None
            else:
                doc_id = validate_metadata(
                    path, is_canonical, errors, metadata=metadata
                )
            if doc_id:
                ids[doc_id].append(path)
            # The repository-root README and manifest are control-plane files,
            # not domain documents.  The workspace checker already exempts
            # them; keep the portable single-repository checker equivalent so
            # CI does not require a non-existent second path segment.
            if (
                not root_control
                and relative.parts
                and relative.parts[0] != "_governance"
            ):
                document_kind = metadata.get("document_kind")
                if document_kind == "index" and path.name != "README.md":
                    errors.append(
                        f"{root_id}: index document must be named README.md: {relative}"
                    )
                expected_directory = KIND_DIRECTORIES.get(document_kind)
                if expected_directory and relative.parts[0] != expected_directory:
                    errors.append(
                        f"{root_id}: document_kind {document_kind} requires "
                        f"{expected_directory}/<domain>/: {relative}"
                    )
                domain = metadata.get("domain")
                if (
                    document_kind in {*KIND_DIRECTORIES, "index"}
                    and isinstance(domain, str)
                    and (len(relative.parts) < 2 or relative.parts[1] != domain)
                ):
                    errors.append(
                        f"{root_id}: document domain {domain} must match the "
                        f"second path segment: {relative}"
                    )
            if read_error is not None:
                errors.append(f"{path}: cannot read Markdown: {read_error}")
            else:
                validate_links(
                    path,
                    repository_root,
                    errors,
                    enforce_missing=is_changed,
                    changed_paths=changed_paths,
                    text=text,
                )
            count += 1
        if (
            has_metadata
            and path.name not in {"README.md", "manifest.yaml"}
            and "_governance" not in relative.parts
        ):
            digest = hashlib.sha256(content).hexdigest()
            hashes[digest].append(path)
        if is_changed and path.suffix.lower() in {
            ".md",
            ".txt",
            ".json",
            ".yaml",
            ".yml",
            ".xml",
            ".svg",
            ".csv",
        }:
            if text is None:
                continue
            for pattern in SECRET_PATTERNS:
                if pattern.search(text):
                    errors.append(
                        f"{root_id}: secret-like content detected: {relative}"
                    )
                    break
    return count


def commit_route(root: Path) -> str:
    """Describe the single owner without running a hook or mutating Git config."""
    hook = Path(
        os.fsdecode(
            distribution_git(
                root,
                "rev-parse",
                "--path-format=absolute",
                "--git-path",
                "hooks/pre-commit",
            )
        ).strip()
    )
    if hook.is_symlink():
        raise ContractError("review the symlinked pre-commit hook before selection")
    if hook.is_file() and os.access(hook, os.X_OK):
        if hook not in (
            root / ".githooks/pre-commit",
            root / "apps/anshin-frontend/.husky/pre-commit",
        ):
            raise ContractError("pre-commit owner is not registered")
        return "pre-commit"
    if not distribution_git(root, "diff", "--cached", "--name-only", "-z", "--"):
        return "none"
    if distribution_git(root, "diff", "--name-only", "-z", "--") or distribution_git(
        root, "ls-files", "--others", "--exclude-standard", "-z"
    ):
        raise ContractError("cannot bind staged documents to a different working tree")
    records = distribution_git(
        root, "diff", "--cached", "--raw", "--no-renames", "-z", "--"
    ).split(b"\0")
    if records.pop() or len(records) % 2 or not records:
        raise ContractError("unrecognized staged changes")
    for meta, raw in zip(records[::2], records[1::2], strict=True):
        file = os.fsdecode(raw)
        if (
            not re.fullmatch(
                rb":(?:100644|000000) 100644 [0-9a-f]+ [0-9a-f]+ [AM]", meta
            )
            or not re.fullmatch(r"(?:AGENTS\.md|README\.md|documents/.+\.md)", file)
            or re.search(
                r"(?i)(?:generated|_governance|quality|release|openapi|build[_-]check|policy|workflow|/api/)",
                file,
            )
        ):
            return "plan"
    return "documents-only"


def _worktree_prior(directory: Path) -> Path | None:
    """Only the last automatically routed attempt in this worktree can supply a result."""
    attempts = [
        p
        for p in directory.glob("anshin-check.*")
        if re.fullmatch(r"anshin-check\.[0-9]{19}\.[a-z0-9_]{8}", p.name)
    ]
    if not attempts:
        return None
    latest = max(attempts)
    stamp = latest.name.split(".")[1]
    if (
        int(stamp) >= time.time_ns()
        or sum(p.name.split(".")[1] == stamp for p in attempts) != 1
    ):
        return None

    def private(path, kind):
        info = path.lstat()
        return (
            kind(info.st_mode)
            and info.st_uid == os.getuid()
            and not info.st_mode & 0o077
            and (kind is stat.S_ISDIR or info.st_nlink == 1)
        )

    try:
        if not private(latest, stat.S_ISDIR):
            return None
        raw = latest / "result.json"
        if not private(raw, stat.S_ISREG):
            return None
        result = json.loads(raw.read_bytes())
        raw_hash = result.pop("result_sha256")
        if raw_hash != hashlib.sha256(_quality_plan_json(result)).hexdigest():
            return None
        if not result["identities"].get("check_inputs"):
            return None
        if not result.get("execution", {}).get("reuse_assignments"):
            return raw
        bound = latest / "bound.json"
        if not private(bound, stat.S_ISREG):
            return None
        data = json.loads(bound.read_bytes())
        sources = data["composition"]["sources"]
        # Leave space for the next leaf under the v2 binder's 32-source limit.
        if not isinstance(sources, list) or not 1 <= len(sources) < 32:
            return None
        last = sources[-1]["bound_result"]
        if last["source_result_sha256"] != raw_hash:
            return None
        if any(
            last[key] != result[key]
            for key in ("execution", "status", "checks", "revision")
        ):
            return None
        if (
            data["revision"] != result["revision"]
            or data["status"] != result["status"]
            or data["identities"]["tree"] != result["identities"]["tree"]
            or data["identities"]["executed_plan_sha256"] != result["check_plan_sha256"]
        ):
            return None
        return bound
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def _automatic_check(root: Path, args: list[str]) -> int:
    """Route ordinary checks through the existing selector, writer and content binder."""
    if args != ["--auto"] and not (len(args) == 3 and args[:2] == ["--auto", "--plan"]):
        return 2
    env = dict(os.environ)
    # Explicit caller-owned attempts retain their existing output and binding contract.
    if (
        env.get("ANSHIN_BUILD_CHECK_RESULT_PATH")
        or "ANSHIN_BUILD_CHECK_PRIOR_RESULT_PATH" in env
    ):
        return 2
    env["ANSHIN_BUILD_CHECK_PRIOR_RESULT_PATH"] = ""
    frontend = (root / "apps/anshin-frontend/scripts/select-build-check.js").is_file()

    def git(*cmd):
        return os.fsdecode(distribution_git(root, *cmd)).strip()

    def run():
        return subprocess.run(
            ["bash", "scripts/build_check.sh", *args], cwd=root, env=env
        ).returncode

    external = frontend or not (root / "sh/change_check.py").is_file()
    if external:
        common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir"))
        authority = Path(
            env.get("ANSHIN_GOVERNANCE_ROOT") or common.parent.parent / "anshin"
        ).resolve()
    else:
        authority = root
    selector = authority / "sh/change_check.py"
    binder = authority / "sh/release_bundle.py"
    if not (selector.is_file() and binder.is_file()):
        return run()
    staged = env.get("ANSHIN_BUILD_CHECK_CALLER") == "pre-commit"
    if external and (staged or git("status", "--porcelain")):
        return run()
    head = git("rev-parse", "HEAD")
    try:
        base = git("merge-base", head, "origin/main")
    except (ContractError, subprocess.CalledProcessError):
        return run()
    if not staged and base == head:
        return run()
    env["ANSHIN_GOVERNANCE_ROOT"] = str(authority)
    directory = Path(git("rev-parse", "--absolute-git-dir"))
    prior = _worktree_prior(directory)
    attempt = Path(
        tempfile.mkdtemp(dir=directory, prefix=f"anshin-check.{time.time_ns():019d}.")
    )
    raw = attempt / "result.json"
    env["ANSHIN_BUILD_CHECK_RESULT_PATH"] = str(raw)
    print(f"[build-check] result destination={raw}", file=sys.stderr, flush=True)
    select = [sys.executable, str(selector), "--repo", str(root), "--base", base]
    select += ["--staged"] if staged else ["--head", head, "--execution-only"]
    planned = None
    previous = None
    if prior is not None:
        # Keep only a validated, immutable snapshot for identical retries.
        try:
            previous = prior.read_bytes()
            validated = subprocess.run(
                [*select, "--prior-result", str(prior)],
                cwd=authority,
                env=env,
                capture_output=True,
            )
            if (
                validated.returncode
                or prior.read_bytes() != previous
                # After an intervening attempt, a recovery can produce the
                # same deterministic leaf as an older retry. The v2 binder
                # cannot represent it twice. Start fresh before executing,
                # never overwrite the intervening failure with an old pass.
                or any(
                    leaf.get("source_revision") == head
                    and leaf.get("execution", {}).get("reuse_assignments")
                    and leaf["identities"]["executed_plan_sha256"]
                    == json.loads(validated.stdout)["plan_sha256"]
                    for source in json.loads(previous)
                    .get("composition", {})
                    .get("sources", [])[:-1]
                    for leaf in [source["bound_result"]]
                )
                or (
                    len(args) == 3
                    and json.loads(Path(args[2]).read_bytes())
                    != json.loads(validated.stdout)
                )
            ):
                prior = None
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            prior = None
        if prior is None:
            print(
                "[build-check] automatic prior unavailable or scope changed",
                file=sys.stderr,
            )
        else:
            planned = validated.stdout
            env["ANSHIN_BUILD_CHECK_PRIOR_RESULT_PATH"] = str(prior)
            print(f"[build-check] verified prior={prior}", file=sys.stderr, flush=True)
    if frontend and len(args) == 1:
        # Include base-only obligations even on the first run or after an invalid prior.
        if planned is None:
            produced = subprocess.run(
                select, cwd=authority, env=env, stdout=subprocess.PIPE
            )
            if produced.returncode:
                return produced.returncode
            planned = produced.stdout
        with tempfile.TemporaryDirectory() as temp:
            plan = Path(temp) / "plan.json"
            with plan.open("xb") as stream:
                plan.chmod(0o600)
                stream.write(planned)
            args += ["--plan", str(plan)]
            rc = run()
    else:
        rc = run()
    if not raw.is_file():
        return rc or 1
    if prior is None:
        return rc
    result = json.loads(raw.read_bytes())
    if not result.get("execution", {}).get("reuse_assignments"):
        return rc
    # Raw results describe what ran. A composed result is required for
    # the next attempt to retain previously qualified leaves.
    bound = attempt / "bound.json"
    # A deterministic retry may produce exactly the same leaf. The binder
    # rejects duplicate leaves. Carry forward only the verified last composition
    # when both the raw attempt and its validated binding are unchanged.
    if (
        prior.name == "bound.json"
        and previous is not None
        and prior.read_bytes() == previous
        and raw.read_bytes() == (prior.parent / "result.json").read_bytes()
        and json.loads(previous)["composition"]["sources"][-1]["bound_result"][
            "source_result_sha256"
        ]
        == result["result_sha256"]
        and hashlib.sha256(
            _quality_plan_json(
                {k: v for k, v in result.items() if k != "result_sha256"}
            )
        ).hexdigest()
        == result["result_sha256"]
    ):
        with os.fdopen(
            os.open(bound, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
        ) as stream:
            stream.write(previous)
        print(f"[build-check] bound result={bound}", file=sys.stderr, flush=True)
        return rc
    bind_env = dict(env)
    bind_env.pop("ANSHIN_BUILD_CHECK_PRIOR_RESULT_PATH", None)
    bind_env.pop("ANSHIN_BUILD_CHECK_RESULT_PATH", None)
    binding = subprocess.run(
        [
            sys.executable,
            str(binder),
            "bind-check-result",
            "--repo",
            str(root),
            "--base",
            base,
            "--reviewed",
            head,
            "--source",
            str(raw),
            "--prior-result",
            str(prior),
            "--output",
            str(bound),
        ],
        cwd=authority,
        env=bind_env,
        stdout=subprocess.DEVNULL,
    )
    if binding.returncode == 0:
        print(f"[build-check] bound result={bound}", file=sys.stderr, flush=True)
    return rc or binding.returncode


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository-root", type=Path, required=True)
    parser.add_argument("--contract-metadata", type=Path)
    parser.add_argument("--completed-check", action="append", default=[])
    parser.add_argument("--failed-check", action="append")
    parser.add_argument("--expected-check-inputs-sha256")
    parser.add_argument("--execution-result", type=Path)
    parser.add_argument("--timing-plan", type=Path)
    parser.add_argument("--timing-parent")
    parser.add_argument("--timing-elapsed", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--timing-start", nargs="+")
    mode.add_argument("--timing-end", nargs=2)
    parser.add_argument("--timing-result", type=Path)
    mode.add_argument("--summarize-timing", nargs="+", type=Path)
    mode.add_argument("--commit-route", action="store_true")
    mode.add_argument("--automatic-check", nargs=argparse.REMAINDER)
    mode.add_argument("--build-check-profile", action="store_true")
    mode.add_argument("--test-build-check-profile", action="store_true")
    mode.add_argument("--build-check-plan", action="store_true")
    mode.add_argument("--list-change-paths", action="store_true")
    mode.add_argument("--build-check-plan-profile", type=Path)
    mode.add_argument("--build-check-execution-selection", type=Path)
    mode.add_argument("--validate-build-check-plan", type=Path)
    mode.add_argument("--execute-build-check-plan", type=Path)
    mode.add_argument(
        "--write-build-check-result",
        nargs=3,
        metavar=("PLAN", "RESULT", "STATUS"),
    )
    parser.add_argument("plan_paths", nargs="*")
    args = parser.parse_args()
    repository_root = args.repository_root.resolve()
    if args.commit_route:
        try:
            print(commit_route(repository_root))
            return 0
        except (ContractError, OSError) as exc:
            print(f"[commit-route] {exc}", file=sys.stderr)
            return 2
    if args.automatic_check is not None:
        return _automatic_check(repository_root, args.automatic_check)
    if args.summarize_timing is not None:
        print(
            json.dumps(
                summarize_timing_logs(
                    args.summarize_timing,
                    result=(
                        json.loads(args.timing_result.read_bytes())
                        if args.timing_result
                        else None
                    ),
                ),
                sort_keys=True,
                indent=2,
            )
        )
        return 0
    timing_parent = None
    if args.timing_parent:
        try:
            timing_parent = json.loads(base64.urlsafe_b64decode(args.timing_parent))[
                "identity"
            ]["span_id"]
        except (ValueError, TypeError, KeyError):
            pass
    if args.timing_start is not None or args.timing_end is not None:
        # Observations cannot block native work, even when output is unavailable.
        try:
            if args.timing_start is not None:
                context = None
                if args.timing_plan:
                    try:
                        context = json.loads(args.timing_plan.read_text())
                    except (OSError, ValueError):
                        pass
                context = context if isinstance(context, dict) else {}
                token = timing_start(
                    (
                        "build.canonical"
                        if args.timing_start == ["build.canonical"]
                        else "build.check"
                    ),
                    args.timing_start,
                    context={**context, "parent_span_id": timing_parent},
                )
                print(base64.urlsafe_b64encode(json.dumps(token).encode()).decode())
            else:
                token = json.loads(base64.urlsafe_b64decode(args.timing_end[0]))
                rc = int(args.timing_end[1])
                elapsed = timing_end(
                    token,
                    {"returncode": rc, "status": "passed" if rc == 0 else "failed"},
                )
                if args.timing_elapsed:
                    print(int(elapsed) if elapsed is not None else "unmeasured")
        except Exception:
            if args.timing_end is not None and args.timing_elapsed:
                print("unmeasured")
        return 0
    if (
        args.build_check_profile
        or args.test_build_check_profile
        or args.build_check_plan
        or args.list_change_paths
        or args.build_check_plan_profile is not None
        or args.build_check_execution_selection is not None
        or args.validate_build_check_plan is not None
        or args.execute_build_check_plan is not None
        or args.write_build_check_result is not None
    ):
        try:
            prior_state: dict[str, Any] = {}
            if args.test_build_check_profile:
                test_distribution_profile()
            elif args.list_change_paths:
                if args.plan_paths:
                    raise ContractError(
                        "change path listing does not accept path arguments"
                    )
                sys.stdout.buffer.write(
                    b"".join(
                        os.fsencode(path) + b"\0"
                        for path in _distribution_changed_paths(repository_root)
                    )
                )
            elif args.build_check_plan:
                paths = args.plan_paths
                explain = paths[:1] == ["--explain"] and "--" in paths[1:]
                change = None
                if explain:
                    index = paths.index("--")
                    if index == 2 and paths[1].startswith("--change="):
                        change = paths[1].split("=", 1)[1]
                    elif index != 1:
                        raise ContractError("unexpected explanation options")
                    paths = paths[index + 1 :]
                plan = distribution_quality_plan(repository_root, paths or None)
                if explain:
                    plan = explain_quality_plan(repository_root, plan, change)
                print(json.dumps(plan, ensure_ascii=False, indent=2, sort_keys=True))
            elif args.build_check_execution_selection is not None:
                validate_distribution_quality_plan(
                    repository_root,
                    args.build_check_execution_selection,
                    _prior_state=prior_state,
                )
                plan = json.loads(
                    args.build_check_execution_selection.read_text(encoding="utf-8")
                )
                started = check_execution_start(
                    repository_root, plan, _prior_state=prior_state
                )
                selection = started["execution"]
                selection["inputs_sha256"] = hashlib.sha256(
                    _quality_plan_json(started["runtime_inputs"])
                ).hexdigest()
                if args.expected_check_inputs_sha256:
                    if selection["inputs_sha256"] != args.expected_check_inputs_sha256:
                        raise ContractError(
                            "quality execution inputs changed during verification"
                        )
                    validate_completed_check_coverage(
                        plan, selection, args.completed_check
                    )
                print(json.dumps(selection, sort_keys=True))
            elif args.build_check_plan_profile is not None:
                validate_distribution_quality_plan(
                    repository_root, args.build_check_plan_profile
                )
                value = json.loads(
                    args.build_check_plan_profile.read_text(encoding="utf-8")
                )
                print(value["profile"])
            elif args.validate_build_check_plan is not None:
                validate_distribution_quality_plan(
                    repository_root, args.validate_build_check_plan
                )
            elif args.execute_build_check_plan is not None:
                execute_distribution_quality_plan(
                    repository_root,
                    args.execute_build_check_plan,
                    timing_parent=timing_parent,
                    result_path=args.execution_result,
                    _prior_state=prior_state,
                )
            elif args.write_build_check_result is not None:
                write_distribution_check_result(
                    repository_root,
                    Path(args.write_build_check_result[0]),
                    Path(args.write_build_check_result[1]),
                    args.write_build_check_result[2],
                    expected_check_inputs_sha256=args.expected_check_inputs_sha256,
                    completed_checks=(
                        args.completed_check
                        if args.expected_check_inputs_sha256
                        or args.completed_check
                        or args.failed_check
                        else None
                    ),
                    failed_check=args.failed_check,
                )
            else:
                print(distribution_selection(repository_root))
        except (ContractError, OSError, UnicodeError) as error:
            print(f"[document-governance-profile] ERROR: {error}", file=sys.stderr)
            return 1
        return 0
    if args.contract_metadata is None:
        parser.error("--contract-metadata is required for document validation")
    metadata = json.loads(args.contract_metadata.read_text(encoding="utf-8"))
    errors: list[str] = []
    if metadata.get("contract_version") != CONTRACT_VERSION:
        errors.append(
            "contract version mismatch: "
            f"{metadata.get('contract_version')!r} != {CONTRACT_VERSION!r}"
        )
    validate_ai_policy_contract(repository_root, metadata, errors)
    validate_build_check_contract(repository_root, metadata, errors)
    validate_github_actions_usage(repository_root, errors)
    validate_retired_metadata_templates(repository_root, errors)
    validate_repository_markdown_paths(repository_root, errors)
    roots = metadata.get("roots")
    if not isinstance(roots, list) or not roots:
        errors.append("contract metadata has no registered roots")
        roots = []
    ids: dict[str, list[Path]] = defaultdict(list)
    hashes: dict[str, list[Path]] = defaultdict(list)
    documents = 0
    try:
        changed_paths = git_changed_paths(repository_root)
    except ContractError as exc:
        errors.append(str(exc))
        changed_paths = set()
    for root in roots:
        if not isinstance(root, dict):
            errors.append(f"invalid root metadata: {root!r}")
            continue
        root_id = root.get("id")
        documents_path = root.get("documents_path")
        if not isinstance(root_id, str) or not isinstance(documents_path, str):
            errors.append(f"invalid root metadata: {root!r}")
            continue
        documents_root = repository_root / documents_path
        try:
            ignored_count, ignored_bytes = ignored_document_artifact_summary(
                repository_root, documents_root
            )
        except ContractError as exc:
            errors.append(str(exc))
        else:
            if ignored_count:
                errors.append(
                    f"{root_id}: document root contains {ignored_count} Git-ignored "
                    f"unmanaged artifacts ({ignored_bytes} bytes); move "
                    "restricted/runtime "
                    "data outside the document root or register reviewable files as "
                    "governed documents"
                )
        documents += validate_root(
            repository_root,
            root_id,
            documents_root,
            errors,
            ids,
            hashes,
            changed_paths,
        )
    for doc_id, paths in ids.items():
        if len(paths) > 1:
            errors.append(
                f"duplicate doc_id {doc_id}: {', '.join(str(path) for path in paths)}"
            )
    for digest, paths in hashes.items():
        physical = {path.resolve() for path in paths}
        if len(physical) > 1:
            errors.append(
                f"duplicate document content {digest}: "
                f"{', '.join(str(path) for path in paths)}"
            )
    if errors:
        for error in errors:
            print(f"[document-governance-portable] ERROR: {error}", file=sys.stderr)
        print(
            "[document-governance-portable] FAILED "
            f"errors={len(errors)} roots={len(roots)} documents={documents}",
            file=sys.stderr,
        )
        return 1
    print(
        f"[document-governance-portable] OK contract={CONTRACT_VERSION} "
        f"roots={len(roots)} documents={documents}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
