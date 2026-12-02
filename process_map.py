#!/usr/bin/env python3
"""
process_map.py - Build the staff-facing process map (docs/process_map.html).

A simpler companion to docs/rules_map.html. Where the rules map traces every rule, this page
answers three questions per task, in plain English, stage by stage:

    1. How does this task start?
    2. What is on its checklist (always / only when needed)?
    3. What happens next when you finish it?

Inputs (all generated or hand-maintained elsewhere; nothing here is curated by hand):
    rules/graph.json         from rules_graph.py (task/subtask nodes, rule triggers and effects)
    rules/annotations.json   milestone -> stage, equity-track tags
    tasks/**/*.xml           task description, assignee role, duration, subtask descriptions

The payload is embedded in docs/process_map_template.html at the `__DATA__` placeholder.
Never hand-edit docs/process_map.html; edit the template instead.

Usage:
    python process_map.py
    python process_map.py --json

Exit codes: 0 = success, 1 = error.
"""

import argparse
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict

ROOT = os.path.dirname(os.path.abspath(__file__))

STAGES = [
    ("1_origination", "Origination", "The loan application comes in and the file is opened."),
    ("2_processing", "Processing", "The file is built: credit, disclosures, appraisal, title and other orders."),
    ("3_underwriting", "Underwriting", "The loan is reviewed and approved, conditioned, countered or denied."),
    ("4_closing", "Closing", "Closing is scheduled and the closing documents are prepared."),
    ("5_funding", "Funding", "The loan is funded and boarded."),
    ("6_pre-closing-qc", "Pre-Closing QC", "Quality checks run before the loan closes."),
    ("7_post-closing-qc", "Post-Closing QC", "Documents are delivered, recorded, imaged and stored."),
]

DASH = " – "

# The template is written as page content (title, style, markup, script); wrap it so the
# generated file is a complete document that opens straight from disk.
_HEAD = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="generator" content="process_map.py">
<style>[hidden]{display:none!important}</style>
</head>
<body>
"""
_FOOT = """
</body>
</html>
"""


def load_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def tidy_condition(text):
    """Make an Encompass condition script a little easier to read."""
    if not text:
        return ""
    t = text.replace("[", "").replace("]", "")
    t = re.sub(r"\s+", " ", t).strip()
    # collapse "A and A" duplicates produced by rule + process conditions
    parts = t.split(" and ")
    if len(parts) == 2 and parts[0].strip() == parts[1].strip():
        t = parts[0].strip()
    return t


def make_cleaner(annotations):
    equity = {}
    for name, info in (annotations or {}).get("milestones", {}).items():
        if info.get("track") == "equity":
            equity[name] = (name[:-4] if name.endswith(" - E") else name) + " (Equity track)"

    def clean(text):
        if not text:
            return text
        for raw in sorted(equity, key=len, reverse=True):
            text = text.replace(raw, equity[raw])
        return text

    return clean


def read_task_xml(path):
    """Return description, role, duration and subtasks from a task XML file."""
    out = {"desc": "", "role": "", "dur": "", "subs": {}}
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return out
    tt = root if root.tag == "taskTemplate" else root.find("taskTemplate")
    if tt is None:
        return out
    out["desc"] = (tt.get("description") or "").strip()
    d, f = tt.get("duration"), tt.get("durationFormat")
    if d and f and d != "0":
        unit = f.lower() + ("s" if d != "1" else "")
        out["dur"] = f"{d} {unit}"
    assoc = tt.find("associations")
    if assoc is not None:
        for a in assoc:
            if a.get("relationship") == "Assignee" and a.get("entityType", "").endswith(":role"):
                out["role"] = a.get("entityUID") or ""
                break
    subs = tt.find("subTaskTemplates")
    if subs is not None:
        for i, s in enumerate(subs):
            name = (s.get("name") or "").strip()
            stype = s.get("type") or ""
            if not name or name.lower() in ("sub-task name", "subtask name"):
                name = stype.split(DASH, 1)[-1].strip() or name
            desc = (s.get("description") or "").strip()
            # users see "Name – text" in Encompass; the page shows the name separately
            desc = re.sub(r"^" + re.escape(name) + r"\s*[–—-]\s*", "", desc)
            out["subs"][stype or name] = {
                "name": name, "desc": desc, "rank": i,
                "auto": s.get("autoCreate") == "true",
                "info": (s.get("category") or "") == "Informational",
            }
    return out


def split_action(sentence, clean):
    """'When X, Encompass does Y (only if Z).' -> 'Does Y' (condition dropped)."""
    s = clean(sentence or "")
    _, sep, tail = s.partition(", Encompass ")
    action = tail if sep else s
    action = action.split(" (only if ")[0].rstrip(".")
    return action[:1].upper() + action[1:] if action else action


def trigger_text(sentence, clean):
    """'When X is marked Done, the rule "R" runs.' -> 'X is marked Done'."""
    s = clean(sentence or "").split(", the rule ")[0].rstrip(".")
    if s.startswith("When "):
        s = s[5:]
    return s


def build_payload(graph, annotations):
    clean = make_cleaner(annotations)
    nodes = {n["id"]: n for n in graph["nodes"]}

    triggers_by_rule = defaultdict(list)
    triggers_by_source = defaultdict(list)
    effects_by_rule = defaultdict(list)
    effects_by_target = defaultdict(list)
    for e in graph["edges"]:
        if e.get("inactive"):
            continue
        if e["kind"] == "triggers":
            triggers_by_rule[e["target"]].append(e)
            triggers_by_source[e["source"]].append(e)
        elif e["kind"] in ("effects", "cancels"):
            effects_by_rule[e["source"]].append(e)
            effects_by_target[e["target"]].append(e)

    def owner_task(node_id):
        """The repo task a task/subtask node belongs to, or None."""
        n = nodes.get(node_id)
        if not n:
            return None
        if n["kind"] == "taskType":
            return n.get("type") if n.get("inRepo") else None
        if n["kind"] == "subtaskType":
            p = nodes.get("task:" + n.get("taskType", ""))
            return p.get("type") if p and p.get("inRepo") else None
        return None

    def rule_starts(rule_id):
        """Plain-English list of what sets a rule off."""
        out = []
        for t in triggers_by_rule.get(rule_id, []):
            src = nodes.get(t["source"], {})
            out.append({
                "text": trigger_text(t.get("sentence"), clean),
                "from": owner_task(t["source"]),
                "who": "person" if "user" in (t.get("drivenBy") or []) else
                       ("system" if src.get("kind") in ("milestone", "entry", "timer") else "auto"),
                "ev": t.get("event", ""),
            })
        return out

    tasks = []
    repo_tasks = [n for n in graph["nodes"] if n["kind"] == "taskType" and n.get("inRepo")]
    for n in repo_tasks:
        ttype = n["type"]
        x = read_task_xml(os.path.join(ROOT, n["xmlFile"])) if n.get("xmlFile") else {"desc": "", "role": "", "dur": "", "subs": {}}

        # 1. How it starts: rules that create this task
        starts = []
        for e in effects_by_target.get(n["id"], []):
            if e.get("effect") != "task:create":
                continue
            starts.append({
                "when": rule_starts(e["source"]),
                "cond": tidy_condition(e.get("conditionsText") or ""),
            })

        # 2. Checklist: subtasks from XML plus rules that add / tick them
        subs = []
        sub_nodes = [s for s in graph["nodes"] if s["kind"] == "subtaskType" and s.get("taskType") == ttype]
        for s in sub_nodes:
            info = x["subs"].get(s.get("type"), {})
            added, ticked = [], []
            for e in effects_by_target.get(s["id"], []):
                bucket = added if e.get("effect") == "subtask:create" else (
                    ticked if e.get("effect") == "subtask:complete" else None)
                if bucket is None:
                    continue
                for w in rule_starts(e["source"]):
                    bucket.append({"text": w["text"], "from": w["from"],
                                   "cond": tidy_condition(e.get("conditionsText") or "")})
            subs.append({
                "name": info.get("name") or s.get("shortLabel") or s["label"],
                "desc": info.get("desc", ""),
                "rank": info.get("rank", 999),
                "always": bool(info.get("auto", s.get("autoCreate"))),
                "info": bool(info.get("info")),
                "added": added, "ticked": ticked,
                "key": s["id"],
            })
        subs.sort(key=lambda s: (s["rank"], s["name"]))

        # 3. What happens next: rules set off by this task or its subtasks
        nxt = []
        sources = [n["id"]] + [s["id"] for s in sub_nodes]
        own_subs = {s["id"] for s in sub_nodes}
        for src in sources:
            for t in triggers_by_source.get(src, []):
                items = []
                for e in effects_by_rule.get(t["target"], []):
                    eff = e.get("effect", "")
                    # own subtasks being added/ticked is already shown on the checklist
                    if e["target"] in own_subs and eff in ("subtask:create", "subtask:complete"):
                        continue
                    tgt = nodes.get(e["target"], {})
                    goto = None
                    if eff in ("task:create", "task:complete"):
                        goto = tgt.get("type") if tgt.get("inRepo") else None
                    elif eff in ("subtask:create", "subtask:complete"):
                        goto = owner_task(e["target"])
                    items.append({
                        "eff": eff, "text": split_action(e.get("sentence"), clean),
                        "goto": goto if goto != ttype else None,
                        "cond": tidy_condition(e.get("conditionsText") or ""),
                    })
                if not items:
                    continue
                when = trigger_text(t.get("sentence"), clean)
                if t.get("event") == "task_created" and src == n["id"]:
                    when = "As soon as this task is created"
                elif t.get("event") == "task_completed" and src == n["id"]:
                    when = "When this task is completed"
                else:
                    when = "When " + when
                nxt.append({"when": when, "ev": t.get("event", ""), "items": items,
                            "sub": src != n["id"]})
        # merge groups that share the same "when" sentence; dedupe identical items
        merged = {}
        for g in nxt:
            m = merged.setdefault(g["when"], {"when": g["when"], "ev": g["ev"], "sub": g["sub"], "items": []})
            seen = {(i["text"], i["cond"]) for i in m["items"]}
            for i in g["items"]:
                if (i["text"], i["cond"]) not in seen:
                    m["items"].append(i)
                    seen.add((i["text"], i["cond"]))
        order = {"task_created": 0, "subtask_completed": 1, "task_completed": 2}
        nxt = sorted(merged.values(), key=lambda g: (order.get(g["ev"], 3), g["when"]))

        tasks.append({
            "id": ttype, "name": n["label"], "stage": n.get("stage"),
            "desc": x["desc"], "role": x["role"], "dur": x["dur"],
            "starts": starts, "subs": subs, "next": nxt,
        })

    # Started-by links in the other direction ("what comes before")
    by_id = {t["id"]: t for t in tasks}
    for t in tasks:
        t["before"] = sorted({w["from"] for s in t["starts"] for w in s["when"]
                              if w["from"] and w["from"] != t["id"] and w["from"] in by_id})
        t["after"] = sorted({i["goto"] for g in t["next"] for i in g["items"]
                             if i["goto"] and i["eff"] == "task:create" and i["goto"] in by_id})
        if not t["starts"]:
            t["kind"] = "manual"
        elif all(w["from"] for s in t["starts"] for w in s["when"]) and t["before"]:
            t["kind"] = "followon"
        else:
            t["kind"] = "kickoff"

    # depth from kick-off tasks, for a natural reading order inside each stage
    depth = {t["id"]: 0 for t in tasks if t["kind"] != "followon"}
    frontier = list(depth)
    while frontier:
        nxt_f = []
        for tid in frontier:
            for a in by_id[tid]["after"]:
                if a not in depth:
                    depth[a] = depth[tid] + 1
                    nxt_f.append(a)
        frontier = nxt_f
    kind_rank = {"kickoff": 0, "followon": 1, "manual": 2}
    tasks.sort(key=lambda t: (kind_rank[t["kind"]], depth.get(t["id"], 9), t["name"]))

    ms_by_stage = defaultdict(list)
    for name, info in sorted((annotations or {}).get("milestones", {}).items()):
        if info.get("stage"):
            ms_by_stage[info["stage"]].append(clean(name))

    return {
        "gen": graph.get("generatedAt", ""),
        "stages": [{"id": s, "label": l, "blurb": b, "ms": ms_by_stage.get(s, [])} for s, l, b in STAGES],
        "tasks": tasks,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--graph", default=os.path.join(ROOT, "rules", "graph.json"))
    ap.add_argument("--annotations", default=os.path.join(ROOT, "rules", "annotations.json"))
    ap.add_argument("--template", default=os.path.join(ROOT, "docs", "process_map_template.html"))
    ap.add_argument("--out", default=os.path.join(ROOT, "docs", "process_map.html"))
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    try:
        graph = load_json(args.graph)
        ann = load_json(args.annotations) if os.path.isfile(args.annotations) else {}
        payload = build_payload(graph, ann)
        with open(args.template, encoding="utf-8") as fh:
            tpl = fh.read()
        if "__DATA__" not in tpl:
            raise ValueError("template has no __DATA__ placeholder")
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        html = _HEAD + tpl.replace("__DATA__", data, 1) + _FOOT
        os.makedirs(os.path.dirname(args.out), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(html)
        res = {"ok": True, "out": os.path.relpath(args.out, ROOT), "bytes": len(html.encode()),
               "tasks": len(payload["tasks"])}
    except Exception as exc:  # noqa: BLE001
        res = {"ok": False, "error": str(exc)}
    print(json.dumps(res) if args.json else (f"Wrote {res['out']} ({res['tasks']} tasks)" if res["ok"] else res["error"]))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
