#!/usr/bin/env python3
"""Check the Containerization comparison and recompute it without booting a VM."""

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "tools"))
from report_apple_cold import load, summarize  # noqa: E402


def main():
    pins = json.loads((HERE / "builds.json").read_text())
    for name, guest, wins in (("full", "lean_guest", 24), ("same", "common_guest", 21)):
        runs = [load(HERE / f"{name}-{order}.json") for order in ("ab", "ba")]
        assert [r["environment"]["baseline_first"] for r in runs] == [False, True]
        for run in runs:
            env = run["environment"]
            ours, apple = (env["profiles"][k] for k in ("VZ", "Containerization"))
            assert env["agentbox_binary"] == pins["daemon"]
            assert ours["apple_worker"] == pins["native_worker"]
            assert apple["apple_worker"] == pins["containerization_worker"]
            assert (ours["guest"], apple["guest"]) == (pins[guest], pins["common_guest"])
        out = summarize(runs)
        assert out["comparison"] == "containerization" and out["pairs"] == 24
        assert out["same_guest"] is (name == "same")
        assert out["median_ms"]["spawn"]["vz_wins"] == wins
        print(name)
        for key, row in out["median_ms"].items():
            print(f"  {key}: {json.dumps(row)}")


if __name__ == "__main__":
    main()
