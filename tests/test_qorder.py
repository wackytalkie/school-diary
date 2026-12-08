"""Round 10 fixes: questions are ordered by their code in natural order everywhere; uncoded ones follow."""
from types import SimpleNamespace as Q

from app.qorder import question_code, question_sort_key


def _q(qid, label, position=0):
    return Q(id=qid, position=position, labels={"en": label, "fr": label})


def test_natural_code_order_then_uncoded_by_position():
    rows = [_q(1, "A.1.10 · ten", 1), _q(2, "Observation date", 2), _q(3, "A.1.2 · two", 3),
            _q(4, "A.1.1 · one", 9), _q(5, "Free note", 0), _q(6, "B.1 · bee", 4), _q(7, "A.2.1 · a21", 5)]
    assert [q.id for q in sorted(rows, key=question_sort_key)] == [4, 3, 1, 7, 6, 5, 2]


def test_code_comes_from_any_language():
    assert question_code(Q(labels={"lt": "C.4.1 · Nerimas", "en": "Anxiety"})) == "C.4.1"
    assert question_code(Q(labels={"en": "A1 · not a code"})) is None
