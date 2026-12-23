"""Child-process bridge to V4 planning, execution, checkpoint and cloud review APIs."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import sys

import backend_telemetry as tel
import orchestrator_v4 as v
import workflow


def run(
    folder,
    policy,
    project,
    brief=None,
    manifest=None,
    validator=None,
    resume=False,
    correction=None,
    architecture=None,
    seed=None,
    gate=None,
):
    v.require(policy in ("sequential", "parallel", "adaptive"), "Unknown policy")
    config = v.ROOT / "opencode.json"
    standalone = resume and (folder / "state.json").is_file()
    local = folder if standalone else folder / policy
    profile = folder / (policy + "-profile.json")
    v.RUNTIME.mkdir(exist_ok=True)
    if resume and not profile.exists():
        v.save(profile, v.read_profile(v.PROFILE))
    if not resume:
        v.require(not architecture or manifest, "A saved architecture requires a manifest")
        if seed:
            v.require(
                not folder.resolve().is_relative_to(seed.resolve()), "Seed must exclude the run directory"
            )
        v.save(profile, v.read_profile(v.PROFILE))
        v.save(
            folder / "origin.json", dict(project=str(project), policy=policy, correction=bool(correction))
        )
        if validator:
            shutil.copyfile(validator, folder / "acceptance.py")
            validator = folder / "acceptance.py"
        if correction:
            previous = correction / policy
            review = v.load(previous / "verification.json")
            v.require(not (correction / "correction-parent").exists(), "Correction budget exhausted")
            v.require(review["verdict"] == "revise" and review["corrective_tasks"], "No scoped revisions")
            (folder / "correction-parent").write_text(str(correction))
            seed = previous / "project"
            original = v.load(previous / "manifest.json")
            brief = correction / "requirements.md"
            validator = previous / "validator.py" if (previous / "validator.py").exists() else None
            tel.connect(folder / "events.jsonl", "planning")
            for f in ("architecture.md", "requirements.md"):
                shutil.copyfile(correction / f, folder / f)
            tel.emit("phase", phase=2, status="started")
            prompt = folder / "planning-input.md"
            prompt.write_text(
                (folder / "requirements.md").read_text()
                + "\nCorrect only these scoped issues in the accepted project. Retain the original tests.\n"
                + json.dumps(review["corrective_tasks"])
                + "\n"
                + json.dumps(original)
            )
            v.cloud_plan(
                argparse.Namespace(
                    brief=prompt,
                    config=config,
                    output=folder / "manifest.json",
                    log=folder / "decomposition.ndjson",
                    timeout=300,
                )
            )
            changed = v.load(folder / "manifest.json")
            allowed = {path for item in review["corrective_tasks"] for path in item["owned_paths"]}
            v.require(
                all(set(t["permitted_paths"]) <= allowed for t in changed["tasks"]),
                "Correction outside reviewed ownership",
            )
            changed["integration_tests"] = original["integration_tests"]
            v.validate_manifest(changed)
            v.save(folder / "manifest.json", changed)
            tel.emit("phase", phase=2, status="complete")
        elif manifest:
            # A frozen decomposition needs only one architecture call.
            plan = v.load(manifest)
            v.validate_manifest(plan)
            v.require_validator(plan, validator)
            tel.connect(folder / "events.jsonl", "planning")
            requirements = brief.read_text() if brief else json.dumps(plan)
            (folder / "requirements.md").write_text(requirements)
            if architecture:
                v.require(brief is not None, "Select the original brief with the saved architecture")
                architecture = architecture.read_text()
            elif brief:
                tel.emit("phase", phase=1, status="started")
                architecture = v.cloud_call(
                    config,
                    "architect",
                    "Plan interfaces and acceptance criteria concisely for this frozen task graph. Do not implement.\n"
                    + requirements
                    + "\n"
                    + json.dumps(plan),
                    folder / "architecture.ndjson",
                    300,
                )
                tel.emit("phase", phase=1, status="complete")
            else:
                architecture = "User-supplied V4 manifest. " + requirements
            (folder / "architecture.md").write_text(architecture)
            tel.emit("phase", phase=2, status="started")
            v.save(folder / "manifest.json", plan)
            for task in plan["tasks"]:
                tel.emit("task", task=task["id"], dependencies=task["dependencies"], status="pending")
            tel.emit("phase", phase=2, status="complete")
        else:
            v.require(brief is not None, "Select a brief or manifest")
            workflow.plan(folder, brief, config, prepared=True)
    if v.STOP.is_set():
        return 130
    tel.connect(folder / "events.jsonl", policy)
    options = argparse.Namespace(
        out=local,
        manifest=folder / "manifest.json",
        policy=policy,
        config=config,
        validator=validator,
        profile=profile,
        seed=seed,
        contracts=None if standalone else folder / "architecture.md",
        resume=resume,
        max_attempts=2,
        timeout=150,
        checkpoint_after=None,
        dispatch_paused=gate.exists if gate else None,
    )
    result = v.execution(options)
    if result or v.STOP.is_set():
        return result or 130
    if v.load(local / "state.json")["phase"] != "complete":
        return 1
    if standalone:
        return 0
    tel.emit("phase", phase=5, status="started")
    v.cloud_review(
        argparse.Namespace(
            out=local, config=config, brief=folder / "requirements.md", prior_run=None, timeout=300
        )
    )
    tel.emit("phase", phase=5, status="complete")
    return 0


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    for name in (
        "folder",
        "project",
        "manifest",
        "brief",
        "validator",
        "correction",
        "architecture",
        "seed",
        "gate",
    ):
        parser.add_argument("--" + name, type=Path, required=name in ("folder", "project"))
    parser.add_argument("--policy", required=True)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: v.STOP.set())
    v.RUNTIME.mkdir(exist_ok=True)
    # Serialize the planning/review portions too. V4 owns the physical slot lock.
    fd = os.open(v.RUNTIME / f"gui05-{os.getuid()}.lock", os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    project_fd = os.open(args.project, os.O_DIRECTORY)
    fcntl.flock(project_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with v.execution_lock():
        pass
    if args.resume:
        standalone = args.folder / "state.json"
        state = v.load(standalone if standalone.exists() else args.folder / args.policy / "state.json")
        v.require(state.get("policy", "adaptive") == args.policy, "Checkpoint policy mismatch")
        v.require(state["phase"] not in ("complete", "failed"), "No resumable checkpoint")
    try:
        rc = run(**vars(args))
    except Exception as error:
        print(type(error).__name__, str(error)[:400], file=sys.stderr)
        rc = 130 if v.STOP.is_set() else 1
    finally:
        if args.gate and args.gate.parent == args.folder and args.gate.name.startswith(".pause-"):
            args.gate.unlink(missing_ok=True)
    tel.emit("workflow_end", status={0: "complete", 130: "cancelled"}.get(rc, "failed"), exit=rc)
    return rc


if __name__ == "__main__":
    sys.exit(main())
