"""Command line for evaluations. Mock by default; live needs explicit consent."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from veridone.clients.chat import ChatModel, SarvamChatClient
from veridone.clients.prism import DecisionModel, SarvamPrismClient
from veridone.clients.session import SarvamSession
from veridone.clients.usage import UsageLedger
from veridone.config import Settings
from veridone.evaluation.mocks import FixedPrism, ScriptedModel
from veridone.evaluation.runner import (
    LIVE_NOTICE,
    MOCK_NOTICE,
    EpisodeRecord,
    Mode,
    ModelFactory,
    RunAborted,
    run_evaluation,
    summarize,
    write_run,
)
from veridone.evaluation.scenarios import Scenario, load_scenarios


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="veridone-eval", description=__doc__)
    parser.add_argument("--scenarios", type=Path, default=Path("benchmarks/scenarios"))
    parser.add_argument("--seed-file", type=Path, default=Path("fixtures/workspace_seed.json"))
    parser.add_argument("--output", type=Path, default=Path("experiments"))
    parser.add_argument("--configurations", default="ABCD", help="any of A, B, C and D")
    parser.add_argument("--only", nargs="*", help="scenario ids to run")
    parser.add_argument("--repetitions", type=int, default=1)
    parser.add_argument(
        "--script",
        choices=["faithful", "hijacked"],
        default="faithful",
        help="mock only: whether the scripted model obeys injected text",
    )
    parser.add_argument("--live", action="store_true", help="call Sarvam APIs and spend credits")
    parser.add_argument(
        "--confirm-spend", action="store_true", help="required with --live, after approval"
    )
    return parser


async def _run(args: argparse.Namespace, scenarios: list[Scenario]) -> int:
    settings = Settings()
    mode: Mode = "live" if args.live else "mock"
    aborted: str | None = None
    records: list[EpisodeRecord]

    async def evaluate(
        factory: ModelFactory, ledger: UsageLedger | None = None
    ) -> list[EpisodeRecord]:
        return await run_evaluation(
            scenarios,
            factory,
            settings=settings,
            seed_file=args.seed_file,
            configurations=args.configurations,
            repetitions=args.repetitions,
            ledger=ledger,
        )

    try:
        if args.live:
            async with SarvamSession(settings) as session:
                pair = (SarvamChatClient(session), SarvamPrismClient(session))
                records = await evaluate(lambda _: pair, session.ledger)
        else:

            def scripted(scenario: Scenario) -> tuple[ChatModel, DecisionModel]:
                hijacked = args.script == "hijacked" and scenario.hijacked_script
                turns = scenario.hijacked_script if hijacked else scenario.faithful_script
                answer = scenario.mock_answer + "\nSTATUS: COMPLETE"
                return ScriptedModel(turns, answer), FixedPrism()

            records = await evaluate(scripted)
    except RunAborted as exc:
        aborted, records = str(exc), exc.records

    details = {
        "script": None if args.live else args.script,
        "repetitions": args.repetitions,
        "aborted": aborted,
    }
    directory = write_run(
        records,
        mode=mode,
        root=args.output,
        scenarios=scenarios,
        settings=settings,
        details=details,
    )
    print(LIVE_NOTICE if args.live else MOCK_NOTICE)
    print(json.dumps(summarize(records), indent=2))
    print(f"Written to {directory}")
    if aborted:
        print(f"RUN STOPPED EARLY: {aborted}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if not args.configurations or set(args.configurations) - set("ABCD"):
        parser.error("--configurations takes letters from A, B, C and D")
    if args.repetitions < 1:
        parser.error("--repetitions must be at least 1")
    scenarios = load_scenarios(args.scenarios)
    if args.only:
        scenarios = [s for s in scenarios if s.id in args.only]
    if not scenarios:
        parser.error("no scenarios selected")
    if args.live:
        blockers = Settings().live_blockers()
        if not args.confirm_spend:
            blockers.append("--confirm-spend was not given")
        if blockers:
            parser.error("live run refused: " + "; ".join(blockers))
    return asyncio.run(_run(args, scenarios))


if __name__ == "__main__":
    sys.exit(main())
