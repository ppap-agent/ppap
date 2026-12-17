"""Trusted resource limits. Work advances the idle window, heartbeats do not."""

import os

from audit.policy import DEEP_REVIEW_CONCURRENCY, DEEP_REVIEW_CONCURRENCY_RANGE, DEEP_REVIEW_SECONDS, DEEP_REVIEW_SECONDS_RANGE, MAX_INPUT_FILES, MAX_ORIGINAL_BYTES

# Idle protection for standard processing including native preparation.
CHECK_SECONDS = 6 * 60
MAX_BODY = 8 * 1024 * 1024


# One deep task: the review of one file after its programs ran. It keeps its program result when unfinished.
# Host processes read PPAP_DEEP_REVIEW_SECONDS (as Settings does); the guest gets the host's value in its job spec.
def _deep_review_seconds() -> int:
    raw = os.environ.get("PPAP_DEEP_REVIEW_SECONDS", "").strip()
    value = int(raw) if raw else DEEP_REVIEW_SECONDS
    low, high = DEEP_REVIEW_SECONDS_RANGE
    if not low <= value <= high:
        raise ValueError(f"PPAP_DEEP_REVIEW_SECONDS must be within {low}..{high}")
    return value


DEEP_TOTAL_SECONDS = _deep_review_seconds()
# Leave time to start, validate and save, beyond the slowest individual task.
TASK_SECONDS = max(CHECK_SECONDS, DEEP_TOTAL_SECONDS) + 60


# Files of a round reviewed side by side, each with its own time; the gateway sends this many requests at once.
# Host processes read PPAP_DEEP_REVIEW_CONCURRENCY; the guest gets the host's value in its job spec.
def _review_concurrency() -> int:
    raw = os.environ.get("PPAP_DEEP_REVIEW_CONCURRENCY", "").strip()
    value = int(raw) if raw else DEEP_REVIEW_CONCURRENCY
    low, high = DEEP_REVIEW_CONCURRENCY_RANGE
    if not low <= value <= high:
        raise ValueError(f"PPAP_DEEP_REVIEW_CONCURRENCY must be within {low}..{high}")
    return value


REVIEW_CONCURRENCY = _review_concurrency()
# Stage original files one at a time. Programs and the manifest are separate
# artifacts, not part of the user's per-original allowance.
MAX_INPUT_TOTAL = MAX_ORIGINAL_BYTES * MAX_INPUT_FILES
MAX_STAGED_FILES = MAX_INPUT_FILES * 2 + 1
