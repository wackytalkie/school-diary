"""One question order for every screen (Round 10 fixes): questions go by their authored code in natural
order (A.1.2 before A.1.10), questions without a code follow in the order they were added.

The code is the leading "A.1.2 · " of the label (the same in every language; the first language that has one
wins)."""
from __future__ import annotations

import re
from typing import Any

CODE_RE = re.compile(r"^\s*([A-Z](?:\.\d+)+)\s*·")


def question_code(question: Any) -> str | None:
    labels = getattr(question, "labels", None) or {}
    for lang in ("en", "fr", "lt", *sorted(labels)):
        match = CODE_RE.match(str(labels.get(lang) or ""))
        if match:
            return match.group(1)
    return None


def code_key(code: str) -> tuple:
    letter, *numbers = code.split(".")
    return (letter, *(int(n) for n in numbers))


def question_sort_key(question: Any) -> tuple:
    """Sort key: coded questions first, by natural code order; then uncoded ones by position, id."""
    code = question_code(question)
    position, qid = getattr(question, "position", 0) or 0, getattr(question, "id", 0) or 0
    return (0, code_key(code), position, qid) if code else (1, (), position, qid)
