"""Чтение выборок сверки и соответствий приёмника: общее у инструмента и сценария."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from kd_rules_mcp.errors import LiveCodeError, LiveError, LiveParseError
from kd_rules_mcp.live.access import LiveAccess
from kd_rules_mcp.live.codegen.compare import mapping_code, own_nodes_code
from kd_rules_mcp.live.compare import (
    WHOLE,
    Comparison,
    EnumRules,
    Side,
    compare_sides,
    parse_side,
)
from kd_rules_mcp.live.compare_rows import compare_rows, proof_counts
from kd_rules_mcp.live.compare_rules import PkoQueries
from kd_rules_mcp.live.related import Links
from kd_rules_mcp.live.runs import execute

_UUIDS_PER_CALL = 5000


@dataclass(slots=True)
class Task:
    """Что и чем сверять; `row_key=None` — прежняя сверка одна строка к одной."""

    key: list[str]
    fields: list[str] | None = None
    row_key: list[str] | None = None
    doubts: list[str] = field(default_factory=list)
    built: PkoQueries | None = None
    plan: str = ""
    """План обмена, если он известен (сценарий): соответствия других планов не при чём."""
    whole: tuple[bool, bool] = WHOLE
    """Весь ли ответ запроса прочитан: `False` — в запросе есть `ПЕРВЫЕ`."""


def read_rows(
    access: LiveAccess, code: str, plain: str | None, max_rows: int, notes: list[str]
) -> Side:
    """Выборка одной базы. Служебные колонки поиска — помощь, а не условие сверки."""
    try:
        return parse_side(execute(access, code), max_rows)
    except LiveCodeError as error:
        if plain is None:
            raise
        # Не читается и без них — причина в самом запросе, её и показывать.
        side = parse_side(execute(access, plain), max_rows)
        notes.append(
            "база не приняла служебные колонки поиска, связанные объекты по полям поиска не "
            f"доказываются: {error}"
        )
        return side


def compare_read(
    sides: list[Side], task: Task, accesses: Sequence[LiveAccess]
) -> tuple[Comparison, Links | None]:
    """Сверить прочитанное; о чужих UUID приёмник спрашивается, только если без этого нет ответа."""
    built, links = task.built, None
    enums: Mapping[str, EnumRules] = built.enums if built is not None else {}
    source, other = sides
    if built is not None and built.links:
        links = Links(built.links, [item.alias for item in built.hidden], source, other)
        source, other = links.source, links.target

    def once() -> Comparison:
        if task.row_key is None:
            return compare_sides(
                source,
                other,
                task.key,
                task.fields,
                enums,
                task.doubts,
                links,
                task.whole,
                live=True,
            )
        return compare_rows(
            source,
            other,
            task.key,
            task.row_key,
            task.fields,
            enums,
            task.doubts,
            links,
            built.owner if built is not None else "",
            built is not None and built.same_owner,
            task.whole,
            live=True,
        )

    result = once()
    nodes: list[tuple[str, str]] | None = None
    while links is not None and links.wanted:
        if nodes is None:
            nodes = _own_nodes(links, accesses[0], task.plan)
            if nodes is None:
                result = once()
                break
        _ask(links, accesses[1], nodes)
        links.reset_proved()
        result = once()
    if links is not None:
        result.counts |= proof_counts(links) if result.counts else {}
        if links.problem and result.verdict != "match":
            result.reasons.append(links.problem)
    return result, links


def _own_nodes(links: Links, source: LiveAccess, plan: str) -> list[tuple[str, str]] | None:
    """Планы и коды, под которыми источник известен приёмнику: по ним находится узел обмена."""
    try:
        found = _rows(execute(source, own_nodes_code()), "own", 2)
    except LiveError as error:
        links.give_up(f"узлы обмена источника не прочитаны: {error}")
        return None
    return [(name, code) for name, code in found if not plan or name.casefold() == plan.casefold()]


def _ask(links: Links, target: LiveAccess, nodes: list[tuple[str, str]]) -> None:
    """Один проход по недостающим UUID; сбой оставляет ссылки недоказанными, но не рвёт сверку."""
    items = [(table, uuid) for table, uuids in links.wanted.items() for uuid in sorted(uuids)]
    for start in range(0, len(items), _UUIDS_PER_CALL):
        part: dict[str, list[str]] = {}
        for table, uuid in items[start : start + _UUIDS_PER_CALL]:
            part.setdefault(table, []).append(uuid)
        try:
            payload = execute(target, mapping_code(part, nodes))
            pairs, found = _rows(payload, "pairs", 5), _rows(payload, "found", 2)
            known = payload.get("nodes")
            if not isinstance(known, list) or any(not isinstance(node, str) for node in known):
                raise LiveParseError("неверное поле ответа: nodes")
            if type(payload.get("register")) is not bool:
                raise LiveParseError("неверное поле ответа: register")
        except LiveError as error:
            links.give_up(f"соответствия объектов приёмника не прочитаны: {error}")
            return
        if not payload["register"]:
            links.give_up("в приёмнике нет регистра соответствий объектов: сверить UUID нечем")
            return
        links.learn([uuid for uuids in part.values() for uuid in uuids], pairs, found, known)


def _rows(payload: dict[str, Any], name: str, width: int) -> list[Any]:
    """Список строк ответа: в каждой ровно `width` текстов."""
    value = payload.get(name)
    if not isinstance(value, list) or any(
        not isinstance(item, list)
        or len(item) != width
        or any(not isinstance(text, str) for text in item)
        for item in value
    ):
        raise LiveParseError(f"неверное поле ответа: {name}")
    return [tuple(item) for item in value]
