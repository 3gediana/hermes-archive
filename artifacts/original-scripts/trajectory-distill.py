"""trajectory-distill.py — cron wrapper (script fields can't carry args).

Runs the distill stage of trajectory-cycle.py: ONE bounded free-pool pass
over undistilled facts, writing failure-pattern / portrait / demand nodes to
private:agent. Owns its own cursor (state/trajectory-distill-state.json);
reads only the shared index and the graph.
"""
from __future__ import annotations
import os
import subprocess
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.exit(subprocess.call([sys.executable, os.path.join(_HERE, "trajectory-cycle.py"),
                          "--stage", "distill"]))
