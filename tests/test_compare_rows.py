"""Строки внутри объекта: вычитание, пары по ключу, кандидаты, объекты без строк."""

from collections import Counter
from itertools import combinations_with_replacement, permutations, product

import pytest

from kd_rules_mcp.errors import LiveStageError
from kd_rules_mcp.live.compare import EnumRule, EnumRules, parse_side
from kd_rules_mcp.live.compare_rows import compare_rows

A, B, C = (f"{digit * 8}-0000-0000-0000-000000000000" for digit in "abc")
NAMES = {A: "Тёзка", B: "Тёзка", C: "Другой"}


def side(columns, *rows, count=None):
    return parse_side(
        {
            "columns": list(columns),
            "count": len(rows) if count is None else count,
            "rows": [list(row) for row in rows],
            "types": ["Справочник.Товары", "Перечисление.Виды"],
            "refs": {"0": NAMES},
            "read_at": "2027-01-01T10:00:00",
        },
        1000,
    )


def compare(source, target, row_key=(), columns="ОКП", **kwargs):
    return compare_rows(
        side(columns, *source), side(columns, *target), ["О"], list(row_key), **kwargs
    )


def row(name, *values, owner="1"):
    return [f"s{owner}", f"s{name}", *(f"n{value}" for value in values)]


# --- Сценарии спецификации ------------------------------------------------------------------


def test_lost_row_is_named_with_object():
    lines = [row("а", 1), row("б", 2), row("в", 3)]
    result = compare(lines, lines[:2])
    assert result.verdict == "differences" and result.only_target == []
    assert result.only_source == [
        {"key": {"О": "1"}, "row": {"К": "в", "П": "3"}, "status": "different"}
    ]
    assert result.counts["cancelled"] == 2 and result.counts["objects"] == 1


@pytest.mark.parametrize("row_key", [(), ("К",)])
def test_reordered_rows_match(row_key):
    lines = [row("а", 1), row("б", 2), row("б", 2)]
    result = compare(lines, lines[::-1], row_key)
    assert result.verdict == "match" and result.reasons == []


def test_changed_value_under_unique_key_is_a_pair():
    result = compare([row("а", 1), row("б", 2)], [row("б", 5), row("а", 1)], ("К",))
    assert result.verdict == "differences" and result.ambiguous == []
    assert result.rows == [
        {
            "key": {"О": "1"},
            "row_key": {"К": "б"},
            "fields": {
                "П": {"status": "different", "reason": "value", "source": "2", "target": "5"}
            },
        }
    ]


def test_partially_lost_equal_rows():
    result = compare([row("а", 1), row("а", 1)], [row("а", 1)], ("К",))
    assert result.verdict == "differences" and len(result.only_source) == 1
    assert result.ambiguous == [] and result.rows == []


def test_repeated_key_gives_candidates_without_pairs():
    result = compare([row("а", 1), row("а", 2)], [row("а", 3), row("а", 4)], ("К",))
    assert result.verdict == "differences" and result.rows == []
    (item,) = result.ambiguous
    assert [line["П"] for line in item["source"]] == ["1", "2"]
    assert [line["П"] for line in item["target"]] == ["3", "4"]
    assert item["row_key"] == {"К": "а"} and item["status"] == "different"


def test_without_row_key_changed_field_is_not_named():
    result = compare([row("а", 1), row("б", 2)], [row("а", 1), row("б", 5)])
    assert result.verdict == "differences" and result.rows == [] and result.by_field == {}
    (item,) = result.ambiguous
    assert item == {
        "key": {"О": "1"},
        "source": [{"К": "б", "П": "2"}],
        "target": [{"К": "б", "П": "5"}],
        "status": "different",
    }


def test_object_without_rows_is_separate():
    result = compare([row("а", 1), row("а", 2, owner="2")], [row("а", 1)])
    assert result.verdict == "differences" and result.only_source == []
    assert result.no_rows == [{"key": {"О": "2"}, "rows_in": "source", "rows": 1}]
    assert any("сверьте шапку" in reason for reason in result.reasons)


def test_empty_and_incomplete_are_not_match():
    assert compare([], []).verdict == "empty"
    large = compare_rows(side("ОКП", count=5000), side("ОКП"), ["О"], ["К"])
    assert large.verdict == "incomplete" and large.row_key == ["К"]


# --- Ключ и ссылки --------------------------------------------------------------------------


def test_equal_rows_and_reason_give_uncertain():
    result = compare([row("а", 1)], [row("а", 1)], doubts=["обработчик"])
    assert result.verdict == "uncertain" and result.reasons == ["обработчик"]


def test_two_objects_under_one_key_are_not_mixed():
    """Ключ — номер: строки двух документов в одной базе складывать нельзя."""
    source = side("ОСК", ["s1", [0, A], "sа"], ["s1", [0, B], "sб"])
    target = side("ОСК", ["s1", [0, C], "sа"], ["s1", [0, C], "sб"])
    result = compare_rows(source, target, ["О"], [], owner="С")
    assert result.verdict == "differences" and result.counts["cancelled"] == 0
    assert result.duplicates == [{"key": {"О": "1"}, "source": 2, "target": 1}]
    assert "С" not in result.fields


@pytest.mark.parametrize(("same", "verdict"), [(False, "match"), (True, "uncertain")])
def test_other_uuid_of_the_object(same, verdict):
    source, target = (side("ОСК", ["s1", [0, ref], "sа"]) for ref in (A, B))
    result = compare_rows(source, target, ["О"], [], owner="С", same_owner=same)
    assert result.verdict == verdict


def test_broken_reference_is_lost_even_with_equal_uuid():
    gone = "dddddddd-0000-0000-0000-000000000000"
    source = side("ОК", ["s1", [0, A]])
    target = parse_side(
        {
            "columns": ["О", "К"],
            "count": 1,
            "rows": [["s1", [0, A]]],
            "types": ["Справочник.Товары"],
            "refs": {"0": {gone: "x"}},
            "read_at": "",
        },
        10,
    )
    assert compare_rows(source, target, ["О"], []).verdict == "differences"
    paired = compare_rows(source, target, ["О"], ["К"])
    assert paired.rows[0]["fields"]["К"]["reason"] == "target_missing"


@pytest.mark.parametrize(
    ("values", "found", "verdict"),
    [
        ({"старый": "Новый"}, "Новый", "match"),
        ({"старый": "Новый"}, "Старый", "differences"),
        ({"прочий": "Новый"}, "Старый", "uncertain"),
        ({"старый": ""}, "", "match"),
    ],
)
@pytest.mark.parametrize("row_key", [(), ("К",)])
def test_enumeration_is_translated_in_rows(values, found, verdict, row_key):
    rules = EnumRules(True, EnumRule(values, True, "Перечисление.Виды"), {})
    result = compare(
        [["s1", [1, "Старый"]]], [["s1", [1, found]]], row_key, "ОК", enums={"к": rules}
    )
    assert result.verdict == verdict


def test_columns_are_checked():
    with pytest.raises(LiveStageError, match="нет колонки «Х»"):
        compare([row("а", 1)], [row("а", 1)], ("Х",))
    with pytest.raises(LiveStageError, match="разного типа"):
        compare([["s1", "sа", "n1"]], [["s1", "n5", "n1"]], ("К",))


def test_large_rest_is_not_declared_lost_or_equal():
    """Остаток больше предела перебора: итог под вопросом и причина названа."""
    source = [["s1", [0, A], f"n{n}"] for n in range(301)]
    target = [["s1", [0, B], f"n{n}"] for n in range(301)]
    assert compare(source, target).verdict == "uncertain"
    source, target = ([["s1", [0, ref], "n1"]] * 501 for ref in (A, B))
    result = compare(source, target)
    assert result.verdict == "uncertain"
    assert any("слишком велик" in reason for reason in result.reasons)


@pytest.mark.parametrize("row_key", [(), ("К",)])
@pytest.mark.parametrize("lost", [1, 2, 3])
def test_large_rest_with_other_number_of_rows_is_lost(lost, row_key):
    source = [["s1", [0, A], "n1"]] * 501
    result = compare(source, [["s1", [0, B], "n1"]] * (501 - lost), row_key)
    assert result.verdict == "differences"


# --- Перебор --------------------------------------------------------------------------------

# `?` — ссылка на тёзку с другим UUID: равенство не доказано, различие тоже.
Lines = tuple[tuple[str, str], ...]
CELLS = ("n1", "n2", "?")
LINES: Lines = tuple(product("аб", CELLS))
GROUPS = [lines for size in range(4) for lines in combinations_with_replacement(LINES, size)]


def drawn(lines, ref):
    return [["s1", f"s{name}", [0, ref] if value == "?" else value] for name, value in lines]


def expected(source, target):
    """Итог по определению: перебор всех раскладов на пары, без единой строки из сервера."""
    if not source and not target:
        return "empty"
    if len(source) != len(target) or not source:
        return "differences"
    best = "differences"
    for order in permutations(target):
        pairs = list(zip(source, order, strict=True))
        if all(a == b and a[1] != "?" for a, b in pairs):
            return "match"
        if all(a == b for a, b in pairs):
            best = "uncertain"
    return best


def leftovers(source, target):
    """Что остаётся после вычитания доказанно равных строк, по именам."""
    proven = Counter(x for x in source if x[1] != "?") & Counter(x for x in target if x[1] != "?")
    return [
        {name: n for name in "аб" if (n := sum(c for x, c in rest.items() if x[0] == name))}
        for rest in (Counter(source) - proven, Counter(target) - proven)
    ], sum(proven.values())


def check(result, source, target, row_key):
    assert result.verdict == expected(source, target), (source, target, row_key)
    if not source or not target:
        assert len(result.no_rows) == bool(source or target)
        return
    (left, right), cancelled = leftovers(source, target)
    assert result.counts["cancelled"] == cancelled
    if row_key:
        pairs = {n for n in "аб" if left.get(n) == right.get(n) == 1}
        mixed = {n for n in "аб" if n in left and n in right} - pairs
        assert result.counts["compared"] == len(pairs)
        assert {item["row_key"]["К"] for item in result.ambiguous} == mixed
        assert len(result.only_source) == sum(c for n, c in left.items() if n not in right)
        assert len(result.only_target) == sum(c for n, c in right.items() if n not in left)
    else:
        assert result.rows == [] and result.counts["compared"] == 0
        assert len(result.ambiguous) == (bool(left) and bool(right))
        assert len(result.only_source) == (0 if right else sum(left.values()))
        assert len(result.only_target) == (0 if left else sum(right.values()))


def lost_names(source: Lines, target: Lines) -> set[str]:
    """Имена, у которых что-то пропало или изменилось, — по определению, без сервера.

    Тёзки под знаком `?` могут быть одной записью, остальное либо равно, либо нет.
    """
    rest = Counter(source) - Counter(target), Counter(target) - Counter(source)
    return {name for side in rest for name, _ in side}


@pytest.mark.parametrize("size", range(4))
def test_exhaustive_status_belongs_to_its_group(size):
    """Потеря строки «б» не делает доказанной потерю строки «а»."""
    for source in (lines for lines in GROUPS if len(lines) == size):
        for target in GROUPS:
            result = compare(drawn(source, A), drawn(target, B), ("К",))
            if not source or not target:
                continue
            lost = lost_names(source, target)
            for item in result.ambiguous:
                name = item["row_key"]["К"]
                assert item["status"] == ("different" if name in lost else "uncertain"), (
                    source,
                    target,
                )
            gone = [
                dict(rest)
                for rest in (Counter(source) - Counter(target), Counter(target) - Counter(source))
            ]
            sections = result.only_source, result.only_target
            for found, other in zip(sections, gone, strict=True):
                for item in found:
                    shown = item["row"]["П"]
                    value = "?" if isinstance(shown, dict) else f"n{shown}"
                    wanted = "different" if (item["row"]["К"], value) in other else "uncertain"
                    assert item["status"] == wanted, (source, target)


@pytest.mark.parametrize("row_key", [(), ("К",)])
@pytest.mark.parametrize("size", range(4))
def test_exhaustive_verdict_and_sections(row_key, size):
    for source in (lines for lines in GROUPS if len(lines) == size):
        for target in GROUPS:
            if source or target:
                result = compare(drawn(source, A), drawn(target, B), row_key)
                check(result, source, target, row_key)


@pytest.mark.parametrize("row_key", [(), ("К",)])
def test_exhaustive_order_does_not_matter(row_key):
    """Ответ целиком, а не только итог, одинаков при любом порядке строк обеих сторон."""
    full = [lines for lines in GROUPS if len(lines) == 3]
    for source, target in product(full, full):
        orders = [(left, target) for left in permutations(source)]
        orders += [(source, right) for right in permutations(target)]
        answers = [compare(drawn(left, A), drawn(right, B), row_key) for left, right in orders]
        assert all(answer == answers[0] for answer in answers), (source, target)


@pytest.mark.parametrize("row_key", [[], ["К"]])
def test_sections_do_not_depend_on_order_of_objects(row_key):
    """Три объекта: строка пропала, изменилась, нет строк; порядок чтения — любой."""
    source = [
        ["s1", [0, A], "sа", "n1"],
        ["s1", [0, A], "sб", "n1"],
        ["s1", [0, B], "sа", "n2"],
        ["s1", [0, C], "sа", "n3"],
    ]
    target = [["s1", [0, A], "sа", "n1"], ["s1", [0, B], "sа", "n5"], ["s1", [0, B], "sб", "n7"]]
    source, target = ([row[1:] for row in rows] for rows in (source, target))
    answers = [
        compare(left, right, row_key)
        for left in permutations(source)
        for right in permutations(target)
    ]
    assert answers[0].verdict == "differences" and answers[0].no_rows
    assert all(answer == answers[0] for answer in answers)
