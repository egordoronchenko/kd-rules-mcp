"""Правила колонок-ссылок: как обмен ищет связанный объект и чем это повторить (design Р5)."""

from collections.abc import Iterable
from dataclasses import dataclass, replace

from kd_rules_mcp.kd2.lookup import RulesIndex, rule_for
from kd_rules_mcp.kd2.model import Node
from kd_rules_mcp.live.compare import EnumRule
from kd_rules_mcp.live.related import ColumnLink, LinkRule, SearchField
from kd_rules_mcp.live.rule_columns import (
    Property,
    column_enums,
    enabled,
    enum_rule,
    properties_of,
    reference_table,
    single_writer,
    text,
)
from kd_rules_mcp.live.search_key import EXACT_DATE, by_period
from kd_rules_mcp.validation.structure import SOURCE, TARGET

MAX_HIDDEN = 100
_ALIAS = "КД_Поиск_"
_UNPROVED = "search_not_proved"
SEQUENCE = "ПоследовательностьПолейПоиска"
_PREDEFINED_FIELD = "ИмяПредопределенныхДанных"
# Виды объектов с предопределёнными элементами: у них есть поле имени и поиск по нему.
_PREDEFINED_KINDS = ("Справочник", "ПланВидовХарактеристик", "ПланСчетов", "ПланВидовРасчета")


def algorithm_targets(index: RulesIndex) -> set[str]:
    """Приёмники, поля поиска которых выбирает обработчик."""
    return {text(pko, TARGET) for pko in index.by_code.values() if text(pko, SEQUENCE)}


def search_ways(pko: Node) -> tuple[bool, bool]:
    """Ищет ли обмен по UUID и доходит ли до полей поиска (БСП381:8538–8664)."""
    by_uuid = enabled(pko, "СинхронизироватьПоИдентификатору")
    proceed = enabled(pko, "ПродолжитьПоискПоПолямПоискаЕслиПоИдентификаторуНеНашли")
    return by_uuid, not by_uuid or proceed


@dataclass(frozen=True, slots=True)
class HiddenColumn:
    """Служебная колонка: псевдоним и выражение для каждой стороны."""

    alias: str
    source: str
    target: str


def _reference(name: str) -> str:
    """`СправочникСсылка.Имя` → `Справочник.Имя`; не ссылочный объект — пусто."""
    try:
        return reference_table(name, "")
    except ValueError:
        return ""


def _source_type(item: Property) -> str:
    """Тип источника из ПКС; несколько типов или не задан — пусто."""
    child = item.node.child(SOURCE)
    return str(child.attrs.get("Тип", "")).strip() if child is not None else ""


class LinkBuilder:
    """Собирает правила колонок одного запроса и служебные колонки к ним."""

    def __init__(
        self,
        index: RulesIndex,
        enums: dict[str, EnumRule],
        taken: Iterable[str] = (),
        *,
        handler: bool = False,
    ) -> None:
        self._index, self._enums = index, enums
        self._taken = {name.casefold() for name in taken}
        """Имена колонок самого запроса: служебный псевдоним не должен с ними совпасть."""
        self._handler, self._number = handler, 0
        self.hidden: list[HiddenColumn] = []
        # Без `ИмяПКО` в ссылке загрузка берёт алгоритм любого ПКО с этим приёмником
        # (БСП:12361–12367, 8239–8277, 8681–8691).
        self._algorithms = algorithm_targets(index)
        self._by_type: dict[str, LinkRule] = {}
        for source, pko in index.by_source.items():
            rule = self._plain(pko)
            if rule is not None and rule.source and source:
                self._by_type[rule.source.casefold()] = rule

    def column(self, item: Property, source: str, target: str) -> ColumnLink | None:
        """Правило колонки; `source` и `target` — выражения её значения в запросах."""
        declared = _source_type(item)
        code = text(item.node, "КодПравилаКонвертации")
        if not code and declared and not _reference(declared):
            return None  # простой тип или перечисление
        found = rule_for(self._index, code, declared)
        link = self._shallow(item)
        if found is None:
            return link
        pko = found[0]
        rule = self._plain(pko, _reference(declared))
        if rule is None or not rule.source:
            return link
        rule = self._with_hidden(rule, pko, source, target)
        if link.explicit:
            return ColumnLink(True, rule, {})
        return ColumnLink(False, None, {**link.by_type, rule.source.casefold(): rule})

    def _shallow(self, item: Property) -> ColumnLink:
        """Правило без служебных колонок: для полей поиска, которые сами ссылки."""
        code = text(item.node, "КодПравилаКонвертации")
        if not code:
            return ColumnLink(False, None, self._by_type)
        found = rule_for(self._index, code, "")
        rule = self._plain(found[0], _reference(_source_type(item))) if found is not None else None
        return ColumnLink(True, rule, {})

    def _plain(self, pko: Node, declared: str = "") -> LinkRule | None:
        """Как ПКО ищет объект; `None` — приёмник не ссылочный объект."""
        target = _reference(text(pko, TARGET))
        if not target:
            return None
        # Правило исполняется для того объекта, который лежит в колонке, даже если в ПКО другой тип.
        own = _reference(text(pko, SOURCE))
        source = declared or own
        by_uuid, by_fields = search_ways(pko)
        kind = source.partition(".")[0]
        return LinkRule(
            source=source,
            target=target,
            by_uuid=by_uuid,
            by_fields=by_fields,
            handler=self._handler or bool(text(pko, "ПередВыгрузкой")),
            unproved=_UNPROVED,
            predefined=enum_rule(pko).values if kind in _PREDEFINED_KINDS else {},
            registered=own if own != source else "",
        )

    def _with_hidden(self, rule: LinkRule, pko: Node, source: str, target: str) -> LinkRule:
        """Служебные колонки правила; сверх предела поиск остаётся недоказанным."""
        if rule.handler:
            return rule
        left, right = (
            f"ВЫРАЗИТЬ({value} КАК {table})"
            for value, table in ((source, rule.source), (target, rule.target))
        )
        columns: list[HiddenColumn] = []

        def add(own: str, other: str) -> str:
            alias = self._alias()
            columns.append(HiddenColumn(alias, f"{left}.{own}", f"{right}.{other}"))
            return alias

        if rule.predefined and rule.target.partition(".")[0] in _PREDEFINED_KINDS:
            rule = replace(rule, predefined_alias=add(_PREDEFINED_FIELD, _PREDEFINED_FIELD))
        found = self._search(rule, pko)
        if found:
            fields = tuple(
                SearchField(
                    name=item.target,
                    alias=add(item.source, item.target),
                    enums=column_enums(self._index, item, self._enums),
                    link=self._shallow(item),
                    cut=bool(item.node.values.get("ПриводитьКДлине")),
                )
                for item in found
            )
            rule = replace(rule, fields=fields, unproved="", period=_by_period(rule, found))
        if len(self.hidden) + len(columns) > MAX_HIDDEN:
            return replace(rule, fields=(), unproved=_UNPROVED, predefined_alias="", period=False)
        self.hidden += columns
        return rule

    def _alias(self) -> str:
        while True:
            self._number += 1
            alias = f"{_ALIAS}{self._number}"
            if alias.casefold() not in self._taken:
                return alias

    def _search(self, rule: LinkRule, pko: Node) -> list[Property]:
        """Поля поиска правила; пусто — повторить поиск по ним нельзя."""
        if not rule.by_fields or text(pko, SEQUENCE) or text(pko, TARGET) in self._algorithms:
            return []
        listed = pko.child("Свойства")
        search = [
            item
            for item in single_writer(list(properties_of(listed.items if listed else [])))
            if item.search and item.reason not in ("disabled", "parameter")
        ]
        return [] if any(item.reason for item in search) else search


def _by_period(rule: LinkRule, search: list[Property]) -> bool:
    """Номер и дата без «поиска по дате на равенство» — `НайтиПоНомеру` (БСП:8279–8305)."""
    exact = any(enabled(item.node, EXACT_DATE) for item in search)
    return by_period(rule.target, [item.target for item in search], exact)
