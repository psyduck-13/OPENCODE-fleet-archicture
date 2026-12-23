"""Correlate request, native sample, worker and validator clocks without imputing unobserved stages."""
from collections import defaultdict
import json
from statistics import median

from orchestrator_v4 import stream_events


def calibrated_rates(path):
    starts = {}
    tokens = {}
    rates = defaultdict(list)
    for e in stream_events(path):
        key = e.get("request")
        if e["type"] == "request_start":
            starts[key] = e["ts"]
        elif e["type"] == "usage":
            tokens[key] = e["tokens"]
        elif e["type"] == "request_end" and e["http"] == 200 and tokens.get(key, 0) >= 128 and key in starts:
            elapsed = e["ts"]-starts[key]
            if elapsed > 0:
                rates[e["slot"]].append(tokens[key]/elapsed)
    return {s:median(values) for s,values in rates.items()}


def correlate(journal, state=None, policy=None):
    requests = {}
    attempts = defaultdict(lambda: {"requests": [], "tools": [], "tests": []})
    samples = {}
    native = []
    for e in stream_events(journal):
        if policy and e["policy"] != policy:
            continue
        kind, ts = e["type"], e["ts"]
        if kind == "engine_sample":
            slot = e["slot"]
            old = samples.get(slot, {})
            samples[slot] = e
            if "instance" in e and old.get("instance") == e["instance"] and ts-old["ts"] <= 2:
                for field,label in (("count","generation"),("prompt_processed","prompt")):
                    if e.get(field,0) > old.get(field,0):
                        native.append((slot,old["start"],e["end"],label,e[field]-old.get(field,0)))
        if "task" not in e or "attempt" not in e or "slot" not in e:
            continue
        key = (e["task"], e["attempt"], e["slot"])
        a = attempts[key]
        rid = e.get("request")
        if rid:
            r = requests.setdefault(rid, dict(request=rid, task=key[0], attempt=key[1], slot=key[2],
                                             frames=0, delivery_active_s=0.0))
            if kind == "relay_received":
                r.update(received=ts, message_bytes=e.get("message_bytes"), body_bytes=e.get("bytes"))
            elif kind == "request_start":
                r.update(start=ts, tools_offered=e.get("tools_offered"))
                a["requests"].append(r)
            elif kind == "output":
                if "last" in r and ts-r["last"] <= 1:
                    r["delivery_active_s"] += ts-r["last"]
                r.setdefault("first",ts)
                r.update(last=ts,frames=r["frames"]+1)
                if "reasoning_bytes" in e:
                    r["reasoning_bytes"] = r.get("reasoning_bytes",0)+e["reasoning_bytes"]
            elif kind == "backend_timing":
                r.update({k:e[k] for k in ("prompt_s","generation_s") if k in e})
            elif kind == "usage":
                r.update(tokens=e["tokens"],prompt_tokens=e.get("prompt_tokens"))
            elif kind == "request_end":
                r.update(end=ts,http=e["http"])
        elif kind == "dispatch":
            a["dispatch"] = ts
        elif kind == "process_start":
            a["process"] = ts
        elif kind == "tool" and "end" in e and "start" in e:
            a["tools"].append((e["start"],e["end"]))
        elif kind == "validation" and e["status"] == "result":
            a["tests"].append(e.get("seconds"))
    if state:
        for row in state["attempts"]:
            a = attempts[row["task"],row["attempt"],row["slot"]]
            a.setdefault("process", row.get("cli_start_epoch"))
            a["tests"] = [t["seconds"] for t in row.get("tests",[])]
    for a in attempts.values():
        last_end = None
        for i,r in enumerate(a["requests"]):
            begin = r.get("received",r["start"])
            r["dispatch_epoch"] = a.get("dispatch")
            r["dispatch_to_process_s"] = (a["process"]-a["dispatch"] if a.get("process") and "dispatch" in a else None)
            r["init_to_first_request_s"] = begin-a["process"] if not i and a.get("process") else None
            r["ttfo_s"] = r["first"]-r["start"] if "first" in r else None
            r["http_s"] = r["end"]-r["start"] if "end" in r else None
            r["inter_request_gap_s"] = max(0,begin-last_end) if last_end is not None else None
            # Tools run between model turns. Count the union within that gap.
            intervals = sorted((max(left,last_end),min(right,begin)) for left,right in a["tools"]
                               if last_end is not None and right>last_end and left<begin)
            end = last_end
            tool_s = 0
            for left,right in intervals:
                tool_s += max(0,right-max(left,end))
                end = max(end,right)
            r["tool_in_gap_s"] = tool_s if last_end is not None else None
            r["inter_request_idle_s"] = max(0,r["inter_request_gap_s"]-tool_s) if last_end is not None else None
            last_end = max(last_end or 0,r.get("end",r["start"]))
            r["attempt_validation_s"] = sum(x for x in a["tests"] if x is not None) if a["tests"] else None
    return list(requests.values()), native
