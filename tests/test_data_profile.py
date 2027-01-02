"""`live_data_profile`: охват правил данными и сравнение ключей поиска."""

import json
import random
import re
from collections import Counter
from dataclasses import replace
from decimal import Decimal
from itertools import combinations_with_replacement, product

import pytest

from kd_rules_mcp.errors import LiveParseError, LiveStageError
from kd_rules_mcp.kd2.model import ExchangeRules
from kd_rules_mcp.kd2.rules_io import load_rules
from kd_rules_mcp.live.codegen.profile import coverage_code, keys_code
from kd_rules_mcp.live.compare import EMPTY_DATE, EMPTY_UUID, Cell
from kd_rules_mcp.live.coverage import coverage, rule_tables, table_of
from kd_rules_mcp.live.profile import KeySide, Variant, parse_keys, profile_variants
from kd_rules_mcp.live.profile_rules import key_plan
from kd_rules_mcp.live.search_key import PROBES, ordinary, period_of, same_text
from tests.compare_rules_xml import (
    PROCEED,
    SEQUENCE,
    SYNC,
    pko,
    pks,
    read_rules,
    search,
    tag,
    write_rules,
)
from tests.test_exchange_log import WRITES

ANSWERS = tuple(answer for *_, answer in PROBES)
AGENT = "СправочникСсылка.Контрагенты"
TABLE = "Справочник.Контрагенты"
INN, BOTH = Variant(("ИНН",), ("ИНН",), (0,)), Variant(("ИНН", "КПП"), ("ИНН", "КПП"), (0, 1))


def cell(value) -> Cell:
    if isinstance(value, Cell):
        return value
    if value is None:
        return Cell("null")
    return Cell("string", value) if isinstance(value, str) else Cell("number", Decimal(value))


def side(*rows, marked=(), **changes) -> KeySide:
    made = KeySide(
        refs=tuple(f"ref{n}" for n in range(len(rows))),
        marked=tuple(n in marked for n in range(len(rows))),
        rows=tuple(tuple(map(cell, row)) for row in rows),
        total=len(rows),
        read_at="",
        unlimited=frozenset(),
        distinct=(None,) * 9,
        probes=ANSWERS,
        period="",
    )
    return replace(made, **changes)


def profile(source, target, *variants) -> list[dict]:
    return profile_variants(list(variants or (INN, BOTH)), source, target)


# --- keys: сценарии спецификации


def test_keys_second_field_removes_the_repeat():
    source = side(("77", "1"), ("77", "2"))
    first, second = profile(source, side(("77", "1")))
    assert first["verdict"] == "repeats"
    assert first["source"]["repeats"] == {"keys": 1, "records": 2}
    (item,) = first["examples"]["repeats_source"]
    assert item["split_by"] == ["ИНН, КПП"] and item["refs"] == ["ref0", "ref1"]
    assert second["verdict"] == "distinct" and not second["examples"]["repeats_source"]
    assert second["pairs"]["one_to_one"] == 1 and second["pairs"]["only_source"] == 1


def test_keys_empty_second_field_is_partial_and_not_a_sure_pair():
    _, second = profile(side(("77", "")), side(("77", "")))
    assert second["verdict"] == "gaps" and second["source"]["partial"] == 1
    assert second["pairs"] == {
        "one_to_one": 0,
        "both_sides": 1,
        "ambiguous": 0,
        "only_source": 0,
        "only_target": 0,
        "not_proven": 0,
    }
    (item,) = second["examples"]["both_sides"]  # недоказанную пару смотрят глазами
    assert item["source"]["refs"] == item["target"]["refs"] == ["ref0"]


@pytest.mark.parametrize(
    "empty",
    ["", Cell("undefined"), Cell("date", EMPTY_DATE), Cell("ref", EMPTY_UUID, TABLE)],
)
def test_keys_empty_both_sides_are_not_a_pair(empty):
    first, _ = profile(side((empty, empty)), side((empty, empty)))
    assert first["source"]["empty"] == first["target"]["empty"] == 1
    assert first["verdict"] == "gaps"
    assert not first["pairs"] or not any(first["pairs"].values())


def test_keys_missing_field_in_target_is_never_found():
    """Группа приёмника: `ИНН = ""` её не находит, а группа источника уйдёт с пустым ИНН."""
    folder, item = ("Ромашка", None), ("Ромашка", "")
    (found,) = profile(side(item), side(folder), BOTH)
    assert found["target"]["no_field"] == 1 and found["target"]["empty"] == 0
    assert found["pairs"]["only_source"] == 1 and found["pairs"]["both_sides"] == 0
    (found,) = profile(side(folder, item), side(item), BOTH)
    assert found["source"]["repeats"]["records"] == 2 and found["source"]["no_field"] == 0
    (found,) = profile(side(), side(folder, folder), BOTH)
    assert found["target"]["repeats"]["keys"] == 0 and found["verdict"] == "distinct"


def test_keys_missing_number_goes_as_zero_so_it_is_unclear():
    (found,) = profile(side((None,), (1,)), side((0,)), INN)
    assert found["source"]["unclear"] == 1 and found["pairs"]["only_target"] == 0


def test_keys_empties_of_different_kinds_have_no_pairs():
    (found,) = profile(side(("a", "")), side(("a", Cell("undefined"))), BOTH)
    assert found["pairs"] is None and found["verdict"] == "gaps"


@pytest.mark.parametrize("value", [0, Cell("boolean", "false")])
def test_keys_zero_and_false_are_values(value):
    (found,) = profile(side((value,)), side((value,)), INN)
    assert found["source"]["full"] == 1 and found["verdict"] == "distinct"


@pytest.mark.parametrize(
    ("left", "right", "same"),
    [
        ("ООО", "ооо", True),
        ("а ", "а", True),
        ("ёж", "ЁЖ", True),
        ("еж", "ёж", False),
        (" а", "а", False),
        ("01", "1", False),
    ],
)
def test_keys_compare_as_the_search_does(left, right, same):
    (found,) = profile(side((left,), (right,)), side(), INN)
    assert (found["verdict"] == "repeats") is same


@pytest.mark.parametrize("text", ["а\u00a0", "а\t", "straße", "ʼа"])
def test_keys_unchecked_characters_are_unclear_not_different(text):
    (found,) = profile(side((text,)), side(("а",)), INN)
    assert found["source"]["unclear"] == 1 and found["verdict"] == "unproven"
    assert found["pairs"]["only_target"] == 0 and found["pairs"]["not_proven"] == 1


NUMBER_DATE = Variant(("Номер", "Дата"), ("Номер", "Дата"), (0, 1), (), True)


@pytest.mark.parametrize(
    ("period", "other", "same"),
    [
        ("Год", "2026-12-31T23:59:59", True),
        ("Год", "2027-01-01T00:00:00", False),
        ("Квартал", "2026-03-31T00:00:00", True),
        ("Квартал", "2026-04-01T00:00:00", False),
        ("Месяц", "2026-02-01T00:00:00", False),
        ("День", "2026-01-15T23:00:00", True),
        ("День", "2026-01-16T00:00:00", False),
        ("Непериодический", "2020-01-16T00:00:00", True),
    ],
)
def test_keys_document_date_is_a_numbering_period(period, other, same):
    rows = [("1", Cell("date", "2026-01-15T10:00:00"))]
    target = side(("1", Cell("date", other)), period=period)
    (found,) = profile(side(*rows, period="День"), target, NUMBER_DATE)
    assert found["pairs"]["one_to_one"] == int(same)
    assert found["date_as"] == period
    (exact,) = profile(side(*rows), target, replace(NUMBER_DATE, by_period=False))
    assert exact["pairs"]["one_to_one"] == 0


def test_keys_unknown_period_proves_nothing():
    row = ("1", Cell("date", "2026-01-15T10:00:00"))
    (found,) = profile(side(row), side(row), NUMBER_DATE)
    assert found["verdict"] == "unproven" and found["source"]["unclear"] == 1


def test_keys_reference_counts_repeats_but_not_pairs():
    ref = Cell("ref", "11111111-1111-4111-8111-111111111111", TABLE)
    (found,) = profile(side((ref,), (ref,)), side((ref,), (ref,)), INN)
    assert found["pairs"] is None and found["basis"] == "stored"
    assert found["source"]["repeats"]["keys"] == 1
    assert found["verdict"] == "repeats" and found["why"][0].startswith("приёмник")
    assert any("ссылка" in reason for reason in found["why"])
    assert found["examples"]["repeats_source"][0]["key"]["ИНН"] == {
        "ref": ref.value,
        "type": TABLE,
    }


def test_keys_changed_value_makes_the_source_stored_only():
    changed = replace(INN, changed=("«ИНН»: ПКС приводит значение к длине",))
    (found,) = profile(side(("1",), ("1",)), side(("1",)), changed)
    assert found["pairs"] is None and found["verdict"] == "unproven"
    assert found["basis"] == "stored" and found["source"]["repeats"]["keys"] == 1
    (found,) = profile(side(("1",)), side(("1",), ("1",)), changed)
    assert found["verdict"] == "repeats"  # хранимое в приёмнике поиск видит как есть


@pytest.mark.parametrize(
    "target",
    [
        side(("1",), ("1",), unlimited=frozenset({0})),
        side(("1",), ("1",), probes=(False, *ANSWERS[1:])),
    ],
)
def test_keys_other_comparison_in_the_base_proves_nothing(target):
    (found,) = profile(side(("1",), ("1",)), target, INN)
    assert found["verdict"] == "unproven" and found["pairs"] is None


def test_keys_different_kinds_have_no_pairs_but_keep_repeats():
    (found,) = profile(side(("1",), ("1",)), side((1,)), INN)
    assert found["pairs"] is None and found["verdict"] == "repeats"
    assert any("число и строка" in r or "строка и число" in r for r in found["why"])


def test_keys_base_counted_other_number_of_keys():
    (found,) = profile(side(("1",), ("2",), distinct=(1,)), side(), INN)
    assert found["verdict"] == "unproven" and found["pairs"] is None
    (found,) = profile(side(("1",), ("2",), distinct=(2,)), side(), INN)
    assert found["verdict"] == "distinct"


def test_keys_repeat_refuted_by_the_base_is_not_proven():
    """Число базы опровергает повторы своей стороны; другую сторону не трогает."""
    (found,) = profile(side(("1",), ("1",), distinct=(2,)), side(("1",)), INN)
    assert (found["verdict"], found["basis"], found["pairs"]) == ("unproven", "stored", None)
    (found,) = profile(side(("1",), distinct=(2,)), side(("1",), ("1",)), INN)
    assert found["verdict"] == "repeats" and found["why"][0].startswith("приёмник")


@pytest.mark.parametrize(
    ("limit", "source", "target"),
    [
        ({}, True, True),
        ({"changed": ("«КПП»: значение меняет обработчик",)}, False, True),
        ({"control": (3, 2)}, False, True),
        ({"control": (2, 3)}, True, False),
        ({"unlimited": frozenset({1})}, False, False),
        ({"probes": (False, *ANSWERS[1:])}, False, False),
    ],
)
def test_keys_split_by_names_only_proven_variants(limit, source, target):
    """Предел второго варианта × сторона повтора: что вариант не доказал, того не обещает."""
    rows = (("a", "1"), ("a", "2"))
    own, other = limit.get("control", (2, 2))
    left = side(*rows, distinct=(1, own))
    right = side(
        *rows,
        distinct=(1, other),
        **{k: v for k, v in limit.items() if k in ("unlimited", "probes")},
    )
    both = replace(BOTH, changed=limit.get("changed", ()))
    first, _ = profile(left, right, INN, both)
    for name, proven in (("repeats_source", source), ("repeats_target", target)):
        (found,) = first["examples"][name]
        assert found["split_by"] == (["ИНН, КПП"] if proven else [])


def test_keys_no_records():
    (found,) = profile(side(), side(), INN)
    assert found["verdict"] == "no_data"


@pytest.mark.parametrize("partial", [{"total": 5}, {"filtered": True}])
def test_keys_partial_read_keeps_repeats_and_never_says_unique(partial):
    (found,) = profile(side(("1",), ("1",), **partial), side(), INN)
    assert found["verdict"] == "repeats"
    (found,) = profile(side(("1",), **partial), side(("2",)), INN)
    assert found["verdict"] == "unproven"
    assert found["pairs"]["only_target"] == 0 and found["pairs"]["only_source"] == 1


# --- keys: перебор


def _expected(source, target, whole) -> tuple[dict, str]:
    """То же решение, посчитанное сравнением каждого с каждым: без групп и словарей."""
    counts = Counter()
    both = [*source, *target]
    for n, key in enumerate(both):
        if not any(key) or any(key == seen for seen in both[:n]):
            continue
        left = sum(1 for other in source if other == key)
        right = sum(1 for other in target if other == key)
        if left and right:
            if left + right > 2:
                counts["ambiguous"] += 1
            else:
                counts["one_to_one" if all(key) and all(whole) else "both_sides"] += 1
        elif left:
            counts["only_source" if whole[1] else "not_proven"] += 1
        else:
            counts["only_target" if whole[0] else "not_proven"] += 1

    def repeated(rows):
        return any(any(rows[i]) and rows[i] == rows[j] for i in range(len(rows)) for j in range(i))

    if not both:
        return counts, "no_data"
    if repeated(source) or repeated(target):
        return counts, "repeats"
    if not all(all(key) for key in both):
        return counts, "gaps"
    return counts, "distinct" if all(whole) else "unproven"


def test_keys_exhaustive():
    """До трёх записей с каждой стороны, два поля, пустоты, полнота сторон."""
    records = list(product(("", "a", "b"), ("", "x")))
    sides = [rows for n in range(4) for rows in combinations_with_replacement(records, n)]
    seen = Counter()
    for source, target in product(sides, sides):
        for whole in product((True, False), repeat=2):
            left, right = (
                side(*rows, total=len(rows) + (0 if full else 1))
                for rows, full in zip((source, target), whole, strict=True)
            )
            (found,) = profile(left, right, BOTH)
            counts, verdict = _expected(source, target, whole)
            assert found["verdict"] == verdict, (source, target, whole)
            assert {k: v for k, v in found["pairs"].items() if v} == dict(counts)
            for name, rows in (("source", source), ("target", target)):
                view = found[name]
                assert view["full"] == sum(1 for row in rows if all(row))
                assert view["empty"] == sum(1 for row in rows if not any(row))
                assert view["full"] + view["partial"] + view["empty"] == len(rows)
            seen[verdict] += 1
    assert set(seen) == {"no_data", "repeats", "gaps", "distinct", "unproven"}


def test_keys_exhaustive_order_does_not_matter():
    """Порядок записей, регистр и пробел в конце не меняют чисел."""
    rng = random.Random(1)
    values = ["", " ", "a", "A", "a  ", "b"]
    for _ in range(2000):
        rows = [[(rng.choice(values), rng.choice(values)) for _ in range(4)] for _ in range(2)]
        found = profile(side(*rows[0]), side(*rows[1]))
        plain = [[tuple(v.strip().lower() for v in row) for row in part] for part in rows]
        for part in plain:
            rng.shuffle(part)
        other = profile(side(*plain[0]), side(*plain[1]))
        for one, two in zip(found, other, strict=True):
            for name in ("verdict", "source", "target", "pairs"):
                assert one[name] == two[name], rows


# --- keys: правило


def searched(tmp_path, *properties, **kwargs) -> dict:
    found = plan(tmp_path, *properties, **kwargs).search
    assert found is not None
    return found


def plan(tmp_path, *properties, keys=(("ИНН",), ("ИНН", "КПП")), extra="", names=None, **kwargs):
    rules = read_rules(tmp_path, pko("К", AGENT, AGENT, *properties, extra=extra), **kwargs)
    return key_plan(rules, "К", None, [list(key) for key in keys], names)


def test_keys_rule_gives_target_names(tmp_path):
    found = plan(tmp_path, search("ИНН", "КодПоЕГРН"), pks("КПП"))
    assert found.fields == (["ИНН", "КПП"], ["КодПоЕГРН", "КПП"])
    assert found.variants[1].target == ("КодПоЕГРН", "КПП") and not found.variants[1].changed
    assert (found.search or {})["fields"] == ["КодПоЕГРН"]


@pytest.mark.parametrize(
    ("extra", "ways", "reaches"),
    [("", ["fields"], True), (SYNC, ["uuid"], False), (SYNC + PROCEED, ["uuid", "fields"], True)],
)
def test_keys_search_ways(tmp_path, extra, ways, reaches):
    found = searched(tmp_path, search("ИНН"), pks("КПП"), extra=extra)
    assert found["ways"] == ways and found["reaches_fields"] is reaches


def test_keys_search_algorithm_and_handlers_are_named(tmp_path):
    found = searched(
        tmp_path,
        search("ИНН"),
        pks("КПП"),
        extra=SEQUENCE + tag("ПередВыгрузкой", "А = 1;"),
        events=tag("ПередКонвертациейОбъекта", "Б = 1;"),
    )
    assert "algorithm" in found
    assert found["handlers"] == ["ПередВыгрузкой", "ПередКонвертациейОбъекта (общий)"]


@pytest.mark.parametrize(
    ("rule", "word"),
    [
        (search("ИНН", extra=tag("ПередВыгрузкой", "Отказ = Ложь;")), "обработчик"),
        (search("ИНН", extra=tag("ПриводитьКДлине", "10")), "длине"),
        (search("ИНН", extra=tag("КодПравилаКонвертации", "Виды")), "переводит ПКО «Виды»"),
        (search("ИНН") + pks("Код", "ИНН"), "несколько"),
        (pks("Код", "ИНН"), "из «Код»"),
        ("", "ни одна ПКС"),
    ],
)
def test_keys_changed_field_is_named(tmp_path, rule, word):
    found = plan(tmp_path, rule, pks("КПП"), names={"ИНН": "ИНН"})
    assert word in " ".join(found.variants[0].changed)


def test_keys_field_without_a_rule_needs_names(tmp_path):
    with pytest.raises(ValueError, match="names"):
        plan(tmp_path, search("ИНН"))


@pytest.mark.parametrize(("flag", "by_period"), [("", True), ("true", False)])
def test_keys_document_by_number_and_date(tmp_path, flag, by_period):
    doc = "ДокументСсылка.Счет"
    extra = tag("ПоискПоДатеНаРавенство", flag) if flag else ""
    rules = read_rules(
        tmp_path, pko("С", doc, doc, search("Номер"), search("Дата", extra=extra), pks("Сумма"))
    )
    found = key_plan(rules, "С", None, [["Номер", "Дата"], ["Номер", "Дата", "Сумма"]], None)
    assert [v.by_period for v in found.variants] == [by_period, False]


@pytest.mark.parametrize(
    "keys",
    [
        None,
        [["ИНН"]],
        [["ИНН"], []],
        [["ИНН"], ["ИНН", "инн"]],
        [["ИНН", "КПП"], ["кпп", "инн"]],
        [["ИНН"], ["КПП КАК А"]],
        [["ИНН"], "КПП"],
        [["ИНН"], ["КПП;"]],
        [["ИНН"]] * 11,
    ],
)
def test_keys_bad_lists_are_refused(keys):
    with pytest.raises(ValueError, match="keys"):
        key_plan(None, None, [TABLE, TABLE], keys, None)


def test_keys_bad_objects_and_names():
    good = [["ИНН"], ["КПП"]]
    for objects in ([TABLE], [TABLE, "РегистрСведений.Х"], [TABLE, "Справочник.Х КАК Т"], "х"):
        with pytest.raises(ValueError, match="objects"):
            key_plan(None, None, objects, good, None)
    for names in ({"Код": "Код"}, {"ИНН": "а б"}, ["ИНН"]):
        with pytest.raises(ValueError, match="names"):
            key_plan(None, None, [TABLE, TABLE], good, names)


# --- keys: код и разбор ответа


def answer(rows, *, total=None, variants=2, **changes) -> dict:
    return {
        "columns": ["С", "П", "Ф0", "Ф1"],
        "count": len(rows),
        "rows": [
            [[0, f"{n:08d}-0000-4000-8000-000000000000"], "bfalse", f"s{a}", f"s{b}"]
            for n, (a, b) in enumerate(rows)
        ],
        "types": [TABLE],
        "refs": {},
        "read_at": "2027-01-02T10:00:00",
        "total": len(rows) if total is None else total,
        "unlimited": [],
        "distinct": [None] * variants,
        "probes": list(ANSWERS),
        "period": "",
    } | changes


def test_keys_code_only_reads_and_asks_no_presentations():
    code = keys_code(TABLE, ["ИНН", "Владелец.Код"], [[0], [0, 1]], "НЕ Т.ЭтоГруппа", 50)
    assert not WRITES.search(code) and not any(mark in code for mark in ("\r", "\n", "//"))
    assert "Представление" not in code.replace("ПодробноеПредставлениеОшибки", "")
    assert "ПЕРВЫЕ 50" in code and "Т.Владелец.Код КАК Ф1" in code
    assert code.count("НЕ Т.ЭтоГруппа") == 4


@pytest.mark.parametrize(
    "spoil",
    [
        {"total": 3},
        {"count": 1},
        {"columns": ["С", "П", "Ф0"]},
        {"unlimited": ["Ф9"]},
        {"distinct": [1]},
        {"distinct": ["1", None]},
        {"probes": [True]},
        {"probes": [1] * len(PROBES)},
        {"period": None},
    ],
)
def test_keys_damaged_answer_is_an_error(spoil):
    data = answer([("1", "2"), ("3", "4")])
    assert parse_keys(data, 2, 2, 50).total == 2
    with pytest.raises(LiveParseError):
        parse_keys(data | spoil, 2, 2, 50)


def test_keys_over_the_limit_keeps_read_rows():
    found = parse_keys(answer([("1", "2"), ("3", "4")], total=9), 2, 2, 2)
    assert len(found.rows) == 2 and not found.complete


# --- общее правило поиска


def test_probes_match_the_shared_rule():
    for left, right, same in PROBES:
        assert (same_text(left) == same_text(right)) is same and ordinary(left + right)
    assert period_of("2026-05-01T00:00:00", "Неделя") is None


# --- rules


def pvd(code: str, source: str, *, off: bool = False) -> str:
    flag = ' Отключить="true"' if off else ""
    return f"<Правило{flag}>{tag('Код', code)}{tag('ОбъектВыборки', source)}</Правило>"


def rules_file(tmp_path, exports=(), conversions=(), algorithm=""):
    path = write_rules(tmp_path / "rules.xml", *conversions)
    text = path.read_text(encoding="utf-8")
    tail = tag("ПравилаВыгрузкиДанных", "".join(exports))
    if algorithm:
        tail += f'<Алгоритмы><Алгоритм Имя="А">{tag("Текст", algorithm)}</Алгоритм></Алгоритмы>'
    path.write_text(text.replace("</ПравилаОбмена>", tail + "</ПравилаОбмена>"), "utf-8")
    return path


def load(path) -> ExchangeRules:
    rules = load_rules(path)
    assert isinstance(rules, ExchangeRules)
    return rules


def row(name, *, ordinary=True, any=True, status="read", reason="", count=None, service=None):
    return {
        "object": name,
        "status": status,
        "ordinary": ordinary,
        "any": any,
        "reason": reason,
        "count": count,
        "service": service,
    }


@pytest.mark.parametrize(
    ("export", "conversion", "section"),
    [
        ("on", True, "export_rule"),
        ("on", False, "export_rule"),
        ("both", True, "export_rule"),
        ("off", True, "disabled_rule"),
        ("off", False, "disabled_rule"),
        ("", True, "conversion_only"),
        ("", False, "no_rule"),
    ],
)
@pytest.mark.parametrize("data", ["filled", "service", "empty", "unread", "missing"])
def test_rules_table(tmp_path, export, conversion, section, data):
    exports = {
        "on": [pvd("В", AGENT)],
        "off": [pvd("В", AGENT, off=True)],
        "both": [pvd("В", AGENT, off=True), pvd("В2", AGENT)],
        "": [],
    }[export]
    rules = load(rules_file(tmp_path, exports, [pko("К", AGENT, AGENT)] if conversion else []))
    record = {
        "filled": row(TABLE),
        "service": row(TABLE, ordinary=False),
        "empty": row(TABLE, ordinary=False, any=False),
        "unread": row(TABLE, ordinary=False, any=False, status="unread", reason="нет прав"),
        "missing": row(TABLE, ordinary=False, any=False, status="missing"),
    }[data]
    sections, other = coverage(rule_tables(rules), [record], [TABLE])
    filled = {name: items for name, items in sections.items() if items}
    if data in ("unread", "missing"):
        expected = data
    elif data == "empty":
        expected = "empty_source" if section != "no_rule" else None
    else:
        expected = section
    assert list(filled) == ([expected] if expected else [])
    assert other["empty_without_rule"] == int(expected is None)
    if expected:
        (item,) = filled[expected]
        assert item["in_plan"] is True
        assert item.get("only_service", False) is (data == "service")
        if section == "disabled_rule":
            assert item["pko"] == (["К"] if conversion else [])


def test_rules_constants_registers_and_simple_sources(tmp_path):
    rules = load(
        rules_file(
            tmp_path,
            [pvd("К", "КонстантыНабор"), pvd("Р", "РегистрСведенийЗапись.Курсы")],
            [pko("П", "ПеречислениеСсылка.Вид", "ПеречислениеСсылка.Вид"), pko("С", "Строка", "")],
        )
    )
    tables = rule_tables(rules)
    assert tables.not_tables == 2
    assert list(tables.names.values()) == ["КонстантыНабор", "РегистрСведений.Курсы"]
    mapping = "РегистрСведений.СоответствияОбъектовИнформационныхБаз"
    sections, other = coverage(
        tables, [row("Константа.Валюта"), row(mapping), row("РегистрСведений.Курсы")], []
    )
    assert [item["object"] for item in sections["export_rule"]] == [
        "Константа.Валюта",
        "РегистрСведений.Курсы",
    ]
    assert sections["no_rule"] == [] and other["sent_without_rule"] == 1


@pytest.mark.parametrize("plan", [None, ["Константа.Валюта"]])
@pytest.mark.parametrize(
    ("off", "conversion", "section"),
    [
        (False, False, "export_rule"),
        (True, False, "disabled_rule"),
        (True, True, "disabled_rule"),
        (None, True, "conversion_only"),
        (None, False, "no_rule"),
    ],
)
def test_rules_set_of_constants_is_one_object(tmp_path, off, conversion, section, plan):
    """Включённое, отключённое, только ПКО, без правила × с планом и без него."""
    rules = load(
        rules_file(
            tmp_path,
            [] if off is None else [pvd("К", "КонстантыНабор", off=off)],
            [pko("П", "КонстантыНабор", "КонстантыНабор")] if conversion else [],
        )
    )
    tables = rule_tables(rules)
    asked = sorted(tables.names.values())
    assert asked == ([] if section == "no_rule" else ["КонстантыНабор"])
    rows = [row(name) for name in [*asked, *(plan or [])]]
    sections, _ = coverage(tables, rows, plan)
    found = {name: [item["object"] for item in items] for name, items in sections.items() if items}
    assert found == ({section: sorted(row["object"] for row in rows)} if rows else {})
    assert all(
        item.get("pko", []) == ["П"] * conversion for items in sections.values() for item in items
    )


@pytest.mark.parametrize("status", ["unread", "missing"])
def test_rules_refused_mapping_register_is_not_hidden(tmp_path, status):
    mapping = "РегистрСведений.СоответствияОбъектовИнформационныхБаз"
    tables = rule_tables(load(rules_file(tmp_path, [], [])))
    refused = row(mapping) | {"status": status, "reason": "нет прав"}
    sections, other = coverage(tables, [refused], [mapping])
    assert sections[status][0]["reason"] == "нет прав" and other["sent_without_rule"] == 0


@pytest.mark.parametrize(
    ("name", "table"),
    [
        (AGENT, TABLE),
        ("РегистрНакопленияНаборЗаписей.Х", "РегистрНакопления.Х"),
        ("РегистрСведенийЗапись.Х", "РегистрСведений.Х"),
        ("КонстантаМенеджерЗначения.Х", "Константа.Х"),
        ("ПеречислениеСсылка.Х", ""),
        ("Строка", ""),
        ("", ""),
        ("СправочникСсылка.Х;У", ""),
    ],
)
def test_rules_table_names(name, table):
    assert table_of(name) == table


def test_rules_code_only_reads():
    for count in (False, True):
        code = coverage_code([TABLE], "План", count)
        assert not WRITES.search(code) and not any(m in code for m in ("\r", "\n", "//"))
        assert ("service = " in code) is count


# --- инструмент целиком


class Base:
    def __init__(self, data):
        self.data, self.codes = data, []

    def execute(self, code: str) -> str:
        assert not any(mark in code for mark in ("\r", "\n", "//"))
        self.codes.append(code)
        return "OK " + json.dumps(self.data, ensure_ascii=False)


def connect(service, source, target=None):
    service.live_access_factory = lambda access: source if "/bp" in access.url else target


def test_rules_tool(live_service, tmp_path):
    path = rules_file(
        tmp_path / "workspace",
        [pvd("В", AGENT)],
        [pko("К", AGENT, AGENT), pko("С", "СправочникСсылка.Страны", "СправочникСсылка.Страны")],
        algorithm="Выборка = Справочники.Склады.Выбрать();",
    )
    opened = live_service.rules_open(str(path))["project_id"]
    content = [TABLE, "Справочник.Склады", "Справочник.Банки"]
    rows = [row(name) for name in (*content, "Справочник.Страны")]
    base = Base({"rows": rows, "content": content, "read_at": "2027-01-02T10:00:00"})
    connect(live_service, base)
    found = live_service.live_data_profile("bp.dev", "rules", rules_id=opened, plan="План")
    items = {item["object"]: item for item in found["no_rule"]["items"]}
    assert list(items) == ["Справочник.Банки", "Справочник.Склады"]
    assert "mentioned_in" not in items["Справочник.Банки"]
    assert items["Справочник.Склады"]["mentions"] == 1
    assert found["conversion_only"]["items"][0]["in_plan"] is False

    connect(live_service, Base(base.data | {"rows": [row(name, any=False) for name in content]}))
    found = live_service.live_data_profile("bp.dev", "rules", rules_id=opened, plan="План")
    assert [item["object"] for item in found["empty_source"]["items"]] == [TABLE]
    assert not re.search(r"отключите|исправ", json.dumps(found, ensure_ascii=False))

    connect(live_service, Base(base.data | {"content": []}))
    found = live_service.live_data_profile("bp.dev", "rules", rules_id=opened)
    assert found["no_rule"] is None and any("plan не передан" in note for note in found["notes"])


@pytest.mark.parametrize("head", ["Чтение запрещено", "Длинная причина " * 20])
def test_unread_reason_is_whole_in_the_report_and_marked_in_the_answer(
    live_service, tmp_path, head
):
    """Проверяется ответ инструмента: пометку мог бы обрезать и следующий за показом шаг."""
    reason = f"{head.strip()}\nЕсли используется разделение данных, укажите область"
    path = rules_file(tmp_path / "workspace", [], [])
    opened = live_service.rules_open(str(path))["project_id"]
    rows = [row(TABLE, status="unread", reason=reason)]
    connect(
        live_service, Base({"rows": rows, "content": [TABLE], "read_at": "2027-01-02T10:00:00"})
    )
    found = live_service.live_data_profile("bp.dev", "rules", rules_id=opened, plan="План")
    shown = found["unread"]["items"][0]["reason"]
    assert shown.startswith(head[:200]) and "укажите область" not in shown
    count = 1 if len(head) < 300 else 2
    assert shown.endswith(
        f" (показана не вся причина, строк не показано: {count}; полный текст — в отчёте)"
    )
    report = next((live_service.workspace.root / ".live").glob("*/profile.json"))
    assert json.loads(report.read_text(encoding="utf-8"))["unread"][0]["reason"] == reason


def test_keys_tool(live_service):
    source = Base(answer([("77", "1"), ("77", "2")]))
    target = Base(answer([("77", "1")]))
    connect(live_service, source, target)
    found = live_service.live_data_profile(
        "bp.dev",
        "keys",
        target="do.dev",
        objects=[TABLE, TABLE],
        keys=[["ИНН"], ["ИНН", "КПП"]],
    )
    assert [v["verdict"] for v in found["variants"]] == ["repeats", "distinct"]
    assert found["search"] is None and any("правило не передано" in n for n in found["notes"])
    notes = " ".join(found["notes"])
    assert "среди прочитанных записей на момент чтения, а не на будущее" in notes
    assert "обмен взял бы первую запись приёмника, у которой они тоже пусты" in notes
    report = next((live_service.workspace.root / ".live").glob("*/profile.json"))
    assert json.loads(report.read_text(encoding="utf-8"))["variants"][0]["pairs"]["ambiguous"] == 1

    found = live_service.live_data_profile(
        "bp.dev",
        "keys",
        target="do.dev",
        objects=[TABLE, TABLE],
        keys=[["ИНН", "КПП"], ["КПП"]],
        source_where="Т.ИНН <> 1",
    )
    assert found["source"]["complete"] is False and found["target"]["complete"] is True
    assert [v["verdict"] for v in found["variants"]] == ["unproven", "unproven"]
    assert "Т.ИНН <> 1" in source.codes[-1] and "Т.ИНН <> 1" not in target.codes[-1]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"scope": "x"},
        {"scope": "rules"},
        {"scope": "rules", "rules_id": "r", "pko": "К"},
        {"scope": "keys"},
        {"scope": "keys", "target": "do.dev"},
        {"scope": "keys", "target": "do.dev", "pko": "К"},
        {"scope": "keys", "target": "do.dev", "objects": [TABLE, TABLE], "plan": "П"},
        {"scope": "keys", "target": "do.dev", "objects": [TABLE, TABLE], "rules_id": "r"},
        {"scope": "keys", "target": "do.dev", "objects": [TABLE, TABLE], "max_rows": 0},
        {"scope": "keys", "target": "bp.dev", "objects": [TABLE, TABLE], "keys": [["А"], ["Б"]]},
        {"scope": "keys", "target": "do.prod", "objects": [TABLE, TABLE], "keys": [["А"], ["Б"]]},
    ],
)
def test_bad_calls_are_refused_before_the_bases(live_service, kwargs):
    base = Base({})
    connect(live_service, base, base)
    with pytest.raises(Exception) as error:
        live_service.live_data_profile("bp.dev", **kwargs)
    assert not isinstance(error.value, LiveStageError | TypeError) and not base.codes


def test_server_never_names_a_cause():
    found = profile(side(("1", "")), side(("1", "2")))
    assert not re.search(r"причин|cause|исправ|отключит", json.dumps(found, ensure_ascii=False))
