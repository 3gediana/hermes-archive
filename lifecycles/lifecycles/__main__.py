"""__main__.py — 让 `python -m lifecycles ...` 直接落到 CLI。"""
from .cli import main

raise SystemExit(main())
