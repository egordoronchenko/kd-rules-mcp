"""Запросы к строкам табличной части по группе ПКО: выбор группы, отказы, ключ, тексты."""

from pathlib import Path

import pytest

from kd_rules_mcp.live.compare_tables import table_queries
from tests.compare_rules_xml import PROCEED, SYNC, group, pko, pks, read_rules, search, tag

ORDER = "ДокументСсылка.Заказ", "ДокументСсылка.Заявка"
COLUMNS = pks("Номенклатура", "Товар"), pks("Кол", "Количество")
ITEMS = group("Товары", "Запасы", *COLUMNS)
HANDLERS = (
    "ПередОбработкойВыгрузки",
    "ПередВыгрузкой",
    "ПриВыгрузке",
    "ПослеВыгрузки",
    "ПослеОбработкиВыгрузки",
)


def build(tmp_path: Path, *properties: str, extra: str = SYNC, table: str = "Запасы", **kwargs):
    rules = read_rules(tmp_path, pko("Заказ", *ORDER, *properties, extra=extra))
    wheres = kwargs.pop("source_where", None), kwargs.pop("target_where", None)
    return table_queries(rules, "Заказ", table, *wheres, **kwargs)


# --- Группа и отказы ------------------------------------------------------------------------


def test_group_is_found_by_target_name_in_any_case(tmp_path):
    other = group("Услуги", "Работы", pks("Сумма"))
    built = build(tmp_path, other, ITEMS, table="запасы")
    assert built.table == "Запасы" and built.row_key == [] and built.doubts == []
    assert built.key == ["Ссылка"] and built.owner == ""


def test_group_unknown_lists_known(tmp_path):
    with pytest.raises(ValueError, match="нет группы табличной части «Нет»; есть: Запасы"):
        build(tmp_path, ITEMS, table="Нет")
    with pytest.raises(ValueError, match="есть: нет ни одной"):
        build(tmp_path, pks("Сумма"))


@pytest.mark.parametrize(
    ("item", "text"),
    [
        (group("Товары", "Запасы", *COLUMNS, attrs='Отключить="true"'), "отключена"),
        (
            group("Товары", "Запасы", *COLUMNS, extra=tag("ПолучитьИзВходящихДанных", "true")),
            "из входящих данных; передайте source_query",
        ),
        (group("Товары", "Запасы", *COLUMNS, kind="НаборДвиженийРегистраНакопления"), "не таблич"),
        (group("Товары", "Запасы", *COLUMNS, kind=""), "не табличная часть"),
        (group("", "Запасы", *COLUMNS), "не табличная часть"),
        (group("Товары.Х", "Запасы", *COLUMNS), "не табличная часть"),
        (
            group("Товары", "Запасы", pks("А", extra=tag("ПриВыгрузке", "Значение = 1;"))),
            "нет ни одной колонки",
        ),
    ],
)
def test_group_refuse_before_network(tmp_path, item, text):
    with pytest.raises(ValueError, match=text):
        build(tmp_path, item)


def test_group_refuse_two_writers_names_both(tmp_path):
    second = group("Услуги", "Запасы", *COLUMNS, extra=tag("Код", "2"))
    with pytest.raises(ValueError, match="несколько групп") as caught:
        build(tmp_path, ITEMS, second)
    assert "«Товары → Запасы»" in str(caught.value) and "«Услуги → Запасы (2)»" in str(caught.value)
    # Отключённая вторая группа не мешает.
    off = group("Услуги", "Запасы", *COLUMNS, attrs='Отключить="true"')
    assert "Документ.Заказ.Товары" in build(tmp_path, ITEMS, off).source


def test_group_without_source_reads_target_name(tmp_path):
    """Вид и имя источника пусты — БСП берёт коллекцию с именем приёмника (БСП:11271–11273)."""
    built = build(tmp_path, group("", "Запасы", *COLUMNS, kind=""))
    assert "ИЗ Документ.Заказ.Запасы КАК Т" in built.source


def test_group_inside_group_is_refused(tmp_path):
    nested = group("Товары", "Запасы", *COLUMNS, group("А", "Б", pks("В"), kind="", target_kind=""))
    with pytest.raises(ValueError, match="группа внутри группы"):
        build(tmp_path, nested)


@pytest.mark.parametrize("name", HANDLERS)
def test_group_handler_forbids_match_and_is_named(tmp_path, name):
    built = build(tmp_path, group("Товары", "Запасы", *COLUMNS, extra=tag(name, "А = 1;")))
    assert len(built.doubts) == 1 and built.doubts[0].endswith(f"обработчики группы: {name}")
    assert built.source


def test_group_columns_skipped_with_reasons_and_notes(tmp_path):
    built = build(
        tmp_path,
        group(
            "Товары",
            "Запасы",
            *COLUMNS,
            pks("А", extra=tag("ПередВыгрузкой", "Отказ = Истина;")),
            pks("Б", attrs='Отключить="true"'),
            extra=tag("НеЗамещать", "true"),
        ),
    )
    assert built.skipped == [
        {"property": "А", "reason": "handler"},
        {"property": "Б", "reason": "disabled"},
    ]
    assert any("НеЗамещать: таблица «Запасы»" in note for note in built.notes)
    assert " А" not in built.source.partition(" ИЗ ")[0].replace("Т.", "")


# --- Запрос и ключ --------------------------------------------------------------------------


def test_query_by_reference(tmp_path):
    built = build(
        tmp_path, ITEMS, source_where="Т.Ссылка.Дата > &С", target_where="Т.Ссылка В (&Ссылки)"
    )
    assert built.source == (
        "ВЫБРАТЬ Т.Ссылка КАК Ссылка, Т.Номенклатура КАК Товар, Т.Кол КАК Количество "
        "ИЗ Документ.Заказ.Товары КАК Т ГДЕ Т.Ссылка.Дата > &С"
    )
    assert built.target == (
        "ВЫБРАТЬ Т.Ссылка КАК Ссылка, Т.Товар КАК Товар, Т.Количество КАК Количество "
        "ИЗ Документ.Заявка.Запасы КАК Т ГДЕ Т.Ссылка В (&Ссылки)"
    )


def test_query_by_search_fields_keeps_owner(tmp_path):
    """Ключ — реквизиты шапки; ссылка нужна, чтобы увидеть два объекта под одним ключом."""
    built = build(tmp_path, search("Номер", "НомерД"), search("Дата"), ITEMS, extra="")
    assert built.key == ["Объект_НомерД", "Объект_Дата"]
    assert built.owner == "Ссылка" and built.same_owner is False
    assert "Т.Ссылка.Номер КАК Объект_НомерД" in built.source
    assert "Т.Ссылка.НомерД КАК Объект_НомерД" in built.target


def test_query_key_is_header_property(tmp_path):
    header = pks("Номер"), pks("Вид", extra=tag("ПриВыгрузке", "Значение = 1;"))
    built = build(tmp_path, *header, ITEMS, key=["номер"])
    assert built.key == ["Объект_Номер"] and built.same_owner is True
    with pytest.raises(ValueError, match=r"«Вид» по правилу не сверяется \(handler\)"):
        build(tmp_path, *header, ITEMS, key=["Вид"])
    with pytest.raises(ValueError, match="нет в правиле"):
        build(tmp_path, *header, ITEMS, key=["Количество"])
    assert build(tmp_path, *header, ITEMS, key=["ссылка"]).key == ["Ссылка"]


def test_query_incomplete_object_key_is_reported(tmp_path):
    lost = search("Номер", extra=tag("ПриВыгрузке", "Значение = 1;"))
    built = build(tmp_path, lost, search("Дата"), ITEMS, extra="")
    assert built.key == ["Объект_Дата"] and built.lost_search == ["Номер"]
    with pytest.raises(ValueError, match="нет ни синхронизации"):
        build(tmp_path, lost, ITEMS, extra="")


def test_query_row_key_uses_direct_columns(tmp_path):
    item = group("Товары", "Запасы", *COLUMNS, pks("А", extra=tag("ПослеВыгрузки", "А = 1;")))
    assert build(tmp_path, item, row_key=["товар"]).row_key == ["Товар"]
    with pytest.raises(ValueError, match=r"колонка «А» таблицы «Запасы» не сверяется \(handler\)"):
        build(tmp_path, item, row_key=["А"])
    with pytest.raises(ValueError, match="нет в группе"):
        build(tmp_path, item, row_key=["Цена"])


def test_query_line_number_only_on_request(tmp_path):
    assert "НомерСтроки" not in build(tmp_path, ITEMS).source
    built = build(tmp_path, ITEMS, row_key=["номерстроки"])
    assert built.row_key == ["НомерСтроки"]
    assert "Т.НомерСтроки КАК НомерСтроки" in built.source and "Т.НомерСтроки" in built.target
    assert any("перестановка" in note for note in built.notes)


def test_query_alias_collision_is_refused(tmp_path):
    item = group("Товары", "Запасы", pks("А", "Объект_Номер"))
    with pytest.raises(ValueError, match="«Объект_Номер» занято"):
        build(tmp_path, search("Номер"), item, extra="")
    with pytest.raises(ValueError, match="«Ссылка» занято"):
        build(tmp_path, group("Товары", "Запасы", pks("А", "Ссылка")))


def test_query_mentions_rule_flags(tmp_path):
    notes = build(tmp_path, ITEMS, extra=SYNC + PROCEED).notes
    assert any("имеет в приёмнике другой UUID" in note for note in notes)


# --- Обработчики, которые называют таблицу -----------------------------------------------------

PKO_EVENTS = (
    "ПередВыгрузкой",
    "ПриВыгрузке",
    "ПослеВыгрузки",
    "ПослеВыгрузкиВФайл",
    "ПередЗагрузкой",
    "ПриЗагрузке",
    "ПослеЗагрузки",
)
COMMON_EVENTS = (
    "ПередВыгрузкойОбъекта",
    "ПередКонвертациейОбъекта",
    "ПослеВыгрузкиОбъекта",
    "ПередЗагрузкойОбъекта",
    "ПослеЗагрузкиОбъекта",
)


@pytest.mark.parametrize(
    ("body", "named"),
    [
        ("Объект.Запасы.Очистить();", True),
        ("Для Каждого С Из Источник.ТОВАРЫ Цикл КонецЦикла;", True),
        ('З.Текст = "ВЫБРАТЬ * ИЗ Документ.Заказ.Товары";', True),
        ("Выполнить(Алгоритмы.Чистка);", True),
        ("Объект.ЗапасыПрочие.Очистить();", False),
        ('Источник["Това" + "ры"].Очистить();', False),
        ("ОбщийМодуль.Заполнить(Объект);", False),
        ("// Объект.Запасы.Очистить();", False),
        ("Объект.Номер = 1;", False),
        ("Выполнить(Алгоритмы.Прочее);", False),
    ],
)
@pytest.mark.parametrize("event", [*PKO_EVENTS, *COMMON_EVENTS])
def test_handler_that_names_the_table_forbids_match(tmp_path, event, body, named):
    """Обработчик ПКО или общий меняет строки в обход колонок группы — «совпало» не доказать."""
    algorithms = tag(
        "Алгоритмы",
        '<Алгоритм Имя="Чистка"><Текст>Объект.Запасы.Очистить();</Текст></Алгоритм>'
        '<Алгоритм Имя="Прочее"><Текст>А = 1;</Текст></Алгоритм>',
    )
    handler = tag(event, body)
    own = event in PKO_EVENTS
    rules = read_rules(
        tmp_path,
        pko("Заказ", *ORDER, ITEMS, extra=SYNC + (handler if own else "")),
        events=algorithms + ("" if own else handler),
    )
    built = table_queries(rules, "Заказ", "Запасы", None, None)
    assert bool(built.doubts) is named
    label = f"{event} {'ПКО' if own else '(общий)'}"
    if named:
        assert built.doubts[0].endswith(label)
    # Не назван — в замечаниях сказано, что именно не проверено.
    assert any("не проверено" in note and note.endswith(label) for note in built.notes) != named


def test_group_without_source_name_is_searched_by_target_only(tmp_path):
    item = group("", "Запасы", *COLUMNS, kind="")
    built = build(tmp_path, item, extra=SYNC + tag("ПриЗагрузке", "А = 1;"))
    assert built.doubts == []
