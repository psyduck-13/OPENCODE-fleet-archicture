"""Recompute physical-slot overlap from the journal, independently of scheduler estimates."""
from collections import Counter, defaultdict
import json
from pathlib import Path

from orchestrator_v4 import atomic, load, save
from engine_monitor import progress_window

SLOTS = ("i7", "i9", "asus")


def durations(intervals):
    """Seconds with any, two or three *distinct slots* active (union within each slot)."""
    points = []
    for slot, start, end in intervals:
        if end > start:
            points.extend(((start, slot, 1), (end, slot, -1)))
    active, seconds = Counter(), Counter()
    last = 0
    for moment, slot, delta in sorted(points):
        count = sum(n > 0 for n in active.values())
        if count:
            seconds[count] += moment-last
        active[slot] += delta
        last = moment
    return seconds


def measure(events, state):
    requests, frames, bins = {}, defaultdict(list), defaultdict(Counter)
    for e in events:
        kind = e["type"]
        if kind == "request_start":
            requests[e["request"]] = dict(slot=e["slot"], task=e["task"], attempt=e["attempt"], start=e["ts"])
        elif kind == "request_end" and e["request"] in requests:
            requests[e["request"]].update(end=e["ts"], http=e["http"], complete=e["complete"])
        elif kind == "output":
            frames[e["request"]].append(e["ts"])
            bins[int(e["ts"])][e["slot"]] += 1
    req_intervals, output_intervals, cli = [], [], []
    for ident, req in requests.items():
        if "end" in req:
            req_intervals.append((req["slot"], req["start"], req["end"]))
        times = frames[ident]
        req.update(frames=len(times), first=times[0] if times else None, last=times[-1] if times else None)
        output_intervals.extend((req["slot"], a, b) for a, b in zip(times, times[1:]) if 0 < b-a <= 1)
    for row in state["attempts"]:
        if "cli_end_epoch" in row:
            cli.append((row["slot"], row["cli_start_epoch"], row["cli_end_epoch"]))
    wall = sum(s["end_epoch"]-s["start_epoch"] for s in state["sessions"] if s["end_epoch"])
    by_slot = {}
    for slot in SLOTS:
        busy = sum(durations(i for i in cli if i[0] == slot).values())
        occupied = sum(durations(i for i in req_intervals if i[0] == slot).values())
        by_slot[slot] = dict(cli_s=busy, idle_s=max(0, wall-busy), request_s=occupied,
                             utilization_pct=100*busy/wall if wall else None)
    triple_bins = {s: c for s, c in bins.items() if len(c) == 3}
    return dict(scheduler_s=wall, slots=by_slot, requests=list(requests.values()),
                request_overlap=durations(req_intervals), output_overlap=durations(output_intervals),
                cli_overlap=durations(cli), triple_bins=triple_bins)


def engine_evidence(path, requests):
    """Bounded common observation windows, not continuous GPU-busy durations."""
    evidence = {"windows": [], "three_request_sample_pairs": 0}
    if not path.is_file():
        return evidence
    previous = None
    by_slot = {s: [r for r in requests if r["slot"] == s and r.get("http") == 200 and "end" in r] for s in SLOTS}
    with path.open() as f:
        for line in f:
            if not line.endswith("\n"):
                continue
            current = json.loads(line)
            # Early capture saved both counters with forwards in `count`. On these
            # Colibri builds forwards stays zero even while the live token count grows.
            for slot in ("i7", "i9"):
                sample = current.get(slot, {})
                if sample.get("source") == "colibri.health.live.forwards" and "tokens" in sample:
                    sample["count"] = sample["tokens"]
            prior, previous = previous, current
            if not prior or not all(s in prior and s in current for s in SLOTS):
                continue
            start = min(prior[s]["start"] for s in SLOTS)
            end = max(current[s]["end"] for s in SLOTS)
            if 0 < end-start <= 1 and all(any(r["start"] <= start and end <= r["end"] for r in by_slot[s])
                                           for s in SLOTS):
                evidence["three_request_sample_pairs"] += 1
                window = progress_window(prior, current)
                if window:
                    evidence["windows"].append(window)
    return evidence


def engine_windows(path, requests):
    return engine_evidence(path, requests)["windows"]


def report(folder):
    journal = defaultdict(list)
    with (folder / "events.jsonl").open() as f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            journal[e["policy"]].append(e)
    project = load(folder / "manifest.json")["project"]
    lines = [f"# {project}: policy benchmark", "",
             "One cloud plan; fresh workspaces and the same task manifest, initial capability profile, "
             "offline validator, timeout and retry budget for each policy. Runs are successive, not randomized.",
             "", "|Policy|Accepted|Rate|Scheduler s|Tasks/min|Implementation through review s|Retries|Integration|Review|",
             "|---|---:|---:|---:|---:|---:|---:|---|---|"]
    slots = ["|Policy|Slot|CLI busy %|CLI idle s|Upstream request s|", "|---|---|---:|---:|---:|"]
    overlaps = ["|Policy|3 CLIs s|3 requests s|3 output streams s*|Seconds with frames from all 3|",
                "|---|---:|---:|---:|---:|"]
    engine = ["|Policy|Three engines advanced in same ≤1 s window|Example Unix time bounds|", "|---|---:|---|"]
    timeline = ["# Execution timeline", "",
                "Times in Unix seconds on the capture host. One row per backend request. "
                "First/last refer to nonempty streamed deltas; blanks mean none observed."]
    for policy in ("sequential", "parallel", "adaptive"):
        local = folder / policy
        if not (local / "results.json").exists():
            continue
        state, result = load(local / "state.json"), load(local / "results.json")
        events = journal[policy]
        m = measure(events, state)
        samples = local / "engine-samples.jsonl"
        if not samples.exists():
            samples = folder / "engine-samples.jsonl"
        native = engine_evidence(samples, m["requests"])
        windows = native["windows"]
        m["three_request_sample_pairs"] = native["three_request_sample_pairs"]
        m["three_engine_windows"] = windows
        example = f"{windows[0]['start']:.3f}–{windows[0]['end']:.3f}" if windows else "—"
        observed = samples.exists() and (native["three_request_sample_pairs"] or m["request_overlap"][3] == 0)
        engine.append(f"|{policy}|{len(windows) if observed else 'N/A (no matched samples)'}|{example}|")
        n, total, wall = result["accepted"], result["planned"], m["scheduler_s"]
        retries = sum(r["attempt"] > 1 for r in state["attempts"])
        m["manifest_hash"], m["validator_hash"] = state["manifest_hash"], state["validator_hash"]
        save(local / "concurrency.json", m)
        elapsed = events[-1]["ts"] - events[0]["ts"]
        verdict = load(local/"verification.json")["verdict"] if (local/"verification.json").is_file() else "N/A"
        lines.append(f"|{policy}|{n}/{total}|{100*n/total:.1f}%|{wall:.2f}|{60*n/wall:.2f}|{elapsed:.2f}|"
                     f"{retries}|{result['phase']}|{verdict}|")
        for slot, data in m["slots"].items():
            slots.append(f"|{policy}|{slot}|{data['utilization_pct']:.1f}|{data['idle_s']:.2f}|{data['request_s']:.2f}|")
        overlaps.append(f"|{policy}|{m['cli_overlap'][3]:.2f}|{m['request_overlap'][3]:.2f}|"
                        f"{m['output_overlap'][3]:.3f}|{len(m['triple_bins'])}|")
        timeline.extend(["", f"## {policy}", "", "|Task/attempt|Slot|Request start|First delta|Last delta|End|Frames|HTTP|",
                         "|---|---|---:|---:|---:|---:|---:|---:|"])
        for r in m["requests"]:
            fields = ["" if r.get(k) is None else f"{r[k]:.3f}" for k in ("start", "first", "last", "end")]
            timeline.append(f"|{r['task']}/{r['attempt']}|{r['slot']}|" + "|".join(fields) + f"|{r['frames']}|{r.get('http')}|")
        timeline.extend(["", "Seconds containing delivered output from all three endpoints:",
                         "", "|Unix second|i7 frames|i9 frames|ASUS frames|", "|---:|---:|---:|---:|"])
        for sec, counts in sorted(m["triple_bins"].items()):
            timeline.append(f"|{sec}|{counts['i7']}|{counts['i9']}|{counts['asus']}|")
        timeline += ["", "Server counter increments within common observation windows (all three positive):", "",
                     "|Start|End|i7 live tokens|i9 live tokens|ASUS decoded tokens|", "|---:|---:|---:|---:|---:|"]
        for window in windows:
            counts = window["advances"]
            timeline.append(f"|{window['start']:.3f}|{window['end']:.3f}|{counts['i7']}|{counts['i9']}|{counts['asus']}|")
    lines += ["", *slots, "", *overlaps, "", *engine, "",
              "CLI utilization uses the local scheduling window; idle includes validation, waiting for "
              "dependencies and unused slots in sequential mode. Request time includes queueing and prefill.",
              "", "\\* Output activity joins adjacent nonempty SSE delta arrivals only within the same request "
              "and only across gaps ≤1 s. The table intersects those intervals across distinct machines. "
              "Same-second counts measure actual deliveries without interpolation. Buffered deltas are not "
              "individual tokens. Neither measure verifies simultaneous hardware instructions.",
              "", "Engine windows require increments of both Colibri engines' live token counters and the native "
              "Ollama runner's decoded-token counter across two successive concurrent samples, stable admitted "
              "request/task identities, ≤1 s outer time bounds and successful benchmark requests spanning "
              "the window on all three endpoints. This verifies engine progress at sample resolution. "
              "It does not establish a continuous or cycle-exact three-machine compute duration (**N/A**).",
              "", "[Request and output timeline](TIMELINE.md) · [Persistent journal](events.jsonl)"]
    plan = journal.get("planning", [])
    if plan:
        lines.append(f"\nShared planning and decomposition: {plan[-1]['ts']-plan[0]['ts']:.2f} s (once).")
        ends = [e["ts"] for events in journal.values() for e in events if e["type"] == "policy_end"]
        if ends:
            lines.append(f"Elapsed from architecture start to last recorded policy end: "
                         f"{max(ends)-plan[0]['ts']:.2f} s, including gaps between phases.")
    atomic(folder / "BENCHMARK_REPORT.md", ("\n".join(lines)+"\n").encode())
    atomic(folder / "TIMELINE.md", ("\n".join(timeline)+"\n").encode())


if __name__ == "__main__":
    import sys
    report(Path(sys.argv[1]))
