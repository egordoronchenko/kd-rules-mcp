"""Сверка выборок: код чтения, разбор ответа, сравнение значений и запросы по ПКО."""

import re
from pathlib import Path

import pytest

from kd_rules_mcp.errors import LiveParseError, LiveStageError
from kd_rules_mcp.kd2.model import ExchangeRules
from kd_rules_mcp.kd2.rules_io import load_rules
from kd_rules_mcp.live.codegen.compare import rows_code
from kd_rules_mcp.live.compare import EnumRule, EnumRules, compare_sides, parse_side
from kd_rules_mcp.live.compare_rules import pko_queries

A, B, C = (f"{digit * 8}-0000-0000-0000-000000000000" for digit in "abc")
ZERO = "00000000-0000-0000-0000-000000000000"
TYPES = ["Справочник.Контрагенты", "Перечисление.Виды"]


def side(columns, *rows, refs=None, count=None, max_rows=100, types=None):
    """Выборка, как её отдаёт код базы; `refs` — существующие объекты с представлением."""
    return parse_side(
        {
            "columns": list(columns),
            "count": len(rows) if count is None else count,
            "rows": [list(row) for row in rows],
            "types": types or TYPES,
            "refs": {"0": {A: "Альфа", B: "Бета"} if refs is None else refs},
            "read_at": "2026-12-22T10:00:00",
        },
        max_rows,
    )


def one(left, right, **kwargs):
    """Единственное поле единственной общей строки."""
    refs = kwargs.pop("target_refs", None)
    result = compare_sides(
        side("КП", ["s1", left]), side("КП", ["s1", right], refs=refs), ["К"], **kwargs
    )
    found = result.rows[0]["fields"]["П"] if result.rows else None
    return result.verdict, (found["status"], found["reason"]) if found else None


# --- Код для базы ---------------------------------------------------------------------------


def test_code_only_reads_and_is_one_line():
    code = rows_code(
        'ВЫБРАТЬ 1 КАК А // Записать()\nГДЕ "x" = &П',
        {"П": 'я"; Документ.Записать(); //', "С": [{"type": "Дата", "value": "2026-01-01"}, 5]},
        10,
    )
    assert not any(mark in code for mark in ("\r", "\n", "//"))
    # Значения и текст запроса — только внутри строковых литералов.
    outside = re.sub(r'"(?:[^"]|"")*"', '""', code)
    assert not re.search(
        r"\b(?:Записать|Удалить|НачатьТранзакцию|УстановитьПометкуУдаления|УдалитьФайлы)\b", outside
    )
    assert "Если Всего <= 10 Тогда" in code
    assert "ТипЗаписиЗапроса.ДетальнаяЗапись" in code
    assert "Не БизнесПроцессы.ТипВсеСсылки().СодержитТип(Т)" in code  # точка маршрута — не ссылка
    assert 'XMLЗначение(Тип(("Число")), ("5"))' in code


@pytest.mark.parametrize(
    ("params", "text"),
    [({"П": []}, "пустой список"), ({"П": {"x": 1}}, "params.П"), ({"П П": 1}, "неверное имя")],
)
def test_code_rejects_bad_parameters(params, text):
    with pytest.raises(ValueError, match=text):
        rows_code("ВЫБРАТЬ 1", params, 10)


# --- Разбор ---------------------------------------------------------------------------------


def test_lost_rows_are_parse_error():
    """Строк меньше, чем насчитала база: иначе вышло бы ложное «нет в приёмнике»."""
    with pytest.raises(LiveParseError):
        side("К", ["s1"], count=2)


@pytest.mark.parametrize("cell", ["", "q1", "nабв", [5, A], [0], [True, A], 1, None])
def test_broken_cell_is_parse_error(cell):
    with pytest.raises(LiveParseError):
        side("К", [cell])


# --- Значения -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("n5", "n5.00"),
        ("sабв  ", "sабв"),
        ("z", "s"),
        ("u", [0, ZERO]),
        ("d0001-01-01T00:00:00", "z"),
        ([1, ""], "u"),
        ([0, A], [0, A.upper()]),
        ([1, "Начисление"], [1, "Начисление"]),
    ],
)
def test_equal_values(left, right):
    assert one(left, right) == ("match", None)


@pytest.mark.parametrize(
    ("left", "right", "reason"),
    [
        ("n5", "s5", "type"),
        ("n0", "z", "target_empty"),
        ("bfalse", "u", "target_empty"),
        ("s", "sа", "source_empty"),
        ("sабвг", "sаб", "truncated"),
        ("sа", "sА", "value"),
        ("btrue", "bfalse", "value"),
        ([0, A], [0, B], "value"),
        ([1, "Один"], [1, "Два"], "value"),
    ],
)
def test_different_values(left, right, reason):
    assert one(left, right) == ("differences", ("different", reason))


def test_broken_target_reference_is_not_equal():
    """UUID совпал, но объекта в приёмнике нет: молчаливое «равно» скрыло бы потерю."""
    assert one([0, A], [0, A], target_refs={}) == (
        "differences",
        ("different", "target_missing"),
    )


def test_broken_reference_in_key_is_not_match():
    rows = [[0, A], "n1"]
    result = compare_sides(side("КП", rows), side("КП", rows, refs={}), ["К"])
    assert result.verdict == "differences"
    assert result.rows[0]["fields"]["К"]["reason"] == "target_missing"
    both = compare_sides(side("КП", rows, refs={}), side("КП", rows, refs={}), ["К"])
    assert both.verdict == "uncertain" and both.by_field["К"]["uncertain"] == 1


def test_different_references_broken_in_both_bases_are_different():
    result = compare_sides(
        side("КП", ["s1", [0, A]], refs={}), side("КП", ["s1", [0, B]], refs={}), ["К"]
    )
    assert result.rows[0]["fields"]["П"]["status"] == "different"


def _explicit(values, *, to_enum=True, source_type="Перечисление.Виды"):
    """Явное правило колонки «П» или «К»: имя источника → имя приёмника."""
    rule = EnumRule(
        {name.casefold(): target for name, target in values.items()}, to_enum, source_type
    )
    return EnumRules(True, rule, {})


def test_key_translated_to_empty_is_counted_as_empty():
    enums = {"к": _explicit({"Один": ""})}
    result = compare_sides(side("К", [[1, "Один"]]), side("К", ["u"]), ["К"], enums=enums)
    assert result.verdict == "uncertain" and result.only_source == []
    assert result.counts["empty_key_source"] == 1


def test_other_type_with_equal_value_is_reported():
    kinds = ["Справочник.Организации", "Перечисление.Виды"]
    result = compare_sides(
        side("КП", ["s1", [0, A]]), side("КП", ["s1", [0, A]], types=kinds), ["К"]
    )
    assert result.other_types == {"П": ["Справочник.Контрагенты → Справочник.Организации"]}


@pytest.mark.parametrize("text", ["а\n\t", "а\u00a0"])
def test_only_spaces_are_trimmed(text):
    assert one("s" + text, "sа")[0] == "differences"


def test_namesake_reference_is_uncertain():
    assert one([0, A], [0, C], target_refs={C: "Альфа"}) == (
        "uncertain",
        ("uncertain", "same_name"),
    )


def test_uncomparable_value_is_uncertain():
    assert one("xХранилищеЗначения", "xХранилищеЗначения")[0] == "uncertain"


def test_enum_translated_by_rules():
    enums = {"п": _explicit({"Один": "Первый"})}
    assert one([1, "Один"], [1, "Первый"], enums=enums) == ("match", None)
    assert one([1, "Один"], [1, "Один"], enums=enums)[0] == "differences"
    nothing = {"п": _explicit({"Один": ""})}
    assert one([1, "Один"], "u", enums=nothing) == ("match", None)
    assert one([1, "Один"], [1, "Один"], enums=nothing)[0] == "differences"
    last = {"п": _explicit({"Один": "Иной"})}
    assert one([1, "Один"], [1, "Иной"], enums=last) == ("match", None)


# --- Строки и ключ --------------------------------------------------------------------------


def test_missing_extra_and_changed_rows():
    result = compare_sides(
        side("КП", ["s1", "n1"], ["s2", "n2"], ["s3", "n3"]),
        side("пк", ["n1", "s1"], ["n9", "s3"], ["n4", "s4"]),
        ["К"],
    )
    assert result.verdict == "differences"
    assert result.only_source == [{"К": "2"}] and result.only_target == [{"К": "4"}]
    assert [row["key"] for row in result.rows] == [{"К": "3"}]
    assert result.counts["compared"] == 2 and result.counts["equal"] == 1


def test_duplicate_key_is_not_compared():
    result = compare_sides(side("КП", ["s1", "n1"]), side("КП", ["s1", "n1"], ["s1", "n1"]), ["К"])
    assert result.verdict == "differences"
    assert result.duplicates == [{"key": {"К": "1"}, "source": 1, "target": 2}]
    assert result.counts["compared"] == 0


def test_empty_key_does_not_match():
    rows = ["s1", "n1"], ["s", "n1"]
    result = compare_sides(side("КП", *rows), side("КП", *rows), ["К"])
    assert result.verdict == "uncertain" and result.counts["empty_key_source"] == 1


def test_key_of_other_kind_and_unpaired_column_are_errors():
    with pytest.raises(LiveStageError, match="разного типа"):
        compare_sides(side("К", ["s1"]), side("К", ["n1"]), ["К"])
    with pytest.raises(LiveStageError, match="только в одном запросе: п"):
        compare_sides(side("КП", ["s1", "n1"]), side("К", ["s1"]), ["К"])
    with pytest.raises(LiveStageError, match="нет колонки «П» в запросе приёмника"):
        compare_sides(side("КП", ["s1", "n1"]), side("К", ["s1"]), ["К"], ["П"])
    allowed = compare_sides(side("КП", ["s1", "n1"]), side("К", ["s1"]), ["К"], [])
    assert allowed.verdict == "match" and allowed.fields == []


def test_enum_key_without_translation_is_not_match():
    """Нет перевода — ключ идёт своим именем, равенство ключа проверяет обычная сверка."""
    enums = {"к": EnumRules(True, None, {})}
    result = compare_sides(side("К", [[1, "Один"]]), side("К", [[1, "Один"]]), ["К"], enums=enums)
    assert result.verdict == "uncertain"
    assert result.rows[0]["fields"]["К"] == {
        "status": "uncertain",
        "reason": "no_rule",
        "source": {"enum": "Один", "type": "Перечисление.Виды"},
        "target": {"enum": "Один", "type": "Перечисление.Виды"},
    }


def test_incomplete_empty_and_doubtful_are_not_match():
    full = side("К", ["s1"])
    cut = compare_sides(side("К", count=500), full, ["К"])
    assert cut.verdict == "incomplete" and "500" in cut.reasons[0] and not cut.only_target
    assert compare_sides(side("К"), side("К"), ["К"]).verdict == "empty"
    assert compare_sides(full, full, ["К"], doubts=["часть"]).verdict == "uncertain"


def test_row_without_pair_when_other_side_is_empty():
    result = compare_sides(side("К", ["s1"]), side("К"), ["К"])
    assert result.verdict == "differences" and len(result.only_source) == 1


# --- Запросы по ПКО -------------------------------------------------------------------------


def _rules(tmp_path: Path, pko: str, properties: str = "", values: str = "") -> ExchangeRules:
    path = tmp_path / "rules.xml"
    path.write_text(
        f"""<ПравилаОбмена><ВерсияФормата>2.01</ВерсияФормата>
<Источник>А</Источник><Приемник>Б</Приемник>
<ПравилаКонвертацииОбъектов><Правило><Код>П</Код>{pko}
<Свойства>{properties}</Свойства><Значения>{values}</Значения></Правило>
</ПравилаКонвертацииОбъектов></ПравилаОбмена>""",
        encoding="utf-8",
    )
    rules = load_rules(path)
    assert isinstance(rules, ExchangeRules)
    return rules


CATALOG = "<Источник>СправочникСсылка.Валюты</Источник><Приемник>СправочникСсылка.Деньги</Приемник>"
BY_ID = "<СинхронизироватьПоИдентификатору>true</СинхронизироватьПоИдентификатору>" + CATALOG


def _pks(source: str, target: str, extra: str = "", attrs: str = "") -> str:
    return (
        f'<Свойство {attrs}><Источник Имя="{source}" Вид="Реквизит"/>'
        f'<Приемник Имя="{target}" Вид="Реквизит"/>{extra}</Свойство>'
    )


def test_pko_queries_and_skipped(tmp_path):
    properties = (
        _pks("Код", "Номер")
        + _pks("А", "Б", "<ПриВыгрузке>Значение = 1;</ПриВыгрузке>")
        + _pks("", "Пустой")
        + _pks("В", "")
        + _pks("Г", "Выключен", attrs='Отключить="true"')
        + '<Группа><Приемник Имя="Строки" Вид="ТабличнаяЧасть"/>'
        + _pks("Сумма", "Сумма")
        + "</Группа><Группа><Наименование>Просто</Наименование>"
        + _pks("ИНН", "Налоговый")
        + "</Группа>"
    )
    built = pko_queries(_rules(tmp_path, BY_ID, properties), "П", "Т.Код > &К", None)
    assert built.source == (
        "ВЫБРАТЬ Т.Ссылка КАК Ссылка, Т.Код КАК Номер, Т.ИНН КАК Налоговый "
        "ИЗ Справочник.Валюты КАК Т ГДЕ Т.Код > &К"
    )
    assert built.target == (
        "ВЫБРАТЬ Т.Ссылка КАК Ссылка, Т.Номер КАК Номер, Т.Налоговый КАК Налоговый "
        "ИЗ Справочник.Деньги КАК Т"
    )
    assert built.key == ["Ссылка"]
    assert {row["property"]: row["reason"] for row in built.skipped} == {
        "Б": "handler",
        "Пустой": "no_source",
        "В": "no_target",
        "Выключен": "disabled",
        "Строки": "table",
    }


def test_pko_group_with_handler_names_every_property(tmp_path):
    group = (
        "<Группа><Наименование>Реквизиты</Наименование>"
        + _pks("ИНН", "ИНН")
        + _pks("КПП", "КПП")
        + "<ПередОбработкойВыгрузки>Отказ = Истина;</ПередОбработкойВыгрузки></Группа>"
    )
    built = pko_queries(_rules(tmp_path, BY_ID, _pks("Код", "Код") + group), "П", None, None)
    assert built.skipped == [
        {"property": "ИНН", "reason": "handler"},
        {"property": "КПП", "reason": "handler"},
    ]


def test_pko_property_as_parameter_is_skipped(tmp_path):
    properties = _pks("Код", "Код") + _pks(
        "Имя", "Имя", "<ИмяПараметраДляПередачи>Имя</ИмяПараметраДляПередачи>"
    )
    built = pko_queries(_rules(tmp_path, BY_ID, properties), "П", None, None)
    assert built.skipped == [{"property": "Имя", "reason": "parameter"}]
    assert "Имя" not in built.source


def test_pko_target_written_by_several_rules_is_skipped(tmp_path):
    handler = "<ПриВыгрузке>Значение = 1;</ПриВыгрузке>"
    properties = (
        _pks("А", "Имя")
        + _pks("Б", "Имя")
        + _pks("В", "Код")
        + _pks("В", "Код", handler)
        + _pks("Владелец", "Владелец")
        + _pks("Владелец", "Владелец")
    )
    built = pko_queries(_rules(tmp_path, BY_ID, properties), "П", None, None)
    assert built.source == (
        "ВЫБРАТЬ Т.Ссылка КАК Ссылка, Т.Владелец КАК Владелец ИЗ Справочник.Валюты КАК Т"
    )
    assert [tuple(row.values()) for row in built.skipped] == [
        ("Имя", "several_rules"),
        ("Имя", "several_rules"),
        ("Код", "several_rules"),
        ("Код", "handler"),
    ]


def test_pko_flags_explain_differences(tmp_path):
    flags = "".join(
        f"<{name}>true</{name}>"
        for name in (
            "ПродолжитьПоискПоПолямПоискаЕслиПоИдентификаторуНеНашли",
            "НеСоздаватьЕслиНеНайден",
        )
    )
    properties = _pks("Код", "Код", "<ПриводитьКДлине>11</ПриводитьКДлине>") + _pks(
        "Имя", "Имя", "<НеЗамещать>true</НеЗамещать>"
    )
    notes = "\n".join(
        pko_queries(_rules(tmp_path, flags + BY_ID, properties), "П", None, None).notes
    )
    assert "другой UUID" in notes and "не создаются" in notes
    assert "ПриводитьКДлине меняет значение: Код" in notes
    assert "не обновляются Имя" in notes


def test_pko_search_key_ignores_groups_and_reports_loss(tmp_path):
    handler = "<ПриВыгрузке>Значение = 1;</ПриВыгрузке>"
    properties = (
        _pks("Код", "Код", attrs='Поиск="true"')
        + _pks("Владелец", "Владелец", handler, attrs='Поиск="true"')
        + "<Группа><Наименование>Г</Наименование>"
        + _pks("ИНН", "ИНН", attrs='Поиск="true"')
        + "</Группа>"
    )
    built = pko_queries(_rules(tmp_path, CATALOG, properties), "П", None, None)
    assert built.key == ["Код"]
    assert built.lost_search == ["Владелец"]
    assert any("ключ неполный" in note and "Владелец" in note for note in built.notes)
    own = pko_queries(_rules(tmp_path, BY_ID, properties), "П", None, None, ["Код"])
    assert own.key == ["Код"] and "Т.Ссылка КАК Ссылка" in own.source
    assert "Ссылка" not in built.source
    assert own.lost_search == []


def test_pko_duplicate_rules(tmp_path):
    """Полный дубль — одно правило с признаком поиска; разные настройки — разные правила."""
    search = _pks("Владелец", "Владелец", attrs='Поиск="true"')
    built = pko_queries(
        _rules(tmp_path, CATALOG, _pks("Владелец", "Владелец") + search), "П", None, None
    )
    assert built.key == ["Владелец"] and built.skipped == []
    length = _pks("Код", "Код", "<ПриводитьКДлине>11</ПриводитьКДлине>")
    built = pko_queries(_rules(tmp_path, BY_ID, _pks("Код", "Код") + length), "П", None, None)
    assert [row["reason"] for row in built.skipped] == ["several_rules", "several_rules"]


def test_pko_parameter_with_handler_does_not_block_property(tmp_path):
    parameter = (
        "<ИмяПараметраДляПередачи>Имя</ИмяПараметраДляПередачи><ПриВыгрузке>А = 1;</ПриВыгрузке>"
    )
    properties = _pks("Имя", "Имя") + _pks("Б", "Имя", parameter)
    built = pko_queries(_rules(tmp_path, BY_ID, properties), "П", None, None)
    assert built.skipped == [{"property": "Имя", "reason": "parameter"}]
    assert "Т.Имя КАК Имя" in built.source


@pytest.mark.parametrize("side", ["СправочникСсылка.Валюты", "СправочникСсылка.Деньги"])
@pytest.mark.parametrize("other", ["РегистрСведенийЗапись.Курсы", "ПеречислениеСсылка.Виды"])
def test_pko_of_not_reference_object_is_refused_with_advice(tmp_path, side, other):
    assert CATALOG.count(side) == 1
    rules = _rules(tmp_path, CATALOG.replace(side, other), _pks("Код", "Номер"))
    with pytest.raises(ValueError, match="передайте source_query и target_query"):
        pko_queries(rules, "П", None, None)


def test_pko_search_key_and_refusals(tmp_path):
    search = _pks("Код", "Номер", attrs='Поиск="true"') + _pks("ИНН", "ИНН")
    built = pko_queries(_rules(tmp_path, CATALOG, search), "П", None, None)
    assert built.key == ["Номер"] and "Ссылка" not in built.source
    with pytest.raises(ValueError, match="ни свойств поиска"):
        pko_queries(_rules(tmp_path, CATALOG, _pks("ИНН", "ИНН")), "П", None, None)
    registers = CATALOG.replace("СправочникСсылка.Валюты", "РегистрСведенийЗапись.Курсы")
    with pytest.raises(ValueError, match="только ссылочные объекты"):
        pko_queries(_rules(tmp_path, registers, search), "П", None, None)


def _pack(tmp_path: Path, *rules: str) -> ExchangeRules:
    path = tmp_path / "pack.xml"
    path.write_text(
        "<ПравилаОбмена><ВерсияФормата>2.01</ВерсияФормата>"
        "<Источник>А</Источник><Приемник>Б</Приемник>"
        f"<ПравилаКонвертацииОбъектов>{''.join(rules)}</ПравилаКонвертацииОбъектов>"
        "</ПравилаОбмена>",
        encoding="utf-8",
    )
    loaded = load_rules(path)
    assert isinstance(loaded, ExchangeRules)
    return loaded


def _enum_pko(
    code: str,
    *pairs: tuple[str, str],
    source: str = "Виды",
    target: str = "Виды",
    catalog: bool = False,
) -> str:
    values = "".join(
        f"<Значение><Источник>{left}</Источник><Приемник>{right}</Приемник></Значение>"
        for left, right in pairs
    )
    dest = "СправочникСсылка.Деньги" if catalog else f"ПеречислениеСсылка.{target}"
    return (
        f"<Правило><Код>{code}</Код>"
        f"<Источник>ПеречислениеСсылка.{source}</Источник><Приемник>{dest}</Приемник>"
        f"<Значения>{values}</Значения></Правило>"
    )


def _owner(properties: str, extra: str = "") -> str:
    return f"<Правило><Код>П</Код>{CATALOG}{extra}<Свойства>{properties}</Свойства></Правило>"


def _kind(code: str = "", attrs: str = "") -> str:
    extra = f"<КодПравилаКонвертации>{code}</КодПравилаКонвертации>" if code else ""
    return _pks("Вид", "Вид", extra, attrs)


def _search() -> str:
    return _pks("Код", "Код", attrs='Поиск="true"')


def _compared(built, left, right, field="Вид"):
    result = compare_sides(
        side(("Код", field), ["s1", left]),
        side(("Код", field), ["s1", right]),
        built.key,
        enums=built.enums,
    )
    found = result.rows[0]["fields"].get(field) if result.rows else None
    return result, found


def test_pko_enum_column_rules(tmp_path):
    built = pko_queries(
        _pack(tmp_path, _owner(_search() + _kind("Виды")), _enum_pko("Виды", ("Один", "Первый"))),
        "П",
        None,
        None,
    )
    rule = built.enums["вид"]
    assert rule.explicit and rule.rule is not None
    assert rule.rule.values == {"один": "Первый"}
    assert rule.rule.to_enum and rule.rule.source_type == "Перечисление.Виды"


def test_enum_translation_of_other_rule_is_ignored(tmp_path):
    rules = _pack(
        tmp_path,
        _owner(_search() + _kind("Виды")),
        _enum_pko("Виды", ("А", "Б")),
        _enum_pko("Другие", ("В", "Г")),
    )
    result, found = _compared(pko_queries(rules, "П", None, None), [1, "В"], [1, "Г"])
    assert result.verdict != "match"
    assert found == {
        "status": "different",
        "reason": "no_translation",
        "source": {"enum": "В", "type": "Перечисление.Виды"},
        "target": {"enum": "Г", "type": "Перечисление.Виды"},
    }


def test_enum_two_rules_translate_each_column(tmp_path):
    properties = (
        _search()
        + _pks("Вид", "Вид", "<КодПравилаКонвертации>Первое</КодПравилаКонвертации>")
        + _pks("Ставка", "Ставка", "<КодПравилаКонвертации>Второе</КодПравилаКонвертации>")
    )
    built = pko_queries(
        _pack(
            tmp_path,
            _owner(properties),
            _enum_pko("Первое", ("НДС0", "Нулевая")),
            _enum_pko("Второе", ("НДС0", "НДС0")),
        ),
        "П",
        None,
        None,
    )
    result = compare_sides(
        side(("Код", "Вид", "Ставка"), ["s1", [1, "НДС0"], [1, "НДС0"]]),
        side(("Код", "Вид", "Ставка"), ["s1", [1, "Нулевая"], [1, "НДС0"]]),
        built.key,
        enums=built.enums,
    )
    assert result.verdict == "match" and result.rows == []


def test_enum_translation_implicit_last_rule(tmp_path):
    built = pko_queries(
        _pack(
            tmp_path,
            _owner(_search() + _kind()),
            _enum_pko("Первое", ("А", "Б")),
            _enum_pko("Второе", ("А", "В")),
        ),
        "П",
        None,
        None,
    )
    assert built.enums["вид"].explicit is False
    result, found = _compared(built, [1, "А"], [1, "В"])
    assert result.verdict == "match" and found is None
    missed, other = _compared(built, [1, "А"], [1, "Б"])
    assert other is not None
    assert missed.verdict == "differences" and other["reason"] == "value"


def test_enum_translation_code_with_spaces(tmp_path):
    built = pko_queries(
        _pack(
            tmp_path,
            _owner(_search() + _kind("Виды   ")),
            _enum_pko("Виды", ("А", "Б")),
        ),
        "П",
        None,
        None,
    )
    result, found = _compared(built, [1, "А"], [1, "Б"])
    assert result.verdict == "match" and found is None


def test_enum_translation_to_empty(tmp_path):
    built = pko_queries(
        _pack(tmp_path, _owner(_search() + _kind("Виды")), _enum_pko("Виды", ("А", ""))),
        "П",
        None,
        None,
    )
    result, found = _compared(built, [1, "А"], "u")
    assert result.verdict == "match" and found is None


def test_enum_no_translation_same_name_is_uncertain(tmp_path):
    built = pko_queries(
        _pack(tmp_path, _owner(_search() + _kind("Виды")), _enum_pko("Виды", ("А", "Б"))),
        "П",
        None,
        None,
    )
    result, found = _compared(built, [1, "В"], [1, "В"])
    assert found is not None
    assert result.verdict == "uncertain"
    assert found["status"] == "uncertain" and found["reason"] == "no_translation"


def test_enum_no_translation_target_empty_is_different(tmp_path):
    built = pko_queries(
        _pack(tmp_path, _owner(_search() + _kind("Виды")), _enum_pko("Виды", ("А", "Б"))),
        "П",
        None,
        None,
    )
    result, found = _compared(built, [1, "В"], "u")
    assert found is not None
    assert result.verdict == "differences"
    assert found["status"] == "different" and found["reason"] == "no_translation"


def test_enum_rule_without_translation_sends_nothing(tmp_path):
    """Уходит номер без имени, загрузка пишет пустое (БСП:750–804, БСП:7557)."""
    built = pko_queries(
        _pack(tmp_path, _owner(_search() + _kind("Виды")), _enum_pko("Виды")),
        "П",
        None,
        None,
    )
    result, found = _compared(built, [1, "В"], [1, "В"])
    assert result.verdict == "uncertain" and found and found["reason"] == "no_values"
    result, found = _compared(built, [1, "В"], [1, ""])
    assert result.verdict == "differences" and found and found["reason"] == "no_values"


def test_enum_translation_not_changed_by_foreign_rule(tmp_path):
    own = _pack(tmp_path, _owner(_search() + _kind("Виды")), _enum_pko("Виды", ("А", "Б")))
    both = _pack(
        tmp_path,
        _owner(_search() + _kind("Виды")),
        _enum_pko("Виды", ("А", "Б")),
        _enum_pko("Другие", ("В", "Г")),
    )
    first, left = _compared(pko_queries(own, "П", None, None), [1, "В"], [1, "В"])
    second, right = _compared(pko_queries(both, "П", None, None), [1, "В"], [1, "В"])
    assert left is not None and right is not None
    assert first.verdict == second.verdict == "uncertain"
    assert left["reason"] == right["reason"] == "no_translation"


def test_enum_translation_own_rule(tmp_path):
    built = pko_queries(
        _pack(tmp_path, _owner(_search() + _kind("Виды")), _enum_pko("Виды", ("А", "Б"))),
        "П",
        None,
        None,
    )
    equal, found = _compared(built, [1, "А"], [1, "Б"])
    assert equal.verdict == "match" and found is None
    changed, other = _compared(built, [1, "А"], [1, "А"])
    assert other is not None
    assert changed.verdict == "differences" and other["reason"] == "value"


def test_enum_explicit_missing_rule_same_and_different_names(tmp_path):
    built = pko_queries(_pack(tmp_path, _owner(_search() + _kind("НетТакого"))), "П", None, None)
    same, found = _compared(built, [1, "В"], [1, "В"])
    assert found is not None
    assert same.verdict == "uncertain" and found["reason"] == "no_rule"
    differ, other = _compared(built, [1, "В"], [1, "Г"])
    assert other is not None
    assert differ.verdict == "differences" and other["reason"] == "no_rule"


def test_enum_implicit_missing_rule(tmp_path):
    built = pko_queries(_pack(tmp_path, _owner(_search() + _kind())), "П", None, None)
    same, found = _compared(built, [1, "В"], [1, "в"])
    assert found is not None
    assert same.verdict == "uncertain" and found["reason"] == "no_rule"
    differ, other = _compared(built, [1, "В"], [1, "Г"])
    assert other is not None
    assert differ.verdict == "differences" and other["reason"] == "no_rule"


def test_enum_translation_code_other_case(tmp_path):
    built = pko_queries(
        _pack(tmp_path, _owner(_search() + _kind("виды")), _enum_pko("Виды", ("А", "Б"))),
        "П",
        None,
        None,
    )
    result, found = _compared(built, [1, "А"], [1, "Б"])
    assert result.verdict == "match" and found is None


def test_enum_two_rules_same_code_uses_last(tmp_path):
    built = pko_queries(
        _pack(
            tmp_path,
            _owner(_search() + _kind("Виды")),
            _enum_pko("Виды", ("А", "Б")),
            _enum_pko("Виды", ("А", "В")),
        ),
        "П",
        None,
        None,
    )
    result, found = _compared(built, [1, "А"], [1, "В"])
    assert result.verdict == "match" and found is None


def test_enum_duplicate_value_uses_last_translation(tmp_path):
    built = pko_queries(
        _pack(
            tmp_path,
            _owner(_search() + _kind("Виды")),
            _enum_pko("Виды", ("А", "Б"), ("А", "В")),
        ),
        "П",
        None,
        None,
    )
    result, found = _compared(built, [1, "А"], [1, "В"])
    assert result.verdict == "match" and found is None


def test_enum_catalog_target_translation_first(tmp_path):
    """Перевод ищется до вида приёмника (БСП:704–711); без перевода — обычная сверка."""
    built = pko_queries(
        _pack(
            tmp_path,
            _owner(_search() + _kind("Виды")),
            _enum_pko("Виды", ("А", ""), ("Б", "Г"), catalog=True),
        ),
        "П",
        None,
        None,
    )
    assert _compared(built, [1, "А"], [1, ""])[0].verdict == "match"
    assert _compared(built, [1, "Б"], [1, "Г"])[0].verdict == "match"
    assert _compared(built, [1, "В"], [1, "В"])[0].verdict == "match"
    found = _compared(built, [1, "В"], [1, ""])[1]
    assert found and found["reason"] == "target_empty"


def test_enum_rule_handler_may_replace_value(tmp_path):
    """ПередВыгрузкой исполняется до перевода (БСП:540–556): совпадение не доказано."""
    rule = _enum_pko("Виды", ("А", "Б")).replace(
        "<Значения>", "<ПередВыгрузкой>Отказ = Истина;</ПередВыгрузкой><Значения>"
    )
    built = pko_queries(_pack(tmp_path, _owner(_search() + _kind("Виды")), rule), "П", None, None)
    result, found = _compared(built, [1, "А"], [1, "Б"])
    assert result.verdict == "uncertain" and found and found["reason"] == "rule_handler"
    result, found = _compared(built, [1, "В"], [1, "Г"])
    assert result.verdict == "differences" and found and found["reason"] == "rule_handler"


def test_enum_names_ignore_letter_case():
    built = compare_sides(
        side(("Код", "Вид"), ["s1", [1, "Аб"]]), side(("Код", "Вид"), ["s1", [1, "аБ"]]), ["Код"]
    )
    assert built.verdict == "match"


def test_enum_other_type_under_explicit_rule(tmp_path):
    built = pko_queries(
        _pack(
            tmp_path,
            _owner(_search() + _kind("Виды")),
            _enum_pko("Виды", ("А", "Б"), source="Виды"),
        ),
        "П",
        None,
        None,
    )
    result = compare_sides(
        side(("Код", "Вид"), ["s1", [2, "А"]], types=[*TYPES, "Перечисление.Иные"]),
        side(("Код", "Вид"), ["s1", [2, "А"]], types=[*TYPES, "Перечисление.Иные"]),
        built.key,
        enums=built.enums,
    )
    assert result.verdict == "uncertain"
    assert result.rows[0]["fields"]["Вид"]["reason"] == "no_translation"


def test_enum_key_translated_rows_find_each_other(tmp_path):
    properties = _pks(
        "Вид",
        "Вид",
        "<КодПравилаКонвертации>Виды</КодПравилаКонвертации>",
        attrs='Поиск="true"',
    ) + _pks("Имя", "Имя")
    built = pko_queries(
        _pack(tmp_path, _owner(properties), _enum_pko("Виды", ("А", "Б"))),
        "П",
        None,
        None,
    )
    result = compare_sides(
        side(("Вид", "Имя"), [[1, "А"], "sраз"]),
        side(("Вид", "Имя"), [[1, "Б"], "sраз"]),
        built.key,
        enums=built.enums,
    )
    assert built.key == ["Вид"]
    assert result.verdict == "match" and result.counts["compared"] == 1


def test_enum_key_without_rule_is_not_match(tmp_path):
    properties = _pks("Вид", "Вид", attrs='Поиск="true"') + _pks("Имя", "Имя")
    built = pko_queries(_pack(tmp_path, _owner(properties)), "П", None, None)
    result = compare_sides(
        side(("Вид", "Имя"), [[1, "А"], "sраз"]),
        side(("Вид", "Имя"), [[1, "А"], "sраз"]),
        built.key,
        enums=built.enums,
    )
    assert result.verdict != "match"
    assert result.rows[0]["fields"]["Вид"]["reason"] == "no_rule"


def test_enum_two_key_fields_use_their_rules(tmp_path):
    properties = (
        _pks(
            "Вид",
            "Вид",
            "<КодПравилаКонвертации>Первое</КодПравилаКонвертации>",
            attrs='Поиск="true"',
        )
        + _pks(
            "Ставка",
            "Ставка",
            "<КодПравилаКонвертации>Второе</КодПравилаКонвертации>",
            attrs='Поиск="true"',
        )
        + _pks("Имя", "Имя")
    )
    built = pko_queries(
        _pack(
            tmp_path,
            _owner(properties),
            _enum_pko("Первое", ("А", "Б")),
            _enum_pko("Второе", ("А", "В")),
        ),
        "П",
        None,
        None,
    )
    result = compare_sides(
        side(("Вид", "Ставка", "Имя"), [[1, "А"], [1, "А"], "sраз"]),
        side(("Вид", "Ставка", "Имя"), [[1, "Б"], [1, "В"], "sраз"]),
        built.key,
        enums=built.enums,
    )
    assert built.key == ["Вид", "Ставка"]
    assert result.verdict == "match" and result.counts["compared"] == 1


def test_enum_rule_inside_group(tmp_path):
    grouped = f"<Группа><Код>Г</Код>{_enum_pko('Виды', ('А', 'Б'))}</Группа>"
    built = pko_queries(
        _pack(tmp_path, _owner(_search() + _kind("Виды")), grouped),
        "П",
        None,
        None,
    )
    result, found = _compared(built, [1, "А"], [1, "Б"])
    assert result.verdict == "match" and found is None


def test_disabled_search_keeps_key_complete(tmp_path):
    properties = (
        _pks("Код", "Код", attrs='Поиск="true"')
        + _pks("Номер", "Номер", attrs='Поиск="true" Отключить="true"')
        + _pks(
            "Имя",
            "Имя",
            "<ИмяПараметраДляПередачи>Имя</ИмяПараметраДляПередачи>",
            attrs='Поиск="true"',
        )
        + _pks("Дата", "Дата")
    )
    built = pko_queries(_pack(tmp_path, _owner(properties)), "П", None, None)
    assert built.key == ["Код"]
    assert built.lost_search == []
    assert not any("Имя" in note and "ключ неполный" in note for note in built.notes)
    assert not any("Номер" in note and "ключ неполный" in note for note in built.notes)


def test_sync_by_id_does_not_lose_search_key(tmp_path):
    handler = "<ПриВыгрузке>Значение = 1;</ПриВыгрузке>"
    properties = _pks("Номер", "Номер", handler, attrs='Поиск="true"') + _pks("Дата", "Дата")
    sync = "<СинхронизироватьПоИдентификатору>true</СинхронизироватьПоИдентификатору>"
    built = pko_queries(_pack(tmp_path, _owner(properties, sync)), "П", None, None)
    assert built.key == ["Ссылка"]
    assert built.lost_search == []


def test_required_property_is_search_property(tmp_path):
    """`Обязательное` ведёт в таблицу поиска, как и `Поиск` (БСП:5344–5350)."""
    folder = _pks("ЭтоГруппа", "ЭтоГруппа", attrs='Обязательное="true"')
    built = pko_queries(_pack(tmp_path, _owner(_search() + folder)), "П", None, None)
    assert built.key == ["Код", "ЭтоГруппа"] and built.lost_search == []
    rows = ["s1", "btrue"], ["s1", "bfalse"]
    columns = ("Код", "ЭтоГруппа")
    result = compare_sides(side(columns, *rows), side(columns, *rows), built.key)
    assert result.verdict == "match" and result.counts["compared"] == 2

    branch = _pks("Филиал", "Филиал", "<ПриВыгрузке>А = 1;</ПриВыгрузке>", 'Обязательное="true"')
    built = pko_queries(_pack(tmp_path, _owner(_search() + branch)), "П", None, None)
    assert built.key == ["Код"] and built.lost_search == ["Филиал"]


def test_enum_key_names_the_reason(tmp_path):
    """Строка без пары из-за непереведённого ключа: причина названа, а не только `only_source`."""
    properties = _search() + _pks(
        "Вид",
        "Вид",
        "<КодПравилаКонвертации>Виды</КодПравилаКонвертации>",
        attrs='Поиск="true"',
    )
    built = pko_queries(
        _pack(tmp_path, _owner(properties), _enum_pko("Виды", ("А", "Б"))), "П", None, None
    )
    columns = ("Код", "Вид")
    result = compare_sides(
        side(columns, ["s1", [1, "В"]]),
        side(columns, ["s1", [1, ""]]),
        built.key,
        None,
        built.enums,
    )
    assert result.verdict == "differences"
    assert len(result.only_source) == len(result.only_target) == 1
    assert any("«Вид»" in reason and "no_translation" in reason for reason in result.reasons)


def test_global_handler_is_noted(tmp_path):
    rules = _pack(tmp_path, _owner(_search()))
    assert not any("ПередКонвертациейОбъекта" in n for n in pko_queries(rules, "П", "", "").notes)
    path = tmp_path / "pack.xml"
    text = path.read_text(encoding="utf-8").replace(
        "<ПравилаКонвертацииОбъектов>",
        "<ПередКонвертациейОбъекта>А = 1;</ПередКонвертациейОбъекта><ПравилаКонвертацииОбъектов>",
        1,
    )
    path.write_text(text, encoding="utf-8")
    loaded = load_rules(path)
    assert isinstance(loaded, ExchangeRules)
    assert any("ПередКонвертациейОбъекта" in n for n in pko_queries(loaded, "П", "", "").notes)


def test_simple_search_property_with_parameter_stays_in_key(tmp_path):
    """Простой тип уходит упрощённой веткой, имя параметра не читается (БСП:5474-5480)."""
    zone = (
        '<Свойство Поиск="true"><Код>2</Код><Источник Имя="Зона" Тип="Строка"/>'
        '<Приемник Имя="Зона" Тип="Строка"/>'
        "<ИмяПараметраДляПередачи>П</ИмяПараметраДляПередачи></Свойство>"
    )
    built = pko_queries(_pack(tmp_path, _owner(_search() + zone)), "П", None, None)
    assert built.key == ["Код", "Зона"]
    assert built.skipped == []
    assert "Т.Зона КАК Зона" in built.source and "Т.Зона КАК Зона" in built.target
    columns = ("Код", "Зона")
    result = compare_sides(
        side(columns, ["s1", "sА"]), side(columns, ["s1", "sБ"]), built.key, enums=built.enums
    )
    assert result.verdict == "differences"


@pytest.mark.parametrize("zone", ["parameter", "special"])
def test_group_handler_does_not_make_parameter_a_writer(tmp_path, zone):
    """Параметр и служебная ПКС реквизит не заполняют и в группе с обработчиком."""
    code, parameter = ("2", "П") if zone == "parameter" else ("{УникальныйИдентификатор}", "")
    child = (
        f'<Свойство><Код>{code}</Код><Источник Имя="Зона"/><Приемник Имя="Зона"/>'
        f"<ИмяПараметраДляПередачи>{parameter}</ИмяПараметраДляПередачи></Свойство>"
    )
    group = (
        '<Группа><Код>7</Код><Источник Имя=""/><Приемник Имя=""/>'
        f"<ПередОбработкойВыгрузки>А = 1;</ПередОбработкойВыгрузки>{child}</Группа>"
    )
    built = pko_queries(
        _pack(tmp_path, _owner(_search() + group + _pks("Другой", "Зона"))), "П", None, None
    )
    assert built.skipped == [{"property": "Зона", "reason": zone}]
    assert "Т.Другой КАК Зона" in built.source


@pytest.mark.parametrize(
    ("kind", "target", "code", "lost", "reason"),
    [
        ("Строка", "", "2", ["Зона"], "no_target"),
        ("строка", 'Имя="Зона"', "2", [], "parameter"),
        ("строка", 'Имя="Зона"', "{УникальныйИдентификатор}", ["Зона"], "special"),
        ("строка", 'Имя="Зона" Вид="ВидыСубконтоСчета"', "2", ["Зона"], "special"),
    ],
)
def test_ignored_parameter_does_not_hide_lost_search(tmp_path, kind, target, code, lost, reason):
    """Параметр уходит только обычной веткой выгрузки (БСП:12197-12323)."""
    zone = (
        f'<Свойство Поиск="true"><Код>{code}</Код><Источник Имя="Зона" Тип="{kind}"/>'
        f'<Приемник {target} Тип="{kind}"/>'
        "<ИмяПараметраДляПередачи>П</ИмяПараметраДляПередачи></Свойство>"
    )
    built = pko_queries(_pack(tmp_path, _owner(_search() + zone)), "П", None, None)
    assert built.key == ["Код"] and built.lost_search == lost
    assert [item["reason"] for item in built.skipped] == [reason]


_UID = "<Код>{УникальныйИдентификатор}</Код>"


@pytest.mark.parametrize(
    ("code", "view"), [(_UID, ""), ("<Код>2</Код>", ' Вид="ВидыСубконтоСчета"')]
)
def test_special_property_does_not_hide_ordinary_one(tmp_path, code, view):
    """Служебная ПКС реквизит не заполняет: соседняя сверяется (БСП:12246-12267)."""
    special = f'<Свойство>{code}<Источник Имя="Зона"/><Приемник Имя="Зона"{view}/></Свойство>'
    plain = '<Свойство><Код>3</Код><Источник Имя="Зона"/><Приемник Имя="Зона"/></Свойство>'
    rules = _pack(tmp_path, _owner(_search() + special + plain))
    built = pko_queries(rules, "П", None, None)
    assert built.skipped == [{"property": "Зона", "reason": "special"}]
    assert "Т.Зона КАК Зона" in built.source and "Т.Зона КАК Зона" in built.target
    columns = ("Код", "Зона")
    left, right = side(columns, ["s1", "sА"]), side(columns, ["s1", "sБ"])
    assert compare_sides(left, right, built.key, enums=built.enums).verdict == "differences"


@pytest.mark.parametrize(
    ("code", "view", "reasons"),
    [
        (_UID, "", ["special"]),
        ("", ' Вид="ВидыСубконтоСчета"', ["special"]),
        ("<Код>5</Код>", "", []),
    ],
)
def test_special_group_is_not_expanded(tmp_path, code, view, reasons):
    """Группу с этими признаками выгрузка до свойств не раскрывает (БСП:12246-12275)."""
    child = '<Свойство><Код>3</Код><Источник Имя="Зона"/><Приемник Имя="Зона"/></Свойство>'
    group = f'<Группа>{code}<Источник Имя=""/><Приемник Имя=""{view}/>{child}</Группа>'
    built = pko_queries(_pack(tmp_path, _owner(_search() + group)), "П", None, None)
    assert [item["reason"] for item in built.skipped] == reasons
    assert ("Т.Зона" in built.source) == (not reasons)


@pytest.mark.parametrize(
    ("catalog", "left", "right", "verdict"),
    [
        (False, "А", "А", "differences"),
        (False, "А", "Б", "uncertain"),
        (True, "В", "В", "uncertain"),
    ],
)
def test_enum_handler_in_key_is_named(tmp_path, catalog, left, right, verdict):
    """ПередВыгрузкой ПКО перечисления исполняется до перевода (БСП:540-556)."""
    enum = _enum_pko("Э", ("А", "Б"), catalog=catalog).replace(
        "<Значения>", "<ПередВыгрузкой>Отказ = Истина;</ПередВыгрузкой><Значения>"
    )
    rules = _pack(tmp_path, _owner(_kind("Э", 'Поиск="true"')) + enum)
    built = pko_queries(rules, "П", None, None)
    result = compare_sides(
        side(["Вид"], [[1, left]]), side(["Вид"], [[1, right]]), built.key, enums=built.enums
    )
    assert result.verdict == verdict
    assert any("«Вид»" in reason and "rule_handler" in reason for reason in result.reasons)


def test_enum_handler_with_reference_in_target_is_refused_in_key(tmp_path):
    """Имя и ссылка в ключе несопоставимы: отказ, а не итог."""
    enum = _enum_pko("Э", ("А", "Б"), catalog=True).replace(
        "<Значения>", "<ПередВыгрузкой>Отказ = Истина;</ПередВыгрузкой><Значения>"
    )
    built = pko_queries(_pack(tmp_path, _owner(_kind("Э", 'Поиск="true"')) + enum), "П", "", "")
    with pytest.raises(LiveStageError, match="«Вид» разного типа: enum и ref"):
        compare_sides(
            side(["Вид"], [[1, "А"]]), side(["Вид"], [[0, A]]), built.key, enums=built.enums
        )


def test_enum_handler_outside_key_is_not_match(tmp_path):
    """Штатная выгрузка без перевода тоже идёт после ПередВыгрузкой (БСП:540-556)."""
    enum = _enum_pko("Э", ("А", "Б"), catalog=True).replace(
        "<Значения>", "<ПередВыгрузкой>Отказ = Истина;</ПередВыгрузкой><Значения>"
    )
    built = pko_queries(_pack(tmp_path, _owner(_search() + _kind("Э")) + enum), "П", "", "")
    row = side(["Код", "Вид"], ["s1", [1, "В"]])
    result = compare_sides(row, row, built.key, enums=built.enums)
    assert result.verdict == "uncertain"
    assert result.rows[0]["fields"]["Вид"]["reason"] == "rule_handler"


def test_comment_in_handler_sends_parameter(tmp_path):
    """Комментария достаточно, чтобы упрощённая выгрузка отключилась (БСП:5405-5415)."""
    zone = (
        '<Свойство Поиск="true"><Код>2</Код><Источник Имя="Зона" Тип="Строка"/>'
        '<Приемник Имя="Зона" Тип="Строка"/><ПередВыгрузкой>// тест</ПередВыгрузкой>'
        "<ИмяПараметраДляПередачи>П</ИмяПараметраДляПередачи></Свойство>"
    )
    built = pko_queries(_pack(tmp_path, _owner(_search() + zone)), "П", None, None)
    assert built.key == ["Код"]
    assert built.skipped == [{"property": "Зона", "reason": "parameter"}]


@pytest.mark.parametrize("off", ["", ' Отключить="true"'])
def test_group_inside_group_is_refused(tmp_path, off):
    inner = f"<Группа{off}><Код>2</Код>{_pks('Зона', 'Зона')}</Группа>"
    rules = _pack(tmp_path, _owner(_search() + f"<Группа><Код>1</Код>{inner}</Группа>"))
    with pytest.raises(ValueError, match="группа внутри группы"):
        pko_queries(rules, "П", None, None)
