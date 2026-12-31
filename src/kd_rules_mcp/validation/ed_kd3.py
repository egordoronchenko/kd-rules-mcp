"""Направление ПКО после загрузки модуля менеджера в «Конвертацию данных 3»."""

from __future__ import annotations

from collections import defaultdict

from kd_rules_mcp.ed.address import AddressIndex
from kd_rules_mcp.ed.kd3_loader import (
    RECEIVE,
    SEND,
    LoaderDirection,
    direction_events,
    loader_directions,
    loading_break,
)
from kd_rules_mcp.ed.model import EdDocument, Entity
from kd_rules_mcp.validation.report import ValidationReport

CHECK = "ed.kd3.loader_direction"
_CALL_LIMIT = 90
_PREFIX = "ДобавитьПКО_"


def validate_kd3_loader(document: EdDocument, addresses: AddressIndex) -> ValidationReport:
    """Сведения о ПКО, у которых загрузчик КД 3 сменит направление; неизвестное — skip."""
    report = ValidationReport()
    broken = loading_break(document)
    if broken is not None:
        report.skip(CHECK, f"Весь модуль: {broken}")
        return report
    skipped: dict[str, list[str]] = defaultdict(list)
    for item in loader_directions(document):
        uses_present = item.call_line is not None
        if not uses_present:
            continue
        if item.loader is None:
            skipped[item.loader_reason or "направление загрузчика неизвестно"].append(item.pko.name)
            continue
        if item.model is None:
            skipped[item.model_reason or "направление в модуле неизвестно"].append(item.pko.name)
            continue
        if not item.lost and not item.gained and item.code_problem is None:
            continue
        report.info(CHECK, _address(addresses, item.pko), _message(item))
    for reason, names in skipped.items():
        report.skip(CHECK, f"{_names(names)}: {reason}")
    return report


def _message(item: LoaderDirection) -> str:
    loader = item.loader or frozenset()
    if item.not_exported:
        became = "правило не будет выгружено"
    elif item.lost or item.gained:
        became = f"направление станет «{_label(loader)}»"
    else:
        became = "направление прежнее"
    if item.lost:
        became += f", потеряно «{_label(item.lost)}»"
    elif item.gained:
        became += f", лишнее «{_label(item.gained)}»"
    parts = [f"Если загружать модуль в КД 3: {became}"]
    if item.code_problem is not None:
        # Полный список обработчиков даёт прогноз круга; здесь важна причина.
        stored = (
            f"КД 3 запомнит «{item.cut_code}» и по нему не найдёт ни вызов, ни обработчики"
            if item.cut_code is not None
            else "ПКО в КД 3 не появится"
        )
        parts.append(f"{item.code_problem}; {stored}")
    else:
        parts.append(_decision(item))
        if item.lost:
            parts.append(_losses(item))
    return "; ".join(parts) + "."


def _decision(item: LoaderDirection) -> str:
    if item.decided_region:
        decided = f"загрузчик решил по области «{item.decided_region}»"
    elif item.decided_line is not None:
        call = (item.decided_text or "").strip().partition("(")[0]
        call = call if len(call) <= _CALL_LIMIT else call[: _CALL_LIMIT - 1] + "…"
        decided = f"загрузчик решил по строке {item.decided_line} «{call}»"
    else:
        decided = f"загрузчик не нашёл вызов {item.pko.procedure_name}"
    return f"{decided}, точный вызов на строке {item.call_line}"


def _losses(item: LoaderDirection) -> str:
    """Имена событий без кода ПКО: он уже в адресе."""
    prefix = f"ПКО_{item.pko.procedure_name.removeprefix(_PREFIX)}_".casefold()
    events = [
        name[len(prefix) :] for name in item.lost_routines if name.casefold().startswith(prefix)
    ]
    lost = ["обработчики " + ", ".join(events)] if events else []
    lost.extend(
        f"привязка {binding.event} к {binding.target_name}"
        for binding in item.pko.events
        if binding.event in direction_events(item.lost)
        and binding.event not in events
        and binding.target_name != item.lost_after_load_ref
    )
    if item.lost_after_load_ref:
        lost.append(f"ссылка ПослеЗагрузкиВсехДанных на {item.lost_after_load_ref}")
    if item.lost_search:
        lost.append("поля поиска")
    if lost:
        return "не вернутся: " + "; ".join(lost)
    absent = ", ".join(direction_events(item.lost))
    return f"обработчиков этого направления ({absent}) у правила нет"


def _label(directions: frozenset[str]) -> str:
    if directions == frozenset({SEND, RECEIVE}):
        return "отправка и получение"
    if SEND in directions:
        return "отправка"
    if RECEIVE in directions:
        return "получение"
    return "нет"


def _names(names: list[str]) -> str:
    shown = names[:5]
    hidden = len(names) - len(shown)
    tail = f" и ещё {hidden}" if hidden else ""
    return ", ".join(shown) + tail


def _address(index: AddressIndex, entity: Entity) -> str:
    found = index.by_id.get(entity.entity_id, ())
    return found[0] if found else "Конвертация"
