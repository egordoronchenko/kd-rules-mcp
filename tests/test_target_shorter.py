"""Приёмник короче источника: таблица 2.7 протокола выпуска 1.24 и все, кто показывает ответ.

Ожидания записаны отдельно от кода: сравнение длин, замечание проверки, кандидаты, создание ПКО.
"""

from pathlib import Path

import pytest

from kd_rules_mcp.authoring.candidates import NotFound, property_candidates
from kd_rules_mcp.authoring.edits import (
    create_pko_many,
    create_pko_with_properties,
    delete_rule,
    update_rule,
)
from kd_rules_mcp.kd2.rules_io import load_exchange_rules
from kd_rules_mcp.service.views import candidate_row, pko_batch_view
from kd_rules_mcp.structures.lengths import Limits, shorter
from kd_rules_mcp.validation.structure import check_structures
from tests.sqlite_structure import StructureBuilder

STRING, NUMBER, BOTH = ("Строка",), ("Число",), ("Число", "Строка")


@pytest.mark.parametrize(
    ("source_types", "source", "target_types", "target", "expected"),
    [
        (STRING, (11,), STRING, (9,), "строка 11 → 9"),
        (STRING, (9,), STRING, (9,), ""),
        (STRING, (9,), STRING, (11,), ""),
        (STRING, (9,), STRING, (0,), ""),
        (STRING, (0,), STRING, (9,), "строка без предела → 9"),
        (STRING, (0,), STRING, (0,), ""),
        (NUMBER, (0, 17, 5), NUMBER, (0, 15, 3), "число 17,5 → 15,3"),
        (NUMBER, (0, 15, 2), NUMBER, (0, 15, 3), "число 15,2 → 15,3"),
        (NUMBER, (0, 10, 0), NUMBER, (0, 12, 2), ""),
        (NUMBER, (0, 0, 0), NUMBER, (0, 10, 0), "число без предела → 10,0"),
        (NUMBER, (0, 20, 5), NUMBER, (0, 0, 0), ""),
        (BOTH, (50, 10, 2), BOTH, (12, 10, 2), "строка 50 → 12"),
        (BOTH, (50, 15, 2), BOTH, (12, 10, 2), "строка 50 → 12; число 15,2 → 10,2"),
        (STRING, (50,), NUMBER, (0, 10, 0), ""),
        (STRING, (50,), ("СправочникСсылка.А",), (9,), ""),
        (("Дата",), (0,), STRING, (9,), ""),
        ((), (50,), STRING, (9,), ""),
    ],
)
def test_shorter(
    source_types: tuple[str, ...],
    source: tuple[int, ...],
    target_types: tuple[str, ...],
    target: tuple[int, ...],
    expected: str,
) -> None:
    assert shorter(source_types, Limits(*source), target_types, Limits(*target)) == expected


def _side(path: Path, lengths: dict[str, tuple[int, int, int]]):
    """Документ `Заказ`: реквизиты `имя → (строка, цифры, дробных)` и ТЧ `Товары`."""
    builder = StructureBuilder(path)
    props = [
        ("Реквизит", name, "", "Число" if digits else "Строка", ())
        for name, (_string, digits, _fraction) in lengths.items()
    ]
    row = ("Реквизит", "Артикул", "", "Строка", ())
    builder.add("Документ", "Заказ", [*props, ("ТабличнаяЧасть", "Товары", "", "", [row])])
    for name, (string, digits, fraction) in lengths.items():
        builder.conn.execute(
            "UPDATE properties SET string_length=?, number_length=?, number_precision=?"
            " WHERE path=?",
            (string, digits, fraction, name),
        )
    return builder.conn


@pytest.fixture
def sides(tmp_path: Path):
    source = {"Код": (11, 0, 0), "Адрес": (50, 0, 0), "Сумма": (0, 17, 5), "Имя": (9, 0, 0)}
    target = {"Код": (9, 0, 0), "Адрес": (12, 0, 0), "Сумма": (0, 15, 3), "Имя": (9, 0, 0)}
    left, right = _side(tmp_path / "s.db", source), _side(tmp_path / "t.db", target)
    left.execute("UPDATE properties SET string_length=25 WHERE path='Товары.Артикул'")
    right.execute("UPDATE properties SET string_length=10 WHERE path='Товары.Артикул'")
    return left, right


def _rules(body: str, head: str = ""):
    ref = "ДокументСсылка.Заказ"
    return load_exchange_rules(
        "<ПравилаОбмена><ВерсияФормата>2.01</ВерсияФормата><ПравилаКонвертацииОбъектов><Правило>"
        f"<Код>Заказ</Код>{head}<Источник>{ref}</Источник><Приемник>{ref}</Приемник>"
        f"<Свойства>{body}</Свойства></Правило></ПравилаКонвертацииОбъектов></ПравилаОбмена>".encode()
    )


def _pks(name: str, extra: str = "", attrs: str = "") -> str:
    side = f'Имя="{name}" Вид="Реквизит"'
    return f"<Свойство{attrs}><Источник {side}/><Приемник {side}/>{extra}</Свойство>"


def _found(sides, body: str, head: str = "") -> list[tuple[str, str]]:
    report = check_structures(_rules(body, head), *sides)
    return [(i.check, i.level.name) for i in report.issues if "target_shorter" in i.check]


SEARCH = ("search.target_shorter", "WARNING")
PLAIN = ("structure.target_shorter", "INFO")
SYNC = "<СинхронизироватьПоИдентификатору>true</СинхронизироватьПоИдентификатору>"
GO_ON = (
    "<ПродолжитьПоискПоПолямПоискаЕслиПоИдентификаторуНеНашли>true"
    "</ПродолжитьПоискПоПолямПоискаЕслиПоИдентификаторуНеНашли>"
)


@pytest.mark.parametrize(
    ("attrs", "head", "expected"),
    [
        ("", "", PLAIN),
        (' Поиск="true"', "", SEARCH),
        (' Обязательное="true"', "", SEARCH),
        # Ищут только по идентификатору: поле в поиске не участвует.
        (' Поиск="true"', SYNC, PLAIN),
        (' Поиск="true"', SYNC + GO_ON, SEARCH),
    ],
)
def test_level_follows_the_search(sides, attrs: str, head: str, expected: tuple[str, str]) -> None:
    assert _found(sides, _pks("Адрес", attrs=attrs), head) == [expected]


def test_messages_name_lengths_and_consequence(sides) -> None:
    body = _pks("Адрес", attrs=' Поиск="true"') + _pks("Сумма") + _pks("Имя")
    issues = check_structures(_rules(body), *sides).issues
    search, plain = [item for item in issues if "target_shorter" in item.check]
    assert "строка 50 → 12" in search.message and "не найдёт" in search.message
    assert "число 17,5 → 15,3" in plain.message and "запишется изменённым" in plain.message
    assert all("дойдёт без изменения" in item.message for item in (search, plain))


@pytest.mark.parametrize(
    ("extra", "attrs", "speaks"),
    [
        ("", ' Отключить="true"', False),
        ("<КодПравилаКонвертации>Другое</КодПравилаКонвертации>", "", False),
        ("<ПолучитьИзВходящихДанных>true</ПолучитьИзВходящихДанных>", "", False),
        ("<ПередВыгрузкой>Значение = Лев(Значение, 12);</ПередВыгрузкой>", "", False),
        ("<ПриВыгрузке>Если А Тогда Значение = 1; КонецЕсли;</ПриВыгрузке>", "", False),
        ('<ПередВыгрузкой>Выражение = "1";</ПередВыгрузкой>', "", False),
        ('<ПередВыгрузкой>ИмяПКО = "Другое";</ПередВыгрузкой>', "", False),
        ("<ПередВыгрузкой>Модуль.Сократить(Значение);</ПередВыгрузкой>", "", False),
        ("<ПередВыгрузкой>Выполнить(А);</ПередВыгрузкой>", "", False),
        ("<ПередВыгрузкой>Значение = 1;</ПередВыгрузкой>", "", False),
        ("<ПередВыгрузкой>Если</ПередВыгрузкой>", "", False),
        # `Значение` по проходу обработчика не меняется: говорим, обработчик назван в тексте.
        ("<ПередВыгрузкой>Источник.Адрес = 1;</ПередВыгрузкой>", "", True),
        ("<ПередВыгрузкой>Модуль.Сократить(Источник);</ПередВыгрузкой>", "", True),
        ("<ПриВыгрузке>УзелСвойства.Записать();</ПриВыгрузке>", "", True),
        ("<ПередВыгрузкой>Отказ = Источник.Пометка;</ПередВыгрузкой>", "", True),
        (
            "<ПередВыгрузкой>Если Источник.Вид = 1 Тогда Отказ = Истина;"
            " КонецЕсли;</ПередВыгрузкой>",
            "",
            True,
        ),
        ("<ПередВыгрузкой>// Значение = 1;</ПередВыгрузкой>", "", True),
        ("<ПриВыгрузке>Возврат; Значение = 1;</ПриВыгрузке>", "", True),
    ],
)
def test_changed_value_gets_no_notice(sides, extra: str, attrs: str, speaks: bool) -> None:
    assert _found(sides, _pks("Адрес", extra, attrs)) == ([PLAIN] if speaks else [])


def _group(extra: str = "") -> str:
    side = 'Имя="Товары" Вид="ТабличнаяЧасть"'
    return (
        f"<Группа><Источник {side}/><Приемник {side}/>{extra}"
        f"{_pks('Артикул', attrs=' Поиск="true"')}</Группа>"
    )


def test_rows_of_a_table(sides) -> None:
    # Поиск у строки таблицы объект не ищет (БСП:5331): обычное замечание.
    assert _found(sides, _group()) == [PLAIN]


UNCHECKED = ". Влияние обработчиков не проверено: "
REFUSE, READS = "Отказ = Истина;", "А = Источник.Имя;"
ONLY_KEYS = "ТолькоПолучитьУзелСсылки = Истина;"
KEY = ' Поиск="true"'


def _event(name: str, code: str) -> str:
    return f"<{name}>{code}</{name}>"


def _messages(sides, body: str, head: str = "", before_all: str = "") -> list[str]:
    rules = _rules(body, head)
    if before_all:
        rules.root.values["ПередКонвертациейОбъекта"] = before_all
    found = check_structures(rules, *sides).issues
    return [item.message for item in found if "target_shorter" in item.check]


OTHER = {
    "конвертация (ПередКонвертациейОбъекта)": lambda own: (own, "", READS),
    "ПКО (ПриВыгрузке, ПриЗагрузке)": lambda own: (
        own,
        _event("ПриВыгрузке", "Источник = Б;") + _event("ПриЗагрузке", "Выполнить Б;"),
    ),
    "другие свойства ПКО: 1": lambda own: (_pks("Имя", _event("ПослеВыгрузки", REFUSE)) + own,),
}


@pytest.mark.parametrize("other", [None, *OTHER])
@pytest.mark.parametrize(
    ("own", "expected"),
    [
        # Своего обработчика нет, или он `Значение` не меняет: говорим.
        (_pks("Адрес"), ""),
        (_pks("Адрес", _event("ПередВыгрузкой", READS)), "это ПКС (ПередВыгрузкой)"),
        (_pks("Адрес", _event("ПослеВыгрузки", "А = Б;")), "это ПКС (ПослеВыгрузки)"),
        (_pks("Адрес", _event("ПослеВыгрузки", REFUSE)), "это ПКС (ПослеВыгрузки)"),
        (_pks("Адрес", _event("ПослеВыгрузки", "Выполнить(А);")), "это ПКС (ПослеВыгрузки)"),
        (_pks("Адрес", _event("ПередВыгрузкой", "// Значение = 1;")), ""),
        # Передачу решает само правило: молчим, есть чужие обработчики или нет.
        (_pks("Адрес", _event("ПередВыгрузкой", "Значение = Лев(Значение, 12);")), None),
        (_pks("Адрес", _event("ПередВыгрузкой", REFUSE)), None),
        (_pks("Адрес", _event("ПриВыгрузке", "Выполнить(А);")), None),
        (_pks("Адрес", _event("ПриВыгрузке", "Выполнить А;")), None),
        (_pks("Адрес", _event("ПриВыгрузке", "Execute(A);")), None),
        (_pks("Адрес", attrs=' Отключить="true"'), None),
        (_pks("Адрес", _event("КодПравилаКонвертации", "Другое")), None),
        (_pks("Адрес", _event("ПолучитьИзВходящихДанных", "true")), None),
    ],
)
def test_when_it_speaks_and_what_it_names(sides, own: str, expected: str | None, other) -> None:
    """Таблица 8.1 протокола: признаки молчания × чужие обработчики."""
    messages = _messages(sides, *(OTHER[other](own) if other else (own,)))
    if expected is None:
        assert messages == []
        return
    # Порядок мест: конвертация, ПКО, группы, своё, другие свойства.
    named = [expected, other] if other and other.startswith("другие") else [other, expected]
    places = "; ".join(filter(None, named))
    (message,) = messages
    assert message.partition(UNCHECKED)[2] == places
    assert "строка 50 → 12" in message and "дойдёт без изменения" in message


def test_group_above_is_named(sides) -> None:
    (message,) = _messages(sides, _group(_event("ПриВыгрузке", "Источник = Б;")))
    assert message.endswith(f"{UNCHECKED}группа «Товары» (ПриВыгрузке)")
    off = _group().replace("<Группа>", '<Группа Отключить="true">')
    assert _messages(sides, off) == []
    incoming = _group(_event("ПолучитьИзВходящихДанных", "true"))
    assert _messages(sides, incoming) == []


def test_disabled_neighbours_are_not_named(sides) -> None:
    handler = _event("ПередВыгрузкой", "Источник = Б;")
    off = _pks("Имя", handler, ' Отключить="true"')
    off += _group(handler).replace("<Группа>", '<Группа Отключить="true">')
    (message,) = _messages(sides, off + _pks("Адрес"))
    assert UNCHECKED not in message


@pytest.mark.parametrize("where", ["ПКО", "конвертация"])
def test_object_that_sends_nothing(sides, where: str) -> None:
    """ПКО всегда отказывается — молчит; оставляет только ссылку — говорит о поле поиска."""

    def found(code: str, attrs: str = "") -> list[str]:
        head = _event("ПередВыгрузкой", code) if where == "ПКО" else ""
        return _messages(sides, _pks("Адрес", attrs=attrs), head, "" if head else code)

    assert found(REFUSE) == found(REFUSE, KEY) == []
    assert found(f"Если А Тогда {REFUSE} КонецЕсли;")
    assert found(ONLY_KEYS) == []
    (message,) = found(ONLY_KEYS, KEY)
    assert message.startswith("Поле поиска")


def test_candidates_and_creation(sides) -> None:
    found = property_candidates(sides[0], sides[1], "Документ.Заказ", "Документ.Заказ")
    assert not isinstance(found, NotFound)
    rows = {row["source"]["name"]: row for row in (candidate_row(c, "") for c in found)}
    assert rows["Код"]["shorter"] == "строка 11 → 9"
    assert "shorter" not in rows["Имя"] and "shorter" not in rows["Товары"]

    rules = _rules("")
    result = create_pko_with_properties(
        rules, "Новый", sides[0], sides[1], "Документ.Заказ", "Документ.Заказ"
    )
    (note,) = [text for text in result.warnings if "короче" in text]
    # Ключ — первым, остальные по порядку; созданы все.
    assert note.index("Код: строка 11 → 9") < note.index("Адрес") < note.index("Сумма")
    assert "Товары/Артикул: строка 25 → 10" in note and "Имя:" not in note
    created = {item.code for item in rules.pko()}
    assert created == {"Заказ", "Новый"}


def test_edit_is_not_refused(sides) -> None:
    """Сведение о длине — не ошибка: правка проходит, текст остаётся в предупреждениях."""
    rules = _rules(_pks("Адрес"))
    source, target = sides
    result = update_rule(
        rules, "pks", "Адрес", {"Поиск": False}, owner="Заказ", source=source, target=target
    )
    assert any("structure.target_shorter" in text for text in result.warnings)


def _no_pko():
    rules = _rules("")
    delete_rule(rules, "pko", "Заказ")
    return rules


def test_many_rules_are_summed_up(sides) -> None:
    """Пачка: короткие приёмники — в сводке, с адресом ПКО, до записи правил."""
    pair = {"source": "Документ.Заказ", "target": "Документ.Заказ", "code": "Новый"}
    batch = create_pko_many(_no_pko(), "и", "п", sides[0], sides[1], pairs=[pair])
    summary = pko_batch_view(batch, 0, 1)["summary"]
    assert summary["shorter_total"] == len(summary["shorter"]) > 1
    assert "ПКО «Новый» / Код: строка 11 → 9" in summary["shorter"]


def test_summary_of_many_rules_shows_the_first_lines(tmp_path: Path) -> None:
    """Десятки ПКО: в сводке число всех пар и первые из них, а не весь список."""
    count, fields = 24, ("Код", "Адрес")
    opened = []
    for side, length in (("s", 11), ("t", 9)):
        builder = StructureBuilder(tmp_path / f"{side}.db")
        for number in range(count):
            props = [("Реквизит", name, "", "Строка", ()) for name in fields]
            builder.add("Документ", f"Д{number:02}", props)
        builder.conn.execute("UPDATE properties SET string_length=?", (length,))
        opened.append(builder.conn)
    names = [f"Документ.Д{number:02}" for number in range(count)]
    pairs = [{"source": name, "target": name} for name in names]
    batch = create_pko_many(_no_pko(), "и", "п", *opened, pairs=pairs)
    summary = pko_batch_view(batch, 0, 1)["summary"]
    shown = summary["shorter"]
    assert summary["shorter_total"] == count * len(fields)
    assert 0 < len(shown) <= count
    every = [f"Д{n:02}» / {field}: строка 11 → 9" for n in range(count) for field in fields]
    assert [line.partition("«")[2] for line in shown] == every[: len(shown)]


def test_many_rules_without_short_targets_say_nothing(sides) -> None:
    source, _ = sides
    pair = {"source": "Документ.Заказ", "target": "Документ.Заказ", "code": "Новый"}
    batch = create_pko_many(_no_pko(), "и", "и", source, source, pairs=[pair])
    assert "shorter" not in pko_batch_view(batch, 0, 1)["summary"]
