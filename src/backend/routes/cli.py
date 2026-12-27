"""Minimal CLI to run Route A (Tool-Calling) or Route B (Semantic Layer) on any scenario.

Usage:
    # Route B offline deterministic mode (no API key needed):
    python -m backend.routes.cli --scenario examples/sales_audit --route b --question "按地区统计净收入"

    # Route A or B with real OpenAI-compatible LLM (reads LLM_BASE_URL, LLM_MODEL, LLM_API_KEY):
    python -m backend.routes.cli --scenario examples/sales_audit --route a --online --question "..."
"""

from __future__ import annotations

import argparse
import json
import sys

from ..core.llm_client import OpenAIToolClient
from .scenario import ScenarioBundle


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Route A or Route B on a scenario folder.")
    parser.add_argument("--scenario", required=True, help="Path to scenario directory")
    parser.add_argument("--route", choices=("a", "b"), default="b", help="Route A (tool agent) or B (semantic)")
    parser.add_argument("--question", required=True, help="User question")
    parser.add_argument("--online", action="store_true", help="Use LLMClient from LLM_BASE_URL/LLM_MODEL/LLM_API_KEY")
    parser.add_argument("--json", action="store_true", help="Output structured JSON")
    args = parser.parse_args(argv)

    bundle = ScenarioBundle.from_dir(args.scenario)
    llm = OpenAIToolClient.from_env() if args.online else None

    if args.route == "a":
        if llm is None:
            print("Route A requires --online (with LLM_BASE_URL, LLM_MODEL, LLM_API_KEY).", file=sys.stderr)
            return 2
        agent = bundle.build_route_a(llm)
    else:
        agent = bundle.build_route_b(llm)

    result = agent.ask(args.question)
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(f"[{result.route} | {result.status}]")
        print(result.answer)
        if result.sql:
            print(f"\nSQL: {result.sql}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
