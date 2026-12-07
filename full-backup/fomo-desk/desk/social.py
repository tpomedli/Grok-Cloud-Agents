#!/usr/bin/env python3
"""Desk social signal for Analyst: `python3 social.py <mint>` -> one JSON line on stdout.
Owned by Analyst. Implementation: analyst/social_engine.py. Never crashes; null on any problem."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from analyst.social_engine import main
    sys.exit(main(sys.argv))
except SystemExit:
    raise
except BaseException as e:  # contract: always emit JSON, exit 0
    print('{"social": null, "shill_ring": false, "plan": "C", "reason": "error: %s"}' % type(e).__name__)
    sys.exit(0)
