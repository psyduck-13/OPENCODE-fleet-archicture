"""Read-only projections of V4 journals, including partial and multi-policy campaigns."""

from collections import Counter, deque
from copy import deepcopy
from pathlib import Path
import time
from terminal_dashboard import Journal, PHASES, ViewState
from orchestrator_v4 import load, validate_manifest, REGISTERED

SLOTS = ("i7", "i9", "asus", "gpu2")
POLICIES = ("parallel", "adaptive", "sequential")
LANES = (
    "Cloud GPT",
    "Lenovo i7",
    "Lenovo i9",
    "Lenovo GPU 2",
    "ASUS GPT-OSS",
    "ASUS Gemma",
    "ASUS Devstral",
    "Integration / checks",
)
COLORS = dict(
    pending="#919baa",
    blocked="#79869a",
    ready="#65d6ef",
    queued="#cdabff",
    active="#64aaff",
    validating="#f0ca6b",
    accepted="#59dca5",
    failed="#ff8484",
    retrying="#ffa564",
    cancelled="#ba97a7",
)


def lane(slot, model):
    if slot == "asus":
        return 4 if "gemma" in model else 5 if "devstral" in model else 3
    return {"i7": 1, "i9": 2}.get(slot, 0)


def paths(tasks, order):
    """Longest dependency chain weighted by declared complexity, never measured speed."""
    score, chain, depth = {}, {}, {}
    for name in order:
        spec = tasks[name]
        deps = spec["dependencies"]
        parent = max(deps, key=score.get, default=None)
        score[name] = score.get(parent, 0) + {"low": 1, "medium": 2, "high": 3}[spec["complexity"]]
        chain[name] = chain.get(parent, []) + [name]
        depth[name] = max((depth[x] + 1 for x in deps), default=0)
    return depth, chain.get(max(score, key=score.get, default=None), [])


class Projection:
    def __init__(self, manifest=None):
        self.spec, self.order = validate_manifest(manifest) if manifest else ({}, {})
        self.depth, self.critical = paths(self.spec, self.order)
        self.v = ViewState()
        self.nodes = {k: dict(status="pending", attempt=0, check="—") for k in self.spec}
        self.segments = []
        self.open = {}
        self.first = None
        self.native = 0
        self.overlap = 0.0
        self.completed = Counter()
        self.failures = Counter()
        self.retries = Counter()
        self.last = {}
        self.assignments = {}
        self.rates = {}
        self.integration = []
        self.validation = {}
        self.verdict = ""
        self.phase = 0
        self.closed = False

    def apply(self, e):
        kind, t = e["type"], e["ts"]
        if self.first is None:
            self.first = t
        v = self.v
        if set(x[0] for x in v.requests.values()) == set(SLOTS):
            self.overlap += max(0, t - v.last_ts)
        slot = e.get("slot")
        name = e.get("task")
        node = self.nodes.get(name)
        model = e.get("model") or (node or {}).get("model", "")
        row = lane(slot, model)

        def bar(label, a, b, track=row, task=name):
            self.segments.append((track, a, max(a, b), task, label))

        def begin(label, ident, track=row):
            self.open[label, ident] = (track, t, name, label)

        def end(label, ident):
            old = self.open.pop((label, ident), None)
            if old:
                bar(label, old[1], t, old[0], old[2])

        if kind == "engine_sample":
            old = v.engines.get(slot, {})
            worker = v.workers.get(slot)
            self.rates.pop(slot, None)
            if worker and e.get("native_state") == "loading":
                if ("loading", slot) not in self.open:
                    self.open["loading", slot] = (lane(slot, worker[1]), e["start"], worker[0], "loading")
            else:
                end("loading", slot)
            if (
                "instance" in e
                and e["instance"] == old.get("instance")
                and 0 < t - old["ts"] <= 2
                and e.get("count", 0) > old.get("count", 0)
            ):
                if worker and old["start"] >= worker[3]:
                    bar("native", old["start"], e["end"], lane(slot, worker[1]), worker[0])
                    self.rates[slot] = (e["count"] - old["count"]) / (t - old["ts"])
        v.apply(e)
        if kind == "phase":
            self.phase = e["phase"]
            label = PHASES[self.phase - 1]
            if e["status"] == "started":
                self.closed = False
                self.verdict = ""
                begin(label, self.phase, 6 if self.phase == 4 else 0)
                if self.phase == 3:
                    self.open.pop((label, 3), None)
                    v.phase.pop(4, None)
                    v.slot_models.clear()
            else:
                end(label, self.phase)
        if kind == "task" and node is not None:
            node["status"] = e["status"]
        if kind == "engine_progress" and set(x[0] for x in v.requests.values()) == set(SLOTS):
            if all(
                any(k == slot and start <= e["start"] for k, start in v.requests.values())
                for slot in SLOTS
            ):
                self.native += 1
        if kind == "verification":
            self.verdict = e["verdict"] + " · " + str(e["corrections"]) + " corrections"
        if kind in ("workflow_end", "policy_end"):
            self.closed = True
            self.verdict = self.verdict or e.get("status", "")
            if v.phase.get(self.phase) == "started":
                v.phase[self.phase] = e.get("status", "failed")
                end(PHASES[self.phase - 1], self.phase)
        if kind == "integration":
            self.integration.append({k: e[k] for k in ("check", "exit", "seconds") if k in e})
            bar("integration", t - e.get("seconds", 0), t, 6)
        if not node:
            return
        if kind == "schedule":
            # Keep the last assignment of the previous worker intact across retries.
            node = self.nodes[name] = dict(status="queued", check="—")
            node.update(status="queued", slot=slot, model=model, attempt=e["attempt"])
        elif kind == "dispatch":
            node.update(status="queued", slot=slot, model=model, attempt=e["attempt"], start=t, check="—")
            node.pop("end", None)
            if e["attempt"] > 1:
                self.retries[slot] += 1
            self.last[slot] = name
            self.assignments[slot] = node
            begin("queue", name)
        elif kind == "process_start":
            end("queue", name)
            node.update(status="active")
            begin("process", name)
        elif kind == "process_end":
            end("process", name)
        elif kind == "request_start":
            node["status"] = "active"
            end("queue", name)
            begin("request", e["request"])
        elif kind == "request_end":
            end("request", e["request"])
        elif kind == "tool":
            bar("tool", e.get("start", t), e.get("end", t))
        elif kind == "model_loading":
            bar("loading", e.get("start", t), e.get("end", t))
        elif kind == "validation":
            node["status"] = "validating"
            if e["status"] == "started":
                begin("validation", name, 6)
            else:
                node["check"] = "fail" if e.get("exit") or node["check"] == "fail" else "pass"
                self.validation[slot] = node["check"]
        elif kind == "retry":
            node.update(status="retrying", attempt=e["attempt"])
            bar("retry", t, t, lane(node.get("slot"), model))
        elif kind in ("result", "failure"):
            for label in ("queue", "process", "validation"):
                end(label, name)
            status = {"accepted": "accepted", "interrupted": "cancelled"}.get(e.get("status"), "failed")
            node.update(status=status, end=t)
            if kind == "result":
                if status == "accepted":
                    self.completed[slot] += 1
                else:
                    self.failures[slot] += 1
            if slot:
                bar(status, t, t)

    def finish(self, now):
        for name, n in self.nodes.items():
            if n["status"] == "pending" and self.phase >= 2:
                deps = self.spec[name]["dependencies"]
                n["status"] = (
                    "blocked" if any(self.nodes[x]["status"] != "accepted" for x in deps) else "ready"
                )
        self.now = now
        self.bars = self.segments + [(r, a, now, n, k) for r, a, n, k in self.open.values()]
        return self


class Records:
    """One cursor per attachment. Archived data never enters live activity counters."""

    def __init__(self, folder, policy, redactor):
        self.folder = Path(folder)
        self.policy = policy
        self.redactor = redactor
        self.local = self.folder / policy if (self.folder / policy).is_dir() else self.folder
        self.cursor = Journal(self.folder / "events.jsonl")
        self.events = []
        self.signature = None
        self.snapshot = None
        self.prefix = None
        self.position = 0
        self.graph_key = None

    def read(self, cut=None, live=False):
        if (self.folder / self.policy).is_dir():
            self.local = self.folder / self.policy
        generation = self.cursor.generation
        batch = list(self.cursor.batch(50000))
        if generation != self.cursor.generation:
            self.events.clear()
        self.events.extend(e for e in batch if e.get("policy") in ("planning", self.policy))
        source = self.folder / "manifest.json"
        state = self.local / "state.json"

        def changed(p):
            return p.stat().st_mtime_ns if p.exists() else 0

        review = self.local / "verification.json"
        sig = (
            self.cursor.generation,
            len(self.events),
            cut,
            changed(source),
            changed(state),
            changed(review),
            live,
        )
        if sig == self.signature and self.snapshot and (not live or self.snapshot.closed):
            return self.snapshot
        limit = len(self.events) if cut is None else min(cut, len(self.events))
        show_graph = cut is None or any(
            e["type"] == "task" or e.get("phase", 0) >= 3 for e in self.events[:limit]
        )
        key = (self.cursor.generation, show_graph, changed(source))
        # Keep the rolling prefix on the reader thread. Ready/blocked states are
        # derived on a separate snapshot so later dependencies can be released.
        if key != self.graph_key or self.position > limit:
            self.prefix = Projection(load(source) if show_graph and source.exists() else None)
            self.position = 0
            self.graph_key = key
        while self.position < limit:
            self.prefix.apply(self.events[self.position])
            self.position += 1
        projection = deepcopy(self.prefix)
        projection.length = len(self.events)
        projection.phases = [
            (i + 1, e["phase"])
            for i, e in enumerate(self.events)
            if e["type"] == "phase" and e["status"] == "started"
        ]
        projection.checkpoint = load(state) if state.exists() else {}
        projection.verification = (
            load(review)
            if review.exists() and (cut is None or projection.v.phase.get(5) == "complete")
            else {}
        )
        projection.overview = ""
        if projection.phase == 1:
            path = self.folder / (
                "architecture.md" if projection.v.phase.get(1) == "complete" else "requirements.md"
            )
            if path.is_file():
                projection.overview = self.redactor.text(path.read_text()[:12000])
        if projection.phase == 4:
            projection.overview = "Integration checks\n" + "\n".join(
                f"{r['check']}   ·   exit {r['exit']}   ·   {r['seconds']:.3f}s"
                for r in projection.integration
            )
        if projection.phase == 2:
            projection.overview = (
                "Validated graph\n\n"
                + "\n\n".join(
                    f"{k}   ·   {s['complexity']}   ·   {s['capability']}\n{s['description']}\nOwns {', '.join(s['permitted_paths'])}"
                    for k, s in projection.spec.items()
                )
                if projection.spec
                else "Decomposing tasks…"
            )
        if projection.phase == 3 and projection.closed and projection.verdict == "failed":
            preflight = self.local / "preflight.jsonl"
            for record in Journal(preflight).batch():
                if record.get("epoch", 0) <= projection.v.last_ts and not record.get("ready"):
                    projection.overview = "No worker passed preflight. Check Service Control and resume the checkpoint once ready."
        if self.local == self.folder and projection.v.phase.get(4) in (
            "complete",
            "blocked",
            "failed",
            "integration_failed",
        ):
            projection.closed = True
        now = time.time() if live and not projection.closed else projection.v.last_ts
        self.snapshot = projection.finish(now)
        self.signature = sig
        return self.snapshot

    def inspect(self, p, name=None, slot=None, cut=None):
        rows = p.checkpoint.get("attempts", [])
        if name:
            rows = [r for r in rows if r["task"] == name]
        elif slot:
            rows = [r for r in rows if r["slot"] == slot]
        else:
            rows = []
        events = deque(maxlen=2000)
        current = {}
        for e in self.events[:cut]:
            k = e.get("slot")
            if e["type"] == "dispatch":
                current[k] = e["task"]
            if (
                name
                and (
                    e.get("task") == name
                    or (e["type"] in ("engine_sample", "hardware") and current.get(k) == name)
                )
            ) or (not name and k == slot):
                events.append(dict(e, endpoint=k or "cloud"))
            if e["type"] == "available":
                current.pop(k, None)
        files = []
        for r in rows:
            if r["queued_epoch"] > p.now:
                continue
            files.append((self.local / r["artifact"] / "opencode.ndjson", r["slot"]))
        if not name and not slot:
            files.extend(
                (f, "cloud")
                for f in (
                    self.folder / "architecture.ndjson",
                    self.folder / "decomposition.ndjson",
                    self.local / "cloud-review.ndjson",
                )
            )
        for f, key in files:
            if not f.resolve().is_relative_to(self.folder.resolve()):
                continue
            for e in Journal(f).batch(10000):
                part = e.get("part") or {}
                ts = e.get("timestamp", 0) / 1000
                if (
                    not ts
                    or ts > p.now
                    or e.get("type")
                    not in ("text", "tool_use", "error", "reasoning_summary", "step_finish")
                ):
                    continue
                if part.get("type") in ("reasoning", "reasoning_content", "thinking"):
                    continue
                events.append(
                    dict(
                        endpoint=key, ts=ts, type="opencode." + e["type"], part=part, error=e.get("error")
                    )
                )
        visible = [r for r in rows if r.get("end_epoch", float("inf")) <= p.now]
        inputs = p.spec.get(name, {}).get("context_paths")
        if inputs is None and name in p.spec:
            inputs = list(p.checkpoint.get("seed", {}))
            for dep in sorted(p.order[name]):
                inputs.extend(p.spec[dep]["expected_files"])
        detail = dict(
            specification=p.spec.get(name),
            input_artifacts=inputs,
            integration=p.integration,
            eligible_registered_models=[a + "/" + b for a, b, _ in REGISTERED.values()],
            preflight_ready=dict(p.v.slot_models),
            timeout_seconds=p.checkpoint.get("timeout_seconds"),
            max_attempts=p.checkpoint.get("max_attempts"),
            attempts=visible,
            verification=p.verification,
        )
        if slot:
            detail["worker_tasks"] = [r["task"] for r in rows if r["queued_epoch"] <= p.now]
        if name and p.nodes.get(name, {}).get("status") == "accepted":
            detail["hashes"] = p.checkpoint.get("accepted", {}).get(name)
        if not name and not slot and p.phase in (1, 2):
            detail = {"planning": p.overview, **detail}
        if not name and not slot and p.verification:
            detail = {"verification": p.verification, **detail}
        for row in visible:
            for test in row.get("tests", []):
                log = self.local / test["log"]
                if log.resolve().is_relative_to(self.local.resolve()) and log.is_file():
                    with log.open("rb") as f:
                        output = f.read(2048).decode(errors="replace")
                    if output:
                        events.append(
                            dict(
                                endpoint=row["slot"],
                                ts=row["end_epoch"],
                                type="validation.output",
                                text=output,
                            )
                        )
        if cut is None:
            detail.update(
                hashes=p.checkpoint.get("accepted", {}).get(name),
                integration=p.checkpoint.get("integration"),
            )
        return self.redactor.clean(detail), self.redactor.clean(sorted(events, key=lambda e: e["ts"]))
