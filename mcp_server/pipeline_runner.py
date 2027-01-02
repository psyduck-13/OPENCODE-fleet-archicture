"""Continuous branch-isolated Pipeline Runner for OpenCode Fleet v2.

Replaces the manual "go / verify" turn loop with a continuous scheduler:
  - Reads fresh `.fleet/plan.json` on every cycle so live inline reassignments
    and edited retry budgets take effect immediately with zero restarts.
  - Runs all ready tasks in parallel (1 worker thread per distinct endpoint).
  - Immediately runs each finished task's linked verification check(s) and writes
    a structured `.fleet/reports/<task_id>.json` bug report.
  - Feeds structured `fix_instruction` bullets back to the worker on retry up to
    `retry_budget` (default: 5 simple / 10 moderate / 20 complex).
  - Branch-level autonomy: if a task hits configurable infra/same-error thresholds
    or exhausts `retry_budget`, automatically diagnoses & replans (up to
    `max_auto_replan_depth`), keeping all unrelated parallel branches running!
  - Never marks a check `VALIDATION FAILED` while its linked task is still pending/running.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import threading
import time
from typing import Any

from mcp_server.antigravity_bridge import AntigravityBridge
from mcp_server.executor import FleetExecutor
from mcp_server.history_log import record_outcome
from mcp_server.planner import DOMAIN_FOR_MCP, PlanStore, compute_phase_gate_status, detect_required_mcps
from mcp_server.verify_report import (
    append_thinking,
    clear_thinking_log,
    default_retry_budget,
    format_bugs_for_prompt,
    format_scrap_memory_for_prompt,
    load_scrap_report,
    load_workspace_lessons,
    parse_verification_bugs,
    read_thinking_log,
    should_trigger_redo,
    write_abort_report,
    write_scrap_report,
    write_verify_report,
)
from orchestrator.fleet_client import FleetClient
from orchestrator.state import atomic_write_json

_CLOUD_EPS = {"deepseek", "nemotron", "openai"}
_AGY_EPS = {"agy-cli", "antigravity", "agy"}


def _canonical_ep_key(ep: str) -> str:
    base = str(ep or "").split(":", 1)[0].strip().lower()
    if base in _AGY_EPS:
        return "antigravity"
    if base in ("nvidia", "nemotron"):
        return "nemotron"
    if base in ("openai", "codex"):
        return "openai"
    if base in ("deepseek", "deepseek-dgx"):
        return "deepseek"
    return base


def run_pcb_final_acceptance_gate(workspace_dir: str | Path) -> dict[str, Any]:
    """Hard cross-sheet acceptance gate for multi-sheet KiCad PCB workspaces.

    Runs automatically before declaring a multi-sheet PCB pipeline complete:
      1. Locates root schematic (`schematics/Board.kicad_sch` or any sheet containing `(sheet ` blocks).
      2. Runs `kicad-cli sch erc --severity-error --exit-code-violations <root> -o reports/erc_errors.rpt`.
      3. If `scripts/verify_netlist.py` exists, exports `reports/Board.net` (kicadxml) and runs it with `--self-test`.
    Returns `{"applicable": bool, "ok": bool, "errors": [...], ...}`.
    """
    import shutil
    from mcp_server.executor import safe_verify_env

    ws = Path(workspace_dir).resolve()
    sch_dir = ws / "schematics"
    if not sch_dir.is_dir():
        return {"applicable": False, "ok": True, "errors": [], "reason": "No schematics/ directory"}
    sheets = sorted(sch_dir.glob("*.kicad_sch"))
    if len(sheets) < 2:
        return {"applicable": False, "ok": True, "errors": [], "reason": "Fewer than 2 schematic sheets"}

    root_sch = sch_dir / "Board.kicad_sch"
    if not root_sch.is_file():
        for cand in sheets:
            try:
                if "(sheet " in cand.read_text(encoding="utf-8", errors="ignore"):
                    root_sch = cand
                    break
            except OSError:
                continue
    if not root_sch.is_file():
        return {
            "applicable": True,
            "ok": False,
            "errors": ["Multiple child .kicad_sch files found, but no root hierarchical schematic (e.g. Board.kicad_sch)."],
            "root_schematic": "",
        }

    if not shutil.which("kicad-cli"):
        return {
            "applicable": True,
            "ok": False,
            "errors": ["kicad-cli not found on PATH — cannot run mandatory cross-sheet ERC acceptance gate."],
            "root_schematic": str(root_sch.relative_to(ws)),
        }

    reports_dir = ws / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    env = safe_verify_env()
    errors: list[str] = []

    erc_rpt = reports_dir / "erc_errors.rpt"
    try:
        r_erc = subprocess.run(
            ["kicad-cli", "sch", "erc", "--severity-error", "--exit-code-violations", str(root_sch), "-o", str(erc_rpt)],
            cwd=str(ws),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if r_erc.returncode != 0:
            tail = ((r_erc.stdout or "") + "\n" + (r_erc.stderr or "")).strip()[-600:]
            errors.append(f"Cross-sheet ERC failed (exit {r_erc.returncode}): {tail}")
    except Exception as exc:
        errors.append(f"Cross-sheet ERC execution error: {exc}")

    verify_netlist = ws / "scripts" / "verify_netlist.py"
    board_net = reports_dir / "Board.net"
    ds_checklist = ws / "docs" / "datasheet_checklist.json"
    ds_verifier = ws / "scripts" / "verify_datasheet_compliance.py"
    if not ds_verifier.is_file():
        bundled = Path(__file__).resolve().parent.parent / "opencode" / "skills" / "pcb-design" / "scripts" / "verify_datasheet_compliance.py"
        if bundled.is_file():
            ds_verifier = bundled

    if not errors and (verify_netlist.is_file() or ds_checklist.is_file()):
        try:
            r_net = subprocess.run(
                ["kicad-cli", "sch", "export", "netlist", "--format", "kicadxml", str(root_sch), "-o", str(board_net)],
                cwd=str(ws),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=120,
            )
            if r_net.returncode != 0 or not board_net.is_file() or board_net.stat().st_size == 0:
                errors.append(f"XML netlist export failed (exit {r_net.returncode})")
            else:
                if verify_netlist.is_file():
                    r_chk = subprocess.run(
                        ["python3", str(verify_netlist), str(board_net), "--self-test"],
                        cwd=str(ws),
                        env=env,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=90,
                    )
                    if r_chk.returncode != 0:
                        tail = ((r_chk.stdout or "") + "\n" + (r_chk.stderr or "")).strip()[-600:]
                        errors.append(f"verify_netlist.py failed (exit {r_chk.returncode}): {tail}")
                if ds_checklist.is_file() and ds_verifier.is_file():
                    r_ds = subprocess.run(
                        [
                            "python3",
                            str(ds_verifier),
                            str(ws),
                            "--checklist",
                            str(ds_checklist),
                            "--netlist",
                            str(board_net),
                        ],
                        cwd=str(ws),
                        env=env,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=90,
                    )
                    if r_ds.returncode != 0:
                        tail = ((r_ds.stdout or "") + "\n" + (r_ds.stderr or "")).strip()[-800:]
                        errors.append(f"verify_datasheet_compliance.py failed (exit {r_ds.returncode}): {tail}")
        except Exception as exc:
            errors.append(f"Netlist/datasheet acceptance gate error: {exc}")

    return {
        "applicable": True,
        "ok": not errors,
        "root_schematic": str(root_sch.relative_to(ws)),
        "erc_report": str(erc_rpt.relative_to(ws)),
        "netlist_report": str(board_net.relative_to(ws)) if board_net.is_file() else "",
        "sheet_count": len(sheets),
        "errors": errors,
        "checked_at": time.time(),
    }


class PipelineRunner:
    """Continuous background scheduler for one workspace's `.fleet/plan.json`."""

    def __init__(self, workspace_dir: str | Path, client: FleetClient | None = None):
        self.workspace = Path(workspace_dir).resolve()
        self.store = PlanStore(self.workspace)
        self.client = client or FleetClient()
        self.executor = FleetExecutor(self.client)
        self.ag_bridge = AntigravityBridge()
        self._stop_evt = threading.Event()
        self._pause_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._active_lock = threading.Lock()
        self._in_flight: set[str] = set()
        self._ep_busy: set[str] = set()
        self._ep_active_tasks: dict[str, set[str]] = {}
        self._task_active_ep: dict[str, str] = {}
        self._task_abort_evts: dict[str, threading.Event] = {}
        self._task_run_gen: dict[str, int] = {}
        self._node_avail_cache: tuple[float, dict[str, bool]] = (0.0, {})
        self._auto_replan_in_flight: set[str] = set()

    def _maybe_auto_replan(
        self,
        task: dict[str, Any],
        *,
        trigger_reason: str,
        failed_ep: str,
        diag_category: str = "",
        invoke_fn=None,
    ) -> bool:
        """Autonomously diagnose, replan, apply, and log a replacement DAG if enabled & within depth budget.

        Returns True if the task was replaced in `.fleet/plan.json` (caller should exit its retry loop).
        """
        st = self.client.store.read()
        if not st.get("auto_replan_enabled", True):
            return False
        tid = str(task.get("id") or "")
        cur_depth = int(task.get("replan_depth") or 0)
        max_depth = int(st.get("max_auto_replan_depth") if st.get("max_auto_replan_depth") is not None else 2)
        if cur_depth >= max_depth:
            return False
        from mcp_server.issues import IssueStore, should_allow_auto_replan
        open_cnt = len(IssueStore(self.workspace).open_issues_for_task(tid))
        if not should_allow_auto_replan(diag_category, open_issue_count=open_cnt):
            return False
        with self._active_lock:
            if tid in self._auto_replan_in_flight:
                return False
            self._auto_replan_in_flight.add(tid)
        try:
            pref_ep = str(st.get("replan_endpoint") or "auto").strip() or "auto"
            pref_model = str(st.get("replan_model") or "").strip()
            from mcp_server.replanner import analyze_and_replan_task, pick_best_replan_endpoint
            chosen_ep = pick_best_replan_endpoint(pref_ep, failed_ep_key=failed_ep, client=self.client)
            self.store.update_task(
                tid,
                diagnosis_alert=f"🤖 AUTO-REPLANNING ({cur_depth + 1}/{max_depth}) via {chosen_ep}",
            )
            res = analyze_and_replan_task(
                self.workspace,
                tid,
                chosen_ep,
                client=self.client,
                model_override=pref_model,
                user_guidance=f"Triggered autonomously by: {trigger_reason}",
                apply_immediately=True,
                auto_replanned=True,
                auto_replan_reason=trigger_reason,
                invoke_fn=invoke_fn,
            )
            if res.get("applied"):
                self._refresh_phase_gates()
                return True
        except Exception as exc:
            try:
                self.store.update_task(
                    tid,
                    diagnosis_alert=f"⚠ AUTO-REPLAN FAILED — {str(exc)[:80]}",
                )
            except Exception:
                pass
        finally:
            with self._active_lock:
                self._auto_replan_in_flight.discard(tid)
        return False

    def _is_stale_gen(self, tid: str, my_gen: int) -> bool:
        with self._active_lock:
            return int(self._task_run_gen.get(tid, 0)) != my_gen

    def _is_endpoint_dispatchable(self, ep_id: str) -> bool:
        """Check whether an assigned endpoint is enabled, online, and unlocked before dispatching."""
        ep_k = _canonical_ep_key(ep_id)
        st = self.client.store.read()
        if ep_k in ("deepseek", "nemotron", "openai", "antigravity"):
            en_online = st.get("enabled_online_endpoints") or {}
            return bool(en_online.get(ep_k, True))
        # Cache local ZeroTier node reachability for 10s so _loop() stays responsive
        now = time.monotonic()
        ts, cached = self._node_avail_cache
        if now - ts >= 10.0:
            new_map: dict[str, bool] = {}
            try:
                for n in self.client.get_all_nodes(timeout=1.5):
                    ok = bool(
                        n.get("online")
                        and n.get("enabled_by_user")
                        and n.get("ollama_status") == "active"
                        and (n.get("orchestrator_control_enabled") or not n.get("agent_online"))
                    )
                    for key_cand in (str(n.get("id") or ""), str(n.get("name") or "")):
                        if key_cand:
                            new_map[_canonical_ep_key(key_cand)] = ok
            except Exception:
                new_map = cached
            self._node_avail_cache = (now, new_map)
            cached = new_map
        return cached.get(ep_k, True)

    def abort_task(self, tid: str) -> None:
        """Request graceful abort for one running/retrying task.

        Guaranteed fallback: if the worker/endpoint fails to exit gracefully within 4s
        (e.g. hung network call or unresponsive endpoint), force-aborts the task anyway,
        writes a fallback abort report updating the user, and unlocks Redo/Replan.
        """
        with self._active_lock:
            target_gen = int(self._task_run_gen.get(tid, 0))
            evt = self._task_abort_evts.get(tid)
            if evt is None:
                evt = threading.Event()
                self._task_abort_evts[tid] = evt
            evt.set()

        def _force_abort_watchdog() -> None:
            t0 = time.monotonic()
            while time.monotonic() - t0 < 4.5:
                plan = self.store.load_plan()
                cur = next((t for t in plan.get("tasks", []) if str(t.get("id") or "") == tid), None)
                if cur and str(cur.get("status") or "").lower() in ("aborted", "passed"):
                    return
                time.sleep(0.3)
            # Still stuck after 4.5s -> force-abort cleanly, invalidate old generation so ghost thread cannot overwrite
            plan = self.store.load_plan()
            cur = next((t for t in plan.get("tasks", []) if str(t.get("id") or "") == tid), None)
            if not cur or str(cur.get("status") or "").lower() in ("aborted", "passed"):
                return
            with self._active_lock:
                if int(self._task_run_gen.get(tid, 0)) == target_gen:
                    self._task_run_gen[tid] = target_gen + 1
            ep = ((cur.get("assigned_endpoints") or [""])[0] or str(cur.get("last_worker") or ""))
            rb = int(
                cur.get("retry_budget")
                if cur.get("retry_budget") is not None
                else default_retry_budget(str(cur.get("complexity") or "medium"))
            )
            thinking_tail = read_thinking_log(self.workspace, tid, tail_chars=4000)
            arep = write_abort_report(
                self.workspace,
                tid,
                endpoint=ep,
                attempts=int(cur.get("attempts") or 0),
                retry_budget=rb,
                handoff_summary=(
                    f"Graceful handoff report could not be generated by endpoint `{ep}` "
                    f"(endpoint was unresponsive/hung). Task '{tid}' was force-aborted as requested; "
                    f"any partial files on disk and thinking trace have been preserved."
                ),
                target_files=list(cur.get("target_files") or []),
                thinking_tail=thinking_tail,
                last_error=str(cur.get("last_error") or "Force-aborted after endpoint hung."),
                task_title=str(cur.get("title") or ""),
            )
            self.store.update_task(
                tid,
                status="aborted",
                paused_branch=False,
                terminated_reason="user_aborted",
                abort_report_path=str(arep.get("json_path") or ""),
                last_error="Force-aborted by user (endpoint could not produce graceful handoff report).",
            )
            with self._active_lock:
                actual_ep_k = self._task_active_ep.pop(tid, "")
                self._task_abort_evts.pop(tid, None)
            ep_k = actual_ep_k or _canonical_ep_key(ep)
            self._unmark_ep_active(ep_k, tid)
            with self._active_lock:
                self._in_flight.discard(tid)
                self._ep_busy.discard(ep_k)
            self._refresh_phase_gates()

        threading.Thread(target=_force_abort_watchdog, daemon=True).start()

    def _get_abort_evt(self, tid: str) -> threading.Event:
        with self._active_lock:
            evt = self._task_abort_evts.get(tid)
            if evt is None:
                evt = threading.Event()
                self._task_abort_evts[tid] = evt
            return evt

    def _request_graceful_abort_summary(
        self,
        ep_now: str,
        task: dict[str, Any],
        thinking_tail: str,
        last_err: str,
    ) -> str:
        """Ask the endpoint for a concise handoff of work done before exiting (15s cap)."""
        import json as _json
        import urllib.request as _ureq
        from orchestrator.state import load_masters_config

        tid = str(task.get("id") or "")
        targets = list(task.get("target_files") or [])
        existing_files = [rel for rel in targets if (self.workspace / rel).is_file()]
        prompt = (
            f"The user gracefully aborted task '{tid}' ({task.get('title', '')}).\n"
            f"Summarize in 5-8 concise bullets:\n"
            f"1. What progress/work was completed so far.\n"
            f"2. Which target files exist or are partial ({', '.join(existing_files) or 'none'}).\n"
            f"3. Exact remaining steps so a future redo can resume cleanly.\n"
            + (f"\nRecent thinking trace:\n{thinking_tail[-1800:]}\n" if thinking_tail else "")
            + (f"\nLast verification note:\n{last_err[:500]}\n" if last_err else "")
        )
        ep_key = _canonical_ep_key(ep_now)
        try:
            url = ""
            api_key = ""
            model = ""
            if ep_key in _CLOUD_EPS:
                info = (load_masters_config().get("masters") or {}).get(ep_key) or {}
                base = str(info.get("base_url") or "").rstrip("/")
                api_key = str(info.get("api_key") or "").strip()
                model = str((self.client.store.read().get("selected_models") or {}).get(ep_key) or info.get("model") or "")
                if base and api_key and model:
                    url = f"{base}/chat/completions"
            else:
                node = next((n for n in self.client.get_all_nodes() if str(n.get("id") or "").lower() == ep_key), None)
                if node and node.get("ollama_url"):
                    url = str(node["ollama_url"]).rstrip("/") + "/v1/chat/completions"
                    api_key = "ollama"
                    loaded = list(node.get("loaded_models") or [])
                    installed = list(node.get("installed_models") or [])
                    model = loaded[0] if loaded else (installed[0] if installed else "")
            if url and model:
                payload = _json.dumps({
                    "model": model,
                    "messages": [
                        {"role": "system", "content": "Provide a concise bulleted handoff report of work done before abort."},
                        {"role": "user", "content": prompt},
                    ],
                    "temperature": 0.1,
                    "max_tokens": 450,
                    "stream": False,
                }).encode("utf-8")
                req = _ureq.Request(
                    url,
                    data=payload,
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
                    method="POST",
                )
                opener = _ureq.build_opener(_ureq.ProxyHandler({}))
                with opener.open(req, timeout=15) as resp:
                    data = _json.loads(resp.read().decode("utf-8", errors="replace"))
                choices = data.get("choices") or []
                txt = str((choices[0].get("message") or {}).get("content", "")).strip() if choices else ""
                if txt:
                    return txt
        except Exception:
            pass
        # Deterministic fallback salvage report
        lines = [
            f"Task '{tid}' aborted gracefully by user on endpoint `{ep_now}`.",
            f"Target files present on disk: {', '.join(existing_files) if existing_files else 'none yet'}.",
        ]
        if last_err:
            lines.append(f"Last error before abort: {last_err[:300]}")
        if thinking_tail:
            lines.append("Last reasoning excerpt captured in `.fleet/thinking/` log.")
        return "\n".join(lines)

    def _mark_ep_active(self, ep_key: str, tid: str) -> None:
        if not ep_key:
            return
        with self._active_lock:
            s = self._ep_active_tasks.setdefault(ep_key, set())
            s.add(tid)
            label = ",".join(sorted(s))
        try:
            self.client.store.update(active_tasks={ep_key: label})
        except Exception:
            pass

    def _unmark_ep_active(self, ep_key: str, tid: str) -> None:
        if not ep_key:
            return
        with self._active_lock:
            s = self._ep_active_tasks.get(ep_key)
            if s is not None:
                s.discard(tid)
                if not s:
                    self._ep_active_tasks.pop(ep_key, None)
                    label = ""
                else:
                    label = ",".join(sorted(s))
            else:
                label = ""
        try:
            self.client.store.update(active_tasks={ep_key: label})
        except Exception:
            pass

    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and not self._stop_evt.is_set())

    def is_paused(self) -> bool:
        return self._pause_evt.is_set()

    def start(self) -> None:
        self._pause_evt.clear()
        if self.is_running():
            return
        # If a previous loop thread is still winding down from stop(), wait briefly so two loops never overlap
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._stop_evt.clear()
        # Recover any orphaned 'running' tasks left over from a prior UI restart
        try:
            plan = self.store.load_plan()
            with self._active_lock:
                live_ids = set(self._in_flight)
            for t in plan.get("tasks") or []:
                tid = str(t.get("id") or "")
                if str(t.get("status") or "").lower() == "running" and tid not in live_ids:
                    self.store.update_task(tid, status="pending")
        except Exception:
            pass
        self.client.store.update(active_mode="execute", next_mode_hint="")
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def pause(self) -> None:
        self._pause_evt.set()

    def resume(self) -> None:
        self._pause_evt.clear()
        if not self.is_running():
            self.start()

    def stop(self) -> None:
        self._stop_evt.set()
        self._pause_evt.clear()

    def _run_linked_checks(
        self,
        task: dict[str, Any],
        checks: list[dict[str, Any]],
        *,
        already_verified_task_cmd: bool = False,
    ) -> tuple[bool, dict[str, Any]]:
        """Verify checks linked to `task` and write structured `.fleet/reports/<tid>.json`.

        Honors explicit `timeout <N>s` inside verify_cmd and skips redundantly re-running
        a check command identical to `task["verify_cmd"]` if dispatch already verified it.
        """
        from mcp_server.executor import parse_verify_timeout, safe_verify_env

        tid = str(task.get("id") or "")
        linked = [c for c in checks if str(c.get("task_id") or "") == tid]
        v_cmd = str(task.get("verify_cmd") or "").strip()
        raw_parts: list[str] = []
        all_passed = True

        # Reject empty/missing/unsafe declared target_files before claiming pass
        missing_targets: list[str] = []
        for rel in (task.get("target_files") or []):
            rel_s = str(rel).strip()
            if not rel_s:
                continue
            try:
                fp = self.workspace / rel_s
                if (
                    fp.is_symlink()
                    or not fp.resolve().is_relative_to(self.workspace)
                    or not fp.is_file()
                    or fp.stat().st_size == 0
                ):
                    missing_targets.append(rel_s)
            except (OSError, ValueError):
                missing_targets.append(rel_s)
        if missing_targets:
            all_passed = False
            raw_parts.append(f"Missing or empty target file(s): {', '.join(missing_targets)}")

        env = safe_verify_env()

        if all_passed and linked:
            for c in linked:
                cid = str(c.get("id") or "")
                cmd = str(c.get("verify_cmd") or v_cmd).strip()
                if not cmd:
                    continue
                if already_verified_task_cmd and v_cmd and cmd == v_cmd:
                    self.store.update_checklist_item(cid, "passed", "Verified during dispatch.")
                    continue
                eff_t = parse_verify_timeout(cmd, default=120)
                try:
                    proc = subprocess.run(cmd, shell=True, cwd=str(self.workspace), env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=eff_t)
                    out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
                    ok = proc.returncode == 0
                except Exception as exc:
                    out = str(exc)
                    ok = False
                self.store.update_checklist_item(cid, "passed" if ok else "failed", out[-600:])
                if not ok:
                    all_passed = False
                    raw_parts.append(f"[{cid}] {out}")
        elif all_passed and v_cmd and not already_verified_task_cmd:
            eff_t = parse_verify_timeout(v_cmd, default=120)
            try:
                proc = subprocess.run(v_cmd, shell=True, cwd=str(self.workspace), env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=eff_t)
                out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
                all_passed = proc.returncode == 0
                if not all_passed:
                    raw_parts.append(out)
            except Exception as exc:
                all_passed = False
                raw_parts.append(str(exc))

        prev_hist = list(task.get("bug_history") or [])
        prev_cnt = prev_hist[-1] if prev_hist else None
        rep = parse_verification_bugs(
            "\n".join(raw_parts),
            task_id=tid,
            verify_cmd=v_cmd,
            passed=all_passed,
            previous_bug_count=prev_cnt,
            bug_history=prev_hist,
        )
        rep_path = write_verify_report(self.workspace, tid, rep)
        rep["report_path"] = str(rep_path)
        return all_passed, rep

    def _execute_task_with_retry(self, task: dict[str, Any], ep_id: str) -> None:
        from mcp_server.server import _dispatch_openai_peer

        tid = str(task.get("id") or "")
        budget = int(task.get("retry_budget") if task.get("retry_budget") is not None else default_retry_budget(str(task.get("complexity") or "medium")))
        attempts = int(task.get("attempts") or 0)
        bug_hist = list(task.get("bug_history") or [])
        last_report: dict[str, Any] = {}
        attempt_reports: list[dict[str, Any]] = []
        recent_error_tails: list[str] = []
        last_err_sig = ""
        same_err_streak = 0
        infra_streak = 0
        diag_triggered_sigs: set[str] = set()
        raw_sgm = task.get("spec_gap_models")
        error_models_by_sig: dict[str, set[str]] = (
            {str(k): set(str(x) for x in v) for k, v in raw_sgm.items() if isinstance(v, list)}
            if isinstance(raw_sgm, dict)
            else {}
        )
        need_concise_thinking_hint = False
        active_ep_key = ""
        abort_evt = self._get_abort_evt(tid)
        abort_evt.clear()
        with self._active_lock:
            my_gen = int(self._task_run_gen.get(tid, 0))
        last_model_used = ""
        last_ep_used = ep_id
        try:
            while not self._stop_evt.is_set():
                if self._pause_evt.is_set():
                    break
                if abort_evt.is_set():
                    thinking_tail = read_thinking_log(self.workspace, tid, tail_chars=4000)
                    handoff = self._request_graceful_abort_summary(
                        last_ep_used, task, thinking_tail, str(last_report.get("summary") or "")
                    )
                    arep = write_abort_report(
                        self.workspace,
                        tid,
                        endpoint=last_ep_used,
                        model=last_model_used,
                        attempts=attempts,
                        retry_budget=budget,
                        handoff_summary=handoff,
                        target_files=list(task.get("target_files") or []),
                        thinking_tail=thinking_tail,
                        last_error=str(last_report.get("summary") or ""),
                        task_title=str(task.get("title") or ""),
                    )
                    self.store.update_task(
                        tid,
                        status="aborted",
                        last_worker=f"{last_ep_used}:{last_model_used}".strip(":"),
                        last_error="Aborted by user — graceful handoff report saved.",
                        attempts=attempts,
                        paused_branch=False,
                        terminated_reason="user_aborted",
                        abort_report_path=str(arep.get("json_path") or ""),
                    )
                    self._refresh_phase_gates()
                    return
                # Re-read fresh task in case user reassigned endpoint, edited prompt, or changed retry budget live
                if self._is_stale_gen(tid, my_gen):
                    return
                fresh_plan = self.store.load_plan()
                fresh_task = next((t for t in fresh_plan.get("tasks", []) if str(t.get("id") or "") == tid), task)
                base_instr = str(fresh_task.get("instruction") or "")
                cur_eps = [str(e).strip() for e in (fresh_task.get("assigned_endpoints") or []) if str(e).strip()]
                ep_now = cur_eps[0] if cur_eps else ep_id
                budget = int(fresh_task.get("retry_budget") if fresh_task.get("retry_budget") is not None else budget)

                # Gate on required MCP domain(s) before attempting execution
                req_mcps = detect_required_mcps(fresh_task)
                enabled_domains = self.client.store.read().get("enabled_domains") or {}
                missing = [m for m in req_mcps if not enabled_domains.get(DOMAIN_FOR_MCP.get(m, m), False)]
                if missing:
                    self.store.update_task(
                        tid,
                        status="mcp_required",
                        paused_branch=True,
                        missing_mcps=missing,
                        error_type="TOOL_OR_MCP_MISSING",
                        stage=f"MCP disabled ({', '.join(missing)})",
                        last_error=f"Required MCP server disabled: {', '.join(missing)} — enable to retry.",
                    )
                    self._refresh_phase_gates()
                    return

                attempts += 1
                prev_ep_used = last_ep_used
                last_ep_used = ep_now
                clear_thinking_log(
                    self.workspace,
                    tid,
                    header=f"=== Attempt #{attempts}/{budget} on {ep_now} ===",
                )
                now_ts = time.time()
                started_ts = float(fresh_task.get("started_at") or now_ts)
                prog_pct = min(90, int(round(100.0 * max(0, attempts - 1) / float(max(1, budget)))))
                self.store.update_task(
                    tid,
                    status="running",
                    started_at=started_ts,
                    stage=f"Generating (#{attempts}/{budget} on {ep_now})",
                    progress_pct=prog_pct,
                )

                # Pre-flight context truncation check for direct-HTTP endpoints (DeepSeek / local Ollama)
                ep_low = ep_now.lower()
                is_direct_http = ep_low not in _AGY_EPS and ep_low not in ("openai", "nemotron", "nvidia")
                ctx_warn_msg = ""
                if is_direct_http:
                    from mcp_server.executor import assess_context_truncation
                    ctx_chk = assess_context_truncation(
                        self.workspace,
                        list(fresh_task.get("target_files") or []),
                        list(fresh_task.get("context_files") or []),
                    )
                    if ctx_chk.get("truncated"):
                        bad_f = list(ctx_chk.get("truncated_files") or []) + list(ctx_chk.get("dropped_files") or [])
                        ctx_warn_msg = f"Context truncated/dropped ({len(bad_f)} file(s): {', '.join(bad_f[:3])}) — consider agentic endpoint or trimming context_files"

                # Inject remembered scrap post-mortem memory, resolved user Issues,
                # plus structured bug instructions from the immediate prior retry
                from mcp_server.issues import IssueStore as _IssueStore
                from mcp_server.spec_context import build_task_spec_context, is_spec_gap_error
                instr_parts = [base_instr]
                spec_ctx = build_task_spec_context(self.workspace, fresh_task, include_image_paths=not is_direct_http)
                if spec_ctx:
                    instr_parts.append(spec_ctx)
                resolved_ctx = _IssueStore(self.workspace).format_resolved_issues_for_prompt(tid)
                if resolved_ctx:
                    instr_parts.append(resolved_ctx)
                scrap_mem = format_scrap_memory_for_prompt(
                    load_scrap_report(self.workspace, tid),
                    load_workspace_lessons(self.workspace, exclude_task_id=tid, role=str(fresh_task.get("role") or "")),
                )
                if scrap_mem:
                    instr_parts.append(scrap_mem)
                if last_report and last_report.get("bugs"):
                    instr_parts.append(format_bugs_for_prompt(last_report))
                if need_concise_thinking_hint:
                    instr_parts.append(
                        "CRITICAL OUTPUT BUDGET GUARDRAIL: Your previous attempt exhausted max_tokens inside reasoning "
                        "without emitting `===FILE: ...===` blocks. Keep your thinking under 350 words and emit the "
                        "complete `===FILE: ...===` ... `===END_FILE===` blocks immediately."
                    )
                if should_trigger_redo(bug_hist):
                    instr_parts.append(
                        "NOTE: Prior retries produced the same bug count. "
                        "Switch strategy and avoid repeating the same failing edit."
                    )
                instr = "\n\n".join(instr_parts)
                task_run = dict(fresh_task)
                task_run["instruction"] = instr

                self.store.update_task(
                    tid,
                    status="running",
                    last_worker=ep_now,
                    attempts=attempts,
                    is_bugfix=bool(last_report),
                    context_warning=ctx_warn_msg,
                )
                new_ep_key = _canonical_ep_key(ep_now)
                if active_ep_key and active_ep_key != new_ep_key:
                    # Avoid dual-running a busy endpoint on live reassignment: revert cleanly to prev_ep_used
                    with self._active_lock:
                        if new_ep_key in self._ep_busy:
                            ep_now = prev_ep_used
                            new_ep_key = active_ep_key
                        else:
                            self._ep_busy.discard(active_ep_key)
                            self._ep_busy.add(new_ep_key)
                    if new_ep_key != active_ep_key:
                        self._unmark_ep_active(active_ep_key, tid)
                active_ep_key = new_ep_key
                last_ep_used = ep_now
                with self._active_lock:
                    self._task_active_ep[tid] = active_ep_key
                self._mark_ep_active(active_ep_key, tid)
                t0 = time.monotonic()
                if new_ep_key == "antigravity":
                    res = self.ag_bridge.escalate_task(
                        instruction=instr,
                        workspace_dir=str(self.workspace),
                        target_files=list(fresh_task.get("target_files") or []),
                        context_files=list(fresh_task.get("context_files") or []),
                        verify_cmd=str(fresh_task.get("verify_cmd") or ""),
                        task_id=tid,
                        auto_apply=True,
                        abort_evt=abort_evt,
                    )
                    exec_ok = res.get("status") == "passed"
                    exec_err = str(res.get("error") or "")
                    model = str(res.get("model") or "agy-cli")
                elif new_ep_key in _CLOUD_EPS:
                    res = _dispatch_openai_peer(task_run, new_ep_key, str(self.workspace), store=self.client.store, abort_evt=abort_evt)
                    exec_ok = res.get("status") == "passed"
                    exec_err = str(res.get("error") or "")
                    model = str(res.get("model") or new_ep_key)
                else:
                    pref_model = str(fresh_task.get("preferred_model") or "").strip()
                    if not pref_model:
                        sel_models = (self.client.store.read().get("selected_models") or {})
                        pref_model = str(sel_models.get(ep_now) or sel_models.get(new_ep_key) or "").strip()
                    res = self.executor.execute_task(
                        instruction=instr,
                        workspace_dir=str(self.workspace),
                        target_files=list(fresh_task.get("target_files") or []),
                        context_files=list(fresh_task.get("context_files") or []),
                        verify_cmd=str(fresh_task.get("verify_cmd") or ""),
                        preferred_node=ep_now,
                        preferred_model=pref_model,
                        max_retries=0,
                        auto_apply=True,
                        task_id=tid,
                        strict_node=True,
                        strict_model=bool(pref_model),
                        abort_evt=abort_evt,
                    )
                    exec_ok = res.get("status") == "passed"
                    exec_err = str(res.get("last_error") or res.get("reason") or "")
                    model = str(res.get("model") or ep_now)
                last_model_used = model

                # If user aborted (or force-abort watchdog fired) mid-attempt, exit without overwriting aborted state
                if self._is_stale_gen(tid, my_gen):
                    return
                if abort_evt.is_set():
                    thinking_tail = read_thinking_log(self.workspace, tid, tail_chars=4000)
                    handoff = self._request_graceful_abort_summary(ep_now, fresh_task, thinking_tail, exec_err)
                    if self._is_stale_gen(tid, my_gen):
                        return
                    arep = write_abort_report(
                        self.workspace,
                        tid,
                        endpoint=ep_now,
                        model=model,
                        attempts=attempts,
                        retry_budget=budget,
                        handoff_summary=handoff,
                        target_files=list(fresh_task.get("target_files") or []),
                        thinking_tail=thinking_tail,
                        last_error=exec_err,
                        task_title=str(fresh_task.get("title") or ""),
                    )
                    self.store.update_task(
                        tid,
                        status="aborted",
                        last_worker=f"{ep_now}:{model}".strip(":"),
                        last_error="Aborted by user — graceful handoff report saved.",
                        attempts=attempts,
                        paused_branch=False,
                        terminated_reason="user_aborted",
                        abort_report_path=str(arep.get("json_path") or ""),
                    )
                    self._refresh_phase_gates()
                    return

                elapsed = round(time.monotonic() - t0, 2)
                # If worker explicitly raised a structured Issue/Blocker, pause THIS branch
                # WITHOUT burning a retry attempt and preserve any partial files written on disk!
                if str(res.get("status") or "").lower() in ("needs_input", "blocked_fatal") and isinstance(res.get("issue"), dict):
                    iss = res["issue"]
                    attempts = max(0, attempts - 1)
                    istore = _IssueStore(self.workspace)
                    rec = istore.raise_issue(
                        task_id=tid,
                        issue_type=str(iss.get("type") or "MISSING_INPUT"),
                        title=str(iss.get("title") or "Worker requested input"),
                        needed=str(iss.get("needed") or ""),
                        severity=str(iss.get("severity") or "blocker"),
                        source=f"worker:{ep_now}",
                        default_suggestion=str(iss.get("default_suggestion") or ""),
                        evidence=str(iss.get("evidence") or ""),
                    )
                    new_st = str(res.get("status")).lower()
                    open_cnt = len(istore.open_issues_for_task(tid))
                    self.store.update_task(
                        tid,
                        status=new_st,
                        paused_branch=True,
                        attempts=attempts,
                        last_worker=f"{ep_now}:{model}".strip(":"),
                        error_type=rec["type"],
                        open_issue_count=open_cnt,
                        stage=f"Waiting on issue ({rec['type']})" if new_st == "needs_input" else f"Fatal blocker ({rec['type']})",
                        last_error=f"[{rec['type']}] {rec['title']} — {rec['needed']}"[:400],
                        diagnosis_alert=f"📌 ISSUE: {rec['type']}",
                    )
                    self._refresh_phase_gates()
                    return

                latest_checks = list(self.store.load_plan().get("checklist") or [])
                if exec_ok:
                    self.store.update_task(tid, stage=f"Verifying (#{attempts}/{budget})")
                    v_ok, rep = self._run_linked_checks(
                        fresh_task,
                        latest_checks,
                        already_verified_task_cmd=bool(res.get("verified_in_dispatch")),
                    )
                else:
                    v_ok = False
                    prev_cnt = bug_hist[-1] if bug_hist else None
                    rep = parse_verification_bugs(exec_err, tid, str(fresh_task.get("verify_cmd") or ""), passed=False, previous_bug_count=prev_cnt, bug_history=bug_hist)
                    rep["report_path"] = str(write_verify_report(self.workspace, tid, rep))

                bug_cnt = int(rep.get("bug_count") or 0)
                bug_hist.append(bug_cnt)
                last_report = rep
                if not v_ok:
                    attempt_reports.append(rep)
                record_outcome(
                    phase="execute",
                    task_id=tid,
                    role=str(fresh_task.get("role") or "coding"),
                    endpoint=ep_now,
                    model=model,
                    status="passed" if v_ok else "failed",
                    elapsed_s=elapsed,
                    attempts=attempts,
                    error="" if v_ok else str(rep.get("summary") or "")[:240],
                )

                if self._is_stale_gen(tid, my_gen):
                    return
                if v_ok:
                    self.store.update_task(
                        tid,
                        status="passed",
                        last_worker=f"{ep_now}:{model}".strip(":"),
                        last_error="",
                        error_type="",
                        stage="Verified",
                        progress_pct=100,
                        attempts=attempts,
                        bug_count=0,
                        bug_history=bug_hist,
                        stagnated=False,
                        paused_branch=False,
                        diagnosis_alert="",
                        same_error_streak=0,
                        verify_report_path=str(rep.get("report_path") or ""),
                    )
                    self._refresh_phase_gates()
                    return

                # Track consecutive identical errors & infra/delivery failures for 2-tier fast diagnosis
                from mcp_server.verify_report import error_signature, is_infra_delivery_error

                raw_fail_txt = exec_err or str(rep.get("raw_tail") or rep.get("summary") or "")
                recent_error_tails.append(raw_fail_txt[:500])
                recent_error_tails = recent_error_tails[-6:]
                cur_sig = error_signature(rep, raw_fail_txt)
                is_infra = is_infra_delivery_error(raw_fail_txt)
                need_concise_thinking_hint = (
                    "reasoning_budget_exhausted" in raw_fail_txt.lower()
                    or "missing target file blocks" in raw_fail_txt.lower()
                    or "missing required target file blocks" in raw_fail_txt.lower()
                )
                if cur_sig and cur_sig == last_err_sig:
                    same_err_streak += 1
                else:
                    last_err_sig = cur_sig
                    same_err_streak = 1
                infra_streak = (infra_streak + 1) if is_infra else 0

                # 2-model SPEC_GAP guardrail: if >=2 distinct workers hit the SAME missing-header/import/symbol error,
                # stop burning retries and escalate back to the planner as an AMBIGUOUS_SPEC Issue!
                if cur_sig and is_spec_gap_error(raw_fail_txt):
                    mset = error_models_by_sig.setdefault(cur_sig, set())
                    mset.add(f"{ep_now}:{model}".strip(":"))
                    persisted_sgm = {k: sorted(v) for k, v in error_models_by_sig.items()}
                    if len(mset) >= 2:
                        rec_sg = _IssueStore(self.workspace).raise_issue(
                            task_id=tid,
                            issue_type="AMBIGUOUS_SPEC",
                            title=f"SPEC_GAP: {len(mset)} different workers hit the same missing spec/schema/import error",
                            needed="Fix the task instructions, context_files, datasheet_refs, or installed dependency contract before retrying.",
                            severity="blocker",
                            source="analyzer:spec-gap-detector",
                            evidence=raw_fail_txt[:500],
                        )
                        open_c = len(_IssueStore(self.workspace).open_issues_for_task(tid))
                        self.store.update_task(
                            tid,
                            status="needs_input",
                            paused_branch=True,
                            attempts=attempts,
                            error_type="AMBIGUOUS_SPEC",
                            open_issue_count=open_c,
                            spec_gap_models=persisted_sgm,
                            stage="SPEC_GAP — patch task contract",
                            diagnosis_alert="📌 SPEC_GAP (2× models)",
                            last_error=f"[SPEC_GAP] {rec_sg['title']}: {raw_fail_txt[:220]}",
                        )
                        self._refresh_phase_gates()
                        return
                    self.store.update_task(tid, spec_gap_models=persisted_sgm)

                # Read live configurable thresholds from FleetStateStore so Pipeline Board edits apply immediately
                live_cfg = self.client.store.read()
                infra_thresh = max(1, int(live_cfg.get("infra_diag_threshold") or 2))
                same_thresh = max(2, int(live_cfg.get("same_error_diag_threshold") or 5))
                auto_replan_on = bool(live_cfg.get("auto_replan_enabled", True))
                max_replan_d = int(live_cfg.get("max_auto_replan_depth") if live_cfg.get("max_auto_replan_depth") is not None else 2)

                trigger_kind = ""
                if infra_streak >= infra_thresh and f"infra:{cur_sig}" not in diag_triggered_sigs:
                    trigger_kind = f"infra_{infra_thresh}x"
                    diag_triggered_sigs.add(f"infra:{cur_sig}")
                elif same_err_streak >= same_thresh and f"same:{cur_sig}" not in diag_triggered_sigs:
                    trigger_kind = f"same_error_{same_thresh}x"
                    diag_triggered_sigs.add(f"same:{cur_sig}")

                err_type_now = "INFRA" if is_infra else ("VERIFY_FAILED" if exec_ok else "CODE_BUG")
                self.store.update_task(
                    tid,
                    error_type=err_type_now,
                    stage=f"Fixing {err_type_now} (#{attempts}/{budget})",
                    progress_pct=min(95, int(round(100.0 * attempts / float(max(1, budget))))),
                )

                if trigger_kind:
                    _snap_task = dict(fresh_task)
                    _snap_errs = list(recent_error_tails)
                    _snap_ep = ep_now
                    _snap_streak = infra_streak if trigger_kind.startswith("infra_") else same_err_streak
                    _is_infra_trig = trigger_kind.startswith("infra_")

                    if auto_replan_on and int(fresh_task.get("replan_depth") or 0) < max_replan_d:
                        # Issue-First Ladder: diagnose first; raise an Issue for missing input/ref/ambig/fatal
                        # and ONLY auto-replan when category is genuinely TOO_COMPLEX!
                        try:
                            from mcp_server.issues import FATAL_TYPES, NEEDS_INPUT_TYPES, normalize_issue_type
                            from mcp_server.replanner import diagnose_repeated_failure
                            diag = diagnose_repeated_failure(
                                self.workspace,
                                _snap_task,
                                endpoint_id=_snap_ep,
                                trigger_kind=trigger_kind,
                                streak_count=_snap_streak,
                                recent_errors=_snap_errs,
                                client=self.client,
                            )
                            d_cat = normalize_issue_type(str(diag.get("category") or ""))
                            if d_cat in NEEDS_INPUT_TYPES or d_cat in FATAL_TYPES:
                                rec_iss = _IssueStore(self.workspace).raise_issue(
                                    task_id=tid,
                                    issue_type=d_cat,
                                    title=(diag.get("summary_bullets") or [f"Repeated failure: {d_cat}"])[0][:200],
                                    needed=str(diag.get("suggested_fix") or "Provide the missing reference/data or clarify the task."),
                                    severity="blocker",
                                    source=f"analyzer:{diag.get('analyzed_by', 'auto')}",
                                    evidence="\n".join(_snap_errs[-2:])[:500],
                                )
                                new_st = "blocked_fatal" if d_cat in FATAL_TYPES else "needs_input"
                                open_c = len(_IssueStore(self.workspace).open_issues_for_task(tid))
                                self.store.update_task(
                                    tid,
                                    status=new_st,
                                    paused_branch=True,
                                    error_type=d_cat,
                                    open_issue_count=open_c,
                                    stage=f"Waiting on issue ({d_cat})" if new_st == "needs_input" else f"Fatal blocker ({d_cat})",
                                    diagnosis_alert=f"📌 ISSUE: {d_cat}",
                                    diagnosis_category=d_cat,
                                    diagnosis_action=str(diag.get("recommended_action") or "RAISE_ISSUE"),
                                    diagnosis_summary=" | ".join(diag.get("summary_bullets") or [])[:400],
                                    diagnosis_path=str(diag.get("json_path") or ""),
                                    last_error=f"[{rec_iss['type']}] {rec_iss['title']}"[:400],
                                )
                                self._refresh_phase_gates()
                                return
                            if d_cat == "TOO_COMPLEX":
                                if self._maybe_auto_replan(
                                    _snap_task,
                                    trigger_reason=f"{trigger_kind} ({d_cat})",
                                    failed_ep=_snap_ep,
                                    diag_category=d_cat,
                                ):
                                    return
                            alert_lbl = (
                                f"⚠ {_snap_streak}× INFRA — {d_cat or 'DIAGNOSIS'}"
                                if _is_infra_trig
                                else f"⚠ {_snap_streak}× SAME — {d_cat or 'DIAGNOSIS'}"
                            )
                            latest_t = next((x for x in self.store.load_plan().get("tasks", []) if str(x.get("id") or "") == tid), None)
                            if not (latest_t and str(latest_t.get("status") or "").lower() == "passed"):
                                self.store.update_task(
                                    tid,
                                    error_type=d_cat,
                                    diagnosis_alert=alert_lbl,
                                    diagnosis_category=d_cat,
                                    diagnosis_action=str(diag.get("recommended_action") or ""),
                                    diagnosis_summary=" | ".join(diag.get("summary_bullets") or [])[:400],
                                    diagnosis_path=str(diag.get("json_path") or ""),
                                )
                        except Exception:
                            pass
                    else:
                        def _run_diag_async(
                            _t=_snap_task, _errs=_snap_errs, _ep=_snap_ep, _tk=trigger_kind, _sc=_snap_streak, _inf=_is_infra_trig
                        ) -> None:
                            try:
                                from mcp_server.replanner import diagnose_repeated_failure
                                diag = diagnose_repeated_failure(
                                    self.workspace,
                                    _t,
                                    endpoint_id=_ep,
                                    trigger_kind=_tk,
                                    streak_count=_sc,
                                    recent_errors=_errs,
                                    client=self.client,
                                )
                                alert_lbl = (
                                    f"⚠ {_sc}× INFRA — {diag.get('category', 'DIAGNOSIS')}"
                                    if _inf
                                    else f"⚠ {_sc}× SAME — {diag.get('category', 'DIAGNOSIS')}"
                                )
                                latest_t = next((x for x in self.store.load_plan().get("tasks", []) if str(x.get("id") or "") == tid), None)
                                if latest_t and str(latest_t.get("status") or "").lower() == "passed":
                                    return
                                self.store.update_task(
                                    tid,
                                    diagnosis_alert=alert_lbl,
                                    diagnosis_category=str(diag.get("category") or ""),
                                    diagnosis_action=str(diag.get("recommended_action") or ""),
                                    diagnosis_summary=" | ".join(diag.get("summary_bullets") or [])[:400],
                                    diagnosis_path=str(diag.get("json_path") or ""),
                                )
                            except Exception:
                                pass

                        threading.Thread(target=_run_diag_async, daemon=True).start()

                # Never pause early for stagnation — only terminate when max retry limit is reached!
                stagnated = should_trigger_redo(bug_hist)
                exhausted = attempts >= max(1, budget)
                if exhausted:
                    reason = (
                        f"Max retry limit reached ({attempts}/{budget}) — terminated; max-retried-failed report saved for redo memory"
                    )
                    scrap_rep = write_scrap_report(
                        self.workspace,
                        tid,
                        reason=reason,
                        endpoint=ep_now,
                        model=model,
                        attempts=attempts,
                        retry_budget=budget,
                        bug_history=bug_hist,
                        attempt_reports=attempt_reports,
                        task_title=str(fresh_task.get("title") or ""),
                        role=str(fresh_task.get("role") or ""),
                    )
                    _latest_for_replan = next(
                        (x for x in self.store.load_plan().get("tasks", []) if str(x.get("id") or "") == tid),
                        fresh_task,
                    )
                    if self._maybe_auto_replan(
                        _latest_for_replan,
                        trigger_reason=f"max_retries ({attempts}/{budget})",
                        failed_ep=ep_now,
                        diag_category=str(_latest_for_replan.get("diagnosis_category") or ""),
                    ):
                        return
                    self.store.update_task(
                        tid,
                        status="failed",
                        last_worker=f"{ep_now}:{model}".strip(":"),
                        last_error=reason,
                        attempts=attempts,
                        bug_count=bug_cnt,
                        bug_history=bug_hist,
                        stagnated=stagnated,
                        paused_branch=False,
                        terminated_reason="max_retries",
                        same_error_streak=same_err_streak,
                        verify_report_path=str(rep.get("report_path") or ""),
                        scrap_report_path=str(scrap_rep.get("json_path") or ""),
                        scrap_count=int(scrap_rep.get("scrap_count") or 1),
                    )
                    self._refresh_phase_gates()
                    return

                # Otherwise keep fixing immediately with structured bugs!
                self.store.update_task(
                    tid,
                    status="verify_failed",
                    last_worker=f"{ep_now}:{model}".strip(":"),
                    last_error=str(rep.get("summary") or ""),
                    attempts=attempts,
                    bug_count=bug_cnt,
                    bug_history=bug_hist,
                    stagnated=False,
                    paused_branch=False,
                    same_error_streak=same_err_streak,
                    verify_report_path=str(rep.get("report_path") or ""),
                )
        finally:
            # Never clear locks/active_tasks owned by a newer replacement run after force-abort!
            if not self._is_stale_gen(tid, my_gen):
                if active_ep_key:
                    self._unmark_ep_active(active_ep_key, tid)
                with self._active_lock:
                    self._in_flight.discard(tid)
                    self._task_active_ep.pop(tid, None)
                    self._task_abort_evts.pop(tid, None)
                    self._ep_busy.discard(_canonical_ep_key(ep_id))
                    if active_ep_key:
                        self._ep_busy.discard(active_ep_key)

    def _refresh_phase_gates(self) -> None:
        self.store.refresh_phase_gates()

    def _loop(self) -> None:
        while not self._stop_evt.is_set():
            if self._pause_evt.is_set():
                time.sleep(0.4)
                continue
            plan = self.store.load_plan()
            tasks = list(plan.get("tasks") or [])
            if not tasks:
                break
            from mcp_server.planner import compute_task_waves, is_archived_task
            active_tasks = [t for t in tasks if not is_archived_task(t)]
            archived_ids = {str(t.get("id") or "") for t in tasks if is_archived_task(t)}
            passed_ids = {str(t.get("id") or "") for t in active_tasks if str(t.get("status") or "").lower() == "passed"}
            if not active_tasks or len(passed_ids) == len(active_tasks):
                # Mandatory cross-sheet ERC + netlist hard gate for multi-sheet PCB pipelines
                gate_res = run_pcb_final_acceptance_gate(self.workspace)
                if gate_res.get("applicable"):
                    try:
                        from orchestrator.state import file_lock as _fl
                        with _fl(self.store.plan_path):
                            cur_p = self.store.load_plan()
                            cur_p["final_acceptance_gate"] = gate_res
                            cur_p["updated_at"] = time.time()
                            if not gate_res.get("ok"):
                                cur_p["status"] = "erc_failed"
                            atomic_write_json(self.store.plan_path, cur_p)
                            self.store._sync_status_md(cur_p)
                    except Exception:
                        pass
                self._refresh_phase_gates()
                break

            dispatched = False
            # Detect circular depends_on among active tasks so _loop() never spins forever
            cyclic_ids = set(compute_task_waves(active_tasks).get("cycles") or [])
            for cid in cyclic_ids:
                ct = next((x for x in active_tasks if str(x.get("id") or "") == cid), None)
                if ct and str(ct.get("status") or "").lower() not in ("failed", "passed", "aborted"):
                    self.store.update_task(
                        cid,
                        status="failed",
                        last_error="Circular depends_on detected — fix dependency cycle to resume.",
                        terminated_reason="cycle_error",
                    )
            # Sort by user-assigned priority (1 = first, 2 = second, ...) then plan order
            ordered = sorted(
                enumerate(active_tasks),
                key=lambda pair: (int(pair[1].get("priority") or 999), pair[0]),
            )
            satisfied_dep_ids = passed_ids | archived_ids
            for _idx, t in ordered:
                tid = str(t.get("id") or "")
                st = str(t.get("status") or "pending").lower()
                if st in ("passed", "running", "failed", "aborted", "mcp_required") or t.get("paused_branch"):
                    continue
                eps = [str(e).strip() for e in (t.get("assigned_endpoints") or []) if str(e).strip()]
                if not eps:
                    continue
                deps = [str(d).strip() for d in (t.get("depends_on") or []) if str(d).strip()]
                if not all(d in satisfied_dep_ids for d in deps):
                    continue
                ep = eps[0]
                if not self._is_endpoint_dispatchable(ep):
                    continue
                ep_key = _canonical_ep_key(ep)
                with self._active_lock:
                    if tid in self._in_flight or ep_key in self._ep_busy:
                        # Endpoint already running a higher-priority task -> stay queued in series (never fail!)
                        continue
                    self._in_flight.add(tid)
                    self._ep_busy.add(ep_key)
                dispatched = True
                threading.Thread(target=self._execute_task_with_retry, args=(t, ep), daemon=True).start()

            with self._active_lock:
                still_busy = bool(self._in_flight)
            if not dispatched and not still_busy:
                # Nothing runnable & nothing running (waiting for user inline assignment / branch resume)
                time.sleep(1.0)
            else:
                time.sleep(0.4)
