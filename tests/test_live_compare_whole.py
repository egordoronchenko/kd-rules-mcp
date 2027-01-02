"""Полнота выборки и ключ сверки: таблицы 2.2 и 2.3 протокола release-1-24-followups, перебором.

Ожидания записаны словами таблиц, а не правилами кода: что доказано прочитанными записями, если
запрос (`ПЕРВЫЕ`) или агент отдал не всё.
"""

import itertools
from collections import Counter

import pytest

from kd_rules_mcp.live.compare import Cell, Side, compare_sides
from kd_rules_mcp.live.compare_rows import compare_rows
from tests.test_live_tools import setup  # noqa: F401 — фикстура

COMPLETENESS = ((True, True), (True, False), (False, True), (False, False))
# Ключ → (что считает обмен одним значением, подтверждено ли это правило пробами).
KEYS = {
    "ab1": ("ab1", True),
    "AB1": ("ab1", True),
    "ab1 ": ("ab1", True),
    " ab1": (" ab1", True),
    "е": ("е", True),
    "ё": ("ё", True),
    "ab1\xa0": ("ab1\xa0", False),
    "AB1\xa0": ("AB1\xa0", False),
    "": ("", True),
}


def text(value: str) -> Cell:
    return Cell("string", value.rstrip(" "), padded=value.endswith(" "))


def side(*rows: tuple[str, ...]) -> Side:
    names = ("К", "П", "Р")[: len(rows[0]) if rows else 2]
    return Side(names, len(rows), tuple(tuple(map(text, row)) for row in rows), "")


def expected(source, target, whole, live) -> str:
    """Таблица 2.2 поверх таблицы 2.3."""
    if not source and not target:
        return "empty"
    sides = [[(KEYS[key][0], key.rstrip(" "), value) for key, value in rows if key]
             for rows in (source, target)]  # fmt: skip
    if any(count > 1 for rows in sides for count in Counter(k for k, _, _ in rows).values()):
        return "differences"
    left, right = ({key: rest for key, *rest in rows} for rows in sides)
    if any(left[key] != right[key] for key in left.keys() & right.keys()):
        return "differences"
    lost = left.keys() - right.keys(), right.keys() - left.keys()
    if (lost[0] and whole[1]) or (lost[1] and whole[0]):
        return "differences"
    if not live and any(
        not rows and not full for rows, full in zip((source, target), whole, strict=True)
    ):
        return "empty"
    if any(lost) or len(sides[0]) != len(source) or len(sides[1]) != len(target):
        return "uncertain"
    if all(whole):
        return "match"
    return "uncertain" if live else "passed_match"


def samples(keys, values, size):
    items = list(itertools.product(keys, values))
    return [
        rows
        for count in range(size + 1)
        for rows in itertools.combinations_with_replacement(items, count)
    ]


@pytest.mark.parametrize(
    "keys,values,size",
    [
        (tuple(KEYS), ("x",), 2),
        (("ab1", "AB1", "ab1\xa0", ""), ("x", "y"), 2),
        (("ab1", "AB1", "ab1\xa0", "AB1\xa0", ""), ("x",), 3),
    ],
)
@pytest.mark.parametrize("live", [True, False])
def test_records(keys, values, size, live) -> None:
    wrong = []
    for source, target in itertools.product(samples(keys, values, size), repeat=2):
        for whole in COMPLETENESS:
            result = compare_sides(side(*source), side(*target), ["К"], whole=whole, live=live)
            wanted = expected(source, target, whole, live)
            if result.verdict != wanted:
                wrong.append((source, target, whole, result.verdict, wanted))
            unread = [KEYS[row["К"]][1] for row in result.only_source + result.only_target]
            named = any("правило сравнения символов" in reason for reason in result.reasons)
            assert named == (not all(unread)) or result.verdict == "empty", (source, target)
    assert not wrong, wrong[:5]


def test_letter_case_is_a_difference_of_the_key() -> None:
    result = compare_sides(side(("ab1", "x")), side(("AB1 ", "x")), ["К"])
    assert result.verdict == "differences" and not result.only_source + result.only_target
    assert result.rows == [
        {
            "key": {"К": "ab1"},
            "fields": {
                "К": {
                    "status": "different",
                    "reason": "letter_case",
                    "source": "ab1",
                    "target": "AB1",
                }
            },
        }
    ]
    assert not compare_sides(side(("ab1", "x")), side(("ab1 ", "x")), ["К"]).rows


def test_field_with_other_letter_case_stays_an_ordinary_difference() -> None:
    """`letter_case` — только о ключе: у поля другое написание — другое значение."""
    result = compare_sides(side(("1", "x")), side(("1", "X")), ["К"])
    assert result.rows[0]["fields"]["П"]["reason"] == "value"


def test_repeated_key_shows_every_spelling() -> None:
    result = compare_sides(side(("ab1", "x"), ("AB1", "x")), side(("ab1", "x")), ["К"])
    assert result.duplicates == [
        {
            "key": {"К": "ab1"},
            "source": 2,
            "target": 1,
            "spellings": [{"К": "ab1"}, {"К": "AB1"}],
        }
    ]
    same = compare_sides(side(("ab1", "x"), ("ab1 ", "x")), side(("ab1", "x")), ["К"])
    assert same.duplicates == [{"key": {"К": "ab1"}, "source": 2, "target": 1}]


def test_compound_key_is_as_proven_as_its_weakest_part() -> None:
    source, target = side(("ab1", "п\xa0")), side(("AB1", "П\xa0"))
    for whole, verdict in (((True, True), "differences"), ((False, False), "uncertain")):
        result = compare_sides(source, target, ["К", "П"], whole=whole, live=True)
        assert result.verdict == verdict and len(result.only_source) == 1
        assert any("есть ли у них пара, не доказано" in reason for reason in result.reasons)


@pytest.mark.parametrize("live", [True, False])
def test_rows_of_an_object(live) -> None:
    """Строки табличной части: та же таблица, лишняя строка против части — «не видно»."""
    one, two = ("ab1", "x"), ("ab1", "y")
    for whole in COMPLETENESS:
        both = side(one, two), side(one)
        result = compare_rows(*both, ["К"], [], whole=whole, live=live)
        assert result.verdict == ("differences" if whole[1] else "uncertain"), whole
        result = compare_rows(side(one), side(), ["К"], [], whole=whole, live=live)
        bare = "uncertain" if live else "empty"
        assert result.verdict == ("differences" if whole[1] else bare), whole
        same = compare_rows(side(one), side(one), ["К"], [], whole=whole, live=live).verdict
        assert same == ("match" if all(whole) else "uncertain" if live else "passed_match")


def test_rows_are_paired_by_the_same_key_rule() -> None:
    def rows(*items):
        return side(*(("o", *item) for item in items))

    pair = compare_rows(rows(("ab1", "x")), rows(("AB1", "x")), ["К"], ["П"])
    assert pair.verdict == "differences" and not pair.only_source
    assert pair.rows[0]["fields"]["П"]["reason"] == "letter_case"
    many = compare_rows(rows(("ab1", "x"), ("AB1", "y")), rows(("ab1", "z")), ["К"], ["П"])
    assert len(many.ambiguous) == 1 and many.verdict == "differences"
    odd = compare_rows(rows(("ab1\xa0", "x")), rows(("AB1\xa0", "x")), ["К"], ["П"])
    assert len(odd.only_source) == len(odd.only_target) == 1
    assert any("есть ли у них пара, не доказано" in reason for reason in odd.reasons)
    repeated = compare_rows(rows(("1", "x")), rows(("1", "x")), ["К"], ["П"])
    assert repeated.verdict == "match"


def test_two_objects_under_one_key_are_not_mixed() -> None:
    """Реквизит объекта во всех его строках написан одинаково: разные написания — разные объекты."""
    result = compare_rows(side(("ab1", "x"), ("AB1", "y")), side(("ab1", "x")), ["К"], [])
    assert result.verdict == "differences" and not result.only_source
    assert result.duplicates[0]["spellings"] == [{"К": "AB1"}, {"К": "ab1"}]


def test_words_name_who_left_the_rest_out() -> None:
    source = side(("1", "x"))
    first = compare_sides(source, source, ["К"], whole=(False, True), live=True).reasons
    passed = compare_sides(source, source, ["К"], whole=(False, True)).reasons
    assert len(first) == len(passed) == 1
    assert "выбраны первые записи: источник" in first[0] and "ПЕРВЫЕ" in first[0]
    assert "переданные записи: источник" in passed[0] and "ПЕРВЫЕ" not in passed[0]
