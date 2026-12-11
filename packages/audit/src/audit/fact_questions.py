"""Original-file questions and fingerprints of the fields shown to the reviewer."""

from __future__ import annotations

import hashlib
import json

from audit.proofs import FIELD_LIMIT as FIELD_LIMIT
from audit.proofs import PROMPT_LIMIT as PROMPT_LIMIT
from audit.proofs import BooleanFactEvaluation as BooleanFactEvaluation
from audit.proofs import FactQuestion as FactQuestion


def fingerprint(question: dict) -> str:
    shown = {key: question[key] for key in ("file_version_id", "field", "prompt", "answer_type", "locator", "clause_ids", "item_keys")}
    return hashlib.sha256(json.dumps(shown, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
