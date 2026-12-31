"""Путь одного реквизита по правилам КД 2: ПКС, ПКО значения, остановки и упоминания.

Чистая функция от документа, графа вызовов и фактов трассы. Из сервиса ничего не
импортирует. В `stops` — только то, что доказано файлом правил; остальное — в `unchecked`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from kd_rules_mcp.errors import Kd2Error
from kd_rules_mcp.kd2.bsl_text import bsl_code, code_matches, strip_comments
from kd_rules_mcp.kd2.lookup import RulesIndex, index_rules, rule_for
from kd_rules_mcp.kd2.model import ExchangeRules, Node, RegistrationRules, rule_code
from kd_rules_mcp.kd2.queries import assignment_expression, statement_assignment, tokens
from kd_rules_mcp.validation.address import (
    CONVERSION_ADDRESS,
    pks_address,
    pks_segments,
    rule_address,
    side_name,
    walk_pks,
)
from kd_rules_mcp.validation.call_graph import (
    _ALGORITHM,
    _ALGORITHM_EXECUTE,
    _EXECUTE_OPAQUE,
    CallGraph,
)
from kd_rules_mcp.validation.handlers import EVENT_AREAS
from kd_rules_mcp.validation.mentions import IDENT, LITERAL, WORD, fragment, iter_texts, leaf_spans
from kd_rules_mcp.validation.pks_export import (
    NESTED_GROUP,
    export_kind,
    nested_groups,
    parameter_name,
)
from kd_rules_mcp.validation.structure import mode_pko_codes

_SOURCE = "Источник"
_TARGET = "Приемник"

# Доказательства исполнителя — строки модуля БСП, проверенные принимающим.
_EVIDENCE_DISABLED = ["БСП:5342-5344", "БСП:5136-5187"]
_EVIDENCE_SEARCH = ["БСП:5346-5352", "БСП:5510", "БСП:5187", "БСП:5514", "БСП:752", "БСП:788"]
_EVIDENCE_RULE = ["БСП:12281", "БСП:12340"]
_EVIDENCE_TYPE = ["БСП:12436-12458", "БСП:12464-12495"]
_EVIDENCE_PARAM = ["БСП:12064-12074"]
_EVIDENCE_UNREACHABLE = ["БСП:333-343", "БСП:6833-6855", "БСП:12485-12497"]
_NAME_LIST = re.compile(rf'"\s*[{IDENT}]+(?:\s*,\s*[{IDENT}]+)*\s*"')
_FLAGS = frozenset({"выгрузитьобъект", "толькополучитьузелссылки", "значение"})
_SELECT = re.compile(rf"(?<![{IDENT}])ВЫБРАТЬ(?![{IDENT}])", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class TracedPko:
    """ПКО из раздела `pko` трассы: код, адрес и глубина обхода."""

    code: str
    address: str
    depth: int
    node: Node
    order: int


def parse_property_name(name: str) -> tuple[str, str | None]:
    """Имя без точки или `Таблица.Реквизит`. Края обрезаются."""
    text = name.strip()
    if not text:
        raise Kd2Error("Имя реквизита пустое")
    if text.count(".") > 1:
        raise Kd2Error(
            "Имя реквизита: без точки или ТабличнаяЧасть.Реквизит, больше одной точки нельзя"
        )
    if "." not in text:
        return text, None
    table, _, attribute = text.partition(".")
    table, attribute = table.strip(), attribute.strip()
    if not table or not attribute:
        raise Kd2Error("Имя реквизита: пустая табличная часть или реквизит")
    return attribute, table


def trace_property(
    rules: ExchangeRules,
    graph: CallGraph,
    name: str,
    *,
    traced: Sequence[TracedPko],
    branches: Sequence[Mapping[str, Any]],
    unreachable: set[str],
    ref_only: set[str],
    found: bool,
    depth_limited: bool,
    registration: Sequence[RegistrationRules],
    registration_available: bool,
) -> dict[str, Any]:
    """Раздел `property` без страниц: `rules`, `mentions`, `stops`, `unchecked`."""
    leaf, table = parse_property_name(name)
    index = index_rules(rules)
    rows: list[dict[str, Any]] = []
    unknown_choice: list[str] = []
    ordered = sorted(traced, key=lambda item: (item.depth, item.order))
    for traced_pko in ordered:
        properties = traced_pko.node.child("Свойства")
        if properties is None:
            continue
        for file_index, (path, node, ancestors) in enumerate(_walk_with_ancestors(properties)):
            side = _match_side(node, ancestors, leaf, table)
            if side is None:
                continue
            row = _rule_row(traced_pko, path, node, ancestors, side, graph.index, index)
            row["_file"] = file_index
            rows.append(row)
            if row.get("value_rule", {}).get("choice") == "unknown":
                unknown_choice.append(_unknown_choice(node))
    order_of = {item.code: item.order for item in ordered}
    rows.sort(key=lambda row: (row["depth"], order_of.get(row["pko"], 0), row["_file"]))
    for row in rows:
        del row["_file"]

    mention_names = {leaf.casefold()}
    for row in rows:
        if row["kind"] != "property":
            continue
        if row["source"]:
            mention_names.add(str(row["source"]).casefold())
        if row["target"]:
            mention_names.add(str(row["target"]).casefold())
        if row.get("parameter"):
            mention_names.add(str(row["parameter"]).casefold())

    mentions = _collect_mentions(rules, graph, ordered, branches, mention_names)
    stops, extra_unchecked = _collect_stops(
        rules,
        name.strip(),
        rows,
        ordered,
        unreachable,
        ref_only,
        found,
        graph,
        registration,
        registration_available,
    )
    nested = nested_groups(rules)
    if nested:
        # Что из файла дойдёт до исполнителя, неизвестно: причины по нему не доказаны.
        stops = [item for item in stops if item["reason"] == "not_in_rules"]
        extra_unchecked = [f"{nested[0]}: {NESTED_GROUP}. Причины остановки не определялись"]
    unchecked = _unchecked([*extra_unchecked, *unknown_choice], depth_limited)
    return {
        "name": name.strip(),
        "rules": rows,
        "mentions": mentions,
        "stops": stops,
        "unchecked": unchecked,
    }


def _walk_with_ancestors(
    container: Node, prefix: str = "", ancestors: tuple[tuple[str, Node], ...] = ()
) -> list[tuple[str, Node, tuple[tuple[str, Node], ...]]]:
    found: list[tuple[str, Node, tuple[tuple[str, Node], ...]]] = []
    for segment, item in zip(pks_segments(container), container.items, strict=True):
        path = f"{prefix}{segment}"
        found.append((path, item, ancestors))
        if item.is_group:
            found.extend(_walk_with_ancestors(item, f"{path}/", (*ancestors, (path, item))))
    return found


def _last_segment(value: str) -> str:
    return value.rsplit(".", 1)[-1].strip()


def _names_equal(left: str, right: str) -> bool:
    return bool(left) and _last_segment(left).casefold() == right.casefold()


def _nearest_named_group(ancestors: Sequence[tuple[str, Node]], *sides: str) -> Node | None:
    for _path, group in reversed(ancestors):
        if any(side_name(group, side).strip() for side in sides):
            return group
    return None


def _match_side(
    node: Node,
    ancestors: Sequence[tuple[str, Node]],
    leaf: str,
    table: str | None,
) -> str | None:
    source = side_name(node, _SOURCE)
    target = side_name(node, _TARGET)
    table_hit = False
    if table is None:
        source_hit = _names_equal(source, leaf)
        target_hit = _names_equal(target, leaf)
    else:
        # Пустой источник группы — имя приёмника (БСП:11271-11273).
        source_group = _nearest_named_group(ancestors, _SOURCE, _TARGET)
        target_group = _nearest_named_group(ancestors, _TARGET)
        table_hit = source_group is not None and _names_equal(
            side_name(source_group, _SOURCE) or side_name(source_group, _TARGET), table
        )
        source_hit = table_hit and _names_equal(source, leaf)
        target_hit = (
            target_group is not None
            and _names_equal(side_name(target_group, _TARGET), table)
            and _names_equal(target, leaf)
        )
    if source_hit and target_hit:
        return "both"
    if source_hit:
        return "source"
    if target_hit:
        return "target"
    if table is not None and table_hit and not source and _names_equal(target, leaf):
        # Имя источника пусто — исполнитель берёт имя приёмника (БСП:11526-11534).
        return "source"
    # Параметр принадлежит группе: её имя подходит с любой стороны (БСП:5178-5187, 5423-5424).
    group = _nearest_named_group(ancestors, _SOURCE, _TARGET)
    in_table = table is None or (
        group is not None
        and any(_names_equal(side_name(group, side), table) for side in (_SOURCE, _TARGET))
    )
    if in_table and _names_equal(parameter_name(node).lstrip(), leaf):
        return "parameter"
    return None


def _disabled_by(
    pko_code: str,
    path: str,
    node: Node,
    ancestors: Sequence[tuple[str, Node]],
) -> str | None:
    # Отключённая группа не выполняется вместе с содержимым (БСП:5136-5187).
    for group_path, group in ancestors:
        if group.attrs.get("Отключить") is True:
            return pks_address(pko_code, group_path)
    if node.attrs.get("Отключить") is True:
        return pks_address(pko_code, path)
    return None


def _handler_events(node: Node) -> list[str]:
    kind = node.kind.name
    found: list[str] = []
    for (found_kind, event), _area in EVENT_AREAS.items():
        if found_kind != kind:
            continue
        text = node.values.get(event, "")
        if isinstance(text, str) and strip_comments(text).strip():
            found.append(event)
    return found


def _has_handler(node: Node, event: str) -> bool:
    text = node.values.get(event, "")
    return isinstance(text, str) and bool(strip_comments(text).strip())


def _source_types(node: Node) -> list[str]:
    source = node.child(_SOURCE)
    if source is None:
        return []
    raw = str(source.attrs.get("Тип", "")).strip()
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def _value_rule(node: Node, index: RulesIndex) -> dict[str, Any]:
    code = rule_code(node.get("КодПравилаКонвертации")).strip()
    types = _source_types(node)
    kind = export_kind(node)
    if kind == "identifier":
        # UUID источника пишется до чтения кода правила (БСП:12253-12267, 12281).
        return {"choice": "not_needed", "code": None, "address": None}
    if kind == "subconto":
        # Субконто выгружает отдельная процедура, код ПКС она не читает (БСП:12246-12251, 11607).
        return {"choice": "unknown", "code": None, "address": None}
    if code:
        found = rule_for(index, code, "")
        return {
            "choice": "explicit",
            "code": found[0].code if found is not None else None,
            "address": rule_address(found[0]) if found is not None else None,
        }
    # Тип значения из входящих данных задаёт обработчик, а не сторона-источник (БСП:11506-11518).
    if not types or node.values.get("ПолучитьИзВходящихДанных") is True:
        return {"choice": "unknown", "code": None, "address": None}
    refs = [item for item in types if "." in item]
    plains = [item for item in types if "." not in item]
    if refs and (plains or len(types) > 1):
        return {"choice": "unknown", "code": None, "address": None}
    if not refs:
        return {"choice": "not_needed", "code": None, "address": None}
    type_name = refs[0]
    found = rule_for(index, "", type_name)
    return {
        "choice": "by_type",
        "type": type_name,
        "code": found[0].code if found is not None else None,
        "address": rule_address(found[0]) if found is not None else None,
    }


def _unknown_choice(node: Node) -> str:
    """Почему ПКО значения неизвестно: причины те же, что в `_value_rule`."""
    if export_kind(node) == "subconto":
        reason = "Значение субконто выгружает отдельная процедура"
    elif node.values.get("ПолучитьИзВходящихДанных") is True:
        reason = "Значение берётся из входящих данных"
    else:
        reason = "Тип источника не записан или составной"
    return f"{reason}: выбор ПКО значения неизвестен"


def _rule_row(
    traced: TracedPko,
    path: str,
    node: Node,
    ancestors: Sequence[tuple[str, Node]],
    side: str,
    rules_index: Mapping[str, tuple[Node, bool]],
    index: RulesIndex,
) -> dict[str, Any]:
    address = pks_address(traced.node.code, path)
    disabled = rules_index.get(address, (node, False))[1]
    group = pks_address(traced.node.code, ancestors[-1][0]) if ancestors else None
    parameter = parameter_name(node)
    row: dict[str, Any] = {
        "address": address,
        "pko": traced.code,
        "depth": traced.depth,
        "kind": "group" if node.is_group else "property",
        "side": side,
        "source": side_name(node, _SOURCE),
        "target": side_name(node, _TARGET),
        "group": group,
        "search": node.attrs.get("Поиск") is True,
        "required": node.attrs.get("Обязательное") is True,
        "disabled": disabled,
        "disabled_by": _disabled_by(traced.node.code, path, node, ancestors) if disabled else None,
        "handlers": _handler_events(node),
        "_file": path,
    }
    if parameter:
        row["parameter"] = parameter
    if not node.is_group:
        row["value_rule"] = _value_rule(node, index)
    return row


def _is_search_property(row: Mapping[str, Any]) -> bool:
    # Свойства поиска — ПКС шапки с Поиск или Обязательное; у групп таблица поиска
    # не передаётся (БСП:5346-5352, БСП:5510, БСП:5187, БСП:5514).
    if row["kind"] != "property" or row["group"] is not None:
        return False
    return bool(row["search"] or row["required"])


def _handler_builds_node(node: Node) -> bool:
    return _has_handler(node, "ПриВыгрузке") or _has_handler(node, "ПослеВыгрузки")


@dataclass(frozen=True, slots=True)
class _Doubts:
    """Почему статический вывод не доказан; пустая строка — доказан."""

    everywhere: str
    by_pko: Mapping[str, str]
    unreachable: str


def _doubts(rules: ExchangeRules, graph: CallGraph) -> _Doubts:
    """Код, который может выгрузить ПКО целиком или выбрать его при исполнении."""
    everywhere = ""
    by_pko: dict[str, str] = {}
    unreachable = ""
    if any(edge.kind == "dynamic_call" for edge in graph.edges):
        everywhere = "в правилах есть динамический вызов"
    for handler, _location in graph.sources.values():
        node, disabled = graph.index.get(handler.address, (rules.root, False))
        if disabled:
            continue
        place = f"{handler.address}, {handler.event}"
        masked = _ALGORITHM_EXECUTE.sub("", bsl_code(handler.text))
        if _EXECUTE_OPAQUE.search(masked) and not _only_literals(handler.text):
            everywhere = everywhere or f"код собирается при исполнении ({place})"
        items = tokens(handler.text)
        for position, token in enumerate(items):
            name = token.value.casefold()
            if token.string or name not in _FLAGS:
                continue
            if not statement_assignment(items, position):
                continue
            value = assignment_expression(handler.text, items, position + 1).strip().casefold()
            if name == "значение":
                if handler.file_prefix == "Алгоритм" or (
                    node.kind.name == "pks"
                    and not rule_code(node.get("КодПравилаКонвертации")).strip()
                ):
                    unreachable = unreachable or f"значение свойства задаёт обработчик ({place})"
            elif name == "выгрузитьобъект":
                # Литерал в ПередВыгрузкой учтён графом; остальное меняет режим (БСП:12297-12304,
                # БСП:12406-12413).
                known = handler.event == "ПередВыгрузкой" and value == "истина"
                if value != "ложь" and not known:
                    everywhere = everywhere or f"ВыгрузитьОбъект задаёт обработчик ({place})"
            elif value != "истина":
                # Параметр обработчика ПКО возвращается исполнителю (БСП:14397, БСП:843).
                text = f"ТолькоПолучитьУзелСсылки меняет обработчик ({place})"
                if handler.file_prefix == "ПКО":
                    by_pko.setdefault(rule_code(node.get("Код")).casefold(), text)
                else:
                    everywhere = everywhere or text
    if not unreachable:
        for address, (node, disabled) in graph.index.items():
            if not disabled and node.kind.name == "pks" and _untyped(node):
                # ПКО выбирает тип фактического значения (БСП:12485-12497).
                unreachable = f"у свойства нет ни кода правила, ни типа ({address})"
                break
    return _Doubts(everywhere, by_pko, everywhere or unreachable)


def _only_literals(text: str) -> bool:
    """`Выполнить("…")` граф читает сам; остальные вызовы без алгоритма — неизвестный код."""
    code = strip_comments(text)
    return _EXECUTE_OPAQUE.search(_ALGORITHM_EXECUTE.sub("", code)) is None


def _untyped(node: Node) -> bool:
    return not rule_code(node.get("КодПравилаКонвертации")).strip() and not _source_types(node)


def _code_in(code: str, codes: set[str]) -> bool:
    wanted = rule_code(code)
    folded = {item.casefold() for item in codes}
    return wanted in codes or wanted.casefold() in folded


def _collect_stops(
    rules: ExchangeRules,
    name: str,
    rows: Sequence[Mapping[str, Any]],
    traced: Sequence[TracedPko],
    unreachable: set[str],
    ref_only: set[str],
    found: bool,
    graph: CallGraph,
    registration: Sequence[RegistrationRules],
    registration_available: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    stops: list[dict[str, Any]] = []
    extra: list[str] = []
    doubts = _doubts(rules, graph)
    mode_codes: set[str] = set()
    for document in registration:
        # Режим узла может выгрузить объект целиком; значение на узле из правил не видно.
        mode_codes |= mode_pko_codes(rules, document, set(ref_only))

    roots = [item for item in traced if item.depth == 0]
    rows_by_pko: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        rows_by_pko.setdefault(str(row["pko"]).casefold(), []).append(row)

    if not found:
        stops.append(
            {
                "reason": "not_in_rules",
                "address": "",
                "message": f"Объект не найден в правилах, реквизит «{name}» не прослежен",
                "evidence": [],
            }
        )
    else:
        for root in roots:
            if rows_by_pko.get(root.code.casefold()):
                continue
            if (
                name.casefold() == "ссылка"
                and root.node.values.get("СинхронизироватьПоИдентификатору") is True
            ):
                extra.append(
                    f"ПКО «{root.code}» передаёт уникальный идентификатор сама синхронизация, "
                    "ПКС для него не нужна"
                )
                continue
            stops.append(
                {
                    "reason": "not_in_rules",
                    "address": root.address,
                    "message": f"Реквизит «{name}» не назван в ПКС корневого ПКО «{root.code}»",
                    "evidence": [],
                }
            )

    unreachable_seen: set[str] = set()
    traced_by_code = {item.code.casefold(): item for item in traced}
    for row in rows:
        address = str(row["address"])
        pko_code = str(row["pko"])
        if row["disabled"]:
            stops.append(
                {
                    "reason": "disabled",
                    "address": address,
                    "by": row["disabled_by"],
                    "message": f"ПКС отключена: не выполняется ({row['disabled_by']})",
                    "evidence": list(_EVIDENCE_DISABLED),
                }
            )
            continue
        pko = traced_by_code.get(pko_code.casefold())
        if pko is None:
            continue
        if _code_in(pko.node.code, unreachable):
            if doubts.unreachable:
                extra.append(
                    f"ПКО «{pko.code}» явно не вызывается, но недоступность не доказана: "
                    f"{doubts.unreachable}"
                )
                continue
            if pko_code.casefold() in unreachable_seen:
                continue
            unreachable_seen.add(pko_code.casefold())
            stops.append(
                {
                    "reason": "unreachable",
                    "address": pko.address,
                    "message": f"ПКО «{pko.code}» не вызывается ни из ПВД, ни из ПКС",
                    "evidence": list(_EVIDENCE_UNREACHABLE),
                }
            )
            continue
        if _code_in(pko.node.code, ref_only):
            doubt = doubts.everywhere or doubts.by_pko.get(pko.node.code.casefold(), "")
            if _is_search_property(row):
                extra.append(
                    f"ПКО «{pko.code}» по этому свойству только ищут объект: у найденного "
                    "реквизит не меняется"
                )
            elif doubt:
                extra.append(
                    f"ПКО «{pko.code}» похоже на выгрузку только ссылкой, но не доказано: {doubt}"
                )
            elif _code_in(pko.node.code, mode_codes):
                extra.append(
                    f"ПКО «{pko.code}»: режим выгрузки узла может отправить объект целиком, "
                    "значение реквизита режима на узле неизвестно"
                )
            else:
                hint = (
                    ""
                    if registration_available
                    else "; если на узле не включена выгрузка при необходимости"
                )
                stops.append(
                    {
                        "reason": "reference_only",
                        "address": address,
                        "message": (
                            f"ПКО «{pko.code}» выгружается только ссылкой, свойство не входит "
                            f"в поиск{hint}"
                        ),
                        "evidence": list(_EVIDENCE_SEARCH),
                    }
                )
                continue
        if row["kind"] != "property":
            node = graph.index.get(address, (None, False))[0]
            if node is not None and export_kind(node) != "group":
                extra.append(f"{address}: группу БСП выгружает служебным узлом (БСП:12246-12267)")
            continue
        group = graph.index.get(str(row.get("group") or ""), (None, False))[0]
        if group is not None and export_kind(group) != "group":
            extra.append(
                f"{address}: группу БСП выгружает служебным узлом, до её свойств не доходит "
                "(БСП:12246-12267)"
            )
            continue
        value_rule = row.get("value_rule") or {}
        choice = value_rule.get("choice")
        node = graph.index.get(address, (None, False))[0]
        if choice == "explicit" and value_rule.get("address") is None:
            written = ""
            if node is not None:
                written = rule_code(node.get("КодПравилаКонвертации")).strip()
            if node is not None and _has_handler(node, "ПередВыгрузкой"):
                extra.append(
                    f"ПКС {address}: кода ПКО «{written}» в файле нет, "
                    "ПередВыгрузкой может заменить ИмяПКО"
                )
            else:
                stops.append(
                    {
                        "reason": "rule_missing",
                        "address": address,
                        "code": written,
                        "message": (
                            f"Нет ПКО «{written}», а свойство его называет: выгрузка объекта "
                            "прервётся исключением"
                        ),
                        "evidence": list(_EVIDENCE_RULE),
                    }
                )
        elif choice == "by_type" and value_rule.get("address") is None:
            type_name = str(value_rule.get("type") or "")
            if node is not None and (
                _has_handler(node, "ПередВыгрузкой") or _has_handler(node, "ПриВыгрузке")
            ):
                extra.append(
                    f"ПКС {address}: нет ПКО типа «{type_name}», "
                    "ПередВыгрузкой или ПриВыгрузке могут заменить значение и тип"
                )
            else:
                stops.append(
                    {
                        "reason": "rule_missing",
                        "address": address,
                        "code": type_name,
                        "message": (
                            f"Нет ПКО для типа «{type_name}»: заполненное значение пропускается, "
                            "уйти может только пустое"
                        ),
                        "evidence": list(_EVIDENCE_TYPE),
                    }
                )
        kind = export_kind(node) if node is not None else "field"
        target = str(row.get("target") or "")
        if kind in ("subconto", "identifier"):
            sent = "узлами субконто" if kind == "subconto" else "как UUID источника"
            extra.append(f"{address}: БСП выгружает {sent}, а не реквизитом (БСП:12246-12267)")
        elif node is not None and kind == "parameter":
            name = parameter_name(node)
            stops.append(
                {
                    "reason": "no_target",
                    "address": address,
                    "message": (
                        f"Задан параметр «{name}»: в сообщение пишется ЗначениеПараметра, "
                        "реквизит ставит только обработчик загрузки"
                    ),
                    "evidence": list(_EVIDENCE_PARAM),
                }
            )
        elif not target and node is not None and _handler_builds_node(node):
            extra.append(f"{address}: нет имени приёмника, узел свойства может изменить обработчик")
        elif not target:
            stops.append(
                {
                    "reason": "no_target",
                    "address": address,
                    "message": "Нет имени приёмника: свойство в приёмник не записывается",
                    "evidence": list(_EVIDENCE_PARAM),
                }
            )
    return stops, extra


def _unchecked(extra: Sequence[str], depth_limited: bool) -> list[str]:
    phrases = [
        "Условия и присваивания в обработчиках не проверялись",
        "Регистрация и отбор ПВД не проверялись",
        "Данные и настройки узла не проверялись",
        "Именованные запросы и имена, собранные в коде из частей, не просматривались",
    ]
    phrases.extend(dict.fromkeys(extra))
    if depth_limited:
        phrases.append("Глубже заданной глубины каскада не смотрели")
    return phrases


def _collect_mentions(
    rules: ExchangeRules,
    graph: CallGraph,
    traced: Sequence[TracedPko],
    branches: Sequence[Mapping[str, Any]],
    names: set[str],
) -> list[dict[str, Any]]:
    if not names:
        return []
    pko_rank = {
        item.address: (0 if item.depth == 0 else 1, item.depth, item.order) for item in traced
    }
    allowed: set[str] = {CONVERSION_ADDRESS}
    disabled_addresses = {address for address, (_node, disabled) in graph.index.items() if disabled}
    for item in traced:
        allowed.add(item.address)
        properties = item.node.child("Свойства")
        if properties is None:
            continue
        for path, _node in walk_pks(properties):
            allowed.add(pks_address(item.node.code, path))
    branch_addresses = {str(branch["address"]) for branch in branches}
    allowed.update(branch_addresses)

    texts = list(iter_texts(rules))
    scope_texts: list[dict[str, str]] = []
    for item in texts:
        address = item["address"]
        if item["kind"] == "algorithm":
            continue
        if address in disabled_addresses:
            continue
        if item["kind"] in {"query", "parameter", "pod", "pro"}:
            continue
        if address == CONVERSION_ADDRESS or address in allowed:
            scope_texts.append(item)

    algorithm_addresses = _called_algorithms(scope_texts, rules)
    for item in texts:
        if item["kind"] == "algorithm" and item["address"] in algorithm_addresses:
            scope_texts.append(item)

    def sort_key(item: Mapping[str, str]) -> tuple[Any, ...]:
        address = item["address"]
        owner = address.split(" / ", 1)[0]
        if owner in pko_rank:
            group, depth, order = pko_rank[owner]
            return (group, depth, order, address, item["event"])
        if address == CONVERSION_ADDRESS:
            return (-1, 0, 0, address, item["event"])
        if address in branch_addresses:
            return (2, 0, 0, address, item["event"])
        return (3, 0, 0, address, item["event"])

    scope_texts.sort(key=sort_key)
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int, str]] = set()
    for item in scope_texts:
        cleaned = strip_comments(item["text"])
        spans = {(a, b) for a, b, _ in leaf_spans(cleaned, item["event"])}
        for start, end in sorted(spans | _literal_spans(cleaned)):
            found_name = cleaned[start:end]
            if found_name.casefold() not in names:
                continue
            line = cleaned.count("\n", 0, start) + 1
            mark = (item["address"], item["event"], line, found_name)
            if mark in seen:
                continue
            seen.add(mark)
            rows.append(
                {
                    "address": item["address"],
                    "event": item["event"],
                    "line": line,
                    "name": found_name,
                    "match": "text",
                    "fragment": fragment(cleaned, start, end),
                }
            )
    return rows


def _literal_spans(cleaned: str) -> set[tuple[int, int]]:
    """Имена в строках: список имён целиком (`"ИНН, КПП"`) и слова текста запроса."""
    return {
        word.span()
        for literal in LITERAL.finditer(cleaned)
        if _NAME_LIST.fullmatch(literal.group()) or _SELECT.search(literal.group())
        for word in WORD.finditer(cleaned, *literal.span())
    }


def _called_algorithms(scope_texts: Sequence[Mapping[str, str]], rules: ExchangeRules) -> set[str]:
    bodies = {rule_address(node): str(node.get("Текст")) for node in rules.algorithms()}
    by_name = {
        str(node.attrs.get("Имя", "")).strip().casefold(): rule_address(node)
        for node in rules.algorithms()
        if str(node.attrs.get("Имя", "")).strip()
    }
    pending: list[str] = []
    for item in scope_texts:
        pending.extend(_algorithm_refs(item["text"]))
    found: set[str] = set()
    seen_names: set[str] = set()
    while pending:
        algo_name = pending.pop()
        key = algo_name.casefold()
        if key in seen_names:
            continue
        seen_names.add(key)
        address = by_name.get(key)
        if address is None:
            continue
        found.add(address)
        pending.extend(_algorithm_refs(bodies.get(address, "")))
    return found


def _algorithm_refs(text: str) -> list[str]:
    return [match.group(1) for match in code_matches(_ALGORITHM, text)]
