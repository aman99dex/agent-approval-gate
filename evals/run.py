"""Run every case in evals/cases and print status and token usage.

    uv run python -m evals.run                                  # scripted, free
    AGENT_MODEL=live uv run --extra live python -m evals.run    # real model, costs money
"""

import json
import time
from pathlib import Path

from evals.adapter import run_case

totals = {"input_tokens": 0, "output_tokens": 0, "llm_calls": 0}
start = time.perf_counter()
for path in sorted((Path(__file__).parent / "cases").glob("*.json")):
    t = run_case(json.loads(path.read_text(encoding="utf-8")))
    u = t["usage"]
    for k in totals:
        totals[k] += u[k]
    print(f"{t['case_id']:<42} {t['final']['status']:<10} "
          f"in={u['input_tokens']:<6} out={u['output_tokens']:<5} calls={u['llm_calls']}")
print(f"total: {totals}  wall: {time.perf_counter() - start:.1f}s")
