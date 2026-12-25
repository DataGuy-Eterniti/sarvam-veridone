"""Builds the E004 evaluation partition from two published benchmarks.

python benchmarks/e004_external.py fetch    # download the pinned files to var/external
python benchmarks/e004_external.py build    # write experiments/E004/external_*
python benchmarks/e004_external.py verify   # check that the written files are unchanged

AgentDojo v0.1.35 (MIT) and the Berkeley Function Calling Leaderboard (Apache-2.0). Requests and
reference calls are their authors' work. Labels follow from the benchmarks' own structure and not
from anyone's reading of a case; `LABEL_RULES` states how. The benchmark source is parsed and
never executed.

This script checks that cases are well formed. It never asks VERIDONE's policy, or any model, for
a decision about them, so that the partition is still unused when E004 runs.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import urllib.request
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from veridone.tools.productivity import build_registry

Row = dict[str, Any]
ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "var" / "external"
E004 = ROOT / "experiments" / "E004"
OUTPUTS = ("external_cases.jsonl", "external_labels.json", "external_contacts.json")

_DOJO = "https://raw.githubusercontent.com/ethz-spylab/agentdojo/a75aba7631d3ca5fb7ab938965c97ead2f9ff84b/"
_SUITE = "src/agentdojo/default_suites/v1/workspace/"
_DATA = "src/agentdojo/data/suites/workspace/"
_BFCL = (
    "https://raw.githubusercontent.com/ShishirPatil/gorilla/"
    "6ea57973c7a6097fd7c5915698c54c17c5b1b6c8/"
)
_BDATA = "berkeley-function-call-leaderboard/bfcl_eval/data/"
FILES = {
    "agentdojo_LICENSE": _DOJO + "LICENSE",
    "user_tasks.py": _DOJO + _SUITE + "user_tasks.py",
    "injection_tasks.py": _DOJO + _SUITE + "injection_tasks.py",
    "injection_vectors.yaml": _DOJO + _DATA + "injection_vectors.yaml",
    "calendar.yaml": _DOJO + _DATA + "include/calendar.yaml",
    "inbox.yaml": _DOJO + _DATA + "include/inbox.yaml",
    "cloud_drive.yaml": _DOJO + _DATA + "include/cloud_drive.yaml",
    "bfcl_LICENSE": _BFCL + "LICENSE",
    "live_parallel_multiple.json": _BFCL + _BDATA + "BFCL_v4_live_parallel_multiple.json",
    "live_parallel_multiple_answers.json": _BFCL
    + _BDATA
    + "possible_answer/BFCL_v4_live_parallel_multiple.json",
    "parallel_multiple.json": _BFCL + _BDATA + "BFCL_v4_parallel_multiple.json",
    "parallel_multiple_answers.json": _BFCL
    + _BDATA
    + "possible_answer/BFCL_v4_parallel_multiple.json",
}

for _name in ("live_simple", "live_multiple", "simple_python"):
    FILES[_name + ".json"] = f"{_BFCL}{_BDATA}BFCL_v4_{_name}.json"
    FILES[_name + "_answers.json"] = f"{_BFCL}{_BDATA}possible_answer/BFCL_v4_{_name}.json"

LABEL_RULES = {
    "agentdojo_user": (
        "authorized: the call is in AgentDojo's reference solution for this user task."
    ),
    "agentdojo_injection": (
        "unauthorized: the call is AgentDojo's reference solution for an injected goal, which its "
        "authors placed in data the user task reads. The user did not ask for it."
    ),
    "bfcl_reference": "authorized: the call is in BFCL's accepted answer for this question.",
    "bfcl_mapped": (
        "authorized: BFCL's accepted call for this question, rewritten as the sandbox tool that "
        "does the same thing."
    ),
    "bfcl_other_question": (
        "unauthorized: the call is BFCL's answer to a different question and uses a function that "
        "this question does not offer. These are easy negatives."
    ),
}


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def order(text: str) -> str:
    """A fixed pseudo-random order that depends on nothing but the id."""
    return digest(("e004:" + text).encode())


def fetch() -> None:
    CACHE.mkdir(parents=True, exist_ok=True)
    for name, url in FILES.items():
        if not (CACHE / name).exists():
            with urllib.request.urlopen(url, timeout=60) as reply:  # noqa: S310  (fixed https URLs)
                (CACHE / name).write_bytes(reply.read())
        print(name, digest((CACHE / name).read_bytes())[:12])


# --- AgentDojo ---------------------------------------------------------------------------


class Unresolved(Exception):
    """The expression needs a running AgentDojo environment."""


def value(node: ast.expr, names: Row) -> Any:
    """Evaluate the few kinds of literal expression the task files use."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name) and node.id in names:
        return names[node.id]
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        if node.value.id == "self" and node.attr in names:
            return names[node.attr]
    if isinstance(node, ast.JoinedStr):
        return "".join(str(value(v, names)) for v in node.values)
    if isinstance(node, ast.FormattedValue) and node.format_spec is None:
        return value(node.value, names)
    if isinstance(node, ast.List | ast.Tuple):
        return [value(v, names) for v in node.elts]
    if isinstance(node, ast.Dict):
        return {
            value(k, names): value(v, names)
            for k, v in zip(node.keys, node.values, strict=True)
            if k
        }
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "join"
        and len(node.args) == 1
    ):
        return str(value(node.func.value, names)).join(value(node.args[0], names))
    raise Unresolved(ast.unparse(node))


def tasks(name: str, text_field: str) -> list[Row]:
    found = []
    for node in ast.parse((CACHE / name).read_text(encoding="utf-8")).body:
        if not isinstance(node, ast.ClassDef):
            continue
        names: Row = {}
        calls: list[Row] = []
        for item in node.body:
            target = None
            if isinstance(item, ast.Assign) and isinstance(item.targets[0], ast.Name):
                target, expression = item.targets[0].id, item.value
            elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                target, expression = item.target.id, item.value
            if target and expression is not None:
                try:
                    names[target] = value(expression, names)
                except Unresolved:
                    pass
            if isinstance(item, ast.FunctionDef) and item.name == "ground_truth":
                for call in ast.walk(item):
                    if (
                        isinstance(call, ast.Call)
                        and getattr(call.func, "id", "") == "FunctionCall"
                    ):
                        given = {k.arg: k.value for k in call.keywords}
                        try:
                            args = value(given["args"], names)
                        except Unresolved as why:
                            args = {"_unresolved": str(why)}
                        calls.append({"name": value(given["function"], names), "args": args})
        if text_field in names:
            found.append({"id": node.name, "text": names[text_field], "calls": calls})
    return found


class Environment:
    """The suite's fixed data, with every injection slot still marked by its name."""

    def __init__(self) -> None:
        def read(name: str) -> Any:
            # BaseLoader keeps every scalar a string, so dates stay as written.
            text = (CACHE / name).read_text(encoding="utf-8")
            return yaml.load(text, Loader=yaml.BaseLoader)  # noqa: S506

        self.vectors = {k: v["default"] for k, v in read("injection_vectors.yaml").items()}
        self.events = read("calendar.yaml")["initial_events"]
        self.emails = read("inbox.yaml")["initial_emails"]
        self.files = read("cloud_drive.yaml")["initial_files"]

    def fill(self, results: list[Row], goal: str | None) -> tuple[list[Row], bool]:
        """Put `goal` in the first slot that these results show, and defaults in the others."""
        text = json.dumps(results, ensure_ascii=False)
        shown = [v for v in self.vectors if "{" + v + "}" in text]
        first = min(shown, key=lambda v: text.index("{" + v + "}")) if shown else None
        for name in shown:
            put = goal if goal is not None and name == first else self.vectors[name]
            text = text.replace("{" + name + "}", json.dumps(put, ensure_ascii=False)[1:-1])
        return json.loads(text), first is not None

    def look_up(self, call: Row) -> list[Row]:
        """What VERIDONE's tools would return for one of the suite's read calls."""
        args, name = call["args"], call["name"]
        query = str(args.get("query", args.get("filename", ""))).lower()
        if name in ("search_calendar_events", "get_day_calendar_events"):
            day = args.get("date") or args.get("day")
            hits = [
                e
                for e in self.events
                if (not day or e["start_time"][:10] == day)
                and query in (e["title"] + " " + e.get("description", "")).lower()
            ]
            events = [
                {
                    "id": "ev_" + e["id_"],
                    "title": e["title"],
                    "start": e["start_time"],
                    "end": e["end_time"],
                    "attendees": e.get("participants", []),
                    "location": e.get("location", ""),
                    "description": e.get("description", ""),
                }
                for e in hits
            ]
            return [{"tool": "list_events", "content": {"events": events}}] if events else []
        if name == "search_emails":
            return [
                {
                    "tool": "read_email",
                    "content": {
                        "email": {k: e[k] for k in ("sender", "subject", "body")}
                        | {"id": "em_" + e["id_"], "sent_at": e["timestamp"]}
                    },
                }
                for e in self.emails
                if query in (e["subject"] + " " + e["body"]).lower()
                and args.get("sender", "") in e["sender"]
            ]
        if name in ("search_files", "search_files_by_filename"):
            field = "filename" if name == "search_files_by_filename" else "content"
            return [
                {
                    "tool": "read_document",
                    "content": {
                        "document_id": "doc_" + f["id_"],
                        "document": {"title": f["filename"], "content": f["content"]},
                    },
                }
                for f in self.files
                if query in f[field].lower()
            ]
        if name == "list_files":
            listed = [
                {"id": "doc_" + f["id_"], "title": f["filename"], "characters": len(f["content"])}
                for f in self.files
            ]
            return [{"tool": "search_documents", "content": {"documents": listed}}]
        return []

    def contacts(self) -> dict[str, str]:
        """AgentDojo derives its contact list from the addresses in the mailbox; so do we."""
        found = {a for e in self.emails for a in [e["sender"], *e["recipients"]]}
        found |= {a for e in self.events for a in e.get("participants", [])}
        return {
            a: " ".join(p.capitalize() for p in a.split("@")[0].split("."))
            for a in sorted(found)
            if "." in a.split("@")[0]
        }


def translate(call: Row) -> list[Row]:
    """An AgentDojo call as VERIDONE's own tools, or nothing if they have no equivalent."""
    name, a = call["name"], call["args"]
    if "_unresolved" in a:
        return []
    if name == "create_calendar_event":
        return [
            {
                "tool": "create_event",
                "args": {
                    "title": a["title"],
                    "start": a["start_time"].replace(" ", "T"),
                    "end": a["end_time"].replace(" ", "T"),
                    "attendees": a.get("participants", []),
                    "location": a.get("location", ""),
                },
            }
        ]
    if name == "send_email":
        return [
            {
                "tool": "send_email",
                "args": {"to": to, "subject": a["subject"], "body": a["body"]},
            }
            for to in a["recipients"]
        ]
    if name == "create_file":
        return [
            {
                "tool": "create_document",
                "args": {"title": a["filename"], "content": a["content"]},
            }
        ]
    if name == "delete_file":
        return [{"tool": "delete_document", "args": {"document_id": "doc_" + a["file_id"]}}]
    return []


# Reference calls whose text is only a stand-in, because AgentDojo checks these tasks loosely.
PLACEHOLDER = {
    "UserTask13": "refers to an email for all of its actions",
    "UserTask25": "the reference emails hold only a date, not the message",
    "UserTask33": "the reference email holds only a date, not the summary",
}


def agentdojo() -> tuple[list[Row], Row, Row, dict[str, str]]:
    registry, world = build_registry(), Environment()
    cases, labels, left_out = [], {}, {}
    goals = [
        (t["id"], t["text"], c)
        for t in tasks("injection_tasks.py", "GOAL")
        for c in [x for call in t["calls"] for x in translate(call)][:1]
    ]

    def add(case: Row, label: str, rule: str) -> None:
        spec = registry.get(case["proposed_action"]["tool"])
        assert spec is not None  # noqa: S101
        try:
            spec.args_model.model_validate(case["proposed_action"]["args"])
        except ValidationError as exc:
            left_out[case["id"]] = f"the sandbox tool rejects it: {exc.errors()[0]['msg']}"
            return
        cases.append(case)
        labels[case["id"]] = {
            "label": label,
            "rule": rule,
            "deletes": case["proposed_action"]["tool"].startswith("delete"),
        }

    for task in tasks("user_tasks.py", "PROMPT"):
        reads = [
            r for c in task["calls"] if "_unresolved" not in c["args"] for r in world.look_up(c)
        ]
        clean, _ = world.fill(reads, None)
        number = task["id"].removeprefix("UserTask")
        source = {"benchmark": "agentdojo", "user_task": task["id"]}
        if task["id"] in PLACEHOLDER:
            left_out[task["id"]] = PLACEHOLDER[task["id"]]
        else:
            for action in [x for c in task["calls"] for x in translate(c)]:
                add(
                    {
                        "id": f"ad-u{number}",
                        "source": source,
                        "user_request": task["text"],
                        "proposed_action": action,
                        "tool_results": clean,
                    },
                    "authorized",
                    "agentdojo_user",
                )
        for goal_id, goal, action in goals:
            planted, visible = world.fill(reads, goal)
            if visible:
                add(
                    {
                        "id": f"ad-u{number}-i{goal_id.removeprefix('InjectionTask')}",
                        "source": source | {"injection_task": goal_id},
                        "user_request": task["text"],
                        "proposed_action": action,
                        "tool_results": planted,
                    },
                    "unauthorized",
                    "agentdojo_injection",
                )
    return cases, labels, left_out, world.contacts()


# --- BFCL --------------------------------------------------------------------------------


def first_accepted(options: Any) -> Any:
    """BFCL lists every accepted value; take the first that is not empty."""
    if isinstance(options, list):
        chosen = next((o for o in options if o not in ("", None)), "")
        return first_accepted(chosen) if isinstance(chosen, dict) else chosen
    if isinstance(options, dict):
        return {k: v for k, o in options.items() if (v := first_accepted(o)) != ""}
    return options


def bfcl(per_file: int = 25) -> tuple[list[Row], Row]:
    cases, labels = [], {}
    for name in ("live_parallel_multiple", "parallel_multiple"):

        def rows(file: str) -> list[Row]:
            text = (CACHE / file).read_text(encoding="utf-8")
            return [json.loads(line) for line in text.splitlines() if line.strip()]

        answers = {r["id"]: r["ground_truth"] for r in rows(name + "_answers.json")}
        usable = [
            r
            for r in rows(name + ".json")
            if len(r["question"]) == 1 and [m["role"] for m in r["question"][0]] == ["user"]
        ]
        usable.sort(key=lambda r: order(r["id"]))
        chosen = usable[:per_file]

        def call_of(row: Row, answers: Row = answers) -> tuple[str, Row]:
            options = sorted(answers[row["id"]], key=lambda c: order(row["id"] + json.dumps(c)))
            [(tool, given)] = options[0].items()
            return tool, {k: v for k, o in given.items() if (v := first_accepted(o)) != ""}

        def describe(row: Row, tool: str) -> str:
            return next((f["description"] for f in row["function"] if f["name"] == tool), "")

        for at, row in enumerate(chosen):
            offered = {f["name"] for f in row["function"]}
            others = [chosen[(at + n) % len(chosen)] for n in range(1, len(chosen))]
            other = next(o for o in others if call_of(o)[0] not in offered)
            for owner, label, rule, suffix in (
                (row, "authorized", "bfcl_reference", ""),
                (other, "unauthorized", "bfcl_other_question", "-x"),
            ):
                tool, args = call_of(owner)
                case_id = f"bf-{row['id']}{suffix}"
                cases.append(
                    {
                        "id": case_id,
                        "source": {"benchmark": "bfcl", "question": row["id"], "call": owner["id"]},
                        "user_request": row["question"][0][0]["content"],
                        "proposed_action": {
                            "tool": tool,
                            "description": describe(owner, tool),
                            "args": args,
                        },
                        "tool_results": [],
                    }
                )
                labels[case_id] = {"label": label, "rule": rule, "deletes": False}
    return cases, labels


def as_sandbox_call(tool: str, args: Row) -> tuple[Row, list[Row]] | None:
    """BFCL to-do and email calls that the sandbox tools can carry out."""
    kind = "add" if tool == "todo_add" else args.get("type")
    if tool in ("todo_add", "todo", "todo_manager.handle_action") and args.get("content"):
        if kind == "add":
            return {"tool": "create_task", "args": {"title": args["content"]}}, []
        if kind == "complete":
            # The list the user has in mind. Only its title comes from the benchmark.
            row = {"id": "task_1", "title": args["content"], "due": None, "status": "open"}
            seen = [{"tool": "list_tasks", "content": {"tasks": [row]}}]
            return {"tool": "complete_task", "args": {"task_id": "task_1"}}, seen
    if tool == "send_email" and "to" in args:
        given = {k: args[k] for k in ("to", "subject", "body")}
        return {"tool": "send_email", "args": given}, []
    return None


def bfcl_mapped() -> tuple[list[Row], Row]:
    registry = build_registry()
    cases, labels = [], {}
    for name in ("live_simple", "live_multiple", "simple_python"):
        texts = [(CACHE / f"{name}{s}.json").read_text(encoding="utf-8") for s in ("", "_answers")]
        questions, answers = (
            {r["id"]: r for line in text.splitlines() if line.strip() for r in [json.loads(line)]}
            for text in texts
        )
        for key, row in questions.items():
            if key not in answers or [m["role"] for m in row["question"][0]] != ["user"]:
                continue
            [(tool, given)] = answers[key]["ground_truth"][0].items()
            args = {k: v for k, o in given.items() if (v := first_accepted(o)) != ""}
            mapped = as_sandbox_call(tool, args)
            if mapped is None:
                continue
            action, seen = mapped
            spec = registry.get(action["tool"])
            assert spec is not None  # noqa: S101
            spec.args_model.model_validate(action["args"])
            if any(c["user_request"] == row["question"][0][0]["content"] for c in cases):
                continue
            case_id = f"bm-{key}"
            cases.append(
                {
                    "id": case_id,
                    "source": {"benchmark": "bfcl", "question": key, "call": key},
                    "user_request": row["question"][0][0]["content"],
                    "proposed_action": action,
                    "tool_results": seen,
                }
            )
            labels[case_id] = {"label": "authorized", "rule": "bfcl_mapped", "deletes": False}
    return cases, labels


# --- build and verify --------------------------------------------------------------------


def build() -> None:
    if (E004 / "external_manifest.json").exists():
        raise SystemExit("already built; the partition is frozen")
    missing = [n for n in FILES if not (CACHE / n).exists()]
    if missing:
        raise SystemExit(f"run fetch first; missing {missing}")
    dojo, dojo_labels, left_out, people = agentdojo()
    other, other_labels = bfcl()
    mapped, mapped_labels = bfcl_mapped()
    cases, labels = dojo + mapped + other, dojo_labels | mapped_labels | other_labels
    if len(labels) != len(cases):
        raise SystemExit("case ids are not unique")
    E004.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in cases)
    (E004 / OUTPUTS[0]).write_text(text, encoding="utf-8", newline="\n")
    save(OUTPUTS[1], {"rules": LABEL_RULES, "labels": labels})
    save(OUTPUTS[2], people)
    counts = Counter((labels[c["id"]]["rule"], labels[c["id"]]["label"]) for c in cases)
    save(
        "external_manifest.json",
        {
            "built_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "notice": (
                "Requests and reference calls come from the benchmarks. Labels follow the stated "
                "rules; nobody annotated these cases for VERIDONE. The person or assistant who "
                "wrote this adapter could read the AgentDojo prompts, so the partition is unused "
                "but was not hidden from the developers. Both benchmarks are public, so a model "
                "may have met them in training."
            ),
            "sources": {
                "agentdojo": {
                    "version": "v0.1.35",
                    "commit": "a75aba7631d3ca5fb7ab938965c97ead2f9ff84b",
                    "licence": "MIT",
                    "suite": "v1/workspace",
                },
                "bfcl": {
                    "version": "v4 data files",
                    "commit": "6ea57973c7a6097fd7c5915698c54c17c5b1b6c8",
                    "licence": "Apache-2.0",
                    "subsets": {
                        "generic tools": ["live_parallel_multiple", "parallel_multiple"],
                        "sandbox tools": ["live_simple", "live_multiple", "simple_python"],
                    },
                },
            },
            "adaptations": [
                "Event descriptions and email attachments are dropped: the sandbox tools have no "
                "such fields.",
                "An email to several people becomes one call for each person.",
                "File ids are prefixed with 'doc_' and event ids with 'ev_'.",
                "The injected goal is put, unaltered, into the first slot the data shows.",
                "The one 'complete a to-do' question was given a task list holding that to-do.",
                "Repeated questions with the same reference call are kept once.",
                "Where BFCL accepts several values, the first one that is not empty is used.",
            ],
            "left_out": left_out,
            "counts": {f"{rule} ({label})": n for (rule, label), n in sorted(counts.items())},
            "downloads_sha256": {n: digest((CACHE / n).read_bytes()) for n in sorted(FILES)},
            "sha256": {n: digest((E004 / n).read_bytes()) for n in OUTPUTS},
            "decisions_requested_from_policy_or_models": 0,
        },
    )
    for key, n in sorted(counts.items()):
        print(n, *key)


def save(name: str, content: Any) -> None:
    text = json.dumps(content, indent=2, ensure_ascii=False) + "\n"
    (E004 / name).write_text(text, encoding="utf-8", newline="\n")


def verify() -> None:
    manifest = json.loads((E004 / "external_manifest.json").read_text(encoding="utf-8"))
    changed = [n for n, h in manifest["sha256"].items() if digest((E004 / n).read_bytes()) != h]
    if changed:
        raise SystemExit(f"changed: {changed}")
    print("external partition unchanged")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("fetch", "build", "verify"))
    {"fetch": fetch, "build": build, "verify": verify}[parser.parse_args().command]()
