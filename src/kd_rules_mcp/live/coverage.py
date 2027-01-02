"""Охват правил данными: есть ли ПВД, есть ли ПКО, в составе ли плана и есть ли записи.

Это три признака правил и один — данных, а не одно состояние: включённое ПВД не обещает, что
объект уйдёт (нужна регистрация, обработчик может отказать), а ПКО без ПВД конвертирует объект,
только когда на него ссылаются или его вызвал код.
"""

import re
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from kd_rules_mcp.errors import LiveParseError, LiveStageError
from kd_rules_mcp.kd2.model import ExchangeRules, Node
from kd_rules_mcp.live.codegen.registration import _IDENT
from kd_rules_mcp.live.rule_columns import text
from kd_rules_mcp.validation.registration import enabled_pvd_types
from kd_rules_mcp.validation.structure import SOURCE

ALL_CONSTANTS = "КонстантыНабор"
MAPPINGS = "РегистрСведений.СоответствияОбъектовИнформационныхБаз"
"""Его изменения обмен выгружает сам, без правил (БСП381:17285)."""
_TABLES = (
    "Справочник|Документ|ПланВидовХарактеристик|ПланСчетов|ПланВидовРасчета|БизнесПроцесс|Задача"
    "|РегистрСведений|РегистрНакопления|РегистрБухгалтерии|РегистрРасчета|Константа"
    "|Последовательность"
)
_TYPE = re.compile(
    rf"({_TABLES})(?:Ссылка|Объект|Запись|НаборЗаписей|МенеджерЗаписи|МенеджерЗначения)?"
    rf"\.({_IDENT.pattern})"
)
SECTIONS = (
    "no_rule",
    "conversion_only",
    "disabled_rule",
    "export_rule",
    "empty_source",
    "unread",
    "missing",
)


def table_of(type_name: str) -> str:
    """`СправочникСсылка.Имя` → `Справочник.Имя`; пусто — у типа нет таблицы.

    `КонстантыНабор` обмен выгружает одним объектом (БСП381:17344–17354): он остаётся собой.
    """
    if type_name.strip().partition(".")[0] == ALL_CONSTANTS:
        return ALL_CONSTANTS
    match = _TYPE.fullmatch(type_name.strip())
    return f"{match[1]}.{match[2]}" if match is not None else ""


@dataclass(slots=True)
class RuleTables:
    """Таблицы, названные правилами; ключ — имя в `casefold()`."""

    names: dict[str, str] = field(default_factory=dict)
    enabled: set[str] = field(default_factory=set)
    disabled: set[str] = field(default_factory=set)
    conversions: dict[str, list[str]] = field(default_factory=dict)
    not_tables: int = 0

    def add(self, type_name: str) -> str:
        table = table_of(type_name)
        if not table:
            self.not_tables += 1
            return ""
        return self.names.setdefault(table.casefold(), table).casefold()

    def own(self, folded: str) -> tuple[str, ...]:
        """Имена, под которыми правила знают таблицу: константу — ещё и набором констант."""
        whole = (ALL_CONSTANTS.casefold(),) if folded.startswith("константа.") else ()
        return (folded, *whole)

    def rule(self, folded: str) -> str:
        names = set(self.own(folded))
        if names & self.enabled:
            return "export_rule"
        if names & self.disabled:
            return "disabled_rule"
        return "conversion_only" if names & self.conversions.keys() else "no_rule"

    def pko(self, folded: str) -> list[str]:
        return [code for name in self.own(folded) for code in self.conversions.get(name, [])]


def rule_tables(rules: ExchangeRules) -> RuleTables:
    found = RuleTables()
    enabled = {name.casefold() for name in enabled_pvd_types(rules)}
    for pvd in rules.pvd():
        name = text(pvd, "ОбъектВыборки")
        active = pvd.attrs.get("Отключить") is not True and name.casefold() in enabled
        table = found.add(name)
        if table:
            (found.enabled if active else found.disabled).add(table)
    for pko in rules.pko():
        table = found.add(text(pko, SOURCE))
        if table:
            found.conversions.setdefault(table, []).append(_code(pko))
    return found


def _code(pko: Node) -> str:
    return pko.code.strip()


class Coverage(NamedTuple):
    rows: list[dict[str, Any]]
    content: list[str] | None
    """Состав плана; `None` — план не передан."""
    read_at: str


def parse_coverage(payload: dict[str, Any], asked: list[str], plan: str | None) -> Coverage:
    rows, content = payload.get("rows"), payload.get("content")
    if type(payload.get("read_at")) is not str:
        raise LiveParseError("неверное поле ответа: read_at")
    if not isinstance(content, list) or any(not isinstance(name, str) for name in content):
        raise LiveParseError("неверное поле ответа: content")
    if not isinstance(rows, list) or len(rows) < len(asked):
        raise LiveParseError("неверное поле ответа: rows")
    for row in rows:
        if (
            not isinstance(row, dict)
            or type(row.get("object")) is not str
            or row.get("status") not in ("read", "missing", "unread")
            or type(row.get("ordinary")) is not bool
            or type(row.get("any")) is not bool
            or type(row.get("reason")) is not str
            or any(type(row.get(n)) not in (int, type(None)) for n in ("count", "service"))
        ):
            raise LiveParseError("неверное поле ответа: rows")
    return Coverage(rows, content if plan is not None else None, payload["read_at"])


def coverage(
    tables: RuleTables, rows: list[dict[str, Any]], content: list[str] | None
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int]]:
    """Разделы ответа; `content` — состав плана или `None`, если план не передан."""
    in_plan = None if content is None else {name.casefold() for name in content}
    sections: dict[str, list[dict[str, Any]]] = {name: [] for name in SECTIONS}
    other = {"not_tables": tables.not_tables, "empty_without_rule": 0, "sent_without_rule": 0}
    for row in sorted(rows, key=lambda item: item["object"]):
        folded = row["object"].casefold()
        rule = tables.rule(folded)
        item: dict[str, Any] = {"object": row["object"]}
        if in_plan is not None and folded != ALL_CONSTANTS.casefold():
            item["in_plan"] = folded in in_plan
        if rule != "no_rule":
            item["rule"] = rule
        codes = tables.pko(folded)
        if codes or rule == "disabled_rule":
            item["pko"] = codes
        if row["status"] != "read":
            reason = {"reason": row["reason"]} if row["reason"] else {}
            sections[row["status"]].append(item | reason)
            continue
        # Раньше этой строки — только прочитан ли объект: отказ чтения видом объекта не закрыть.
        if folded == MAPPINGS.casefold() and rule == "no_rule":
            other["sent_without_rule"] += 1
            continue
        if row["count"] is not None:
            item |= {"count": row["count"], "service": row["service"]}
        if not row["any"]:
            if rule == "no_rule":
                other["empty_without_rule"] += 1
            else:
                sections["empty_source"].append(item)
            continue
        if not row["ordinary"]:
            item["only_service"] = True
        sections[rule].append({k: v for k, v in item.items() if k != "rule"})
    counted = sum(map(len, sections.values()))
    if counted + other["empty_without_rule"] + other["sent_without_rule"] != len(rows):
        raise LiveStageError("разделы охвата не сошлись с числом объектов")
    return sections, other
