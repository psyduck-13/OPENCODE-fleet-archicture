"""Read-only samples of native engine progress. Store counters, never prompts or headers."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading
import time
import urllib.request

from backend_telemetry import emit, health


def ollama_runner():
    for proc in Path("/proc").glob("[0-9]*/comm"):
        try:
            if proc.read_text().strip() != "llama-server":
                continue
            ppid = proc.with_name("stat").read_text().rsplit(")", 1)[1].split()[1]
            if Path("/proc", ppid, "comm").read_text().strip() != "ollama":
                continue
            args = proc.with_name("cmdline").read_bytes().decode().split("\0")
            port = int(args[args.index("--port")+1])
            return int(proc.parent.name), f"http://127.0.0.1:{port}/slots"
        except (ValueError, OSError, IndexError):
            continue
    raise ValueError("no accessible native Ollama runner")


class Engine:
    def __init__(self, worker):
        self.worker = worker
        self.runner = None

    def sample(self):
        start = time.time()
        data = {}
        try:
            if self.worker.slot == "asus":
                if self.runner is None:
                    self.runner = ollama_runner()
                pid, url = self.runner
                with urllib.request.urlopen(url, timeout=1) as response:
                    slots = json.load(response)
                active = [s for s in slots if s.get("is_processing")]
                if len(active) == 1:
                    entry = active[0]
                    data = dict(instance=[pid, entry["id_task"]], count=entry["next_token"][0]["n_decoded"],
                                source="ollama.runner.slots.n_decoded")
                    if isinstance(entry.get("n_prompt_tokens_processed"), int):
                        data["prompt_processed"] = entry["n_prompt_tokens_processed"]
                    if isinstance(entry.get("n_past"), int):
                        data["context_tokens"] = entry["n_past"]
            else:
                h = health(self.worker)
                if len(h["live"]) == 1:
                    data = dict(instance=[h["engine_restarts"], h["scheduler"]["admitted"]],
                                count=h["live"][0]["tokens"], forwards=h["live"][0]["forwards"],
                                source="colibri.health.live.tokens")
                    state = h["live"][0].get("state")
                    if isinstance(h["live"][0].get("context_tokens"), int):
                        data["context_tokens"] = h["live"][0]["context_tokens"]
                    if isinstance(state,str) and state in ("prefill","prompt","decoding","generating","reading","loading"):
                        data["native_state"] = state
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            self.runner = None
        return dict(start=start, end=time.time(), **data)


def progress_window(previous, current):
    """All three native counters advanced on unchanged instances inside one second."""
    slots = ("i7", "i9", "asus")
    if not previous or any("count" not in sample.get(s, {}) for sample in (previous, current) for s in slots):
        return None
    start = min(previous[s]["start"] for s in slots)
    end = max(current[s]["end"] for s in slots)
    if not 0 < end-start <= 1:
        return None
    advances = {}
    for slot in slots:
        a, b = previous[slot], current[slot]
        if a["instance"] != b["instance"] or b["start"] < a["end"] or b["count"] <= a["count"]:
            return None
        advances[slot] = b["count"] - a["count"]
    return dict(start=start, end=end, advances=advances)


def collect(workers, path, stop, finished=None):
    engines = {w.slot: Engine(w) for w in workers.values()}
    previous = None
    with ThreadPoolExecutor(max_workers=3) as pool, path.open("a", buffering=1) as log:
        while not stop.is_set() and not (finished and finished()):
            futures = {s: pool.submit(e.sample) for s, e in engines.items()}
            snapshots = {s: f.result() for s, f in futures.items()}
            log.write(json.dumps(snapshots) + "\n")
            for slot, snap in snapshots.items():
                emit("engine_sample", slot=slot, **snap)
            window = progress_window(previous, snapshots)
            if window:
                emit("engine_progress", **window)
            previous = snapshots
            stop.wait(.4)


if __name__ == "__main__":
    from orchestrator_v4 import ROOT, configured_worker, load
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--seconds", required=True, type=float)
    args = parser.parse_args()
    cfg = load(ROOT/"opencode.json")
    workers = {k: configured_worker(cfg, ROOT, k) for k in ("i7", "i9", "gpt-oss")}
    deadline = time.monotonic()+args.seconds
    collect(workers, args.folder/"engine-samples.jsonl", threading.Event(),
            lambda: time.monotonic() >= deadline or (args.folder/"adaptive"/"verification.json").exists())
