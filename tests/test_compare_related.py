"""Связанный объект: правило колонки, таблица шагов, соответствия приёмника, служебные колонки."""

import json
import re
from itertools import permutations, product
from types import SimpleNamespace

import pytest

from kd_rules_mcp.errors import LiveCodeError
from kd_rules_mcp.live.codegen.compare import mapping_code, own_nodes_code
from kd_rules_mcp.live.compare import EnumRules, compare_sides, parse_side
from kd_rules_mcp.live.compare_rows import compare_rows
from kd_rules_mcp.live.compare_rules import pko_queries
from kd_rules_mcp.live.compare_tables import table_queries
from kd_rules_mcp.live.link_rules import MAX_HIDDEN
from kd_rules_mcp.live.related import ColumnLink, LinkRule, Links, Outcome, SearchField
from tests.compare_rules_xml import (
    PROCEED,
    SEQUENCE,
    SYNC,
    group,
    pko,
    pks,
    read_rules,
    search,
    tag,
)

A, B, C, D = (f"{digit * 8}-0000-0000-0000-000000000000" for digit in "abcd")
NO_ENUMS = EnumRules(False, None, {})
NO_LINK = ColumnLink(False, None, {})
TYPES = ["Справочник.Валюты", "Справочник.Деньги", "Справочник.Чужие", "Перечисление.Виды"]


def side(columns, *rows, names=None):
    return parse_side(
        {
            "columns": list(columns),
            "count": len(rows),
            "rows": [list(row) for row in rows],
            "types": TYPES,
            "refs": {"0": names or {}, "1": names or {}, "2": names or {}},
            "read_at": "2027-01-01T10:00:00",
        },
        1000,
    )


def field_rule(name="Код", alias="к1", **kwargs):
    return SearchField(name, alias, NO_ENUMS, NO_LINK, **kwargs)


def make(rule, source, target, *, target_type=1, names=("RUB", "руб."), source_type=0):
    """Одна колонка `В` со ссылками A и B и служебными значениями сторон."""
    hidden = ["к1", "и1"]
    columns = ["О", "В", *hidden]
    return Links(
        {"в": ColumnLink(True, rule, {})},
        hidden,
        side(columns, ["s1", [source_type, A], *source], names={A: names[0]}),
        side(columns, ["s1", [target_type, B], *target], names={B: names[1]}),
    )


def asked(links: Links, place: int = 1) -> Outcome:
    found = links.outcome("В", links.source.rows[0][place], links.target.rows[0][place])
    assert found is not None
    return found


# --- Таблица шагов ---------------------------------------------------------------------------

CODES = {
    "equal": ("s643", "s643"),
    "letters": ("sAb", "saB"),
    "different": ("s643", "s810"),
    "empty": ("s", "s"),
    "one": ("s643", "s"),
    "kinds": ("s643", "n643"),
}
OURS, OTHER = "обмен/01", "обмен/02"
REAL = TYPES[0].replace(".", "Ссылка."), TYPES[1].replace(".", "Ссылка.")
# Ответ приёмника: узлы источника, соответствия (узел, свой UUID, типы) — и что это значит: исход
# соответствия у каждого узла, под которым мог идти обмен.
MAPPED = {
    "none": ([OURS], [], ["none"]),
    "ours": ([OURS], [(OURS, B, REAL)], ["ours"]),
    "other": ([OURS], [(OURS, C, REAL)], ["other"]),
    "both": ([OURS], [(OURS, B, REAL), (OURS, C, REAL)], ["both"]),
    "foreign node": ([OURS], [(OTHER, B, REAL)], ["none"]),
    "foreign node too": ([OURS], [(OURS, B, REAL), (OTHER, C, REAL)], ["ours"]),
    "foreign type": ([OURS], [(OURS, B, (REAL[0], "СправочникСсылка.Чужие"))], ["none"]),
    "foreign source": ([OURS], [(OURS, B, ("СправочникСсылка.Чужие", REAL[1]))], ["none"]),
    "two nodes, one record": ([OURS, OTHER], [(OTHER, B, REAL)], ["none", "ours"]),
    "two nodes, same": ([OURS, OTHER], [(OURS, B, REAL), (OTHER, B, REAL)], ["ours", "ours"]),
    "two nodes, apart": ([OURS, OTHER], [(OURS, B, REAL), (OTHER, C, REAL)], ["ours", "other"]),
    "no node, none": ([], [], ["none"]),
    "no node, ours": ([], [(OTHER, B, REAL)], ["none", "ours"]),
    "no node, other": ([], [(OTHER, C, REAL)], ["none", "other"]),
    "unread": None,
}


def records(items, foreign=A):
    return [(foreign, own, node, *types) for node, own, types in items]


# Что у ссылок с именем предопределённого: нет ПКЗ, то же имя, другое, не предопределённый, пусто.
NAMED = {
    "absent": ({}, "s", "s"),
    "same": ({"rub": "Рубль"}, "sRUB", "sрубль"),
    "other": ({"rub": "Рубль"}, "sRUB", "sЕвро"),
    "plain": ({"rub": "Рубль"}, "s", "sРубль"),
    "blank": ({"rub": ""}, "sRUB", "sРубль"),
}


def by_table(by_uuid, by_fields, handler, unproved, mapped, exists, codes, named, same_name, kind):
    """Ожидание по таблице Р5 — словами, отдельно от кода сервера."""
    if handler:
        return "uncertain", "rule_handler"
    if kind == "foreign":
        return "different", "other_object"
    answer = without_mapping(by_uuid, by_fields, unproved, exists, codes, named, same_name)
    if not by_uuid:
        return answer
    if MAPPED[mapped] is None:
        return answer if answer[0] == "uncertain" else ("uncertain", "mapping_unread")
    answers = [
        {
            "none": answer,
            "ours": ("equal", "mapping"),
            "other": ("different", "other_object"),
            "both": ("uncertain", "mapping_conflict"),
        }[context]
        for context in MAPPED[mapped][2]
    ]
    if all(other[0] == answers[0][0] for other in answers):
        return answers[0]
    return "uncertain", "mapping_node"


def without_mapping(by_uuid, by_fields, unproved, exists, codes, named, same_name):
    by_code = {
        "equal": ("equal", "search"),
        "letters": ("equal", "search"),
        "different": ("different", "other_object"),
        "one": ("different", "other_object"),
        "empty": ("uncertain", "search_empty"),
        "kinds": ("uncertain", "search_not_proved"),
    }[codes]
    blocked = by_uuid and exists
    if named == "same":
        return "equal", "predefined"
    if named == "blank":
        return "uncertain", "search_not_proved"
    if named == "other":
        if not by_fields:
            return "different", "other_object"
        if not unproved and not blocked and by_code[0] == "different":
            return by_code
        return "uncertain", "search_not_proved"
    if not by_fields:
        return ("uncertain", "same_name") if same_name else ("different", "other_object")
    if unproved:
        return "uncertain", "search_not_proved"
    return ("uncertain", "source_object_in_target") if blocked else by_code


def test_steps_exhaustive():
    flags = (False, True)
    count = 0
    for case in product(
        ((True, False), (True, True), (False, True)),
        flags,
        flags,
        MAPPED,
        flags,
        CODES,
        NAMED,
        flags,
        ("own", "foreign"),
    ):
        (by_uuid, by_fields), handler, unproved, mapped, exists, codes, named, same, kind = case
        values, left, right = NAMED[named]
        rule = LinkRule(
            "Справочник.Валюты",
            "Справочник.Деньги",
            by_uuid,
            by_fields,
            handler,
            "search_not_proved" if unproved else "",
            (field_rule(),),
            values,
            "и1",
        )
        links = make(
            rule,
            (CODES[codes][0], left),
            (CODES[codes][1], right),
            target_type=2 if kind == "foreign" else 1,
            names=("Имя", "Имя" if same else "Другое"),
        )
        if MAPPED[mapped] is not None:
            nodes, pairs, _ = MAPPED[mapped]
            found = [("Справочник.Деньги", A)] if exists else []
            links.learn([A], records(pairs), found, nodes)
        elif exists:
            continue  # чтение одно: либо известно и то и другое, либо ничего
        outcome = asked(links)
        found = outcome.status, outcome.by if outcome.status == "equal" else outcome.reason
        expected = by_table(
            by_uuid, by_fields, handler, unproved, mapped, exists, codes, named, same, kind
        )
        assert found == expected, case
        count += 1
    assert count > 10_000


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ([0, A], [1, A]),  # тот же UUID
        ([0, "00000000-0000-0000-0000-000000000000"], [1, B]),
        ([0, A], "z"),
        ("s1", "s2"),
        ([0, A], [1, D]),  # битая ссылка приёмника
    ],
)
def test_steps_leave_other_pairs_to_plain_comparison(source, target):
    links = Links(
        {"в": ColumnLink(True, LinkRule("", "", True, False), {})},
        [],
        side("В", [source], names={A: "x"}),
        side("В", [target], names={A: "x", B: "y"}),
    )
    assert links.outcome("В", links.source.rows[0][0], links.target.rows[0][0]) is None


def test_steps_without_rule_or_service_columns_are_uncertain():
    links = Links(
        {"в": ColumnLink(True, None, {})},
        [],
        side("В", [[0, A]], names={A: "x"}),
        side("В", [[1, B]], names={B: "y"}),
    )
    assert asked(links, 0).reason == "no_rule"
    # Колонки поиска база не приняла: запрос повторён без них.
    rule = LinkRule("Справочник.Валюты", "Справочник.Деньги", False, True, fields=(field_rule(),))
    links = Links(
        {"в": ColumnLink(True, rule, {})},
        ["к1"],
        side("В", [[0, A]], names={A: "x"}),
        side(["В", "к1"], [[1, B], "s1"], names={B: "y"}),
    )
    found = asked(links, 0)
    assert (found.status, found.reason) == ("uncertain", "search_not_proved")


@pytest.mark.parametrize(
    ("left", "right", "status", "reason"),
    [
        (("s7", "d2026-01-01T00:00:00"), ("s7", "d2026-05-01T00:00:00"), "uncertain", ""),
        (("s7", "d2026-01-01T00:00:00"), ("s8", "d2026-01-01T00:00:00"), "different", ""),
        (("s7", "d2026-01-01T00:00:00"), ("s7", "d2026-01-01T00:00:00"), "equal", ""),
    ],
)
def test_steps_document_number_has_period(left, right, status, reason):
    """Номер с датой ищутся в периоде нумерации: другая дата — ещё не другой документ."""
    fields = field_rule("Номер"), field_rule("Дата", "и1")
    rule = LinkRule(TYPES[0], TYPES[1], False, True, fields=fields, period=True)
    assert asked(make(rule, left, right)).status == status


@pytest.mark.parametrize(
    ("group_flag", "other", "status"),
    [
        ("z", "bfalse", "equal"),
        ("btrue", "bfalse", "different"),
        ("btrue", "btrue", "equal"),
    ],
)
def test_steps_group_flag(group_flag, other, status):
    fields = field_rule(), field_rule("ЭтоГруппа", "и1")
    rule = LinkRule(TYPES[0], TYPES[1], False, True, fields=fields)
    assert asked(make(rule, ("s1", group_flag), ("s1", other))).status == status
    # Признак группы сам по себе объект не называет.
    assert asked(make(rule, ("s", "btrue"), ("s", "btrue"))).reason == "search_empty"


@pytest.mark.parametrize("left", ["s", "s1", "z"])
def test_steps_field_absent_in_target_is_not_found(left):
    """NULL приёмника (у группы нет ИНН) поиск не находит даже по пустому значению."""
    rule = LinkRule(TYPES[0], TYPES[1], False, True, fields=(field_rule(), field_rule("ИНН", "и1")))
    assert asked(make(rule, ("s1", left), ("s1", "z"))).status == "uncertain"
    assert asked(make(rule, ("s1", "z"), ("s1", "s"))).status == "equal"


@pytest.mark.parametrize(
    ("left", "right"), list(product(("s1", "s0001", "s12345", "s2"), repeat=2))
)
def test_steps_padded_code_is_not_proof(left, right):
    """`ПриводитьКДлине` меняет код до поиска: ни равенство, ни различие базы не доказывают."""
    rule = LinkRule(TYPES[0], TYPES[1], False, True, fields=(field_rule(cut=True),))
    found = asked(make(rule, (left, "s"), (right, "s")))
    assert (found.status, found.reason) == ("uncertain", "search_not_proved")


@pytest.mark.parametrize("name", ["Код", "Наименование", "Номер", "Артикул"])
@pytest.mark.parametrize("left", ["sАБ", "sА_", "sА%", "s[А]Б", "s^А", "sАБ "])
@pytest.mark.parametrize("right", ["sАБ", "sАВ", "sА_", "sА%", "s[А]Б", "s^А", "sАБ "])
def test_steps_search_by_pattern(name, left, right):
    """Реквизит без предела длины ищется через ПОДОБНО: знаки шаблона и хвостовые пробелы важны."""
    rule = LinkRule(TYPES[0], TYPES[1], False, True, fields=(field_rule(name),))
    status = asked(make(rule, (left, "s"), (right, "s"))).status
    plain = "equal" if left.rstrip() == right.rstrip() else "different"
    pattern = any(mark in left for mark in "_%[]^") or left.endswith(" ") != right.endswith(" ")
    assert status == ("uncertain" if name == "Артикул" and pattern else plain)


SAME = {"code": ("s1", "s"), "named": ("s", "sРубль"), "other": ("s2", "sЕвро")}


@pytest.mark.parametrize("more", [(), *SAME, *product(SAME, repeat=2)])
@pytest.mark.parametrize("found", ["code", "named"])
def test_search_with_second_suitable_object(found, more):
    """Обмен берёт первую найденную запись (БСП:8220–8223): подходят две — какую, неизвестно."""
    more = (more,) if isinstance(more, str) else more
    by_name = found == "named"
    values = {"rub": "Рубль"} if by_name else {}
    alias = "и1" if by_name else ""
    rule = LinkRule(
        TYPES[0],
        TYPES[1],
        False,
        True,
        fields=(field_rule(),),
        predefined=values,
        predefined_alias=alias,
    )
    columns, names = ["О", "В", "к1", "и1"], {uuid: uuid[0] for uuid in (A, B, C, D)}
    own = ["s1", [0, A], "s1", "sRUB" if by_name else "s"]
    others = [["s1", [1, B], *SAME[found]]]
    others += [["s1", [1, uuid], *SAME[kind]] for uuid, kind in zip((C, D), more, strict=False)]
    for rows in permutations(others):
        links = Links(
            {"в": ColumnLink(True, rule, {})},
            ["к1", "и1"],
            side(columns, own, names=names),
            side(columns, *rows, names=names),
        )
        place = next(n for n, row in enumerate(links.target.rows) if row[1].value == B)
        outcome = links.outcome("В", links.source.rows[0][1], links.target.rows[place][1])
        assert outcome is not None
        if found in more or (by_name and "code" in more):
            # По имени нашлась бы одна запись, но по коду годится другая — ответ тоже под вопросом.
            assert outcome.status == "uncertain" or (by_name and found not in more), more
        else:
            assert outcome.status == "equal", more


def test_two_sources_found_as_one_target_are_equal():
    """Дубли в источнике сходятся в одну запись приёмника — так обмен и работает."""
    result, _ = _by_code([(A, "1", 1), (C, "1", 2)], [(B, "1", 1)], row_key=["П"])
    assert len(result.only_source) == 1 and result.rows == []


@pytest.mark.parametrize(
    ("deep", "owner", "status"),
    [
        (LinkRule(TYPES[2], TYPES[2], True, False), C, "equal"),
        (LinkRule(TYPES[2], TYPES[2], True, False), D, "different"),
        (LinkRule(TYPES[2], TYPES[2], False, True, unproved="x"), D, "uncertain"),
        (None, D, "uncertain"),
    ],
)
def test_steps_search_field_is_reference(deep, owner, status):
    """Владелец сравнивается теми же шагами, но без дальнейшей глубины."""
    link = ColumnLink(True, deep, {})
    fields = field_rule(), SearchField("Владелец", "и1", NO_ENUMS, link)
    rule = LinkRule(TYPES[0], TYPES[1], False, True, fields=fields)
    columns = ["О", "В", "к1", "и1"]
    links = Links(
        {"в": ColumnLink(True, rule, {})},
        ["к1", "и1"],
        side(columns, ["s1", [0, A], "s1", [2, C]], names={A: "a", C: "c"}),
        side(columns, ["s1", [1, B], "s1", [2, owner]], names={B: "b", C: "c", D: "d"}),
    )
    links.learn([C], [], [])
    assert asked(links).status == status


# --- Строки и ключ ---------------------------------------------------------------------------


def _by_code(left, right, *rest_left, target_rows=None, row_key=()):
    """Две выборки: `О`, ссылка `В`, число `П` и служебный код; `left` — (UUID, код, число)."""
    rule = LinkRule(TYPES[0], TYPES[1], False, True, fields=(field_rule(),))
    columns = ["О", "В", "П", "к1"]
    names = {uuid: uuid[0] for uuid in (A, B, C, D)}
    links = Links(
        {"в": ColumnLink(True, rule, {})},
        ["к1"],
        side(columns, *(["s1", [0, u], f"n{n}", f"s{c}"] for u, c, n in left), names=names),
        side(columns, *(["s1", [1, u], f"n{n}", f"s{c}"] for u, c, n in right), names=names),
    )
    return compare_rows(links.source, links.target, ["О"], list(row_key), links=links), links


@pytest.mark.parametrize("row_key", [(), ("В",)])
def test_rows_with_linked_objects_found_by_code(row_key):
    left = [(A, "643", 1), (C, "840", 2)]
    result, links = _by_code(left, [(D, "840", 2), (B, "643", 1)], row_key=row_key)
    assert result.verdict == "match" and result.counts["cancelled"] == 2
    assert (result.fields, result.row_key) == ((["П"], ["В"]) if row_key else (["В", "П"], []))
    assert {item["by"] for item in links.proofs} == {"search"} and len(links.proofs) == 2


def test_rows_changed_value_under_reference_key():
    result, _ = _by_code([(A, "643", 1)], [(B, "643", 5)], row_key=["В"])
    assert result.verdict == "differences" and list(result.rows[0]["fields"]) == ["П"]


@pytest.mark.parametrize("number", [1, 2, 3])
def test_proofs_count_pairs_not_attempts(number):
    """Проба возможных пар остатка в число доказанных равенств не идёт."""
    left = [(A, "643", n) for n in range(number)] + [(C, "", 9)]
    right = [(B, "643", n + 100) for n in range(number)] + [(D, "", 9)]
    _, links = _by_code(left, right)
    assert not links.proved and links.proofs == []


def test_rows_replaced_object_is_named_with_codes():
    result, _ = _by_code([(A, "643", 1)], [(B, "810", 1)], row_key=["П"])
    found = result.rows[0]["fields"]["В"]
    assert found["reason"] == "other_object"
    assert found["search"] == {"source": {"Код": "643"}, "target": {"Код": "810"}}


def test_rows_key_reference_without_proof_is_named():
    """Коды пусты: в ключе это не «другой товар», а недоказанный."""
    result, _ = _by_code([(A, "", 1)], [(B, "", 1)], row_key=["В"])
    assert result.verdict == "uncertain"
    assert any("search_empty" in reason for reason in result.reasons)
    assert [item["status"] for item in result.only_source + result.only_target] == ["uncertain"] * 2


def test_rows_double_code_is_still_exhaustive():
    """Два объекта с одним кодом: какой из них нашёл бы обмен, неизвестно.

    Все наборы до двух строк из трёх объектов; итог сверяется с простым перебором пар.
    """
    objects = [(A, "1"), (C, "1"), (D, "2")]
    others = [(B, "1"), (C, "1"), (D, "2")]
    sets = [[], *([x] for x in range(3)), *([x, y] for x in range(3) for y in range(x, 3))]
    for left, right, key in product(sets[1:], sets[1:], ((), ("В",))):
        result, _ = _by_code(
            [(*objects[n], 1) for n in left], [(*others[n], 1) for n in right], row_key=key
        )
        pairs = [
            list(zip(left, order, strict=True))
            for order in ([right, right[::-1]] if len(left) == len(right) else [])
        ]
        seen = {n: [b for b in set(right) if others[b][1] == objects[n][1]] for n in range(3)}
        # Записи 1 и 2 есть в обеих базах под одним UUID, запись 0 — под разными.
        proved = any(all((a == b and a) or seen[a] == [b] for a, b in option) for option in pairs)
        possible = any(all(objects[a][1] == others[b][1] for a, b in option) for option in pairs)
        wanted = "match" if proved else "uncertain" if possible else "differences"
        assert result.verdict == wanted, (left, right, key)


def test_header_key_with_linked_object():
    rule = LinkRule(TYPES[0], TYPES[1], False, True, fields=(field_rule(),))
    links = Links(
        {"в": ColumnLink(True, rule, {})},
        ["к1"],
        side(["В", "П", "к1"], [[0, A], "n1", "s1"], names={A: "a"}),
        side(["В", "П", "к1"], [[1, B], "n1", "s1"], names={B: "b"}),
    )
    result = compare_sides(links.source, links.target, ["В"], links=links)
    assert result.verdict == "match" and result.counts["compared"] == 1


# --- Правило колонки и служебные колонки ------------------------------------------------------

MONEY = "СправочникСсылка.Валюты", "СправочникСсылка.Деньги"
ORDER = "ДокументСсылка.Заказ", "ДокументСсылка.Заявка"


def header(tmp_path, money, *other, column=None, events=""):
    column = column or pks("Валюта", "Деньга", type=MONEY[0], code="Валюты")
    rules = read_rules(
        tmp_path, pko("Заказ", *ORDER, column, extra=SYNC), money, *other, events=events
    )
    return pko_queries(rules, "Заказ", None, None)


@pytest.mark.parametrize("code", ["Валюты", ""])
def test_rule_by_search_fields_adds_service_columns(tmp_path, code):
    money = pko("Валюты", *MONEY, search("Код", "КодД"), pks("Имя"))
    built = header(tmp_path, money, column=pks("Валюта", "Деньга", type=MONEY[0], code=code))
    assert built.source.startswith("ВЫБРАТЬ Т.Ссылка КАК Ссылка, Т.Валюта КАК Деньга, ")
    assert "ВЫРАЗИТЬ(Т.Валюта КАК Справочник.Валюты).Код КАК КД_Поиск_1 ИЗ" in built.source
    assert "ВЫРАЗИТЬ(Т.Деньга КАК Справочник.Деньги).КодД КАК КД_Поиск_1 ИЗ" in built.target
    assert built.plain == (
        "ВЫБРАТЬ Т.Ссылка КАК Ссылка, Т.Валюта КАК Деньга ИЗ Документ.Заказ КАК Т",
        "ВЫБРАТЬ Т.Ссылка КАК Ссылка, Т.Деньга КАК Деньга ИЗ Документ.Заявка КАК Т",
    )
    link = built.links["деньга"]
    rule = link.rule if code else link.by_type["справочник.валюты"]
    assert rule is not None
    assert [item.name for item in rule.fields] == ["КодД"] and rule.by_uuid is False


def _rule(built) -> LinkRule:
    rule = built.links["деньга"].rule
    assert rule is not None
    return rule


def test_rule_by_uuid_only_needs_no_columns(tmp_path):
    built = header(tmp_path, pko("Валюты", *MONEY, search("Код"), extra=SYNC))
    assert built.hidden == [] and built.plain is None
    assert (_rule(built).by_uuid, _rule(built).by_fields) == (True, False)


def test_rule_uuid_then_fields(tmp_path):
    built = header(tmp_path, pko("Валюты", *MONEY, search("Код"), extra=SYNC + PROCEED))
    assert _rule(built).by_uuid and _rule(built).by_fields and len(built.hidden) == 1


@pytest.mark.parametrize(
    "properties",
    [
        (),
        (pks("Код"),),
        (search("Код"), search("ИНН", extra=tag("ПриВыгрузке", "Значение = 1;"))),
        (search("Код"), search("А.Б")),
    ],
)
def test_rule_search_that_cannot_be_repeated(tmp_path, properties):
    built = header(tmp_path, pko("Валюты", *MONEY, *properties))
    assert built.hidden == [] and _rule(built).unproved == "search_not_proved"


def test_rule_disabled_search_field_is_ignored(tmp_path):
    money = pko("Валюты", *MONEY, search("Код"), '<Свойство Отключить="true" Поиск="true"/>')
    assert len(_rule(header(tmp_path, money)).fields) == 1


def test_rule_algorithm_own_and_of_other_rule_with_same_target(tmp_path):
    """Загрузка берёт алгоритм любого ПКО с тем же приёмником (БСП:8239–8277)."""
    plain = pko("Валюты", *MONEY, search("Код"))
    own = header(tmp_path, pko("Валюты", *MONEY, search("Код"), extra=SEQUENCE))
    assert own.hidden == [] and _rule(own).unproved
    other = pko("Другие", "СправочникСсылка.Х", MONEY[1], search("Код"), extra=SEQUENCE)
    shared = header(tmp_path, plain, other)
    assert shared.hidden == [] and _rule(shared).unproved
    foreign = pko("Другие", "СправочникСсылка.Х", "СправочникСсылка.У", extra=SEQUENCE)
    assert len(header(tmp_path, plain, foreign).hidden) == 1


def test_rule_handler_is_marked(tmp_path):
    money = pko("Валюты", *MONEY, search("Код"), extra=tag("ПередВыгрузкой", "А = 1;"))
    built = header(tmp_path, money)
    assert _rule(built).handler and built.hidden == []


@pytest.mark.parametrize("table", [False, True])
def test_rule_common_handler_is_marked(tmp_path, table):
    """Общий `ПередКонвертациейОбъекта` исполняется и для связанного объекта (БСП:493–533)."""
    column = pks("Валюта", "Деньга", type=MONEY[0], code="Валюты")
    rules = read_rules(
        tmp_path,
        pko("Заказ", *ORDER, column, group("Товары", "Запасы", column), extra=SYNC),
        pko("Валюты", *MONEY, search("Код")),
        events=tag("ПередКонвертациейОбъекта", "А = 1;"),
    )
    built = (
        table_queries(rules, "Заказ", "Запасы", None, None)
        if table
        else pko_queries(rules, "Заказ", None, None)
    )
    assert _rule(built).handler and built.hidden == []


@pytest.mark.parametrize("table", [False, True])
@pytest.mark.parametrize(
    "taken", [(), ("КД_Поиск_1",), ("кд_поиск_2",), ("КД_Поиск_1", "КД_ПОИСК_3")]
)
def test_rule_service_alias_gives_way_to_real_column(tmp_path, table, taken):
    """Реквизит приёмника может называться так же, как служебная колонка."""
    columns = [pks("Валюта", "Деньга", type=MONEY[0], code="Валюты")]
    columns += [pks(f"Р{n}", name) for n, name in enumerate(taken)]
    rules = read_rules(
        tmp_path,
        pko("Заказ", *ORDER, *columns, group("Товары", "Запасы", *columns), extra=SYNC),
        pko("Валюты", *MONEY, search("Код"), search("Имя")),
    )
    built = (
        table_queries(rules, "Заказ", "Запасы", None, None)
        if table
        else pko_queries(rules, "Заказ", None, None)
    )
    hidden = [item.alias.casefold() for item in built.hidden]
    assert len(hidden) == len(set(hidden)) == 2
    assert not set(hidden) & {name.casefold() for name in taken}
    for name in (*taken, *hidden):
        assert len(re.findall(rf"(?i)КАК {name}\b", built.target)) == 1


def test_rule_of_other_type_keeps_registered_source(tmp_path):
    """Соответствие записано с типом источника ПКО, а не колонки (БСП:7999–8000)."""
    rules = read_rules(
        tmp_path,
        pko(
            "Заказ", *ORDER, pks("В", "В", type="СправочникСсылка.Иные", code="Валюты"), extra=SYNC
        ),
        pko("Валюты", *MONEY, extra=SYNC),
    )
    rule = pko_queries(rules, "Заказ", None, None).links["в"].rule
    assert rule is not None
    assert (rule.source, rule.registered) == ("Справочник.Иные", "Справочник.Валюты")


def test_rule_predefined_items(tmp_path):
    money = pko("Валюты", *MONEY, search("Код"), extra=SYNC, values={"RUB": "Рубль"})
    built = header(tmp_path, money)
    assert "КАК Справочник.Деньги).ИмяПредопределенныхДанных КАК КД_Поиск_1" in built.target
    assert dict(_rule(built).predefined) == {"rub": "Рубль"} and _rule(built).fields == ()


def test_rule_document_period(tmp_path):
    bill = "ДокументСсылка.Счет", "ДокументСсылка.СчетП"
    column = pks("Валюта", "Деньга", type=bill[0], code="Счет")
    found = header(tmp_path, pko("Счет", *bill, search("Номер"), search("Дата")), column=column)
    assert _rule(found).period
    equal = tag("ПоискПоДатеНаРавенство", "true")
    found = header(
        tmp_path, pko("Счет", *bill, search("Номер"), search("Дата", extra=equal)), column=column
    )
    assert not _rule(found).period


def test_rule_missing_and_simple_types(tmp_path):
    money = pko("Валюты", *MONEY, search("Код"))
    missing = header(tmp_path, money, column=pks("Валюта", "Деньга", code="Нет"))
    assert missing.links["деньга"].rule is None and missing.links["деньга"].explicit
    simple = header(tmp_path, money, column=pks("Сумма", "Деньга", type="Число"))
    assert simple.links == {}
    several = header(tmp_path, money, column=pks("Валюта", "Деньга"))
    link = several.links["деньга"]
    assert several.hidden == [] and link.by_type["справочник.валюты"].unproved


def test_rule_service_columns_have_limit(tmp_path):
    columns = [pks(f"В{n}", type=MONEY[0], code="Валюты") for n in range(60)]
    rules = read_rules(
        tmp_path,
        pko("Заказ", *ORDER, group("Т", "Т", *columns), extra=SYNC),
        pko("Валюты", *MONEY, search("Код"), search("Имя")),
    )
    built = table_queries(rules, "Заказ", "Т", None, None)
    assert len(built.hidden) == MAX_HIDDEN
    rules_of = [built.links[f"в{n}"].rule for n in range(60)]
    assert [bool(rule and rule.fields) for rule in rules_of] == [True] * 50 + [False] * 10


def test_rule_of_object_key_reads_through_reference(tmp_path):
    rules = read_rules(
        tmp_path,
        pko(
            "Заказ",
            *ORDER,
            search("Валюта", type=MONEY[0], code="Валюты"),
            group("Товары", "Запасы", pks("Сумма", type="Число")),
        ),
        pko("Валюты", *MONEY, search("Код")),
    )
    built = table_queries(rules, "Заказ", "Запасы", None, None)
    assert "ВЫРАЗИТЬ(Т.Ссылка.Валюта КАК Справочник.Валюты).Код" in built.source
    assert list(built.links) == ["объект_валюта"]


# --- Соответствия приёмника -------------------------------------------------------------------


def test_mapping_code_only_reads():
    wanted = {"Справочник.Деньги": [A, B], "Документ.Счет": [C]}
    code = mapping_code(wanted, [("Обмен", '0"1')])
    for text in (code, own_nodes_code()):
        assert not any(mark in text for mark in ("\r", "\n", "//"))
        outside = re.sub(r'"(?:[^"]|"")*"', '""', text)
        assert not re.search(
            r"\b(?:Записать|Удалить|НачатьТранзакцию|СоздатьМенеджер\w*)\b", outside
        )
    assert '("Обмен"), ("0""1")' in code
    assert f'"{A},{B}"' in code and '"Документ.Счет"' in code
    assert "Порция.Количество() = 1000" in code


def test_mapping_is_asked_only_for_pairs_that_need_it():
    rule = LinkRule(TYPES[0], TYPES[1], True, False)
    links = make(rule, ("s", "s"), ("s", "s"))
    assert links.wanted == {}
    assert asked(links).reason == "mapping_unread" and links.wanted == {TYPES[1]: {A}}
    links.learn([A], [(A.upper(), B.upper(), OURS, *REAL)], [], [OURS.upper()])
    assert asked(links).by == "mapping" and links.wanted == {}
    by_code = LinkRule(TYPES[0], TYPES[1], False, True, fields=(field_rule(),))
    links = make(by_code, ("s1", "s"), ("s1", "s"))
    assert asked(links).by == "search" and links.wanted == {}


def test_mapping_failure_keeps_difference_uncertain():
    links = make(LinkRule(TYPES[0], TYPES[1], True, False), ("s", "s"), ("s", "s"))
    links.give_up("нет регистра")
    found = asked(links)
    assert (found.status, found.reason) == ("uncertain", "mapping_unread") and not links.wanted


class Receiver:
    def __init__(self, answer):
        self.answer, self.codes = answer, []

    def execute(self, code: str) -> str:
        self.codes.append(code)
        return str(self.answer(code) if callable(self.answer) else self.answer)


OWN = 'OK {"own": [["обмен", "01"], ["Другой", "77"]]}'


def _read(answer, rows=1, own=OWN, plan=""):
    from kd_rules_mcp.live.compare_rules import PkoQueries
    from kd_rules_mcp.service.compare_read import Task, compare_read

    rule = LinkRule(TYPES[0], TYPES[1], True, False)
    built = PkoQueries("", "", ["О"], links={"в": ColumnLink(True, rule, {})})
    uuids = [f"{n:08x}-1111-0000-0000-000000000000" for n in range(rows)]
    others = [f"{n:08x}-2222-0000-0000-000000000000" for n in range(rows)]
    sides = [
        parse_side(
            {
                "columns": ["О", "В"],
                "count": rows,
                "rows": [[f"s{n}", [number, uuid]] for n, uuid in enumerate(found)],
                "types": TYPES,
                "refs": {str(number): {uuid: uuid[:13] for uuid in found}},
                "read_at": "",
            },
            20_000,
        )
        for number, found in enumerate((uuids, others))
    ]
    target = Receiver(answer)
    source = Receiver(own)
    result, links = compare_read(sides, Task(["О"], built=built, plan=plan), [source, target])
    return SimpleNamespace(result=result, links=links, codes=target.codes, asked=source.codes)


def test_mapping_read_in_parts():
    def answer(code):
        found = re.findall(r"[0-9a-f]{8}-1111-[0-9a-f-]{22}", code)
        pairs = [[u, u.replace("-1111-", "-2222-"), OURS, *REAL] for u in found]
        answer = {"register": True, "nodes": [OURS], "pairs": pairs, "found": []}
        return "OK " + json.dumps(answer, ensure_ascii=False)

    done = _read(answer, rows=6000)
    assert done.result.verdict == "match" and len(done.codes) == 2 and len(done.asked) == 1
    assert done.result.counts["proved_by_mapping"] == 6000


@pytest.mark.parametrize(
    ("answer", "text"),
    [
        ('OK {"register": false, "nodes": [], "pairs": [], "found": []}', "нет регистра"),
        ('OK {"register": true, "pairs": [], "found": []}', "nodes"),
        ('OK {"register": true, "nodes": [1], "pairs": [], "found": []}', "nodes"),
        ("ОШИБКА Нет прав", "Нет прав"),
        ('OK {"register": true, "pairs": [["a"]], "found": []}', "pairs"),
        ("", "не прочитаны"),
    ],
)
def test_mapping_not_read_is_named(answer, text):
    done = _read(answer)
    assert done.result.verdict == "uncertain" and len(done.codes) == 1
    assert any(text in reason for reason in done.result.reasons)
    assert done.result.rows[0]["fields"]["В"]["reason"] == "mapping_unread"


@pytest.mark.parametrize("own", ["ОШИБКА Нет прав на планы", 'OK {"own": [["а"]]}', "OK {}"])
def test_mapping_own_nodes_not_read(own):
    """Кто такой источник, неизвестно: приёмник не спрошен, ответ под вопросом."""
    done = _read("", own=own)
    assert done.result.verdict == "uncertain" and done.codes == []
    assert any("узлы обмена источника" in reason for reason in done.result.reasons)


@pytest.mark.parametrize(
    ("plan", "nodes"), [("", ["обмен", "Другой"]), ("ОБМЕН", ["обмен"]), ("Нет", [])]
)
def test_mapping_known_plan_narrows_nodes(plan, nodes):
    done = _read('OK {"register": true, "nodes": [], "pairs": [], "found": []}', plan=plan)
    (code,) = done.codes
    assert re.findall(r'"План,Код"\), \("([^"]+)"', code) == nodes


def test_mapping_empty_register_proves_other_object():
    done = _read('OK {"register": true, "nodes": [], "pairs": [], "found": []}')
    assert done.result.verdict == "differences"
    assert done.result.rows[0]["fields"]["В"]["reason"] == "other_object"


def test_service_columns_refused_by_base_are_dropped():
    from kd_rules_mcp.service.compare_read import read_rows

    good = 'OK {"columns":["О"],"count":0,"rows":[],"types":[],"refs":{},"read_at":""}'
    base = Receiver(lambda code: good if code == "просто" else "ОШИБКА Поле не найдено")
    notes: list[str] = []
    assert read_rows(base, "с колонками", "просто", 10, notes).count == 0
    assert "Поле не найдено" in notes[0]
    with pytest.raises(LiveCodeError):
        read_rows(base, "с колонками", None, 10, notes)
    with pytest.raises(LiveCodeError):
        read_rows(Receiver("ОШИБКА Таблицы нет"), "с колонками", "просто", 10, notes)


# --- Имена объектов против попарных ответов ----------------------------------------------------

CODE_CELLS = ("s", "z", "s1", "s1  ", "sA", "sа", "sa", "n0", "n1", "btrue", "bfalse", "[3, 'X']")
OWNER_CELLS = ("z", "u", "s1", C, D)


@pytest.mark.parametrize("owner_rule", ["uuid", "fields", "handler", None])
def test_tokens_agree_with_pairwise_answers(owner_rule):
    """Имя объекта ищется по указателю, ответ по паре — полным сравнением: расходиться нельзя."""
    deep = (
        None
        if owner_rule is None
        else LinkRule(
            TYPES[2],
            TYPES[2],
            owner_rule != "fields",
            owner_rule == "fields",
            owner_rule == "handler",
        )
    )
    fields = field_rule(), SearchField("Владелец", "и1", NO_ENUMS, ColumnLink(True, deep, {}))
    rule = LinkRule(TYPES[0], TYPES[1], False, True, fields=fields)
    columns, names = ["О", "В", "к1", "и1"], {uuid: uuid[0] for uuid in (A, B, C, D)}

    def cell(text):
        if text.startswith("["):
            return [3, "X"]
        return [2, text] if text in (C, D) else text

    equal = 0
    for left, right, own, other, mapped in product(
        CODE_CELLS, CODE_CELLS, OWNER_CELLS, OWNER_CELLS, (None, [], [D])
    ):
        links = Links(
            {"в": ColumnLink(True, rule, {})},
            ["к1", "и1"],
            side(columns, ["s1", [0, A], cell(left), cell(own)], names=names),
            side(columns, ["s1", [1, B], cell(right), cell(other)], names=names),
        )
        if mapped is not None:
            pairs = [(C, own_uuid, OURS, TYPES[2], TYPES[2]) for own_uuid in mapped]
            links.learn([C, D], pairs, [], [OURS])
        mine, theirs = links.tokens("В")
        found = asked(links)
        assert (mine[A] == theirs[B]) == (found.status == "equal"), (left, right, own, other)
        equal += found.status == "equal"
    assert equal > 50


def test_mapping_of_search_field_is_asked_when_other_fields_match():
    deep = LinkRule(TYPES[2], TYPES[2], True, False)
    fields = field_rule(), SearchField("Владелец", "и1", NO_ENUMS, ColumnLink(True, deep, {}))
    rule = LinkRule(TYPES[0], TYPES[1], False, True, fields=fields)
    columns, names = ["О", "В", "к1", "и1"], {uuid: uuid[0] for uuid in (A, B, C, D)}
    for code, wanted in (("s1", {TYPES[2]: {C}}), ("s2", {})):
        links = Links(
            {"в": ColumnLink(True, rule, {})},
            ["к1", "и1"],
            side(columns, ["s1", [0, A], "s1", [2, C]], names=names),
            side(columns, ["s1", [1, B], code, [2, D]], names=names),
        )
        links.tokens("В")
        assert links.wanted == wanted


@pytest.mark.parametrize("kind", ["empty", "same_name", "one_object"])
def test_tokens_do_not_compare_everything_with_everything(monkeypatch, kind):
    """Тысяча связанных записей без кода или с одним именем у разных владельцев."""
    number = 1000
    deep = LinkRule(TYPES[2], TYPES[2], True, False)
    fields = field_rule(), SearchField("Владелец", "и1", NO_ENUMS, ColumnLink(True, deep, {}))
    rule = LinkRule(TYPES[0], TYPES[1], False, True, fields=fields)

    def rows(part, place):
        for n in range(number):
            owner = C if kind == "one_object" else f"{n:08x}-3333-0000-0000-000000000000"
            code = "s" if kind == "empty" else "sОсновной"
            yield ["s1", [place, f"{n:08x}-{part}-0000-0000-000000000000"], code, [2, owner]]

    left, right = list(rows("1111", 0)), list(rows("2222", 1))
    names = {row[1][1]: "x" for row in left + right} | {row[3][1]: "y" for row in left}
    columns = ["О", "В", "к1", "и1"]
    links = Links(
        {"в": ColumnLink(True, rule, {})},
        ["к1", "и1"],
        side(columns, *left, names=names),
        side(columns, *right, names=names),
    )
    links.learn([row[3][1] for row in left], [], [])
    calls = []
    steps = Links._steps
    monkeypatch.setattr(Links, "_steps", lambda *a, **k: calls.append(1) or steps(*a, **k))
    mine, theirs = links.tokens("В")
    assert len(calls) <= 2 * number
    common = set(mine.values()) & set(theirs.values())
    assert len(common) == (number if kind == "same_name" else 0)


@pytest.mark.parametrize("row_key", [[], ["В"], ["К"]])
@pytest.mark.parametrize("codes", [("s1", "s2", "s"), ("s1", "s1", "s"), ("s1", "s", "s")])
def test_answer_does_not_depend_on_row_order(row_key, codes):
    """Те же строки в любом порядке: разделы, причины и доказательства одинаковы."""
    rule = LinkRule(TYPES[0], TYPES[1], False, True, fields=(field_rule(),))
    left = [["s1", [0, uuid], f"n{n}", codes[n]] for n, uuid in enumerate((A, B, C))]
    right = [
        ["s1", [1, uuid], f"n{n}", codes[n]] for n, uuid in enumerate((D, "e" + D[1:], "f" + D[1:]))
    ]
    names = {row[1][1]: "имя" for row in left + right}
    answers = []
    for first, second in product(permutations(left), permutations(right)):
        links = Links(
            {"в": ColumnLink(True, rule, {})},
            ["к1"],
            side(["О", "В", "К", "к1"], *first, names=names),
            side(["О", "В", "К", "к1"], *second, names=names),
        )
        result = compare_rows(links.source, links.target, ["О"], row_key, links=links)
        answers.append((result, links.proofs, links.proved))
    assert all(answer == answers[0] for answer in answers)
