#!/usr/bin/env python3
"""Standalone self-test for stemming/synonym matching in orchestration/session_summary.py.

Run: python orchestration/test_session_summary_matching.py
Prints PASS/FAIL per assertion and exits non-zero on any failure.
"""
import sys
from pathlib import Path

# Allow running directly from repo root or from orchestration/.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from orchestration import session_summary as ss


def _match(query, text):
    """True if query and text share a canonical keyword."""
    q = set(ss._extract_keywords(query, cap=50))
    t = set(ss._extract_keywords(text, cap=50))
    return bool(q & t)


CASES = [
    ("stem: 'deploy' matches 'deployed'", _match("deploy", "we deployed the service"), True),
    ("stem: 'deploy' matches 'deploying'", _match("deploy", "deploying now"), True),
    ("stem: 'deploy' matches 'deployment'", _match("deploy", "the deployment finished"), True),
    ("stem: 'error' matches 'errors'", _match("error", "several errors appeared"), True),
    ("synonym: 'release' matches a 'deploy' session", _match("release", "we deployed the service"), True),
    ("synonym: 'ship' matches a 'deploy' session", _match("ship", "we deployed the service"), True),
    ("negative: 'banana' does NOT match a 'deploy' session", _match("banana", "we deployed the service"), False),
]


def main():
    failed = 0
    for label, got, want in CASES:
        ok = got == want
        print(f"[{'PASS' if ok else 'FAIL'}] {label}")
        if not ok:
            failed += 1
    print("RESULT: ALL PASS" if failed == 0 else f"RESULT: {failed} FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
