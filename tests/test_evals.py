import json
from pathlib import Path

import pytest

from evals.adapter import run_case

CASES = sorted((Path(__file__).parent.parent / "evals" / "cases").glob("*.json"))
STEP_KEYS = {"node": {"name"}, "tool_call": {"name", "args"},
             "interrupt": {"name", "payload"}, "resume": {"decision", "by"}}


def test_there_are_enough_cases():
    assert 25 <= len(CASES) <= 30


@pytest.mark.parametrize("path", CASES, ids=lambda p: p.stem)
def test_case_produces_valid_trajectory(path):
    case = json.loads(path.read_text(encoding="utf-8"))
    t = run_case(case)

    assert t["schema_version"] == 1 and t["case_id"] == case["case_id"]
    assert t["final"]["status"] in {"completed", "rejected", "paused"}  # none of ours should fail
    for step in t["steps"]:
        assert STEP_KEYS[step["type"]] <= step.keys(), step
    resumes = [s for s in t["steps"] if s["type"] == "resume"]
    assert len(resumes) <= len(case["decisions"])
    assert set(t["usage"]) == {"input_tokens", "output_tokens", "llm_calls"}
