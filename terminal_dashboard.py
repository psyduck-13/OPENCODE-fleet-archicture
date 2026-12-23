#!/usr/bin/env python3
"""Read-only curses monitor for live and archived orchestration journals."""
import argparse
from collections import Counter, defaultdict, deque
import curses
import json
from pathlib import Path
import time

SLOTS = ("i7", "i9", "asus")
VIEWS = ("Phases", "DAG", "Workers", "Queue", "Hardware", "Inference", "Timeline", "Log", "Integration", "Verification")
PHASES = ("Architecture", "Decomposition", "Local implementation", "Integration", "Cloud verification")


class Journal:
    """Advance only over complete JSONL records; handle replacement and truncation."""
    def __init__(self, path):
        self.path = path
        self.offset = 0
        self.identity = None
        self.generation = 0

    def batch(self, limit=1000):
        try:
            stream = self.path.open("rb")
        except FileNotFoundError:
            return
        with stream:
            import os
            stat = os.fstat(stream.fileno())
            identity = (stat.st_dev, stat.st_ino)
            if self.identity != identity or stat.st_size < self.offset:
                self.offset = 0
                self.generation += 1
            self.identity = identity
            stream.seek(self.offset)
            for _ in range(limit):
                line = stream.readline()
                if not line.endswith(b"\n"):
                    break
                self.offset = stream.tell()
                try:
                    yield json.loads(line)
                except (ValueError, UnicodeError):
                    # A torn final record may have been separated at reconnect.
                    continue


def clock(epoch):
    return time.strftime("%H:%M:%S", time.localtime(epoch))


class ViewState:
    def __init__(self):
        self.policy = "waiting"
        self.phase = {}
        self.tasks = {}
        self.status = {}
        self.workers = {}
        self.last_tool = {}
        self.last_result = {}
        self.slot_models = defaultdict(list)
        self.hardware = {}
        self.counts = defaultdict(Counter)
        self.requests = {}
        self.engines = {}
        self.engine_progress = None
        self.timeline = {}
        self.inflight = {}
        self.last_ts = 0
        self.processes = {}
        self.validating = set()
        self.stage = {}
        self.native_intervals = deque(maxlen=180)
        self.events = deque(maxlen=180)
        self.routes = deque(maxlen=60)
        self.integration = deque(maxlen=60)
        self.verification = deque(maxlen=20)

    def apply(self, e):
        if self.policy != e["policy"]:
            planning = {k: v for k, v in self.phase.items() if k <= 2}
            self.__init__()
            self.phase.update(planning)
            self.policy = e["policy"]
        kind, ts = e["type"], e["ts"]
        self.last_ts = ts
        slot, task = e.get("slot"), e.get("task")
        detail = " ".join(str(e[k]) for k in ("slot", "task", "model", "tool", "check", "status",
                                               "reason", "verdict", "exit") if k in e)
        text = f"{clock(ts)}  {kind:<14} {detail}"
        if kind not in ("output", "hardware", "engine_sample"):
            self.events.append(text)
        if kind == "phase":
            self.phase[e["phase"]] = e["status"]
        elif kind == "task":
            self.tasks[task] = e["dependencies"]
            self.status[task] = e["status"]
        elif kind in ("schedule", "retry"):
            if kind == "retry":
                self.status[task] = "retry"
            self.routes.append(text + (f"  {e['eligible_pairs']} eligible pairs; score {e['policy_score']:.2f}"
                                       if "eligible_pairs" in e else ""))
        elif kind == "ready":
            if e["model"] not in self.slot_models[slot]:
                self.slot_models[slot].append(e["model"])
        elif kind == "unavailable":
            if e["model"] in self.slot_models[slot]:
                self.slot_models[slot].remove(e["model"])
        elif kind == "dispatch":
            self.workers[slot] = (task, e["model"], e["attempt"], ts)
            self.status[task] = "dispatched"
        elif kind == "available":
            self.workers[slot] = None
        elif kind == "process_start":
            self.processes[slot] = task
            self.stage[slot] = "initializing"
        elif kind == "process_end":
            self.processes.pop(slot,None)
            self.stage.pop(slot,None)
        elif kind == "hardware":
            self.hardware[slot] = e
        elif kind == "engine_sample":
            old = self.engines.get(slot,{})
            if "instance" in e and old.get("instance")==e["instance"] and ts-old["ts"]<=2:
                for field,label in (("count","output generation"),("prompt_processed","prompt processing")):
                    delta = e.get(field,0)-old.get(field,0)
                    if delta>0:
                        self.native_intervals.append((slot,old["start"],e["end"],label,delta))
                        self.stage[slot] = label
            if e.get("native_state") in ("prefill","prompt"):
                self.stage[slot] = "prompt processing"
            self.engines[slot] = e
        elif kind == "engine_progress":
            self.engine_progress = (f"Three engines advanced at {clock(e['end'])}: "
                                    f"{e['advances']} in {e['end']-e['start']:.3f} s sampling bounds")
        elif kind in ("result", "validation", "failure"):
            self.status[task] = e.get("status", "failed")
            if kind == "validation" and e["status"] == "started":
                self.validating.add(task)
                self.status[task] = "validation"
            if kind == "result":
                self.validating.discard(task)
                self.last_result[slot] = text
        elif kind == "tool":
            duration = f" {(e['end']-e['start'])*1000:.0f} ms" if "start" in e and "end" in e else ""
            self.last_tool[slot] = text + duration
            self.stage[slot] = "tool execution" if e.get("status")=="running" else "tool completed"
        elif kind == "request_start":
            self.stage[slot] = "request active; backend stage N/A"
            self.requests[e["request"]] = (slot, ts)
            self.counts[slot]["requests"] += 1
        elif kind == "request_end":
            self.requests.pop(e["request"], None)
            if not any(machine==slot for machine,_ in self.requests.values()):
                self.stage[slot] = "between requests"
        elif kind == "first_output":
            request = self.requests.get(e["request"])
            if request:
                self.counts[slot]["last_ttfo"] = round(ts-request[1], 3)
        elif kind == "output":
            self.stage[slot] = "output delivery"
            self.counts[slot]["frames"] += 1
            second = int(ts)
            self.timeline.setdefault(second, Counter())[slot] += 1
        elif kind == "usage":
            self.counts[slot]["tokens"] += e["tokens"]
        elif kind == "integration":
            self.integration.append(text)
        if kind == "verification" or kind == "phase" and e["phase"] == 5:
            self.verification.append(text + (f' ({e["corrections"]} corrective tasks)' if "corrections" in e else ""))
        if kind == "phase" and e["phase"] == 4:
            self.integration.append(text)
        if slot:
            second = int(ts)
            self.timeline.setdefault(second, Counter())
            concurrent = self.inflight.setdefault(second, Counter())
            for machine, _ in self.requests.values():
                concurrent[machine] = 1
            if len(self.timeline) > 120:
                oldest = min(self.timeline)
                del self.timeline[oldest]
                self.inflight.pop(oldest, None)

    def lines(self, view):
        accepted = sum(x == "accepted" for x in self.status.values())
        if view == "Phases":
            count = len(self.tasks)
            bar = "#" * (20*accepted//count) if count else ""
            return [f"{i}. {p:23} {self.phase.get(i, 'pending')}" for i, p in enumerate(PHASES, 1)] + [
                "", f"[{bar:<20}]  {accepted}/{count} tasks accepted" if count else "Awaiting decomposition"]
        if view in ("DAG", "Queue"):
            lines = []
            for task, deps in self.tasks.items():
                status = self.status[task]
                if status == "pending":
                    status = "ready" if all(self.status.get(d) == "accepted" for d in deps) else "waiting for dependencies"
                lines.append(f"{status:12} {task}  <-  {', '.join(deps) or '(root)'}")
            return lines + (["", "Latest routing decisions", *reversed(self.routes)] if view == "Queue" else [])
        if view == "Workers":
            lines = []
            for slot in SLOTS:
                active = self.workers.get(slot)
                if active:
                    task, model, attempt, ts = active
                    label = f"{model}  task {task}, attempt {attempt}, observed {self.last_ts-ts:.1f} s"
                else:
                    label = "idle" if self.slot_models[slot] else "N/A"
                lines += [f"{slot}: {label}", "  Eligible: " + (", ".join(self.slot_models[slot]) or "N/A"),
                          f"  Process: {'running' if slot in self.processes else 'none observed'} | "
                          f"open requests: {sum(m==slot for m,_ in self.requests.values())} | "
                          f"last observed stage: {self.stage.get(slot,'N/A')}",
                          "  Last tool: " + self.last_tool.get(slot, "N/A"),
                          "  Last result: " + self.last_result.get(slot, "N/A"), ""]
            return lines + ["Independent validation: "+(", ".join(sorted(self.validating)) or "idle")]
        if view == "Hardware":
            lines = []
            for slot in SLOTS:
                info = self.hardware.get(slot, {})
                lines.append(slot + ("  sampled " + clock(info["ts"]) if info else ""))
                keys = (("host_cpu_pct" if slot == "asus" else "engine_cpu_pct"), "ram_avail_gb",
                        "ram_total_gb", "gpu_pct", "vram_used_gb", "vram_total_gb")
                lines.extend("  " + "   ".join(f"{k}: {info[k] if info.get(k) is not None else 'N/A'}"
                            for k in keys[i:i+3]) for i in (0, 3))
            return lines
        if view == "Inference":
            return [f"{s}: open {sum(r[0]==s for r in self.requests.values())}  requests {self.counts[s]['requests']}"
                    f"  output frames {self.counts[s]['frames']}  reported tokens {self.counts[s].get('tokens','N/A')}"
                    f"  last first-output {self.counts[s].get('last_ttfo','N/A')} s" for s in SLOTS] + [
                "", self.engine_progress or "Three-engine progress window: none observed",
                "Native engine counters (current request):",
                *[f"{s}: {self.engines.get(s, {}).get('source', 'N/A')}  "
                  f"{self.engines.get(s, {}).get('count', 'N/A')}" for s in SLOTS]]
        if view == "Timeline":
            return ["Native sample bounds (Unix seconds); increases observed inside each interval:",
                    *[f"{s:5} {a:.3f}--{b:.3f}  {label} +{n}" for s,a,b,label,n in list(self.native_intervals)[-9:]],
                    "Observed nonempty SSE deltas per second; * = observed open request (may be queued).",
                    "Time        i7       i9     ASUS"] + [
                clock(sec) + "".join(f"{counts[s]:7d}{'*' if self.inflight[sec][s] else ' '}" for s in SLOTS)
                for sec, counts in reversed(self.timeline.items())]
        return list(reversed({"Log": self.events, "Integration": self.integration,
                              "Verification": self.verification}[view]))


def monitor(screen, path, replay=False, child=None):
    screen.keypad(True)
    screen.timeout(100)
    curses.curs_set(0)
    journal = Journal(path)
    generation = 0
    state = ViewState()
    view, top, paused = 0, 0, False
    while True:
        if not paused:
            for e in journal.batch(16 if replay else 2000):
                if generation != journal.generation:
                    state = ViewState()
                    generation = journal.generation
                state.apply(e)
        height, width = screen.getmaxyx()
        rows = state.lines(VIEWS[view]) or ["Awaiting events"]
        top = min(top, max(0, len(rows)-max(1, height-4)))
        screen.erase()
        title = f"V4 | {state.policy} | {VIEWS[view]} | {'paused' if paused else 'replay' if replay else 'live'}"
        lines = [title, "  ".join(f'{(i+1)%10}:{v}' for i,v in enumerate(VIEWS)), "",
                 *rows[top:top+max(0,height-4)]]
        for y, line in enumerate(lines[:max(0,height-1)]):
            screen.addnstr(y, 0, "".join(c if c.isprintable() else " " for c in line), max(0,width-1),
                           curses.A_REVERSE if y == 0 else curses.A_NORMAL)
        screen.addnstr(height-1, 0, "Tab/Left/Right view | Up/Down scroll | Space pause | r replay | q detach", max(0,width-1))
        screen.refresh()
        if child and child.poll() is not None:
            return
        k = screen.getch()
        if k == ord("q"):
            return
        if k in (9, curses.KEY_RIGHT, curses.KEY_LEFT) or ord("0") <= k <= ord("9"):
            view = ((k-ord("1")) if ord("0") <= k <= ord("9") else view + (-1 if k == curses.KEY_LEFT else 1)) % 10
            top = 0
        elif k in (curses.KEY_UP, curses.KEY_DOWN):
            top = max(0, top + (1 if k == curses.KEY_DOWN else -1))
        elif k == ord(" "):
            paused = not paused
        elif k == ord("r"):
            journal, state, replay, paused = Journal(path), ViewState(), True, False


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--replay", action="store_true")
    args = parser.parse_args()
    curses.wrapper(monitor, args.out / "events.jsonl", args.replay)
