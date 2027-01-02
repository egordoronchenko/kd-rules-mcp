"""Перебор для `rules_trace` и групп ПКС: ожидания записаны отдельно от `export_kind`.

Порядок веток — БСП:12197–12323; для группы он тот же, но упрощённой выгрузки у неё нет
(БСП:5150-5198).
"""

from itertools import product
from pathlib import Path

import pytest

from kd_rules_mcp.kd2.rules_io import load_exchange_rules
from kd_rules_mcp.live.compare_rules import pko_queries
from kd_rules_mcp.service import Kd2Service, Settings

pytestmark = pytest.mark.usefixtures("connected_inputs")

_UID = "{УникальныйИдентификатор}"
_SUBCONTO = "ВидыСубконтоСчета"
_SAID = {"subconto": "узлами субконто", "identifier": "UUID источника"}
_DOC, _HAVE = "ДокументСсылка.З", "СправочникСсылка.Есть"


def _property(kind: str, view: str, code: str, parameter: str, target: str, extra: str) -> str:
    return (
        f'<Свойство><Код>{code}</Код><Источник Имя="Зона" Тип="{kind}"/>'
        f'<Приемник Имя="{target}" Тип="{kind}" Вид="{view}"/>'
        f"<ИмяПараметраДляПередачи>{parameter}</ИмяПараметраДляПередачи>{extra}</Свойство>"
    )


def _group(code: str, view: str, name: str, inner: str, attrs: str = "") -> str:
    return (
        f'<Группа{attrs}><Код>{code}</Код><Источник Имя="{name}"/>'
        f'<Приемник Имя="{name}" Вид="{view}"/>{inner}</Группа>'
    )


def _rule(code: str, name: str, properties: str) -> str:
    return (
        f"<Правило><Код>{code}</Код><Источник>{name}</Источник><Приемник>{name}</Приемник>"
        f"<Свойства>{properties}</Свойства></Правило>"
    )


def _rules(body: str) -> str:
    return (
        "<ПравилаОбмена><ВерсияФормата>2.01</ВерсияФормата>"
        f"<ПравилаКонвертацииОбъектов>{body}</ПравилаКонвертацииОбъектов>"
        "<ПравилаВыгрузкиДанных><Правило><Код>В</Код>"
        f"<ОбъектВыборки>{_DOC}</ОбъектВыборки><КодПравилаКонвертации>З</КодПравилаКонвертации>"
        "</Правило></ПравилаВыгрузкиДанных></ПравилаОбмена>"
    )


def _branch(simple: bool, view: str, code: str, parameter: str) -> str:
    if simple:
        return "field"
    if view:
        return "subconto"
    if code == _UID:
        return "identifier"
    return "parameter" if parameter else "field"


@pytest.mark.parametrize("group", ["", "7", _UID])
@pytest.mark.parametrize("handler", ["", "ПередВыгрузкой", "ПриВыгрузке", "ПослеВыгрузки"])
def test_trace_follows_export_branch(tmp_path: Path, group: str, handler: str) -> None:
    service = Kd2Service(Settings(cache_dir=tmp_path / "cache", workspace=tmp_path / "work"))
    kinds = ("", "Строка", "СправочникСсылка.Х", _HAVE)
    cases = product(kinds, ("", _SUBCONTO), ("2", _UID), ("", "Пар"), ("", "Нет"), ("Зона", ""))
    for number, case in enumerate(cases):
        kind, view, code, parameter, rule, target = case
        extra = f"<КодПравилаКонвертации>{rule}</КодПравилаКонвертации>"
        extra += f"<{handler}>А = 1;</{handler}>" if handler else ""
        zone = _property(kind, view, code, parameter, target, extra)
        body = _rule("З", _DOC, _group(group, "", "", zone) if group else zone)
        path = tmp_path / f"r{number}.xml"
        path.write_text(_rules(body + _rule("Есть", _HAVE, "")), encoding="utf-8")
        project = service.rules_open(str(path))["project_id"]
        section = service.rules_trace(project, "З", property="Зона")["property"]
        service.rules_close(project)

        branch = _branch(kind == "Строка" and not handler and not rule, view, code, parameter)
        stops: list[str] = []
        special = group == _UID or branch in ("subconto", "identifier")
        if not special:
            by_type = not rule and kind == "СправочникСсылка.Х"
            replaced = handler == "ПередВыгрузкой" or (by_type and handler == "ПриВыгрузке")
            if (rule or by_type) and not replaced:
                stops.append("rule_missing")
            builds = handler in ("ПриВыгрузке", "ПослеВыгрузки")
            if branch == "parameter" or (not target and not builds):
                stops.append("no_target")
        assert sorted(item["reason"] for item in section["stops"]) == sorted(stops), case
        said = "до её свойств не доходит" if group == _UID else _SAID.get(branch, "")
        found = [item for item in section["unchecked"] if "БСП:12246-12267" in item]
        assert len(found) == int(special) and all(said in item for item in found), case

        chosen = section["rules"]["items"][0]["value_rule"]
        if branch in ("subconto", "identifier"):
            choice = "unknown" if branch == "subconto" else "not_needed"
        elif rule or not kind:
            choice = "explicit" if rule else "unknown"
        else:
            choice = "not_needed" if kind == "Строка" else "by_type"
        address = "ПКО «Есть»" if choice == "by_type" and kind == _HAVE else None
        assert (chosen["choice"], chosen["address"]) == (choice, address), case


_COLLECTIONS = (
    "ТабличнаяЧасть",
    "ПодчиненныйСправочник",
    "НаборЗаписейПоследовательности",
    "НаборДвиженийРегистраНакопления",
)
# Событие группы и мешает ли оно сверке: у простой группировки события строки не исполняются
# (БСП:11079-11118, 11174-11212, 11322-11398).
_EVENTS = {
    "": False,
    "ПередВыгрузкой": False,
    "ПриВыгрузке": False,
    "ПослеВыгрузки": False,
    "ПередОбработкойВыгрузки": True,
    "ПослеОбработкиВыгрузки": True,
}


@pytest.mark.parametrize("neighbour", [False, True])
@pytest.mark.parametrize("event", _EVENTS)
def test_group_is_compared_as_exported(event: str, neighbour: bool) -> None:
    key = '<Свойство Поиск="true"><Код>1</Код><Источник Имя="Код"/><Приемник Имя="Код"/></Свойство>'
    other = '<Свойство><Код>9</Код><Источник Имя="Другой"/><Приемник Имя="Зона"/></Свойство>'
    handler = f"<{event}>А = 1;</{event}>" if event else ""
    for case in product(
        ("7", _UID),
        ("", _SUBCONTO, *_COLLECTIONS),
        ("", ' Отключить="true"'),
        ("", "Строка"),
        ("", _SUBCONTO),
        ("2", _UID),
        ("", "Пар"),
        ("", ' Поиск="true"', ' Обязательное="true"'),
    ):
        code, view, disabled, kind, child_view, child_code, parameter, flag = case
        child = _property(kind, child_view, child_code, parameter, "Зона", "")
        child = child.replace("<Свойство>", f"<Свойство{flag}>")
        table = view in _COLLECTIONS
        group = _group(code, view, "ТЧ" if table else "", handler + child, disabled)
        body = _rule("З", _DOC, key + group + (other if neighbour else ""))
        built = pko_queries(load_exchange_rules(_rules(body).encode()), "З", None, None)

        branch = _branch(kind == "Строка", child_view, child_code, parameter)
        own = {"field": "", "parameter": "parameter"}.get(branch, "special")
        if disabled:
            reason = "disabled"
        elif view == _SUBCONTO or code == _UID:
            reason = "special"
        elif table:
            reason = "table"
        else:
            reason = own or ("handler" if _EVENTS[event] else "")
        clash = neighbour and reason in ("", "handler")
        skipped = [("ТЧ" if table else "Зона", reason or "several_rules")]
        skipped = skipped if reason or clash else []
        skipped += [("Зона", "several_rules")] if clash else []
        column = "" if clash else ", Т.Другой КАК Зона" if neighbour else ""
        column = ", Т.Зона КАК Зона" if not reason and not neighbour else column
        assert built.source == f"ВЫБРАТЬ Т.Код КАК Код{column} ИЗ Документ.З КАК Т", case
        assert [(item["property"], item["reason"]) for item in built.skipped] == skipped, case
        assert built.key == ["Код"] and not built.lost_search, case


@pytest.mark.parametrize("event", _EVENTS)
@pytest.mark.parametrize("kind", ["", _SUBCONTO, *_COLLECTIONS])
def test_group_kind_is_read_without_trailing_space(kind: str, event: str) -> None:
    """Пробел справа в `Вид` группу не меняет, слева — делает простой (БСП:4260-4264)."""
    key = '<Свойство Поиск="true"><Код>1</Код><Источник Имя="Код"/><Приемник Имя="Код"/></Свойство>'
    child = _property("", "", "2", "", "Зона", "")
    handler = f"<{event}>А = 1;</{event}>" if event else ""

    def built(view: str) -> tuple[str, list[dict[str, str]]]:
        body = _rule("З", _DOC, key + _group("7", view, "ТЧ", handler + child))
        found = pko_queries(load_exchange_rules(_rules(body).encode()), "З", None, None)
        return found.source, found.skipped

    exact = built(kind)
    assert built(f"{kind} ") == built(f"{kind}\t") == exact
    reason = "table" if kind in _COLLECTIONS else "special" if kind else ""
    reason = reason or ("handler" if _EVENTS[event] else "")
    assert [item["reason"] for item in exact[1]] == ([reason] if reason else [])
    # «НаборДвижений» БСП ищет внутри строки, остальные виды сравнивает целиком.
    if kind and "НаборДвижений" not in kind:
        assert built(f" {kind}") == built("")
