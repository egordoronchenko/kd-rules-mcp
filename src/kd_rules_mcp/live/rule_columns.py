"""Колонки правила КД 2: что ПКС пишет в приёмник, чем сверяется и почему не сверяется."""

from collections.abc import Iterator
from dataclasses import dataclass

from kd_rules_mcp.kd2.lookup import RulesIndex, rule_for
from kd_rules_mcp.kd2.model import Node
from kd_rules_mcp.live.codegen.compare import REFERENCE_KINDS
from kd_rules_mcp.live.codegen.registration import _IDENT
from kd_rules_mcp.live.compare import EnumRule, EnumRules
from kd_rules_mcp.validation.address import side_name
from kd_rules_mcp.validation.call_graph import PKS_HANDLERS
from kd_rules_mcp.validation.pks_export import export_kind
from kd_rules_mcp.validation.search import _is_search
from kd_rules_mcp.validation.structure import SOURCE, TARGET, is_plain_group

_ENUM_REF = "ПеречислениеСсылка."
_ENUM = "Перечисление."
# Настройки ПКС, от которых зависит записанное значение: разные — это разные правила.
_SETTINGS = ("КодПравилаКонвертации", "ПриводитьКДлине", "НеЗамещать")
# У простой группировки исполняются только они: события строки — в цикле коллекции, до которого
# её выгрузка не доходит (БСП:11079–11118, 11174–11212, 11322–11398).
_GROUP_HANDLERS = ("ПередОбработкойВыгрузки", "ПослеОбработкиВыгрузки")


@dataclass(slots=True)
class Property:
    """ПКС шапки: что пишет и почему не сверяется (`reason` пуст — сверяется)."""

    node: Node
    source: str
    target: str
    reason: str
    search: bool

    @property
    def label(self) -> str:
        return (
            self.target or self.source or text(self.node, "Наименование") or text(self.node, "Код")
        )

    @property
    def writes(self) -> bool:
        """Правило заполняет реквизит приёмника (отключённое, параметр и служебное — нет)."""
        ignored = ("disabled", "parameter", "table", "special")
        return bool(self.target) and self.reason not in ignored


def enabled(node: Node, name: str) -> bool:
    return node.values.get(name) is True


def text(node: Node, name: str) -> str:
    return str(node.values.get(name) or "").strip()


def reference_table(name: str, side: str) -> str:
    kind, dot, rest = name.partition("Ссылка.")
    if not dot or kind not in REFERENCE_KINDS or _IDENT.fullmatch(rest) is None:
        raise ValueError(
            f"{side} ПКО — «{name}»: по правилу сверяются только ссылочные объекты; "
            "передайте source_query и target_query"
        )
    return f"{kind}.{rest}"


def _reason(item: Node, source: str, target: str) -> str:
    # Такая ПКС пишет `ЗначениеПараметра`, а не реквизит (БСП:12064-12074), кроме простого типа:
    # упрощённая выгрузка пишет реквизит и до параметра не доходит (БСП:5474-5480, 12197-12244).
    kind = export_kind(item)
    if kind == "parameter":
        return "parameter"
    if kind != "field":
        return "special"
    if any(text(item, handler) for handler in PKS_HANDLERS):
        return "handler"
    if not target:
        return "no_target"
    if not source or enabled(item, "ПолучитьИзВходящихДанных"):
        return "no_source"
    if _IDENT.fullmatch(source) is None or _IDENT.fullmatch(target) is None:
        return "complex_name"
    return ""


def properties_of(items: list[Node], forced: str = "", nested: bool = False) -> Iterator[Property]:
    """ПКС шапки; простая группировка раскрывается, коллекция — одна запись `table`."""
    for item in items:
        # Пробелы справа БСП у имени снимает (БСП:4260-4264).
        source, target = (side_name(item, side).rstrip() for side in (SOURCE, TARGET))
        reason = "disabled" if item.attrs.get("Отключить") is True else forced
        if item.tag != "Группа":
            # `Обязательное` ведёт в ту же таблицу поиска, что и `Поиск` (БСП:5344–5350). Группа
            # читается без неё: её свойства в поиск не входят (БСП:5331).
            search = _is_search(item) and not nested
            own = _reason(item, source, target)
            # Обработчик группы не делает параметр или служебную ПКС записью в реквизит.
            if reason == "handler" and own in ("parameter", "special"):
                reason = own
            yield Property(item, source, target, reason or own, search)
            continue
        if not reason and export_kind(item) != "group":
            reason = "special"
        if not is_plain_group(item):
            yield Property(item, source, target, reason or "table", False)
        else:
            if not reason and any(text(item, handler) for handler in _GROUP_HANDLERS):
                reason = "handler"
            yield from properties_of(item.items, reason, True)


def single_writer(properties: list[Property]) -> list[Property]:
    """Один приёмник пишут разные ПКС — итог зависит от порядка и обработчиков: не сверяется.

    Одинаковые ПКС (тот же источник и настройки, без обработчиков) — одна.
    """
    writers: dict[str, set[tuple[str, ...]]] = {}
    for item in properties:
        if item.writes:
            same = (item.source.casefold(), item.reason, *(text(item.node, n) for n in _SETTINGS))
            writers.setdefault(item.target.casefold(), set()).add(same)
    result: list[Property] = []
    seen: dict[str, Property] = {}
    for item in properties:
        name = item.target.casefold()
        if not item.reason:
            if len(writers[name]) > 1:
                item.reason = "several_rules"
            elif name in seen:
                seen[name].search |= item.search
                continue
            seen[name] = item
        result.append(item)
    return result


def _enum_type(source: str) -> str:
    """Тип ячейки сверки `Перечисление.Имя` из `Источник` ПКО."""
    name = source.strip()
    if name.casefold().startswith(_ENUM_REF.casefold()):
        return _ENUM + name[len(_ENUM_REF) :]
    return name


def enum_rule(pko: Node) -> EnumRule:
    """ПКЗ одного ПКО; повтор значения — последний (`Значения.Вставить`, БСП:5557)."""
    values: dict[str, str] = {}
    listed = pko.child("Значения")
    for item in listed.walk() if listed is not None else []:
        source = text(item, SOURCE)
        if source:
            values[source.casefold()] = text(item, TARGET)
    target = text(pko, TARGET)
    return EnumRule(
        values=values,
        to_enum=_ENUM_REF in target,
        source_type=_enum_type(text(pko, SOURCE)),
        handler=bool(text(pko, "ПередВыгрузкой")),
    )


def implicit_enums(index: RulesIndex) -> dict[str, EnumRule]:
    """Последнее ПКО каждого перечисления: ключ — `Перечисление.Имя` в `casefold()`."""
    found: dict[str, EnumRule] = {}
    prefix = _ENUM_REF.casefold()
    for source, pko in index.by_source.items():
        if source.startswith(prefix):
            found[_enum_type(source).casefold()] = enum_rule(pko)
    return found


def column_enums(index: RulesIndex, item: Property, implicit: dict[str, EnumRule]) -> EnumRules:
    """Правило колонки: код ПКС без краевых пробелов или неявный выбор по типу значения."""
    code = text(item.node, "КодПравилаКонвертации")
    if code:
        found = rule_for(index, code, "")
        return EnumRules(True, enum_rule(found[0]) if found is not None else None, {})
    return EnumRules(False, None, implicit)
