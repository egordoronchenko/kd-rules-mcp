"""Варианты ключа по ПКО: какие поля чему отвечают, что ПКС делает со значением, как ищет обмен."""

import re
from dataclasses import dataclass, field
from typing import Any

from kd_rules_mcp.kd2.lookup import index_rules
from kd_rules_mcp.kd2.model import ExchangeRules, Node
from kd_rules_mcp.live.codegen.compare import REFERENCE_KINDS
from kd_rules_mcp.live.codegen.registration import _IDENT
from kd_rules_mcp.live.compare_rules import read_header
from kd_rules_mcp.live.link_rules import SEQUENCE, algorithm_targets, search_ways
from kd_rules_mcp.live.profile import Variant
from kd_rules_mcp.live.rule_columns import Property, enabled, text
from kd_rules_mcp.live.search_key import EXACT_DATE, by_period
from kd_rules_mcp.validation.call_graph import PKO_HANDLERS
from kd_rules_mcp.validation.structure import TARGET

MAX_KEYS = 10
MAX_FIELDS = 10
_TABLE = re.compile(rf"({'|'.join(REFERENCE_KINDS)})\.({_IDENT.pattern})")
_FIELD = re.compile(rf"{_IDENT.pattern}(?:\.{_IDENT.pattern}){{0,3}}")
_CHANGES = {
    "handler": "значение меняет или отменяет обработчик ПКС",
    "no_source": "у ПКС нет источника: значение считает код",
    "several_rules": "поле пишут несколько ПКС",
    "complex_name": "имя в ПКС сложное",
    "disabled": "ПКС отключена",
    "parameter": "ПКС пишет параметр, а не поле",
    "special": "ПКС служебная",
    "table": "поле — табличная часть",
}


@dataclass(slots=True)
class KeyPlan:
    """Что прочитать из двух баз и что к этому известно из правила."""

    tables: tuple[str, str]
    fields: tuple[list[str], list[str]]
    variants: list[Variant]
    search: dict[str, Any] | None = None
    notes: list[str] = field(default_factory=list)


def object_pair(objects: Any) -> tuple[str, str]:
    """Имена таблиц двух баз, заданные без правила."""
    if (
        not isinstance(objects, list)
        or len(objects) != 2
        or any(not isinstance(n, str) or _TABLE.fullmatch(n.strip()) is None for n in objects)
    ):
        raise ValueError(
            "objects: пара ссылочных объектов источника и приёмника, например "
            '["Справочник.Контрагенты", "Справочник.Контрагенты"]'
        )
    return objects[0].strip(), objects[1].strip()


def key_lists(keys: Any) -> list[list[str]]:
    """Варианты ключа: два и больше, поля не повторяются ни в ключе, ни набором."""
    shape = f"keys: от двух до {MAX_KEYS} вариантов, каждый — список имён полей источника"
    if not isinstance(keys, list) or not 2 <= len(keys) <= MAX_KEYS:
        raise ValueError(shape)
    found: list[list[str]] = []
    for key in keys:
        if not isinstance(key, list) or not 1 <= len(key) <= MAX_FIELDS:
            raise ValueError(shape)
        names = []
        for name in key:
            if not isinstance(name, str) or _FIELD.fullmatch(name.strip()) is None:
                raise ValueError(f"keys: «{name}» — не имя поля")
            names.append(name.strip())
        if len({name.casefold() for name in names}) != len(names):
            raise ValueError("keys: поле в ключе повторяется")
        found.append(names)
    if len({frozenset(n.casefold() for n in names) for names in found}) != len(found):
        raise ValueError("keys: варианты повторяются")
    return found


def _name_map(names: Any) -> dict[str, str]:
    """`names`: поле источника → поле приёмника."""
    if names is None:
        return {}
    if not isinstance(names, dict) or any(
        not isinstance(v, str) or _FIELD.fullmatch(v.strip()) is None for v in names.values()
    ):
        raise ValueError("names: поле источника → поле приёмника")
    return {str(name).strip().casefold(): value.strip() for name, value in names.items()}


def _sent(name: str, target: str, properties: list[Property]) -> list[str]:
    """Почему в поле приёмника ищется не хранимое значение поля источника; пусто — именно оно."""
    writers = [item for item in properties if item.target.casefold() == target.casefold()]
    active = [item for item in writers if item.writes]
    if not active:
        reason = writers[0].reason if writers else ""
        why = _CHANGES.get(reason, "ни одна ПКС это поле не заполняет")
        return [f"«{target}»: {why}"]
    found = []
    for item in active:
        if item.reason:
            found.append(f"«{target}»: {_CHANGES.get(item.reason, item.reason)}")
        elif item.source.casefold() != name.casefold():
            found.append(f"«{target}»: ПКС берёт значение из «{item.source}», а не из «{name}»")
        elif rule := text(item.node, "КодПравилаКонвертации"):
            found.append(f"«{target}»: значение переводит ПКО «{rule}»")
        elif item.node.values.get("ПриводитьКДлине"):
            found.append(f"«{target}»: ПКС приводит значение к длине")
    return list(dict.fromkeys(found))


def _target_of(name: str, properties: list[Property]) -> str:
    own = [item for item in properties if item.writes and item.source.casefold() == name.casefold()]
    own.sort(key=lambda item: (not item.search, bool(item.reason)))
    return own[0].target if own else ""


def _search_view(rules: ExchangeRules, pko: Node, properties: list[Property]) -> dict[str, Any]:
    """Как ПКО ищет объект и доходит ли до полей (БСП381:8538–8664, 8088–8114)."""
    by_uuid, by_fields = search_ways(pko)
    ways = [name for name, used in (("uuid", by_uuid), ("fields", by_fields)) if used]
    view: dict[str, Any] = {
        "ways": ways,
        "reaches_fields": by_fields,
        "fields": [item.target for item in properties if item.search and item.target],
    }
    # Без кода ПКО в ссылке загрузка берёт алгоритм любого ПКО с этим приёмником.
    algorithm = bool(text(pko, SEQUENCE)) or text(pko, TARGET) in algorithm_targets(
        index_rules(rules)
    )
    if algorithm:
        view["algorithm"] = "поля поиска выбирает обработчик «Последовательность полей поиска»"
    handlers = [name for name in PKO_HANDLERS if text(pko, name)]
    if text(rules.root, "ПередКонвертациейОбъекта"):
        handlers.append("ПередКонвертациейОбъекта (общий)")
    if handlers:
        view["handlers"] = handlers
    return view


def key_plan(
    rules: ExchangeRules | None,
    pko: str | None,
    objects: Any,
    keys: Any,
    names: Any,
) -> KeyPlan:
    """Разобрать вход области `keys`; отказ — до обращения к базам."""
    lists, mapping = key_lists(keys), _name_map(names)
    used = {name.casefold() for key in lists for name in key}
    spare = sorted(set(mapping) - used)
    if spare:
        raise ValueError(f"names: таких полей нет в keys: {', '.join(spare)}")
    properties: list[Property] | None = None
    search = None
    exact = False
    if rules is not None and pko:
        header = read_header(rules, pko)
        tables, properties = header.tables, header.properties
        search = _search_view(rules, header.pko, properties)
        exact = any(item.search and enabled(item.node, EXACT_DATE) for item in properties)
    else:
        tables = object_pair(objects)
    fields: tuple[list[str], list[str]] = ([], [])
    places: dict[tuple[str, str], int] = {}
    variants = []
    for key in lists:
        targets, spots, changed = [], [], []
        for name in key:
            target = mapping.get(name.casefold()) or (
                name if properties is None else _target_of(name, properties)
            )
            if not target:
                raise ValueError(
                    f"keys: у ПКО «{pko}» нет ПКС с источником «{name}»: укажите поле приёмника "
                    "в names"
                )
            if properties is not None:
                changed += _sent(name, target, properties)
            pair = name.casefold(), target.casefold()
            if pair not in places:
                places[pair] = len(fields[0])
                fields[0].append(name)
                fields[1].append(target)
            targets.append(target)
            spots.append(places[pair])
        variants.append(
            Variant(
                tuple(key),
                tuple(targets),
                tuple(spots),
                tuple(changed),
                by_period(tables[1], targets, exact),
            )
        )
    return KeyPlan(tables, fields, variants, search)
