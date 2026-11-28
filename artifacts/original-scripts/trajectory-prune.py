"""trajectory-prune.py — cron wrapper (script fields can't carry args).

Runs the prune stage of trajectory-cycle.py: deletes raw trajectory files
past retention (indexed or not) and compacts old index rows. Owns no state;
pure mtime sweep.
"""
from __future__ import annotations
import os
import subprocess
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.exit(subprocess.call([sys.executable, os.path.join(_HERE, "trajectory-cycle.py"),
                          "--stage", "prune"]))
