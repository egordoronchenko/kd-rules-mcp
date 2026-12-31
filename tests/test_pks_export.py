"""Все сочетания признаков ПКС, от которых зависит ветка выгрузки БСП, и ответы сервера по ним.

Ожидания записаны отдельно от `export_kind` по строкам БСП:12197–12323: сверка, проверки поиска и
выгрузка расходились в ответах по одному случаю за раз.
"""

from itertools import product
from random import Random
from typing import Any

from kd_rules_mcp.kd2.model import ExchangeRules
from kd_rules_mcp.kd2.rules_io import load_exchange_rules
from kd_rules_mcp.live.compare_rules import pko_queries
from kd_rules_mcp.validation.search import (
    NAME_NOT_SEARCH_PROP,
    PARAM_NOT_IN_SEARCH,
    PARAM_NOT_PASSED,
    check_search_objects,
    check_search_params,
)

_UID = "{УникальныйИдентификатор}"
_SUBCONTO = "ВидыСубконтоСчета"
_SEARCH = 'А = ПараметрыОбъекта["Пар"]; СтрокаИменСвойствПоиска = "Зона";'
_KEY = '<Свойство Поиск="true"><Код>1</Код><Источник Имя="Код"/><Приемник Имя="Код"/></Свойство>'
_SIMPLE = ("Строка", "Число", "Дата", "Булево")
_DOMAIN = {
    "kinds": [*((name, name) for name in _SIMPLE), ("", ""), ("Строка", "Число"), ("строка",) * 2],
    "view": ["", "Реквизит", _SUBCONTO],
    "code": ["2", _UID],
    "parameter": ["", "Пар"],
    "flags": ["", ' Поиск="true"', ' Обязательное="true"', ' Поиск="true" Обязательное="true"'],
    "event": ["", "ПередВыгрузкой", "ПриВыгрузке", "ПослеВыгрузки"],
    "text": ["А = 1;", "// пусто"],
    "source": ["Зона", ""],
    "target": ["Зона", ""],
    "incoming": [False, True],
    "rule": ["", "Х"],
    "disabled": [False, True],
    # Соседняя обычная ПКС на реквизит «Зона»: её источник и место.
    "neighbour": [None, ("Зона", True), ("Зона", False), ("Другой", True), ("Другой", False)],
}


def _cases() -> list[dict[str, Any]]:
    """Все сочетания основных признаков и случайная, но постоянная выборка полного набора."""
    first = {name: values[:1] for name, values in _DOMAIN.items()}
    main = ("kinds", "view", "code", "parameter", "flags")
    grid = product(*({**first, **{name: _DOMAIN[name] for name in main}}).values())
    picked = Random(20261231)
    sample = ([picked.choice(values) for values in _DOMAIN.values()] for _ in range(3000))
    return [dict(zip(_DOMAIN, values, strict=True)) for values in (*grid, *sample)]


def _rules(properties: str) -> ExchangeRules:
    return load_exchange_rules(
        (
            "<ПравилаОбмена><ВерсияФормата>2.01</ВерсияФормата><ПравилаКонвертацииОбъектов>"
            "<Правило><Код>П</Код><Источник>СправочникСсылка.П</Источник>"
            "<Приемник>СправочникСсылка.П</Приемник>"
            f"<ПоследовательностьПолейПоиска>{_SEARCH}</ПоследовательностьПолейПоиска>"
            f"<Свойства>{properties}</Свойства></Правило></ПравилаКонвертацииОбъектов>"
            "</ПравилаОбмена>"
        ).encode()
    )


def _property(case: dict[str, Any]) -> str:
    off = ' Отключить="true"' if case["disabled"] else ""
    event, incoming = case["event"], str(case["incoming"]).lower()
    return (
        f"<Свойство{case['flags']}{off}><Код>{case['code']}</Код>"
        f'<Источник Имя="{case["source"]}" Тип="{case["kinds"][0]}"/>'
        f'<Приемник Имя="{case["target"]}" Тип="{case["kinds"][1]}" Вид="{case["view"]}"/>'
        f"<ИмяПараметраДляПередачи>{case['parameter']}</ИмяПараметраДляПередачи>"
        f"<КодПравилаКонвертации>{case['rule']}</КодПравилаКонвертации>"
        f"<ПолучитьИзВходящихДанных>{incoming}</ПолучитьИзВходящихДанных>"
        + (f"<{event}>{case['text']}</{event}>" if event else "")
        + "</Свойство>"
    )


def _skip_reason(case: dict[str, Any]) -> str:
    """Почему ПКС не сверяется; пусто — уходит реквизитом и сверяется."""
    left, right = case["kinds"]
    simple = left == right and left in _SIMPLE and not case["event"]
    simple = simple and not case["rule"] and not case["incoming"]
    if case["disabled"]:
        return "disabled"
    if not simple and (case["view"] == _SUBCONTO or case["code"] == _UID):
        return "special"
    if not simple and case["parameter"]:
        return "parameter"
    if case["event"]:
        return "handler"
    if not case["target"]:
        return "no_target"
    return "" if case["source"] and not case["incoming"] else "no_source"


def test_answers_follow_export_branch() -> None:
    for case in _cases():
        near = case["neighbour"]
        plain = ""
        if near:
            sides = f'<Источник Имя="{near[0]}"/><Приемник Имя="Зона"/>'
            plain = f"<Свойство><Код>9</Код>{sides}</Свойство>"
        zone = _property(case)
        rules = _rules(_KEY + (zone + plain if near is None or near[1] else plain + zone))

        reason = _skip_reason(case)
        search = bool(case["flags"])
        writes = bool(case["target"]) and reason not in ("disabled", "special", "parameter")
        # Одинаковые ПКС — это одна; разные на один реквизит обе не сверяются.
        same = not reason and near is not None and near[0] == "Зона" and not case["rule"]
        clash = bool(near) and writes and not same
        if clash and not reason:
            reason = "several_rules"
        fields = [] if reason else [(case["source"], case["target"])]
        if near and not clash and not same:
            fields.append((near[0], "Зона"))
        label = case["target"] or case["source"] or case["code"]
        skipped = [{"property": label, "reason": reason}] if reason else []
        if near and clash:
            other = {"property": "Зона", "reason": "several_rules"}
            skipped = [*skipped, other] if near[1] else [other, *skipped]
        lost = [label] if search and reason not in ("", "disabled", "parameter") else []

        built = pko_queries(rules, "П", None, None)
        columns = "".join(f", Т.{left} КАК {right}" for left, right in fields)
        assert built.source == f"ВЫБРАТЬ Т.Код КАК Код{columns} ИЗ Справочник.П КАК Т", case
        assert built.skipped == skipped, case
        assert built.key == ["Код", *(["Зона"] if search and not reason else [])], case
        assert built.lost_search == lost, case

        found = {issue.check for issue in check_search_params(rules).issues}
        found |= {issue.check for issue in check_search_objects(rules).issues}
        sends = _skip_reason(case) == "parameter"
        keeps = search and writes
        assert (PARAM_NOT_PASSED in found) == (not sends), case
        assert (PARAM_NOT_IN_SEARCH in found) == (sends and not search), case
        assert (NAME_NOT_SEARCH_PROP in found) == (not keeps), case


def test_names_are_read_without_trailing_space() -> None:
    """Пробелы справа БСП у атрибута снимает, слева — нет (БСП:4260-4264)."""
    zone = '<Свойство><Код>{}</Код><Источник Имя="{}"/><Приемник Имя="{}"/></Свойство>'
    alone = pko_queries(_rules(_KEY + zone.format(2, "Зона ", "Зона ")), "П", None, None)
    assert alone.source == "ВЫБРАТЬ Т.Код КАК Код, Т.Зона КАК Зона ИЗ Справочник.П КАК Т"
    assert alone.skipped == []

    pair = zone.format(2, "Зона", "Зона") + zone.format(3, "Другой", "Зона ")
    both = pko_queries(_rules(_KEY + pair), "П", None, None)
    assert both.source == "ВЫБРАТЬ Т.Код КАК Код ИЗ Справочник.П КАК Т"
    assert both.skipped == [{"property": "Зона", "reason": "several_rules"}] * 2

    ahead = pko_queries(_rules(_KEY + zone.format(2, "Зона", " Зона")), "П", None, None)
    assert ahead.skipped == [{"property": " Зона", "reason": "complex_name"}]
