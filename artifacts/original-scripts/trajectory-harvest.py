"""trajectory-harvest.py — cron wrapper (script fields can't carry args).

Runs the harvest stage of trajectory-cycle.py: deterministic indexing of new
background-agent trajectories into state/trajectory-index.jsonl. Zero model
cost; owns its own watermark (state/trajectory-harvest-state.json).
"""
from __future__ import annotations
import os
import subprocess
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.exit(subprocess.call([sys.executable, os.path.join(_HERE, "trajectory-cycle.py"),
                          "--stage", "harvest"]))
