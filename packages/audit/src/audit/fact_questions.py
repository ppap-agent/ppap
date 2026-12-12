"""Original-file questions and fingerprints of the fields shown to the reviewer."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping

from audit.proofs import FIELD_LIMIT as FIELD_LIMIT
from audit.proofs import PROMPT_LIMIT as PROMPT_LIMIT
from audit.proofs import BooleanFactEvaluation as BooleanFactEvaluation
from audit.proofs import FactQuestion as FactQuestion


def shares_batch_answer(question: Mapping[str, object]) -> bool:
    """A boolean answer proves a fact on one original, even for an obligation shared by the batch."""
    return question.get("answer_type") == "text" and question.get("merge_scope") == "batch"


def fingerprint(question: dict) -> str:
    shown = {key: question[key] for key in ("file_version_id", "field", "prompt", "answer_type", "locator", "clause_ids", "item_keys")}
    return hashlib.sha256(json.dumps(shown, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
