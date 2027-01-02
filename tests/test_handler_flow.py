"""Итог обработчика: режим вызова ПКО, его обработчики и проверки «что останется к чтению».

Ожидания таблиц записаны вручную (протокол `handler-flow-fixes`, раздел 2), а не сняты с кода.
Перебор сверяет обход с отдельным простым исполнителем, который выполняет операторы по одному.
"""

from collections.abc import Iterable, Iterator, Mapping
from html import escape
from itertools import combinations_with_replacement, product
from pathlib import Path
from time import perf_counter

import pytest

from kd_rules_mcp.kd2.bsl_flow import dotted_text
from kd_rules_mcp.kd2.bsl_lexer import Token, tokens
from kd_rules_mcp.kd2.model import Node
from kd_rules_mcp.kd2.queries import parse_queries
from kd_rules_mcp.kd2.rules_io import load_exchange_rules
from kd_rules_mcp.service import Kd2Service, Settings
from kd_rules_mcp.validation import handler_flow as flow
from kd_rules_mcp.validation.call_graph import build_call_graph
from kd_rules_mcp.validation.handler_flow import REFERENCE, WHOLE, HandlerFlow, Mode, live_code
from kd_rules_mcp.validation.structure import check_structures
from tests.test_validation_exchange_plan import (
    DOC,
    NOMENCLATURE,
    exchange,
    hits,
    income,
    pko,
    pks,
    run,
    sides,
    skips,
)

pytestmark = pytest.mark.usefixtures("connected_inputs")

__all__ = ["sides"]  # фикстура сторон обмена

LINK = "СправочникСсылка.Лица"
UNREAD = Mode(frozenset({"unread"}), "вызов не виден")
X = "ВыгрузитьОбъект"
Y, SENT = "ТолькоПолучитьУзелСсылки", "ВсеОбъектыВыгружены"


def handler(event: str, code: str) -> str:
    return f"<{event}>{escape(code, quote=False)}</{event}>" if code else ""


def property_node(before: str = "", late: str = "", rule: str = "Цель") -> Node:
    """ПКС со ссылкой на ПКО и обработчиками."""
    extra = f"<КодПравилаКонвертации>{rule}</КодПравилаКонвертации>"
    extra += handler("ПередВыгрузкой", before) + handler("ПриВыгрузке", late)
    rules = load_exchange_rules(exchange(pko("Шапка", DOC, DOC, pks("Лицо", "Лицо", extra))))
    properties = rules.pko()[0].child("Свойства")
    assert properties is not None
    return properties.items[0]


def call_mode(
    before: str = "",
    late: str = "",
    target: str = "Цель",
    algorithms: Mapping[str, str] | None = None,
) -> str:
    flow = HandlerFlow({name.casefold(): text for name, text in (algorithms or {}).items()})
    return flow.property_mode(
        property_node(before, late), target, "rule" if target == "Цель" else "named"
    ).label


def written(code: str) -> str:
    return code.replace("X", X)


# --- 2.1. Правая часть ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Истина", "whole"),
        ("True", "whole"),
        ("(Истина)", "whole"),
        ("((Истина))", "whole"),
        ("Ложь", "reference"),
        ("False", "reference"),
        ("1", "whole"),
        ("5", "whole"),
        ("0", "reference"),
        ("Не Ложь", "whole"),
        ("Не Истина", "reference"),
        ("Не (Не Истина)", "whole"),
        ("Не 1", "reference"),
        ("Не 0", "whole"),
        ("Истина И Ложь", "reference"),
        ("Ложь И Ф", "reference"),
        ("Ф И Ложь", "reference"),
        ("Истина Или Ф", "whole"),
        ("Ф Или Истина", "whole"),
        ("Ложь Или Ф", "unknown"),
        ("Истина И Ф", "unknown"),
        ("Ф", "unknown"),
        ("Ф()", "unknown"),
        ("Источник.Поле", "unknown"),
        ("Ложь Или Истина И Ложь", "reference"),
        ("Не 1 = 2", "unknown"),
        ("Истина = Ложь", "unknown"),
        ("А > Б", "unknown"),
        ("?(Ф, Истина, Истина)", "whole"),
        ("?(Ф, Истина, Ложь)", "unknown"),
        ("?(Истина, Ложь, Ф)", "reference"),
        ("X", "reference"),
        ("Не X", "whole"),
        ('"Истина"', "unknown"),
        ("'20200101'", "unknown"),
        ("Неопределено", "unknown"),
    ],
)
def test_right_side(value: str, expected: str) -> None:
    assert call_mode(written(f"X = {value};")) == expected


# --- 2.2. Место присваивания ------------------------------------------------------------------

ALGORITHMS = {
    "А": f"{X} = Истина;",
    "Б": "Выполнить(Алгоритмы.А);",
    "Рекурсия": f"{X} = Истина; Выполнить(Алгоритмы.Рекурсия);",
    "Выход": f"Если Ф Тогда Возврат; КонецЕсли; {X} = Истина;",
}


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("X=Истина; X=Ложь;", "reference"),
        ("X=Ложь; X=Истина;", "whole"),
        ("Если Ф Тогда X=Истина; КонецЕсли;", "unknown"),
        ("Если Ф Тогда X=Истина; Иначе X=Истина; КонецЕсли;", "whole"),
        ("Если Ф Тогда X=Истина; Иначе X=Ложь; КонецЕсли;", "unknown"),
        ("Если Ф Тогда X=Истина; ИначеЕсли Г Тогда X=Истина; КонецЕсли;", "unknown"),
        ("X=Истина; Если Ф Тогда X=Истина; КонецЕсли;", "whole"),
        ("Если Ф Тогда X=Истина; КонецЕсли; X=Ложь;", "reference"),
        ("Если Ф Тогда X=Истина; Возврат; КонецЕсли; X=Ложь;", "unknown"),
        ("Возврат; X=Истина;", "reference"),
        ("Если Ф Тогда Возврат; КонецЕсли; X=Истина;", "unknown"),
        ('Если Ф Тогда ВызватьИсключение "нет"; КонецЕсли; X=Истина;', "whole"),
        ("Для Каждого С Из Т Цикл X=Истина; КонецЦикла;", "unknown"),
        ("Пока Ф Цикл X=Истина; КонецЦикла;", "unknown"),
        ("Для Н = 1 По 3 Цикл X=Истина; КонецЦикла;", "unknown"),
        ("X=Истина; Для Н = 1 По К Цикл X=Ложь; X=Истина; КонецЦикла;", "whole"),
        (
            "Для Н = 1 По К Цикл Если Ф Тогда Прервать; КонецЕсли; X=Истина; КонецЦикла; X=Ложь",
            "reference",
        ),
        (
            "Для Н = 1 По К Цикл X=Ложь; Если Ф Тогда Продолжить; КонецЕсли; X=Истина; КонецЦикла;",
            "unknown",
        ),
        ("Для Каждого X Из Т Цикл А = 1; КонецЦикла;", "unknown"),
        ("Для X = 1 По 2 Цикл А = 1; КонецЦикла;", "unknown"),
        ("Попытка X=Истина; Исключение КонецПопытки;", "whole"),
        ("X=Истина; Попытка X=Ф(); Исключение КонецПопытки;", "unknown"),
        (
            "Попытка Если Ф() Тогда X=Истина; Иначе X=Истина; КонецЕсли; Исключение КонецПопытки;",
            "unknown",
        ),
        ("Попытка X=Истина; Ф(); Исключение КонецПопытки;", "whole"),
        ("Попытка Ф(); X=Истина; Исключение КонецПопытки;", "unknown"),
        ("Попытка Ф(); X=Истина; Исключение X=Истина; КонецПопытки;", "whole"),
        ("Попытка X=Истина; Ф(); X=Ложь; Исключение КонецПопытки;", "unknown"),
        (
            'Попытка X=Истина; ВызватьИсключение "нет"; Исключение X=Ложь; КонецПопытки;',
            "reference",
        ),
        ("Выполнить(Алгоритмы.А);", "whole"),
        ("Выполнить(Алгоритмы.А); X=Ложь;", "reference"),
        ("X=Ложь; Выполнить(Алгоритмы.А);", "whole"),
        ("Выполнить(Алгоритмы.Б);", "whole"),
        ("Выполнить(Алгоритмы.Рекурсия);", "unknown"),
        ("Выполнить(Алгоритмы.Нет);", "unknown"),
        ("Код = Алгоритмы.А; Выполнить(Код);", "unknown"),
        ('Выполнить("X = Истина;");', "whole"),
        ('Выполнить "X = Истина;";', "whole"),
        ('Execute("X = True;");', "whole"),
        ("X=Истина; Выполнить(Текст);", "unknown"),
        ("Выполнить(Текст); X=Истина;", "unknown"),
        ("Выполнить(Алгоритмы.Выход);", "unknown"),
        ("Выполнить(Алгоритмы.Выход); X=Истина;", "whole"),
        ("Перейти ~М; X=Истина; ~М:", "unknown"),
        ("~М: X=Истина;", "whole"),
        ('X=Истина; ВызватьИсключение "всегда";', "unknown"),
        ("X=Истина; Пока Истина Цикл КонецЦикла;", "unknown"),
        ("X=Истина; Проц(X);", "unknown"),
        ("X=Истина; Если Ф(X) Тогда КонецЕсли;", "unknown"),
        ("X=Истина; Если Истина Или Ф(X) Тогда КонецЕсли;", "unknown"),
        ("X=Истина; Сообщить(X);", "whole"),
        ("X=Истина; Если ЗначениеЗаполнено(X) Тогда КонецЕсли;", "whole"),
        ("Поле.X = Истина;", "reference"),
        ('А = "X = Истина";', "reference"),
        ("// X = Истина", "reference"),
        ("Если X = Истина Тогда КонецЕсли;", "reference"),
        ("Если X = Истина Тогда X = Ложь; КонецЕсли;", "reference"),
        ("#Если Сервер Тогда\nX=Истина;\n#КонецЕсли", "unknown"),
        ("#Если Сервер Тогда\nX=Истина;\n#Иначе\nX=Истина;\n#КонецЕсли", "whole"),
        ("#Область Раз\nX=Истина;\n#КонецОбласти", "whole"),
        ("X=Истина; КонецЕсли;", "unknown"),
        ("Если Ф Тогда X=Истина;", "unknown"),
        ("X=Истина; А = (1;", "unknown"),
        ('X=Истина; А = "нет', "unknown"),
        ("iF Ф tHeN X=True; eLsE X=False; eNdIf", "unknown"),
        ("Если Ф Тогда X=Истина Иначе X=Истина КонецЕсли", "whole"),
        (";; X=Истина;;", "whole"),
        ('А = "раз\n|""два"" // три"; X=Истина;', "whole"),
    ],
)
def test_place(code: str, expected: str) -> None:
    assert call_mode(written(code), algorithms=ALGORITHMS) == expected


@pytest.mark.parametrize("wrap", ["{}", "Если Ф Тогда {} КонецЕсли;", "deep"])
@pytest.mark.parametrize("length", [5, 1100])
def test_long_chain_of_algorithms_ends_with_an_answer(wrap: str, length: int) -> None:
    """Цепочка без цикла: короткая читается целиком, длинная — «не видно», а не сбой."""
    if wrap == "deep":
        wrap = "Если Ф Тогда " * 40 + "{}" + " КонецЕсли;" * 40
    chain = {f"А{i}": wrap.format(f"Выполнить(Алгоритмы.А{i + 1});") for i in range(length)}
    chain[f"А{length}"] = f"{X} = Истина;"
    expected = "whole" if length == 5 and wrap == "{}" else "unknown"
    assert call_mode(written("Выполнить(Алгоритмы.А0);"), algorithms=chain) == expected


def test_too_many_states_is_unknown_and_named() -> None:
    """Предел состояний не молчит: режим неизвестен, причина названа."""
    names = ("Отказ", "Пусто", "Выражение", "ИмяПКО", X)
    branches = "".join(
        f"Если Ф{i} Тогда {name} = {value}; КонецЕсли;\n"
        for i, (name, value) in enumerate(
            (name, value) for name in names for value in ("Ф1()", "Ф2()", "Ф3()", "Ф4()", "Ф5()")
        )
    )
    flow = HandlerFlow({})
    mode = flow.property_mode(property_node(branches), "Цель", "rule").settled()
    assert mode.label == "unknown"
    assert "слишком много ветвей" in mode.reason


# --- 2.3. Два обработчика ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("before", "late", "expected"),
    [
        ("", "А=1;", "reference"),
        ("X=Истина;", "А=1;", "whole"),
        ("X=Ложь;", "", "reference"),
        ("Если Ф Тогда X=Истина; КонецЕсли;", "А=1;", "unknown"),
        ("", "X=Истина;", "whole"),
        ("X=Истина;", "X=Ложь;", "reference"),
        ("X=Истина;", "Если Ф Тогда X=Ложь; КонецЕсли;", "unknown"),
        ("X=Ложь;", "Если Ф Тогда X=Ложь; КонецЕсли;", "reference"),
        ("X=Истина;", "X = Не X;", "reference"),
        ("", "X = Не X;", "whole"),
        ("X=Истина; Возврат;", "X=Ложь;", "reference"),
        ("Отказ=Истина;", "Отказ=Ложь; X=Истина;", "not_called"),
        ("", "Отказ=Истина; X=Истина;", "not_called"),
        ("Пусто=Истина;", "X=Истина;", "not_called"),
        ('Выражение="1";', "X=Истина;", "not_called"),
        ("Если Ф Тогда Отказ=Истина; Иначе X=Истина; КонецЕсли;", "", "whole"),
        ("Если Ф Тогда Пусто=Истина; Иначе X=Истина; КонецЕсли;", "", "whole"),
        ('Если Ф Тогда Выражение="1"; Иначе X=Истина; КонецЕсли;', "", "whole"),
        ("Отказ = Ф(); X=Истина;", "", "whole"),
        ("", "Если Ф Тогда Пусто=Истина; Иначе X=Истина; КонецЕсли;", "whole"),
        ("", "Пусто=Истина; X=Истина;", "not_called"),
        ("", "Пусто=Истина; X=Истина; Значение=Ф();", "whole"),
        ("", "Значение=Неопределено; X=Истина;", "not_called"),
        ("", "Значение=0; X=Истина;", "not_called"),
        ("", "Значение=Ложь; X=Истина;", "whole"),
        ('Значение="";', "X=Истина;", "not_called"),
        ("Значение=Неопределено;", "X=Истина;", "whole"),
        ("", 'Если Ф Тогда Выражение="1"; Иначе X=Истина; КонецЕсли;', "unknown"),
    ],
)
def test_two_events(before: str, late: str, expected: str) -> None:
    assert call_mode(written(before), written(late)) == expected


@pytest.mark.parametrize("value", ["Истина", "Ложь"])
@pytest.mark.parametrize("event", ["ПередВыгрузкой", "ПриВыгрузке"])
def test_branch_is_named_by_handler_and_line(event: str, value: str) -> None:
    """Флаг меняется в ветке без `Иначе`: причина называет обработчик и строку присваивания."""
    other = "Ложь" if value == "Истина" else "Истина"
    code = f"{X} = {other};\nЕсли Ф Тогда\n\n{X} = {value};\nКонецЕсли;"
    codes = (code, "") if event == "ПередВыгрузкой" else ("", code)
    mode = HandlerFlow({}).property_mode(property_node(*codes), "Цель", "rule")
    assert mode.label == "unknown"
    assert f"{event}, строка 4" in mode.reason


def test_name_and_flag_stay_on_one_path() -> None:
    """Флаг относится к тому имени, с которым он на одном пути."""
    replaced = written('ИмяПКО="А"; ИмяПКО="Б"; X=Истина;')
    assert call_mode(replaced, target="Б") == "whole"
    assert call_mode(replaced, target="А") == "not_called"
    assert call_mode(replaced) == "not_called"
    split = written('Если Ф Тогда X=Истина; ИмяПКО="А"; Иначе ИмяПКО="Б"; КонецЕсли;')
    assert call_mode(split, target="А") == "whole"
    assert call_mode(split, target="Б") == "reference"


CHOICE = ("rule", "type", "А", "Б")
# Оператор и его исходы: что станет с переменными. «Ф()» возвращает что угодно: «?» у имени и
# значения отмечает догадку. Ссылка из «Ф()» может быть любого типа, имя — кодом любого ПКО.
ANY_NAME = [{"name": n, "name?": "да"} for n in ("", "А", "Б", "rule", "type")]
ANY_VALUE = [
    {"value": v, "value?": "да"}
    for v in ("неопределено", "пробелы", "строка", "ссылка", "пустая ссылка")
]
CALL_FORMS: list[tuple[str, list[dict[str, str]]]] = [
    (f"{X} = Истина;", [{"flag": "да"}]),
    ("Отказ = Истина;", [{"refuse": "да"}]),
    ("Отказ = Ложь;", [{"refuse": "нет"}]),
    ("Выражение = 1;", [{"expression": "да"}]),
    ("Пусто = Истина;", [{"empty": "да"}]),
    ("Пусто = Ложь;", [{"empty": "нет"}]),
    ("Если Ф Тогда Пусто = Истина; КонецЕсли;", [{"empty": "да"}, {}]),
    ("Значение = Неопределено;", [{"value": "неопределено", "value?": ""}]),
    ('Значение = "  ";', [{"value": "пробелы", "value?": ""}]),
    ('Значение = "а";', [{"value": "строка", "value?": ""}]),
    ("Значение = Ф();", ANY_VALUE),
    ('ИмяПКО = "";', [{"name": "", "name?": ""}]),
    ('ИмяПКО = "А";', [{"name": "А", "name?": ""}]),
    ("ИмяПКО = Ф();", ANY_NAME),
    ("ПКОСвойств = Правила.Б;", [{"rule": "Б", "rule?": ""}]),
    ("ПКОСвойств = Неопределено;", [{"rule": "", "rule?": ""}]),
]
_EMPTY = ("неопределено", "пробелы", "пусто в источнике", "пустая ссылка")


def _calls(
    before: Iterable[list[dict[str, str]]], late: Iterable[list[dict[str, str]]], code: str
) -> set[tuple[str, str]]:
    """Исполнитель по строкам БСП381:12275–12541 на всех исходах: какой ПКО вызван и с чем.

    «Целиком», которое досталось этому ПКО только по догадке, — «не видно» (таблица 2.3).
    """
    found: set[tuple[str, str]] = set()
    # Источник может дать и то же, что присвоит обработчик: тогда `Значение` не изменилось.
    for source in ("из источника", "пусто в источнике", "неопределено", "пробелы", "строка"):
        for first in product(*before):
            row = {"flag": "нет", "refuse": "нет", "empty": "нет", "expression": "нет"}
            row |= {"value": "неопределено", "name": code, "rule": ""}
            row |= {"name?": "", "value?": "", "rule?": ""}
            for change in first:
                row |= change
            if "да" in (row["refuse"], row["expression"], row["empty"]):
                continue
            row |= {"rule": row["name"], "rule?": row["name?"]}
            if row["value"] == "неопределено":
                row |= {"value": source, "value?": ""}
            old = row["value"]
            row |= {"refuse": "нет", "empty": "да" if old in _EMPTY else "нет"}
            for second in product(*late):
                last = dict(row)
                for change in second:
                    last |= change
                if last["value"] != old:
                    last["empty"] = "да" if last["value"] in _EMPTY else "нет"
                if "да" in (last["refuse"], last["empty"]):
                    continue
                guess = last["name?"]
                target = last["name"]
                if not target:
                    guess = guess or last["rule?"]
                    target = last["rule"]
                if not target:
                    if last["value"] in ("строка", "пробелы", "неопределено"):
                        continue
                    guess = guess or last["value?"]
                    target = "type"
                mode = "whole" if last["flag"] == "да" else "reference"
                found.add((target, "unread" if guess and mode == "whole" else mode))
    return found


@pytest.mark.parametrize("code", ["rule", ""])
@pytest.mark.parametrize("first", range(len(CALL_FORMS)))
def test_exhaustive_choice_of_rule(code: str, first: int) -> None:
    """До трёх операторов о выборе ПКО: кого вызовут и целиком ли — против исполнителя."""
    node = property_node(rule="Цель" if code else "")
    for length in (0, 1, 2):
        for rest in product(CALL_FORMS, repeat=length):
            chosen = (CALL_FORMS[first], *rest)
            for cut in range(len(chosen) + 1):
                before, late = chosen[:cut], chosen[cut:]
                node.values["ПередВыгрузкой"] = "\n".join(text for text, _ in before)
                node.values["ПриВыгрузке"] = "\n".join(text for text, _ in late)
                expected = _calls([o for _, o in before], [o for _, o in late], code)
                flow = HandlerFlow({})
                for choice in CHOICE if code else CHOICE[1:]:
                    by = choice if choice in ("rule", "type") else "named"
                    mode = flow.property_mode(node, choice, by)  # type: ignore[arg-type]
                    wanted = Mode(frozenset(k for target, k in expected if target == choice))
                    codes = node.values["ПередВыгрузкой"], node.values["ПриВыгрузке"], choice
                    assert mode.label == wanted.label, codes
                    # Остановка без места — ответ, который нельзя проверить.
                    assert expected or "строка" in mode.reason, codes


@pytest.mark.parametrize(
    ("before", "late", "value", "key"),
    [
        ("", "", "type", ""),
        ("", 'ИмяПКО="А"; ИмяПКОВидСубконто="В";', "А", "В"),
        ('ИмяПКО="А"; ИмяПКОВидСубконто="В";', "", "type", "В"),
        ("", 'ИмяПКО="А"; Субконто=Неопределено; ИмяПКОВидСубконто="В";', "", ""),
        ("", 'ИмяПКО="А"; Субконто=""; ИмяПКОВидСубконто="В";', "", "В"),
        ("", 'ИмяПКО="А"; Пусто=Истина;', "А", ""),
        ("", "ПКОСвойств=Правила.Б;", "type", ""),
        ("Отказ=Истина;", 'ИмяПКО="А";', "", ""),
        # Примитив без имени: правила нет, не вызывается и ПКО вида; с именем — оба.
        ("", 'Субконто=1; ИмяПКОВидСубконто="В";', "", ""),
        ("", 'ИмяПКО="А"; Субконто=1; ИмяПКОВидСубконто="В";', "А", "В"),
        ("", 'Субконто=Ф(); ИмяПКОВидСубконто="В";', "type", "В"),
        ("", 'Субконто=Значение; ИмяПКОВидСубконто="В";', "type", "В"),
    ],
)
def test_subconto(before: str, late: str, value: str, key: str) -> None:
    """Субконто: код из правил не читается, имя своё у каждого вызова (БСП381:11604–11758)."""
    node = property_node(before, late)
    target = node.child("Приемник")
    assert target is not None
    target.attrs["Вид"] = "ВидыСубконтоСчета"
    flow = HandlerFlow({})
    assert flow.property_mode(node, "Цель", "rule").label == "not_called"
    for name in ("type", "А", "Б"):
        by = "type" if name == "type" else "named"
        expected = "reference" if name == value else "not_called"
        assert flow.property_mode(node, name, by).label == expected, name
    assert flow.property_mode(node, "В", "key").label == ("reference" if key else "not_called")


@pytest.mark.parametrize(
    ("before", "late", "typed", "other"),
    [
        # Тип источника записан: вызов достанется последнему ПКО этого типа и никому другому.
        (f"{X}=Истина;", "", True, False),
        # Примитив, дата и объект языка: менеджера у типа нет, не вызван никто.
        (f"Значение=1; {X}=Истина;", "", "not_called", False),
        (f"{X}=Истина;", 'Значение="а";', "not_called", False),
        (f"{X}=Истина;", "Значение=Ложь;", "not_called", False),
        (f"Значение='20200101'; {X}=Истина;", "", "not_called", False),
        (f"Значение=Новый УникальныйИдентификатор; {X}=Истина;", "", "not_called", False),
        # Новая ссылка: её тип не виден, целиком может уйти любой ПКО.
        (f"Значение=Ф(); {X}=Истина;", "", None, None),
        (f"{X}=Истина;", "Значение=Источник.Поле;", None, None),
        (f"Значение=Перечисления.Виды.А; {X}=Истина;", "", None, None),
        (f"Если Ф Тогда Значение=Ф(); КонецЕсли; {X}=Истина;", "", None, None),
        # Ссылкой уйдёт кто угодно: «только ссылкой» верно для всех.
        ("Значение=Ф();", "", False, False),
        # Имя задано: тип значения ничего не решает.
        (f'ИмяПКО="Цель"; Значение=1; {X}=Истина;', "", "not_called", True),
        (f"ИмяПКО=Ф(); {X}=Истина;", "", None, None),
    ],
)
def test_whose_call_it_is(
    before: str, late: str, typed: bool | str | None, other: bool | None
) -> None:
    """ПКС без кода, тип источника — `LINK`: режим ПКО этого типа и соседа, вызванного ссылкой."""
    extra = handler("ПередВыгрузкой", before) + handler("ПриВыгрузке", late)
    body = pks("Лицо", "Лицо", extra).replace('Имя="Лицо" Вид', f'Имя="Лицо" Тип="{LINK}" Вид', 1)
    body += pks("Ещё", "Ещё", "<КодПравилаКонвертации>Цель</КодПравилаКонвертации>")
    rules = load_exchange_rules(
        exchange(pko("Шапка", DOC, DOC, body) + pko("Цель", DOC, DOC) + pko("Лица", LINK, LINK))
    )
    graph = build_call_graph(rules)
    edge = next(item for item in graph.edges if item.kind == "type_lookup")
    found = edge.mode.label if edge.mode.label == "not_called" else edge.mode.whole
    assert found == typed
    assert graph.exported_whole("Цель") is other
    if typed is None:
        assert "строка 1" in edge.mode.reason and "строка 1" in graph.mode_reason("Цель")
    if typed == "not_called" and other is False:
        assert edge.mode.reason.startswith("значение уходит без ПКО: ")
        assert "строка 1" in edge.mode.reason


# Свои обработчики ПКО: что выйдет из флага «целиком», «ссылкой» и «не видно» (протокол, 2.4).
OWN: dict[str, tuple[str, str, str]] = {
    "": ("Ц", "С", "?"),
    f"{Y}=Ложь;": ("Ц", "Ц", "Ц"),
    f"{Y}=Истина;": ("С", "С", "С"),
    f"{Y}=Не {Y};": ("С", "Ц", "?"),
    f"{SENT}=Ф();": ("?", "С", "?"),
    "Отказ=Истина;": ("нет", "нет", "нет"),
    "Выполнить(Текст);": ("?", "?", "?"),
}
# Чей вызов: код обработчика, код ПКО в правиле, тип источника, доказано ли, что вызвана «Цель».
WHOSE = [
    ("", "Цель", LINK, True),
    ('ИмяПКО="Цель";', "", LINK, True),
    ("ПКОСвойств=Правила.Цель;", "", LINK, True),
    ("", "", LINK, True),
    ("ИмяПКО=Ф();", "Цель", LINK, False),
    ("ИмяПКО=Ф();", "", LINK, False),
    ("Если Ф Тогда ИмяПКО=Ф(); КонецЕсли;", "Цель", LINK, None),
    ("Значение=Ф();", "", LINK, False),
    ("", "", "", False),
]


@pytest.mark.parametrize(("choice", "code", "source_type", "proven"), WHOSE)
@pytest.mark.parametrize("own", OWN)
@pytest.mark.parametrize(("flag", "place"), [("Истина", 0), ("Ложь", 1), ("Ф()", 2)])
def test_addressee_and_own_handlers(
    choice: str, code: str, source_type: str, proven: bool | None, own: str, flag: str, place: int
) -> None:
    """Обработчики ПКО меняют флаг, но не доказывают, что вызван этот ПКО."""
    late = "ПриВыгрузке" if choice.startswith("ПКОСвойств") else "ПередВыгрузкой"
    extra = handler(late, f"{choice} {X}={flag};")
    extra += f"<КодПравилаКонвертации>{code}</КодПравилаКонвертации>" if code else ""
    body = pks("Лицо", "Лицо", extra)
    if source_type:
        body = body.replace('Имя="Лицо" Вид', f'Имя="Лицо" Тип="{source_type}" Вид', 1)
    # Ещё один вызов ссылкой: о нём спрашивают и тогда, когда первый вызов «Цель» не называет.
    body += pks("Ещё", "Ещё", "<КодПравилаКонвертации>Цель</КодПравилаКонвертации>")
    goal = pko("Цель", LINK, LINK, extra=handler("ПередВыгрузкой", own))
    graph = build_call_graph(
        load_exchange_rules(exchange(pko("Шапка", DOC, DOC, body, extra="") + goal))
    )
    came, second = OWN[own][place], OWN[own][1]
    doubted = {"Ц": "?"}.get(came, came)
    first = {True: {came}, False: {doubted}, None: {came, doubted}}[proven]
    together = first | {second}
    expected = True if "Ц" in together else None if "?" in together else False
    assert graph.exported_whole("Цель") is expected, together
    names = {"Ц": "whole", "С": "reference", "?": "unread"}
    for edge in graph.edges:
        if edge.target == "Цель" and edge.address.endswith("ПКС Лицо"):
            assert edge.mode.variants == {names[item] for item in first if item in names}
            assert edge.mode.possible is None
            if edge.mode.whole is None:
                assert edge.mode.reason


# «Любой» вызов: обработчик свойства без кода ПКО, его тип источника, флаг вызова; `None` — нет.
ANYONE: list[tuple[str, str, int | None]] = [
    ("", LINK, None),
    ("Значение=1;", LINK, None),
    (f"ИмяПКО=Ф(); {X}=Истина;", LINK, 0),
    ("ИмяПКО=Ф();", LINK, 1),
    (f"Значение=Ф(); {X}=Истина;", LINK, 0),
    (f"{X}=Ф();", "", 2),
    ("", "", 1),
    ("Выполнить(Текст);", LINK, 0),
]


@pytest.mark.parametrize(("code", "source_type", "place"), ANYONE)
@pytest.mark.parametrize("own", OWN)
def test_rule_nobody_names(code: str, source_type: str, place: int | None, own: str) -> None:
    """ПКО без единой связи: «любой» вызов достаётся и ему, и об этом говорят все ответы."""
    body = pks("Лицо", "Лицо", handler("ПередВыгрузкой", code))
    if source_type:
        body = body.replace('Имя="Лицо" Вид', f'Имя="Лицо" Тип="{source_type}" Вид', 1)
    goal = pko("Цель", NOMENCLATURE, NOMENCLATURE, extra=handler("ПередВыгрузкой", own))
    export = "<Правило><Код>В</Код><КодПравилаКонвертации>Шапка</КодПравилаКонвертации></Правило>"
    rules = load_exchange_rules(
        exchange(pko("Шапка", DOC, DOC, body) + goal + pko("Лица", LINK, LINK), pvd=export)
    )
    graph = build_call_graph(rules)
    if own == "Выполнить(Текст);" and place is None:
        place = 0  # свой обработчик ПКО — тоже включённый код, которого не видно
    came = "нет" if place is None else OWN[own][place]
    assert graph.exported_whole("Цель") is (None if came in ("Ц", "?") else False)
    found = [
        issue.message
        for issue in check_structures(rules, None, None, graph).issues
        if issue.check == "structure.pko_unreachable" and issue.address == "ПКО «Цель»"
    ]
    assert len(found) == 1
    if OWN[own][0] == "нет":
        assert "ничего не выгружает" in found[0]
    elif place is None:
        assert "«Цель» не вызывается" in found[0]
    else:
        assert "явно не вызывается" in found[0]
        assert "ПКО «Шапка» / ПКС Лицо" in found[0] or own == "Выполнить(Текст);"


@pytest.mark.parametrize(
    ("code", "own", "unreachable", "reference_only"),
    [
        ("", "", True, False),
        (f"ИмяПКО=Ф(); {X}=Истина;", "", None, None),
        ("ИмяПКО=Ф();", f"{Y}=Ложь;", None, None),
        ("ИмяПКО=Ф();", "Отказ=Истина;", True, False),
    ],
)
def test_trace_of_rule_nobody_names(
    tmp_path: Path, code: str, own: str, unreachable: bool | None, reference_only: bool | None
) -> None:
    body = pks("Лицо", "Лицо", handler("ПередВыгрузкой", code))
    body = body.replace('Имя="Лицо" Вид', f'Имя="Лицо" Тип="{LINK}" Вид', 1)
    goal = pko("Цель", NOMENCLATURE, NOMENCLATURE, extra=handler("ПередВыгрузкой", own))
    path = tmp_path / "r.xml"
    path.write_bytes(exchange(pko("Шапка", DOC, DOC, body) + goal + pko("Лица", LINK, LINK)))
    service = Kd2Service(Settings(cache_dir=tmp_path / "cache", workspace=tmp_path))
    answer = service.rules_trace(service.rules_open(str(path))["project_id"], "Цель")
    row = next(item for item in answer["pko"]["items"] if item["code"] == "Цель")
    assert (row["unreachable"], row["reference_only"]) == (unreachable, reference_only)
    assert ("ПКС Лицо" in row.get("mode_reason", "")) is (unreachable is None)


@pytest.mark.parametrize(
    ("expression", "assigned", "condition"),
    [
        ("Истина", False, False),
        ("(Не Ложь) И Истина", False, False),
        ("Ф", False, True),
        ("(1)", False, True),
        ('"а"', False, True),
        ("Неопределено", False, True),
        ("Не Неопределено", True, True),
        ("Не Ф", True, True),
        ('"а" И Истина', True, True),
        ("1 / 0", True, True),
        ("Ф()", True, True),
        ("(Ф())", True, True),
        ("Ф.Поле", True, True),
    ],
)
def test_what_can_be_interrupted(expression: str, assigned: bool, condition: bool) -> None:
    """`Исключение` исполнится без единого вызова; это знают все три потребителя обхода."""
    caught = f"Исключение {CALL} КонецПопытки;"
    for code, expected in (
        (f"Попытка А = {expression}; {caught}", assigned),
        (f"Попытка Если {expression} Тогда КонецЕсли; {caught}", condition),
    ):
        assert (CALL in live_code(code)) is expected
        assert _edges({"ПередВыгрузкой": code}) == {"call": "whole" if expected else "not_called"}
        flag = code.replace(CALL, f"{X} = Истина;")
        assert call_mode(flag) == ("unknown" if expected else "reference")
        query = code.replace(CALL, 'З.Текст = "ВЫБРАТЬ 2";')
        found = parse_queries(f'З = Новый Запрос("ВЫБРАТЬ 1"); {query} З.Выполнить();')
        ran = [item["queries"][0]["text"] for item in found["batches"] if item["executions"]]
        assert ran == ["ВЫБРАТЬ 1", "ВЫБРАТЬ 2"][: 1 + expected]


# --- Код, который не исполняется ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "alive"),
    [
        ("М();", True),
        ("Возврат; М();", False),
        ("Если Ф Тогда Возврат; КонецЕсли; М();", True),
        ("Если Ф Тогда Возврат; Иначе Возврат; КонецЕсли; М();", False),
        ("Если Ложь Тогда М(); КонецЕсли;", False),
        ("Если Истина Тогда А=1; Иначе М(); КонецЕсли;", False),
        ('ВызватьИсключение "нет"; М();', False),
        ("Пока Истина Цикл А=1; КонецЦикла; М();", False),
        ("Пока Истина Цикл Если Ф Тогда Прервать; КонецЕсли; КонецЦикла; М();", True),
        ("Для Каждого С Из Т Цикл Продолжить; М(); КонецЦикла;", False),
        ("Попытка Ф(); Исключение М(); КонецПопытки;", True),
        ("Попытка А=1; Исключение М(); КонецПопытки;", False),
        ("Выполнить(Текст); М();", True),
        ("Возврат; Выполнить(М());", False),
        ("Возврат; Если М() Тогда КонецЕсли;", False),
        ("Возврат; Перейти ~К; М(); ~К:", True),
        ("Возврат; КонецЕсли; М();", True),
        ("#Если Сервер Тогда\nМ();\n#КонецЕсли", True),
    ],
)
def test_dead_code_is_blanked_in_place(code: str, alive: bool) -> None:
    """Непрочитанный код живым остаётся целиком: он не доказан мёртвым."""
    text = f"// начало\n{code}\n"
    live = live_code(text)
    assert ("М()" in live) is alive
    assert len(live) == len(text) and live.count("\n") == text.count("\n")
    assert all(new in (old, " ") for new, old in zip(live, text, strict=True))


def _edges(events: Mapping[str, str], algorithms: Mapping[str, str] | None = None) -> dict:
    """Режимы связей с ПКО «Цель»; обработчики — у ПКО «Корень»."""
    rules = load_exchange_rules(exchange(pko("Корень", DOC, DOC) + pko("Цель", LINK, LINK)))
    rules.pko()[0].values.update(events)
    if algorithms:
        body = "".join(
            f'<Алгоритм Имя="{name}"><Текст>{escape(text, quote=False)}</Текст></Алгоритм>'
            for name, text in algorithms.items()
        )
        rules = load_exchange_rules(
            exchange(
                pko("Корень", DOC, DOC, extra="".join(handler(*item) for item in events.items()))
                + pko("Цель", LINK, LINK),
                algorithms=body,
            )
        )
    return {edge.kind: edge.mode.label for edge in build_call_graph(rules).edges if edge.target}


CALL = 'ВыгрузитьПоПравилу(Источник,,,,"Цель");'


@pytest.mark.parametrize(
    ("event", "algorithms", "expected"),
    [
        (CALL, {}, {"call": "whole"}),
        (f"Возврат; {CALL}", {}, {"call": "not_called"}),
        (f"Возврат; {CALL} {CALL}", {}, {"call": "not_called"}),
        (f"Если Ф Тогда {CALL} Возврат; КонецЕсли; Возврат; {CALL}", {}, {"call": "whole"}),
        ("Выполнить(Алгоритмы.А);", {"А": CALL}, {"call": "whole"}),
        ("Возврат; Выполнить(Алгоритмы.А);", {"А": CALL}, {"call": "not_called"}),
        ("Выполнить(Алгоритмы.А);", {"А": f"Возврат; {CALL}"}, {"call": "not_called"}),
        ("А=1;", {"А": CALL}, {"call": "not_called"}),
    ],
)
def test_call_in_dead_code_proves_nothing(
    event: str, algorithms: dict[str, str], expected: dict[str, str]
) -> None:
    assert _edges({"ПередВыгрузкой": event}, algorithms) == expected


@pytest.mark.parametrize(
    ("before", "late", "expected"),
    [
        ("", "", {("Цель", "field", "reference")}),
        # Код снят: ПКО выберет тип значения.
        (
            'ИмяПКО="";',
            "",
            {("Цель", "field", "not_called"), ("Лица", "type_lookup", "reference")},
        ),
        # Имя снято после того, как правило найдено: действует найденное.
        ("", f'ИмяПКО=""; {X}=Истина;', {("Цель", "field", "whole")}),
        (
            "",
            'ИмяПКО=""; ПКОСвойств=Неопределено;',
            {("Цель", "field", "not_called"), ("Лица", "type_lookup", "reference")},
        ),
        (
            "",
            'ИмяПКО=""; ПКОСвойств=Правила.Цель;',
            {("Цель", "field", "reference"), ("Цель", "pko_assignment", "reference")},
        ),
        ("Отказ=Истина;", CALL, {("Цель", "field", "not_called"), ("Цель", "call", "not_called")}),
    ],
)
def test_graph_follows_the_chosen_rule(
    before: str, late: str, expected: set[tuple[str, str, str]]
) -> None:
    """Связи графа — те ПКО, которые свойство вызовет на деле, а не код из правил."""
    extra = "<КодПравилаКонвертации>Цель</КодПравилаКонвертации>"
    extra += handler("ПередВыгрузкой", before) + handler("ПриВыгрузке", late)
    body = pks("Лицо", "Лицо", extra).replace('Имя="Лицо" Вид', f'Имя="Лицо" Тип="{LINK}" Вид', 1)
    rules = load_exchange_rules(
        exchange(pko("Шапка", DOC, DOC, body) + pko("Цель", DOC, DOC) + pko("Лица", LINK, LINK))
    )
    found = {(edge.target, edge.kind, edge.mode.label) for edge in build_call_graph(rules).edges}
    assert found == expected


# --- 2.4. Вызванный ПКО -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("common", "own", "by_reference", "by_whole", "by_unread"),
    [
        ("", "", "reference", "whole", "unknown"),
        ("", "У=Ложь;", "whole", "whole", "whole"),
        ("", "У=Истина;", "reference", "reference", "reference"),
        ("", "В=Истина;", "reference", "reference", "reference"),
        ("", "Если Ф Тогда У=Ложь; КонецЕсли;", "unknown", "whole", "unknown"),
        ("", "У=Ложь; Если Ф Тогда У=Истина; КонецЕсли;", "unknown", "unknown", "unknown"),
        ("У=Ложь;", "У=Истина;", "reference", "reference", "reference"),
        ("У=Ложь;", "", "whole", "whole", "whole"),
        ("", "Если Ф Тогда Отказ=Истина; Иначе У=Ложь; КонецЕсли;", "whole", "whole", "whole"),
        ("", "У = Не У;", "whole", "reference", "unknown"),
        ("", "В = Ф();", "reference", "unknown", "unknown"),
        ("", "Выполнить(Текст);", "unknown", "unknown", "unknown"),
        ("", "Отказ=Истина;", "not_called", "not_called", "not_called"),
        ("Отказ=Истина;", "Отказ=Ложь; У=Ложь;", "not_called", "not_called", "not_called"),
    ],
)
def test_called_pko(
    common: str, own: str, by_reference: str, by_whole: str, by_unread: str
) -> None:
    def full(code: str) -> str:
        return (
            code.replace("У=", f"{Y}=")
            .replace("У = Не У", f"{Y} = Не {Y}")
            .replace("В=", f"{SENT}=")
            .replace("В = ", f"{SENT} = ")
        )

    rules = load_exchange_rules(
        exchange(pko("Цель", LINK, LINK, extra=handler("ПередВыгрузкой", full(own))))
    )
    flow = HandlerFlow({}, full(common))
    target = rules.pko()[0]
    found = [flow.through(target, mode).label for mode in (REFERENCE, WHOLE, UNREAD)]
    assert found == [by_reference, by_whole, by_unread]


# --- Перебор ----------------------------------------------------------------------------------

Values = dict[str, object]
Step = tuple[str, object]
UNSEEN = "не видно"


def _flip(value: object) -> object:
    return UNSEEN if value is UNSEEN else not value


def _steps(program: tuple[Step, ...], state: Values) -> Iterator[tuple[str, Values]]:
    """Все исполнения программы по одному: чем кончилось и с какими значениями."""
    if not program:
        yield "end", state
        return
    (kind, value), rest = program[0], program[1:]
    outcomes: Iterable[tuple[str, Values]]
    if kind == "set":
        name, new = value  # type: ignore[misc]
        outcomes = [("end", {**state, name: _flip(state[name]) if new == "flip" else new})]
    elif kind == "return":
        outcomes = [("return", state)]
    elif kind == "call":
        # Вызов прервётся или нет.
        outcomes = [("end", state), ("raise", state)]
    elif kind == "calculate":
        outcomes = [("raise", state), ("end", {**state, "x": UNSEEN})]
    elif kind == "branch":
        outcomes = [out for body in value for out in _steps(body, state)]  # type: ignore[union-attr]
    elif kind == "try":
        body, caught = value  # type: ignore[misc]
        found = []
        for status, after in _steps(body, state):
            found += list(_steps(caught, after)) if status == "raise" else [(status, after)]
        outcomes = found
    else:
        # Цикл: больше трёх повторений новых значений флага не дают.
        found, current = [("end", state)], [state]
        for _ in range(3):
            following: list[Values] = []
            for before in current:
                for status, after in _steps(value, before):  # type: ignore[arg-type]
                    if status == "end":
                        following.append(after)
                    found.append((status, after))
            current = following
        outcomes = found
    for status, after in outcomes:
        if status == "end":
            yield from _steps(rest, after)
        else:
            yield status, after


YES: Step = ("set", ("x", True))
NO: Step = ("set", ("x", False))
FORMS: list[tuple[str, Step]] = [
    (f"{X} = Истина;", YES),
    (f"{X} = Ложь;", NO),
    (f"{X} = Не {X};", ("set", ("x", "flip"))),
    (f"{X} = Ф();", ("calculate", None)),
    ("Отказ = Истина;", ("set", ("refuse", True))),
    ("Отказ = Ложь;", ("set", ("refuse", False))),
    ("Пусто = Истина;", ("set", ("empty", True))),
    ("Возврат;", ("return", None)),
    (f'Выполнить("{X} = Истина;");', YES),
    (f"Если Ф Тогда {X} = Истина; КонецЕсли;", ("branch", [(YES,), ()])),
    (
        f"Если Ф Тогда {X} = Ложь; Возврат; Иначе {X} = Истина; КонецЕсли;",
        ("branch", [(NO, ("return", None)), (YES,)]),
    ),
    (
        f"Попытка Проц(); {X} = Истина; Исключение {X} = Ложь; КонецПопытки;",
        ("try", ((("call", None), YES), (NO,))),
    ),
    (
        f"Попытка {X} = Ф(); Исключение КонецПопытки;",
        ("try", ((("calculate", None),), ())),
    ),
    (f"Пока Ф Цикл {X} = Не {X}; КонецЦикла;", ("loop", (("set", ("x", "flip")),))),
]


def _finish(program: tuple[Step, ...], states: list[Values]) -> list[Values]:
    """Состояния после события: путь с исключением мимо `Попытка` обработчик не заканчивает."""
    return [
        after for state in states for status, after in _steps(program, state) if status != "raise"
    ]


def _expected(before: tuple[Step, ...], late: tuple[Step, ...]) -> set[str]:
    states = _finish(before, [{"x": False, "refuse": False, "empty": False}])
    states = [s for s in states if s["refuse"] is not True and s["empty"] is not True]
    # Между событиями исполнитель сбрасывает отказ, а «Пусто» вычисляет заново; после второго
    # «Пусто» действует: «Значение» эти операторы не меняют.
    states = _finish(late, [{**s, "refuse": False, "empty": False} for s in states])
    names = {True: "whole", False: "reference", UNSEEN: "unread"}
    states = [s for s in states if s["refuse"] is not True and s["empty"] is not True]
    return {names[s["x"]] for s in states}  # type: ignore[index]


@pytest.mark.parametrize("length", [0, 1, 2, 3])
def test_exhaustive_short_handlers(length: int) -> None:
    """До трёх операторов в двух событиях: обход против исполнителя по одному оператору."""
    node = property_node()
    checked = 0
    for chosen in product(FORMS, repeat=length):
        for cut in range(length + 1):
            before, late = chosen[:cut], chosen[cut:]
            node.values["ПередВыгрузкой"] = "\n".join(text for text, _ in before)
            node.values["ПриВыгрузке"] = "\n".join(text for text, _ in late)
            expected = _expected(tuple(s for _, s in before), tuple(s for _, s in late))
            mode = HandlerFlow({}).property_mode(node, "Цель", "rule").settled()
            assert mode.variants == expected, (
                node.values["ПередВыгрузкой"],
                node.values["ПриВыгрузке"],
            )
            checked += 1
    assert checked == len(FORMS) ** length * (length + 1)


PKO_FORMS: list[tuple[str, Step]] = [
    (f"{Y} = Истина;", YES),
    (f"{Y} = Ложь;", NO),
    (f"{Y} = Не {Y};", ("set", ("x", "flip"))),
    (f"{SENT} = Истина;", ("set", ("empty", True))),
    (f"{SENT} = Ложь;", ("set", ("empty", False))),
    ("Отказ = Истина;", ("set", ("refuse", True))),
    ("Возврат;", ("return", None)),
    (f"Если Ф Тогда {Y} = Ложь; КонецЕсли;", ("branch", [(NO,), ()])),
    (
        f"Если Ф Тогда Отказ = Истина; Иначе {Y} = Ложь; КонецЕсли;",
        ("branch", [(("set", ("refuse", True)),), (NO,)]),
    ),
]


@pytest.mark.parametrize("start", ["whole", "reference", "unread"])
def test_exhaustive_called_pko(start: str) -> None:
    """Глобальный обработчик и `ПередВыгрузкой` ПКО: до трёх операторов на оба события."""
    first = {"whole": False, "reference": True, "unread": UNSEEN}[start]
    rules = load_exchange_rules(exchange(pko("Цель", LINK, LINK)))
    target = rules.pko()[0]
    for length in range(4):
        for chosen in product(PKO_FORMS, repeat=length):
            for cut in range(length + 1):
                common, own = chosen[:cut], chosen[cut:]
                states: list[Values] = [{"x": first, "refuse": False, "empty": False}]
                for part in (common, own):
                    states = _finish(tuple(s for _, s in part), states)
                    states = [s for s in states if s["refuse"] is not True]
                expected = {
                    "reference"
                    if s["x"] is True or s["empty"] is True
                    else ("whole" if s["x"] is False else "unread")
                    for s in states
                }
                target.values["ПередВыгрузкой"] = "\n".join(text for text, _ in own)
                flow = HandlerFlow({}, "\n".join(text for text, _ in common))
                mode = flow.through(target, Mode(frozenset({start}), "вызов"))
                assert mode.variants == expected, (flow.global_event, target.values)


# --- 2.5. Остальные места ---------------------------------------------------------------------

Sides = tuple


def outcome(report: object, check: str) -> str:
    """Что видит пользователь: замечание, «не проверено» или ничего."""
    found = bool(hits(report, check)), bool(skips(report, check))  # type: ignore[arg-type]
    return {
        (True, False): "finding",
        (False, True): "skipped",
        (False, False): "silent",
        (True, True): "both",
    }[found]


@pytest.mark.parametrize(
    ("event", "code", "expected"),
    [
        ("ПослеЗагрузки", "", "finding"),
        ("ПослеЗагрузки", "Объект.Проведен = Истина;", "silent"),
        ("ПослеЗагрузки", "Объект.Проведен = Ф();", "silent"),
        ("ПослеЗагрузки", 'Объект["Проведен"] = Истина;', "silent"),
        ("ПослеЗагрузки", 'Объект["Номер"] = 1;', "finding"),
        ("ПослеЗагрузки", "Если Ф Тогда Объект.Проведен = Истина; КонецЕсли;", "skipped"),
        ("ПослеЗагрузки", "Объект[Имя] = Истина;", "skipped"),
        ("ПослеЗагрузки", "Заполнить(Объект);", "skipped"),
        ("ПослеЗагрузки", "Объект.Записать(Режим);", "skipped"),
        ("ПослеЗагрузки", "Объект.УстановитьНовыйНомер();", "finding"),
        ("ПослеЗагрузки", "Объект.Товары.Очистить();", "finding"),
        ("ПослеЗагрузки", "Док = Объект; Док.Проведен = Истина;", "skipped"),
        ("ПослеЗагрузки", 'С = Новый Структура("О", Объект); Ф(С);', "skipped"),
        ("ПослеЗагрузки", "Если Объект.Проведен = Истина Тогда КонецЕсли;", "finding"),
        ("ПередВыгрузкой", 'РежимЗаписи = "Проведение";', "silent"),
        ("ПередВыгрузкой", 'РежимЗаписи = "Проведение"; РежимЗаписи = "";', "finding"),
        ("ПередВыгрузкой", "РежимЗаписи = Источник.Режим;", "skipped"),
        ("ПриВыгрузке", 'РежимЗаписи = "Проведение";', "finding"),
        ("ПередЗагрузкой", 'РежимЗаписи = "Запись";', "silent"),
        ("ПередЗагрузкой", "РежимЗаписи = РежимЗаписиДокумента.Проведение;", "finding"),
        ("ПередЗагрузкой", 'Отказ = Истина; РежимЗаписи = "";', "silent"),
    ],
)
def test_document_posting(sides: Sides, event: str, code: str, expected: str) -> None:
    report = run(income(extra=handler(event, code)), sides[0], sides[1])
    assert outcome(report, "structure.document_posting") == expected


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("Значение = 1;", "silent"),
        ("Отказ = Истина;", "silent"),
        ("Пусто = Истина;", "silent"),
        ('Выражение = "1";', "silent"),
        ("Отказ = Истина; Отказ = Ложь;", "finding"),
        ("Значение = Неопределено;", "finding"),
        ("Если Ф Тогда Отказ = Истина; КонецЕсли;", "skipped"),
        ("Если Ф Тогда Отказ = Истина; Иначе Значение = 1; КонецЕсли;", "silent"),
        ("Значение = Ф();", "skipped"),
        ("А = 1;", "finding"),
    ],
)
def test_incoming_key(sides: Sides, code: str, expected: str) -> None:
    extra = "<ПолучитьИзВходящихДанных>true</ПолучитьИзВходящихДанных>"
    report = run(
        income(pks("Артикул", "Артикул", extra + handler("ПередВыгрузкой", code))),
        sides[0],
        sides[1],
    )
    assert outcome(report, "structure.incoming_key") == expected


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("ОбъектМодифицирован = Ложь;", "finding"),
        ("Если Ф Тогда ОбъектМодифицирован = Ложь; КонецЕсли;", "finding"),
        ("ОбъектМодифицирован = Ложь; ОбъектМодифицирован = Истина;", "silent"),
        ("ОбъектМодифицирован = Ф();", "skipped"),
        ("Выполнить(Текст);", "skipped"),
        ("А = ОбъектМодифицирован;", "silent"),
    ],
)
def test_modified_flag(sides: Sides, code: str, expected: str) -> None:
    report = run(income(extra=handler("ПослеЗагрузки", code)), sides[0], sides[1])
    assert outcome(report, "handlers.ignored_modified_flag") == expected


@pytest.mark.parametrize(
    ("code", "key", "cache"),
    [
        ("Ключ = Ссылка; Память = Истина;", "silent", "silent"),
        ("Ключ = Ссылка;", "finding", "silent"),
        ("Память = Истина;", "silent", "finding"),
        ("Память = Истина; Память = Ложь;", "silent", "silent"),
        ("Если Ф Тогда Ключ = Ссылка; Память = Истина; КонецЕсли;", "silent", "silent"),
        ("Память = Истина; Если Ф Тогда Ключ = Ссылка; КонецЕсли;", "silent", "finding"),
        ("Ключ = Ссылка; Память = Ф();", "skipped", "silent"),
        ("Память = Ф();", "silent", "skipped"),
        ("Если Ф Тогда Ключ = Ссылка; Иначе Память = Истина; КонецЕсли;", "finding", "finding"),
    ],
)
def test_export_key_and_cache(sides: Sides, code: str, key: str, cache: str) -> None:
    full = code.replace("Ключ", "КлючВыгружаемыхДанных").replace("Память", "ЗапоминатьВыгруженные")
    report = run(income(extra=handler("ПередВыгрузкой", full)), sides[0], sides[1])
    assert outcome(report, "handlers.export_key") == key
    assert outcome(report, "handlers.export_cache_without_key") == cache


def test_every_place_reads_algorithms_and_order(sides: Sides) -> None:
    """Алгоритм подставляется на место вызова: присвоенное после него сильнее."""
    algorithm = (
        '<Алгоритм Имя="Провести"><Текст>Объект.Проведен = Истина;</Текст></Алгоритм>'
        '<Алгоритм Имя="НеМенять"><Текст>ОбъектМодифицирован = Ложь;</Текст></Алгоритм>'
    )
    extra = handler(
        "ПослеЗагрузки",
        "Выполнить(Алгоритмы.Провести); Выполнить(Алгоритмы.НеМенять); ОбъектМодифицирован = 1;",
    )
    pvd = "<Правило><Код>В</Код><КодПравилаКонвертации>Приход</КодПравилаКонвертации></Правило>"
    xml = exchange(pko("Приход", DOC, DOC, extra=extra), pvd, algorithms=algorithm)
    report = run(xml, sides[0], sides[1])
    assert outcome(report, "structure.document_posting") == "silent"
    assert outcome(report, "handlers.ignored_modified_flag") == "silent"


# --- Один режим во всех ответах ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("link", "own", "call", "whole", "reference_only"),
    [
        ("", "", "reference", False, True),
        (f"{X} = Истина;", "", "whole", True, False),
        (f"{X} = Истина; {X} = Ложь;", "", "reference", False, True),
        (f"Если Ф Тогда {X} = Истина; КонецЕсли;", "", "unknown", None, False),
        (f"{X} = Ф();", "", "unknown", None, None),
        ("", f"{Y} = Ложь;", "whole", True, False),
        (f"{X} = Истина;", f"{Y} = Истина;", "reference", False, True),
        ("Выполнить(Текст);", "", "unknown", None, None),
        ("", "Отказ = Истина;", "not_called", False, False),
        # Реквизит «Лица» без кода и типа: его значение могло бы выбрать и само «Лица».
        ("Отказ = Истина;", "", "not_called", False, None),
    ],
)
def test_one_mode_in_every_answer(
    tmp_path: Path,
    link: str,
    own: str,
    call: str,
    whole: bool | None,
    reference_only: bool | None,
) -> None:
    """Связь, строка ПКО, остановка реквизита и проверка отвечают одно и то же."""
    extra = "<КодПравилаКонвертации>Лица</КодПравилаКонвертации>" + handler("ПередВыгрузкой", link)
    source = tmp_path / "rules.xml"
    source.write_bytes(
        exchange(
            pko("Приход", DOC, DOC, pks("Лицо", "Лицо", extra))
            + pko("Лица", LINK, LINK, pks("ИНН", "ИНН"), handler("ПередВыгрузкой", own)),
            "<Правило><Код>В</Код><ОбъектВыборки>ДокументСсылка.Приход</ОбъектВыборки>"
            "<КодПравилаКонвертации>Приход</КодПравилаКонвертации></Правило>",
        )
    )
    service = Kd2Service(Settings(cache_dir=tmp_path / "cache", workspace=tmp_path / "work"))
    pid = service.rules_open(str(source))["project_id"]
    trace = service.rules_trace(pid, "Приход", depth=1)
    cascade = next(row for row in trace["cascades"]["items"] if row["target"] == "Лица")
    called = next(row for row in trace["calls"]["items"] if row["target"] == "Лица")
    row = next(row for row in trace["pko"]["items"] if row["code"] == "Лица")
    assert cascade["validation_mode"] == call
    assert called["whole"] is whole
    assert cascade["reference_only"] is reference_only
    assert row["reference_only"] is reference_only
    # Неизвестное и несостоявшийся вызов без причины пользователю не показываются.
    explained = call in ("unknown", "not_called")
    assert bool(cascade.get("mode_reason")) == bool(called.get("mode_reason")) == explained
    assert bool(row.get("mode_reason")) == (reference_only is None)
    unnamed = call == "not_called"
    assert row["unreachable"] is (None if unnamed and reference_only is None else unnamed)

    prop = service.rules_trace(pid, "Лица", property="ИНН")["property"]
    short = service.rules_trace(pid, "Лица", property="ИНН")["pko"]["items"][0]
    assert short["reference_only"] is reference_only
    # Сокращённый ответ держит причину рядом с `null`, ту же, что полный.
    assert short.get("mode_reason") == row.get("mode_reason")
    reasons = {stop["reason"] for stop in prop["stops"]}
    assert ("reference_only" in reasons) == (reference_only is True)
    about = "явно не вызывается" if unnamed else "целиком или только ссылкой"
    doubts = [text for text in prop["unchecked"] if about in text]
    assert bool(doubts) == (reference_only is None)

    report = service.rules_validate(pid, None, None, None, "structure.", 0, 200)
    checks = {item["check"] for item in report["issues"]["items"] if "«Лица»" in item["address"]}
    skipped = {
        item["check"]
        for item in report["skipped"]
        if item["reason"].startswith("ПКО «Лица»") and item["check"] == "structure.pko_ref_only"
    }
    assert ("structure.pko_ref_only" in checks) == (reference_only is True)
    assert bool(skipped) == (reference_only is None and not unnamed)
    assert ("structure.pko_unreachable" in checks) == (call == "not_called")


def test_graph_is_the_only_source_of_modes() -> None:
    """Проверки берут режим у графа: своего разбора флага в них нет."""
    root = Path(build_call_graph.__code__.co_filename).parents[1]
    flags = ("выгрузитьобъект", "толькополучитьузелссылки")
    found = {
        path.name
        for path in root.rglob("*.py")
        for line in path.read_text(encoding="utf-8").splitlines()
        if any(f'"{flag}"' in line for flag in flags)
    }
    assert found == {"handler_flow.py"}


@pytest.mark.parametrize("name", ["Алгоритмы.Вызов", 'Алгоритмы["Вызов"]', 'Алгоритмы [ "ВЫЗОВ" ]'])
def test_algorithm_named_in_brackets(name: str) -> None:
    """Имя в скобках — то же имя: вызовы из алгоритма видят и граф, и обход."""
    algorithm = '<Алгоритм Имя="Вызов"><Текст>ВыгрузитьПоПравилу(,,,,"Цель");</Текст></Алгоритм>'
    goal = pko("Цель", NOMENCLATURE, NOMENCLATURE)
    head = pko("Шапка", DOC, DOC, extra=handler("ПередВыгрузкой", f"Выполнить({name});"))
    graph = build_call_graph(load_exchange_rules(exchange(head + goal, algorithms=algorithm)))
    assert graph.exported_whole("Цель") is True


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('З["Текст"] = 1;', "З. Текст   = 1;"),
        ('З[ "Текст" ].А = "x[";', 'З.  Текст   .А = "x[";'),
        ('З["не имя"] = А["Б"];', 'З["не имя"] = А. Б  ;'),
        ('// З["Текст"]', '// З["Текст"]'),
        ("З[Имя] = 1;", "З[Имя] = 1;"),
        ('З["Текст"\n] = 1;', "З. Текст \n  = 1;"),
    ],
)
def test_dotted_text_keeps_positions(text: str, expected: str) -> None:
    assert dotted_text(text) == expected
    assert len(dotted_text(text)) == len(text)


def expression(text: str) -> tuple[Token, ...]:
    return tuple(tokens(text))


def _by_rows(items: tuple[Token, ...], lookup, deep: int = 0) -> frozenset:
    """Прежнее вычисление `И` и `Или`: все сочетания исходов частей. Образец для перебора."""
    for words, absorbing in ((flow._OR, True), (flow._AND, False)):
        parts = flow._split(items, words)
        if len(parts) > 1:
            found = set()
            for row in product(*(_by_rows(part, lookup, deep + 1) for part in parts)):
                truths = {value.truth for value in row}
                if absorbing in truths:
                    found.add(flow.TRUE if absorbing else flow.FALSE)
                elif None in truths:
                    found.add(flow.COMPUTED)
                else:
                    found.add(flow.FALSE if absorbing else flow.TRUE)
            return frozenset(found)
    return flow.evaluate(items, lookup, deep)


# Все виды частей: один исход и все их пары и тройки — через `?(…)` с неизвестным условием.
_PARTS = {
    "Истина": 1,
    "Ложь": 1,
    "Данные": 1,
    "?(Данные, Истина, Ложь)": 2,
    "?(Данные, Истина, Данные)": 2,
    "?(Данные, Ложь, Данные)": 2,
    "?(Данные, Истина, ?(Данные, Ложь, Данные))": 3,
}


def test_condition_outcomes_match_the_full_enumeration() -> None:
    for text, outcomes in _PARTS.items():
        assert len(flow.evaluate(expression(text), lambda _: None)) == outcomes, text
    checked = 0
    for size in range(1, 5):
        for parts in product(_PARTS, repeat=size):
            for word in ("И", "Или"):
                items = expression(f" {word} ".join(parts))
                assert flow.evaluate(items, lambda _: None) == _by_rows(items, lambda _: None), (
                    word,
                    parts,
                )
                checked += 1
    for first, second in product(product(_PARTS, repeat=2), repeat=2):
        items = expression(f"{first[0]} И {first[1]} Или {second[0]} И Не ({second[1]})")
        assert flow.evaluate(items, lambda _: None) == _by_rows(items, lambda _: None), items
        checked += 1
    assert checked == 2 * (7 + 7**2 + 7**3 + 7**4) + 7**4
    # Порядок частей исход не меняет (выше — все перестановки): дальше хватает наборов.
    for size in (5, 6):
        for parts in combinations_with_replacement(_PARTS, size):
            for word in ("И", "Или"):
                items = expression(f" {word} ".join(parts))
                assert flow.evaluate(items, lambda _: None) == _by_rows(items, lambda _: None)


@pytest.mark.parametrize("word,last", [("И", "Ложь"), ("Или", "Истина")])
def test_long_condition_takes_no_time(word: str, last: str) -> None:
    """24 части с двумя исходами раньше требовали 2^24 сочетаний."""
    long = f" {word} ".join(["?(Данные, Истина, Ложь)"] * 200)
    started = perf_counter()
    both = flow.evaluate(expression(long), lambda _: None)
    one = flow.evaluate(expression(f"{long} {word} {last}"), lambda _: None)
    assert perf_counter() - started < 1
    assert both == {flow.TRUE, flow.FALSE}
    assert one == {flow.FALSE if last == "Ложь" else flow.TRUE}


@pytest.mark.parametrize("last", ["", " И Ложь"])
def test_rules_with_a_long_condition_are_checked_fast(tmp_path: Path, last: str) -> None:
    """То же условие в обработчиках ПКС и ПКО: быстра вся проверка правил, а не одна свёртка."""
    long = " И ".join(["?(Данные, Истина, Ложь)"] * 200)
    code = handler("ПередВыгрузкой", f"Если {long}{last} Тогда {X} = Истина; КонецЕсли;")
    extra = f"<КодПравилаКонвертации>Лица</КодПравилаКонвертации>{code}"
    body = pko("Приход", DOC, DOC, pks("Лицо", "Лицо", extra), code) + pko("Лица", LINK, LINK)
    path = tmp_path / "rules.xml"
    export = "<Правило><Код>В</Код><КодПравилаКонвертации>Приход</КодПравилаКонвертации></Правило>"
    path.write_bytes(exchange(body, export))
    service = Kd2Service(Settings(cache_dir=tmp_path / "cache", workspace=tmp_path / "work"))
    project = service.rules_open(str(path))["project_id"]
    started = perf_counter()
    report = service.rules_validate(project, None, None, None, None, 0, 200)
    assert perf_counter() - started < 1
    # Условие вычислено: всегда ложное оставляет «Лица» только ссылкой, иначе это не доказано.
    checks = {item["check"] for item in report["issues"]["items"] if "«Лица»" in item["address"]}
    assert ("structure.pko_ref_only" in checks) is bool(last)


def test_nested_choice_reads_every_branch_once() -> None:
    """Ветка `?(…)` вычислялась заново на каждый исход условия: работа росла вдвое с уровнем."""
    for condition in ("Данные", "?(Данные, Истина, Иное)", "?(Данные, Истина, ?(Данные, Ложь, Б))"):
        text, asked = "Дно", []
        for _ in range(20):
            text = f"?({condition}, {text}, Ложь)"
        flow.evaluate(expression(text), lambda name, seen=asked: seen.append(name))
        assert asked.count("дно") == 1, condition
        assert len(asked) <= 20 * 4 + 1
