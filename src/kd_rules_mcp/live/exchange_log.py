"""Протокол обмена: разбор записей и что по каждому источнику можно утверждать.

Ответ не называет причину и не говорит «ошибок не было»: источник прочитан, пуст или не
прочитан, а записи, у которых узел или объект не записан, показываются отдельно.
"""

from typing import Any

from kd_rules_mcp.errors import LiveParseError
from kd_rules_mcp.live.codegen.exchange_log import MAX_ERRORS, MAX_INFO, MAX_PROBLEMS
from kd_rules_mcp.live.log_text import brief, parse_record, refusal

# Вид проблемы → действие обмена, которое её записывает; остальные к направлению не привязаны.
_RECEIVE, _SEND = "ЗагрузкаДанных", "ВыгрузкаДанных"
_DIRECTIONS = {
    "ОшибкаВыполненияКодаОбработчиковПриПолученииДанных": _RECEIVE,
    "НезаполненныеРеквизиты": _RECEIVE,
    "НепроведенныйДокумент": _RECEIVE,
    "ОшибкаВыполненияКодаОбработчиковПриОтправкеДанных": _SEND,
    "ОшибкаПроверкиСконвертированногоОбъекта": _SEND,
}
_CLEARED = [
    "перед каждой отправкой БСП удаляет по узлу ошибки кода обработчиков отправки, ошибки проверки "
    "сконвертированного объекта и административные ошибки",
    "перед получением — ошибки кода обработчиков получения, но только записанные с узлом",
    "обычная запись объекта может удалить его записи о незаполненных реквизитах и непроведённом "
    "документе, а запись со сменой пометки удаления их сохраняет",
    "повторная ошибка с тем же видом, узлом и объектом заменяет прежнюю; объекты из расширений в "
    "регистр не записываются",
]


def _bad(name: str) -> LiveParseError:
    return LiveParseError(f"неверное поле ответа: {name}")


def _check(payload: dict[str, Any], name: str, kind: type) -> Any:
    value = payload.get(name)
    if type(value) is not kind:
        raise _bad(name)
    return value


def _records(value: Any, name: str, keys: dict[str, type]) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise _bad(name)
    for item in value:
        if not isinstance(item, dict) or any(type(item.get(k)) is not t for k, t in keys.items()):
            raise _bad(name)
    return value


_STATE: dict[str, type] = dict.fromkeys(
    ("node", "action", "result", "started", "ended", "succeeded"), str
)
_PROBLEM = dict.fromkeys(("kind", "node", "date", "object", "ref", "presentation", "text"), str) | {
    "skipped": bool,
    "marked": bool,
    "length": int,
}
_EVENT = dict.fromkeys(("date", "level", "event", "node", "text"), str) | {
    "foreign": bool,
    "subject": str,
    "mentions": bool,
    "length": int,
}


def parse_log(payload: dict[str, Any]) -> dict[str, Any]:
    """Строгая форма ответа базы: у каждого источника — данные или причина отказа."""
    _check(payload, "shift", int)
    _check(payload, "read_at", str)
    _check(payload, "nodes", list)
    _check(payload, "object_found", bool)
    for name in ("state", "problems", "journal"):
        if name in payload and f"{name}_error" in payload:
            raise _bad(name)
        if f"{name}_error" in payload:
            _check(payload, f"{name}_error", str)
        elif name not in payload:
            raise _bad(name)
    if "state" in payload:
        _records(payload["state"], "state", _STATE)
    if "problems" in payload:
        problems = _check(payload, "problems", dict)
        records = _records(problems.get("records"), "problems.records", _PROBLEM)
        chosen = _check(problems, "chosen", int)
        if len(records) != min(chosen, MAX_PROBLEMS) or _check(problems, "total", int) < chosen:
            raise _bad("problems.records")
    if "journal" in payload:
        journal = _check(payload, "journal", dict)
        _records(journal.get("events"), "journal.events", _EVENT)
        _check(journal, "since", str)
        _check(journal, "more", bool)
        _check(journal, "info_more", bool)
        _check(journal, "ordered", bool)
        _check(journal, "other_plans", list)
    return payload


def _version(text: Any) -> tuple[int, ...]:
    parts = str(text or "").split(".")
    return tuple(int(part) for part in parts) if all(p.isdigit() for p in parts) else ()


def register_has_handlers(bsp: Any) -> bool | None:
    """Пишет ли исполнитель этой БСП ошибки обработчиков в регистр; `None` — версия не сверена.

    В 3.1.12 пишет (БСП381:4766), в 3.1.2 — только в журнал и файл протокола (БСП343:4308–4401).
    """
    version = _version(bsp)
    if not version:
        return None
    if version >= (3, 1, 12):
        return True
    return False if version < (3, 1, 3) else None


def _not_read(payload: dict[str, Any], name: str) -> dict[str, Any] | None:
    error = payload.get(f"{name}_error")
    if error is None:
        return None
    return {"status": "not_read", "reason": refusal(error, "в отчёте")}


def _missing(known: dict[str, bool]) -> list[str]:
    return [name for name, value in known.items() if not value]


def _split(rows: list[tuple[dict[str, Any], list[str]]], limit: int) -> dict[str, dict[str, Any]]:
    """Записи по отбору и записи, у которых не записано то, по чему отбирали."""
    own = [row for row, missing in rows if not missing]
    other = [row | {"not_recorded": missing} for row, missing in rows if missing]
    return {
        name: {"items": items[:limit], "total": len(items), "has_more": len(items) > limit}
        for name, items in (("matched", own), ("unassigned", other))
    }


def _state_view(payload: dict[str, Any]) -> dict[str, Any]:
    refused = _not_read(payload, "state")
    if refused is not None:
        return refused
    items = []
    for row in payload["state"]:
        finished = bool(row["result"]) and row["ended"] >= row["started"]
        items.append(
            {name: row[name] for name in ("node", "action", "started", "ended")}
            | {"result": row["result"] or None, "finished": finished}
            | {"last_success": row["succeeded"] or None}
        )
    if not items:
        return {
            "status": "empty",
            "proves_not": "обмена этим узлом не было или состояние не записано",
        }
    return {
        "status": "read",
        "items": items,
        "proves_not": "хранится только последний обмен каждого действия; «Выполнено» не значит, "
        "что записан каждый объект",
    }


def _before_last(row: dict[str, Any], state: Any) -> bool | None:
    """Записана ли проблема раньше начала последнего обмена того же узла и направления."""
    direction = _DIRECTIONS.get(row["kind"])
    if not row["node"] or direction is None or not isinstance(state, list):
        return None
    for item in state:
        if item["node"] == row["node"] and item["action"] == direction:
            return row["date"] < item["started"]
    return None


def _problems_view(
    payload: dict[str, Any], node: bool, object_: bool, ref: str | None, limit: int
) -> dict[str, Any]:
    refused = _not_read(payload, "problems")
    if refused is not None:
        return refused
    handlers = register_has_handlers(payload.get("bsp"))
    note = {
        True: [],
        False: [
            "исполнитель этой версии БСП ошибок обработчиков в регистр не пишет: они в журнале"
        ],
        None: ["пишет ли исполнитель этой версии БСП ошибки обработчиков в регистр, не проверено"],
    }[handlers]
    problems = payload["problems"]
    rows = []
    for row in problems["records"]:
        known = {"node": bool(row["node"])}
        if object_:
            known["object"] = bool(row["ref"]) if ref is not None else bool(row["object"])
        item = {
            "kind": row["kind"],
            "date": row["date"],
            "node": row["node"] or None,
            "object": row["object"] or None,
            "ref": row["ref"] or None,
            "presentation": brief(row["presentation"]) or None,
            "skipped": row["skipped"],
            # Отметка самой записи: помечен ли объект сейчас, она не говорит.
            "marked_in_record": row["marked"],
            "before_last_start": _before_last(row, payload.get("state")),
        }
        rows.append((item | parse_record(row["text"], row["length"]), _missing(known)))
    view = {
        "status": "read" if rows else "empty",
        **_split(rows, limit),
        "other": problems["total"] - problems["chosen"],
        "proves_not": [
            "запись хранится, пока её не удалят: исправлена ли причина, она не говорит"
            if rows
            else "записей по этому отбору сейчас нет; это не значит, что ошибок не было",
            *note,
            *_CLEARED,
        ],
    }
    if problems["chosen"] > MAX_PROBLEMS:
        view["cut"] = f"прочитаны последние {MAX_PROBLEMS} из {problems['chosen']}"
    return view


def _journal_view(
    payload: dict[str, Any], plan: str, node: bool, object_: bool, ref: str | None, limit: int
) -> dict[str, Any]:
    refused = _not_read(payload, "journal")
    if refused is not None:
        return refused
    journal = payload["journal"]
    events = sorted(journal["events"], key=lambda item: item["date"], reverse=True)
    other_objects = [row for row in events if ref is not None and row["subject"] == "other"]
    events_of = [row for row in events if not (ref is not None and row["subject"] == "other")]
    own = [item for item in events_of if not (node and item["foreign"])]
    rows = []
    for row in own:
        if row["level"] == "info":
            continue
        known: dict[str, bool] = {}
        if node:
            known["node"] = bool(row["node"])
        known["plan"] = f"{row['event']}.".count(f".{plan}.") > 0
        if object_:
            # Название в тексте — подсказка: так же называется и двойник.
            known["object"] = ref is not None and row["subject"] == "same"
        item = {name: row[name] for name in ("date", "level", "event")}
        item["node"] = row["node"] or None
        if ref is not None:
            item["mentions_object"] = row["mentions"] if payload["object_found"] else None
        rows.append((item | parse_record(row["text"], row["length"]), _missing(known)))
    rows.sort(key=lambda found: not found[0].get("mentions_object"))
    info = [row for row in own if row["level"] == "info"]
    view: dict[str, Any] = {
        "status": "read" if events else "empty",
        "since": journal["since"],
        **_split(rows, limit),
        "info": {
            "items": [
                {"date": row["date"], "event": row["event"], "node": row["node"] or None}
                | parse_record(row["text"], row["length"])
                for row in info[:limit]
            ],
            "total": len(info),
            "has_more": journal["info_more"] or len(info) > limit,
        },
        "other_nodes": len(events_of) - len(own),
        **({"other_objects": len(other_objects)} if ref is not None else {}),
        "other_plans": journal["other_plans"],
        "proves_not": [
            "журнал за период, раньше — другим since; сокращён ли он администратором, не видно"
            if events
            else "за период событий обмена в журнале нет; это не значит, что ошибок не было",
            "исполнитель пишет ошибки без узла, а «не удалось записать объект» — без плана обмена",
            *(
                [
                    "объекта с этим UUID в базе нет, и его название неизвестно: упомянут ли он в "
                    "записях, смотреть по наименованию из другой базы"
                ]
                if ref is not None and not payload["object_found"]
                else []
            ),
        ],
    }
    if journal["more"]:
        view["cut"] = (
            f"прочитаны последние {MAX_ERRORS} ошибок и предупреждений: сузьте период"
            if journal["ordered"]
            else f"прочитаны {MAX_ERRORS} ошибок и предупреждений, не обязательно последние: "
            "сузьте период"
        )
    if journal["info_more"]:
        view["info"]["cut"] = f"прочитано {MAX_INFO} информационных событий"
    return view


def log_view(
    payload: dict[str, Any], plan: str, *, node: bool, object: bool, ref: str | None, limit: int
) -> dict[str, Any]:
    """Ответ агенту: `node`, `object` — был ли по ним отбор."""
    shift = payload["shift"]
    return {
        "bsp": payload.get("bsp"),
        "read_at": payload["read_at"],
        "times": "время сеанса базы"
        + (f"; журнал сдвинут на {shift} с — по нынешней разнице часов" if shift else ""),
        "nodes": payload["nodes"],
        **({"object_in_base": payload["object_found"]} if ref is not None else {}),
        "state": _state_view(payload),
        "problems": _problems_view(payload, node, object, ref, limit),
        "journal": _journal_view(payload, plan, node, object, ref, limit),
    }
