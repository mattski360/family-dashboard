"""Durable skip list for stale or incorrect youth activities.

Items matching (date, title-regex) are dropped by fetch_youth.py (never stored
from the ward site) and by build.py (never shown if a sheet/manual re-import or
leftover JSON entry brings them back).
"""
from __future__ import annotations

import re

# (ISO date, title regex). Case-insensitive.
YOUTH_SKIP = [
    # Ward site and youth sheet still list a leftover 2025 "Dec 3rd: Ward Christmas
    # Party" (a Wednesday in 2025). In 2026 that date is a Thursday and there is no
    # party; the real ward Christmas party is Saturday Dec 19 (fam-20261219-ward-xmas).
    ("2026-12-03", r"ward\s+christmas\s+party"),
]


def youth_skipped(item: dict) -> bool:
    date = item.get("date") or ""
    title = item.get("title") or ""
    return any(date == d and re.search(pat, title, re.I) for d, pat in YOUTH_SKIP)
