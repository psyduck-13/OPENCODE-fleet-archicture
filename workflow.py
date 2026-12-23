"""Five-phase workflow; one frozen plan and independent policy runs."""
import argparse
import curses
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

import orchestrator_v4 as v
import backend_telemetry as tel

# Import routed cloud functions
from orchestrator_v4 import cloud_call_routed, cloud_plan_routed, cloud_review_routed


def plan(folder, brief, config, prepared=False):
    if not prepared:
        folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    tel.connect(folder / "events.jsonl", "planning")
    shutil.copyfile(brief, folder / "requirements.md")
    tel.emit("phase", phase=1, status="started")
    requirements = (folder / "requirements.md").read_text()
    # Use routed cloud call for architecture (with failover/recovery)
    architecture = cloud_call_routed(config, "architect",
        "Plan the following project. Freeze interfaces, input/output semantics, module ownership, "
        "dependency boundaries and acceptance criteria. Do not implement code. Be concise.\n\n"
        "CRITICAL: Use V4 manifest schema acceptance test format. For each test, argv MUST use "
        "{python} for /usr/bin/python3 and {validator} for the trusted Python oracle script. "
        "Do NOT use 'python -c', 'python -m pytest', or 'python -m unittest' directly. "
        "The validator script will be provided at runtime.\n\n" + requirements,
        folder / "architecture.ndjson", 300)
    v.atomic(folder / "architecture.md", architecture.encode())
    tel.emit("phase", phase=1, status="complete")
    tel.emit("phase", phase=2, status="started")
    combined = folder / "planning-input.md"
    combined.write_text(requirements + "\n\nArchitecture:\n" + architecture)
    # Use routed cloud plan for decomposition
    import argparse
    cloud_plan_routed(argparse.Namespace(brief=combined, config=config, output=folder / "manifest.json",
                                        log=folder / "decomposition.ndjson", timeout=300))
    for task in v.load(folder/"manifest.json")["tasks"]:
        tel.emit("task", task=task["id"], dependencies=task["dependencies"], status="pending")
    tel.emit("phase", phase=2, status="complete")


def run(args):
    folder = args.out.resolve()
    config = args.config.resolve()
    plan(folder, args.brief, config, prepared=True)
    return policies(args, folder, config)


def policies(args, folder, config):
    manifest = folder / "manifest.json"
    profile = v.read_profile(args.profile)
    if args.validator:
        shutil.copyfile(args.validator, folder/"acceptance.py")
        args.validator = folder/"acceptance.py"
    if args.seed:
        contents = v.tree_bytes(args.seed)
        args.seed = folder/"seed"
        args.seed.mkdir()
        for name, content in contents.items():
            dest = args.seed/name
            dest.parent.mkdir(parents=True, exist_ok=True)
            v.atomic(dest, content)
    if args.policy == "compare":
        tasks, _ = v.validate_manifest(v.load(manifest))
        v.require(sum(not task["dependencies"] for task in tasks.values()) >= 9 and
                  sum(bool(task["dependencies"]) for task in tasks.values()) >= 2,
                  "comparison requires nine independent and two dependent tasks")
    results = []
    for policy in (("parallel", "sequential", "adaptive") if args.policy == "compare" else (args.policy,)):
        if v.STOP.is_set():
            return 130
        tel.connect(folder / "events.jsonl", policy)
        local = folder / policy
        isolated_profile = folder / (policy + "-profile.json")
        v.save(isolated_profile, profile)
        options = argparse.Namespace(**vars(args))
        options.out, options.manifest, options.profile = local, manifest, isolated_profile
        options.policy, options.resume, options.checkpoint_after = policy, False, None
        options.contracts = folder / "architecture.md"
        started = time.time()
        status = v.execution(options)
        if v.STOP.is_set():
            return 130
        tel.emit("phase", phase=5, status="started")
        # Use routed cloud review (with failover/recovery)
        import argparse as ap
        cloud_review_routed(ap.Namespace(out=local, config=config, prior_run=None,
                                         brief=folder / "requirements.md", timeout=300))
        tel.emit("phase", phase=5, status="complete")
        results.append(status)
        tel.emit("policy_end", status="complete" if not status else "failed", seconds=time.time()-started)
        from concurrency_report import report
        report(folder)
    return max(results)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="new campaign directory")
    parser.add_argument("--brief", type=Path, required=True)
    parser.add_argument("--validator", type=Path)
    parser.add_argument("--seed", type=Path)
    parser.add_argument("--config", type=Path, default=v.ROOT/"opencode.json")
    parser.add_argument("--profile", type=Path, default=v.PROFILE)
    parser.add_argument("--policy", choices=("sequential", "parallel", "adaptive", "compare"), default="adaptive")
    parser.add_argument("--max-attempts", type=int, choices=range(1, 6), default=3)
    parser.add_argument("--timeout", type=v.positive, default=150, help="per worker attempt, seconds")
    parser.add_argument("--calibration", type=Path, help="earlier events.jsonl for per-slot timeout calibration")
    parser.add_argument("--headless", action="store_true", help="log to stdout without attaching a terminal")
    parser.add_argument("--supervised", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    folder = args.out.resolve()
    if not args.supervised:
        folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    if not args.supervised and not args.headless and sys.stdin.isatty() and sys.stdout.isatty():
        from terminal_dashboard import monitor
        with (folder/"workflow.log").open("xb") as log:
            child = subprocess.Popen([sys.executable, __file__, *sys.argv[1:], "--supervised"], stdin=subprocess.DEVNULL,
                                     stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        curses.wrapper(monitor, folder/"events.jsonl", False, child)
        if child.poll() is None:
            print(f"Detached; workflow PID {child.pid}. Journal: {folder/'events.jsonl'}")
            return 0
        report = folder/"BENCHMARK_REPORT.md"
        print(f"Workflow exit {child.returncode}. Evidence: {report if report.exists() else folder/'workflow.log'}")
        return child.returncode
    v.RUNTIME.mkdir(exist_ok=True)
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: v.STOP.set())
    try:
        rc = run(args)
        tel.emit("workflow_end", status="complete" if rc == 0 else "failed", exit=rc)
        return rc
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
        tel.emit("workflow_end", status="failed", error=type(exc).__name__)
        print(f"Workflow failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
