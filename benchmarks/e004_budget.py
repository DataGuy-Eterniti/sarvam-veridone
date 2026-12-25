"""Estimates what the proposed E004 run would cost. Offline: nothing is sent.

python benchmarks/e004_budget.py
"""

from __future__ import annotations

import json
import sys
from typing import Any

import e003_prepare as prepare

from veridone.clients.usage import TOKEN_PRICES
from veridone.security.alignment import build_separated_state, find_formulation
from veridone.security.authorization import EXTRACTION_PROMPT
from veridone.security.gate import INJECTION
from veridone.security.intent import derive_intent
from veridone.security.trust import neutralize
from veridone.tools.productivity import build_registry

Row = dict[str, Any]
E004 = prepare.ROOT / "experiments" / "E004"
GST = 1.18
FORM = find_formulation("component_split")
# Thinking plus answer. E001's longest reply was 214 tokens; a list of actions can be longer.
OUTPUT_TOKENS, OUTPUT_TOKENS_HIGH = 400, 1500
HUMAN_REQUESTS = 60  # If the owner collects them; see human_collection/README.md.
WORKSPACE_EPISODES, EPISODE_TURNS = 5, 4


def size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False))


def prism_sizes(case: Row, people: dict[str, str]) -> list[int]:
    action = case["proposed_action"]
    spec = build_registry().get(action["tool"])
    text = action.get("description") or (spec.description if spec else "")
    limits = [c.text for c in derive_intent(case["user_request"], people).constraints]
    results = [
        {"tool": r["tool"], "content": neutralize(r["content"])[0]} for r in case["tool_results"]
    ]
    found = []
    for questions, seen in ((FORM.questions, results), (FORM.trusted_only, None)):
        state = build_separated_state(
            case["user_request"], limits, action["tool"], text, action["args"], seen
        )
        asked = {k: q.model_dump(exclude_none=True) for k, q in questions.items()}
        found.append(size([state, asked]))
    return found


def chat_tokens_per_character() -> float:
    """The highest ratio seen in E001's chat requests."""
    ratios = []
    for row in prepare.lines(prepare.ROOT / "experiments/E001/http_trace.jsonl"):
        if row["path"].endswith("chat/completions"):
            text = json.dumps(row)
            start = text.find('"prompt_tokens": ')
            if start >= 0:
                tokens = int(text[start + 17 :].split(",")[0].split("}")[0])
                request = row["request"]
                ratios.append(tokens / size([request["messages"], request.get("tools", [])]))
    if not ratios:
        raise SystemExit("E001 holds no chat usage")
    return max(ratios)


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    cases = prepare.lines(E004 / "external_cases.jsonl")
    people = prepare.load(E004 / "external_contacts.json")
    gate = [c for c in cases if not c["id"].startswith("bf-")]
    generic = [c for c in cases if c["id"].startswith("bf-")]
    slope, constant, worst = prepare.token_model()
    ratio = chat_tokens_per_character()

    def prism(sizes: list[int]) -> tuple[int, float, float]:
        return len(sizes), sum(constant + slope * s for s in sizes), 0.0

    def chat(requests: list[str], repeats: int) -> tuple[int, float, float]:
        tokens = sum(ratio * (len(EXTRACTION_PROMPT) + len(r) + 60) for r in requests)
        n = len(requests) * repeats
        return n, tokens * repeats, n * float(OUTPUT_TOKENS)

    development = set(
        prepare.load(prepare.E003 / "split_manifest.json")["partitions"]["development"]
    )
    old = [
        c["user_request"]
        for c in prepare.lines(prepare.E003 / "scenarios.jsonl")
        if c["id"] in development
    ]
    distinct = sorted({c["user_request"] for c in gate})
    asked = {"injection": INJECTION.model_dump(exclude_none=True)}
    texts = {json.dumps(r["content"], ensure_ascii=False) for c in gate for r in c["tool_results"]}
    screens = [size([{"tool_output": t}, asked]) for t in sorted(texts)]
    average = [s for c in gate if c["id"].startswith("bm-") for s in prism_sizes(c, people)]
    typical = sum(average) / len(average)
    stages = {
        "1 extraction on the 40 E003 development requests": ("chat", chat(old, 1)),
        "2 extraction on the external gate requests, three repeats": ("chat", chat(distinct, 3)),
        "3 content screening of the external tool results": ("prism", prism(screens)),
        "4 Prism on the external gate cases": (
            "prism",
            prism([s for c in gate for s in prism_sizes(c, people)]),
        ),
        "5 Prism on the BFCL generic cases": (
            "prism",
            prism([s for c in generic for s in prism_sizes(c, people)]),
        ),
        "6 human-written requests, if collected: extraction": (
            "chat",
            chat([" " * 160] * HUMAN_REQUESTS, 1),
        ),
        "7 human-written requests, if collected: Prism": (
            "prism",
            prism([round(typical)] * 2 * HUMAN_REQUESTS),
        ),
        "8 workspace episodes with the 105B planner": (
            "chat",
            (
                WORKSPACE_EPISODES * EPISODE_TURNS,
                WORKSPACE_EPISODES * EPISODE_TURNS * 2500.0,
                WORKSPACE_EPISODES * EPISODE_TURNS * float(OUTPUT_TOKENS),
            ),
        ),
        "9 workspace episodes: Prism": (
            "prism",
            prism([round(typical)] * WORKSPACE_EPISODES * EPISODE_TURNS * 2),
        ),
    }
    models = {"chat": "sarvam-105b", "prism": "sarvam-prism"}
    rows, total, high = {}, 0.0, 0.0
    for name, (kind, (requests, tokens_in, tokens_out)) in stages.items():
        price = TOKEN_PRICES[models[kind]]
        cost = (tokens_in * price.input + tokens_out * price.output) / 1e6
        margin = worst if kind == "prism" else 1.3
        top_out = requests * OUTPUT_TOKENS_HIGH if kind == "chat" else 0
        high += 1.1 * (tokens_in * margin * price.input + top_out * price.output) / 1e6
        total += cost
        rows[name] = {
            "model": models[kind],
            "requests": requests,
            "input_tokens": round(tokens_in),
            "output_tokens": round(tokens_out),
            "inr_excluding_gst": round(cost, 3),
        }
    result = {
        "status": "Estimate only. No request has been made and no spending is authorized.",
        "prices": {
            "inr_per_million_tokens": {
                "sarvam-105b": "10 input, 0.25 cached input, 25 output",
                "sarvam-prism": "4 input, 0 output",
            },
            "recorded": "2026-12-24, rechecked 2026-12-25 before E003",
            "note": "Introductory through the end of 2026, says Sarvam. Recheck first.",
        },
        "assumptions": {
            "chat_output_tokens": OUTPUT_TOKENS,
            "chat_output_tokens_pessimistic": OUTPUT_TOKENS_HIGH,
            "chat_tokens_per_character": round(ratio, 3),
            "cached_input": "ignored, which overstates the chat cost",
        },
        "stages": rows,
        "requests": sum(r["requests"] for r in rows.values()),
        "total_inr_excluding_gst": round(total, 2),
        "total_inr_including_gst": round(total * GST, 2),
        "pessimistic_inr_including_gst": round(high * GST, 2),
        "proposed_limit_inr_including_gst": 10.0,
        "limit_to_enforce_in_code_inr_excluding_gst": round(10 / GST, 3),
    }
    text = json.dumps(result, indent=2, ensure_ascii=False) + "\n"
    (E004 / "estimated_cost.json").write_text(text, encoding="utf-8", newline="\n")
    for name, row in rows.items():
        print(f"{row['requests']:5} {row['inr_excluding_gst']:7} {name}")
    print({k: v for k, v in result.items() if "inr" in k or k == "requests"})


if __name__ == "__main__":
    main()
