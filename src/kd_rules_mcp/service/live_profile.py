"""`live_exchange_log` и `live_data_profile`: факты для разбора жалобы, только чтение."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from kd_rules_mcp.errors import LiveCodeError, LiveParseError
from kd_rules_mcp.kd2.model import ExchangeRules
from kd_rules_mcp.live.access import LiveAccess
from kd_rules_mcp.live.codegen.exchange_log import exchange_log_code
from kd_rules_mcp.live.codegen.profile import coverage_code, keys_code
from kd_rules_mcp.live.codegen.registration import _IDENT, _UUID
from kd_rules_mcp.live.coverage import coverage, parse_coverage, rule_tables
from kd_rules_mcp.live.exchange_log import log_view, parse_log
from kd_rules_mcp.live.log_text import refusal
from kd_rules_mcp.live.profile import KeySide, parse_keys, profile_variants
from kd_rules_mcp.live.profile_rules import key_plan, object_pair
from kd_rules_mcp.live.response import parse_response
from kd_rules_mcp.live.runs import LiveRun
from kd_rules_mcp.service.base import ServiceBase
from kd_rules_mcp.service.compare_view import check_limit, clip
from kd_rules_mcp.validation.handlers import collect_handlers

if TYPE_CHECKING:
    from kd_rules_mcp.service.live import LiveMixin

MAX_ROWS = 20_000
DAYS = 7
"""Период журнала по умолчанию: без него журнал читался бы целиком."""
_MENTIONS = 5
_KEYS_NOTES = [
    "профиль отвечает о поиске по этим полям среди прочитанных записей на момент чтения, а не на "
    "будущее",
    "при пустых полях ключа обмен взял бы первую запись приёмника, у которой они тоже пусты, если "
    "такая есть; помеченные на удаление и группы поиск не исключает",
    "no_field — у записи приёмника такого поля нет (например, у группы): по этому ключу её не "
    "найти",
]
_NO_RULES = (
    "правило не передано: пары посчитаны так, будто значения полей уходят без изменений, а до "
    "поиска по полям обмен доходит"
)
_RULES_NOTES = [
    "export_rule — у типа есть включённое ПВД; уйдёт ли объект, решают регистрация и обработчики",
    "conversion_only — объект уходит, только когда на него ссылаются или его вызвал код",
]


def _ask[T](run: LiveRun, access: LiveAccess, code: str, parse: Callable[[dict[str, Any]], T]) -> T:
    """Разобранный ответ базы. Отказ показывается как текст протокола, целиком — в `error.txt`."""
    raw = access.execute(code)
    try:
        return parse(parse_response(raw))
    except (LiveCodeError, LiveParseError) as error:
        (run.path / "error.txt").write_text(raw, encoding="utf-8", newline="\n")
        text = raw.removeprefix("ОШИБКА ") if isinstance(error, LiveCodeError) else str(error)
        raise type(error)(refusal(text, "error.txt в папке запуска")) from None


def _identifier(value: Any, title: str) -> str:
    if not isinstance(value, str) or _IDENT.fullmatch(value.strip()) is None:
        raise ValueError(f"{title}: нужно имя из конфигурации")
    return value.strip()


def _moment(value: Any, title: str, *, end: bool = False) -> str | None:
    """`ГГГГ-ММ-ДД` или `ГГГГ-ММ-ДДTЧЧ:ММ:СС`; день в `until` — до его конца."""
    if value is None:
        return None
    text = str(value).strip()
    try:
        found = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f"{title}: нужна дата ГГГГ-ММ-ДД или ГГГГ-ММ-ДДTЧЧ:ММ:СС") from None
    if found.tzinfo is not None:
        raise ValueError(f"{title}: время — по часам сеанса базы, без часового пояса")
    if end and len(text) == 10:
        found = found.replace(hour=23, minute=59, second=59)
    return found.replace(microsecond=0).isoformat()


def _write(run: LiveRun, name: str, data: Any) -> Path:
    path = run.path / name
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    return path


def _shown(item: Any) -> Any:
    """Строка ответа. Причину отказа базы показывают последней: после неё не обрезают ничего."""
    if isinstance(item, dict) and "reason" in item:
        return clip(item) | {"reason": refusal(item["reason"], "в отчёте")}
    return clip(item)


def _page(items: list[Any], limit: int) -> dict[str, Any]:
    return {
        "items": [_shown(item) for item in items[:limit]],
        "total": len(items),
        "has_more": len(items) > limit,
    }


class LiveProfileMixin(ServiceBase):
    """Сервер отдаёт факты и их пределы; причину называет агент по таблице этапов (Р1)."""

    def live_exchange_log(
        self,
        base: str,
        plan: str,
        node: str | None = None,
        since: str | None = None,
        until: str | None = None,
        object: str | None = None,
        ref: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        check_limit(limit)
        plan = _identifier(plan, "plan")
        if node is not None and (not isinstance(node, str) or not node.strip()):
            raise ValueError("node: нужен код узла")
        if object is not None:
            object = object_pair([object, object])[0]
        if ref is not None and (
            object is None or not isinstance(ref, str) or _UUID.fullmatch(ref.strip()) is None
        ):
            raise ValueError("ref: UUID объекта, вместе с object")
        first, last = _moment(since, "since"), _moment(until, "until", end=True)
        if first is not None and last is not None and first > last:
            raise ValueError("since позже until")
        live = cast("LiveMixin", self)
        with self._lock:
            access = live._live_access(base)
            run = live._live_run("live_exchange_log")
            code = exchange_log_code(
                plan,
                node.strip() if node is not None else None,
                first,
                last,
                object,
                ref.strip() if ref is not None else None,
                days=DAYS,
            )
            payload = run.stage("ПРОТОКОЛ", lambda: _ask(run, access, code, parse_log))
            if payload is None:
                return run.result()
            report = _write(run, "log.json", payload)
            view = log_view(
                payload,
                plan,
                node=node is not None,
                object=object is not None,
                ref=ref,
                limit=limit,
            )
            return run.result(base=base, plan=plan, report_path=self._host(report), **view)

    def live_data_profile(
        self,
        source: str,
        scope: str,
        target: str | None = None,
        rules_id: str | None = None,
        plan: str | None = None,
        count: bool = False,
        pko: str | None = None,
        objects: list[str] | None = None,
        keys: list[list[str]] | None = None,
        names: dict[str, str] | None = None,
        source_where: str | None = None,
        max_rows: int = 5000,
        limit: int = 20,
    ) -> dict[str, Any]:
        check_limit(limit)
        if scope == "rules":
            given = (target, pko, objects, keys, names, source_where)
            if any(value is not None for value in given):
                raise ValueError("scope=rules: только source, rules_id, plan, count и limit")
            if not rules_id:
                raise ValueError("scope=rules: нужен rules_id")
            return self._profile_rules(source, rules_id, plan, count, limit)
        if scope != "keys":
            raise ValueError("scope: rules или keys")
        if plan is not None or count:
            raise ValueError("plan и count — только при scope=rules")
        if target is None:
            raise ValueError("scope=keys: нужны source и target")
        if (pko is None) == (objects is None) or (pko is not None and not rules_id):
            raise ValueError("scope=keys: либо rules_id и pko, либо objects")
        if objects is not None and rules_id is not None:
            raise ValueError("scope=keys: rules_id — только вместе с pko")
        if type(max_rows) is not int or not 1 <= max_rows <= MAX_ROWS:
            raise ValueError(f"max_rows: 1…{MAX_ROWS}")
        where = (source_where or "").strip() or None
        with self._lock:
            rules = self._exchange(rules_id) if rules_id else None
            found = key_plan(rules, pko, objects, keys, names)
            live = cast("LiveMixin", self)
            accesses = live._live_pair(source, target)
            run = live._live_run("live_data_profile")
            places = [list(variant.places) for variant in found.variants]
            sides: list[KeySide] = []
            for n, label in enumerate(("ИСТОЧНИК", "ПРИЕМНИК")):
                chosen = where if n == 0 else None
                code = keys_code(found.tables[n], found.fields[n], places, chosen, max_rows)

                def read(n=n, code=code, chosen=chosen) -> bool:
                    def parse(data: dict[str, Any]) -> KeySide:
                        return parse_keys(data, len(found.fields[n]), len(places), max_rows)

                    side = _ask(run, accesses[n], code, parse)
                    sides.append(replace(side, filtered=chosen is not None))
                    return True

                run.stage(label, read)
            variants = run.stage(
                "ПРОФИЛЬ", lambda: profile_variants(found.variants, sides[0], sides[1])
            )
            if variants is None:
                return run.result()
            view: dict[str, Any] = {
                "scope": "keys",
                **{
                    title: {
                        "base": name,
                        "object": table,
                        "records": side.total,
                        "read": len(side.rows),
                        "complete": side.complete,
                        "read_at": side.read_at,
                    }
                    for title, name, table, side in zip(
                        ("source", "target"), (source, target), found.tables, sides, strict=True
                    )
                },
                "search": found.search,
                "notes": _KEYS_NOTES + ([] if rules is not None else [_NO_RULES]),
            }
            report = _write(run, "profile.json", {**view, "variants": variants})
            shown = [
                item
                | {
                    "examples": {
                        name: _page(rows, limit) for name, rows in item["examples"].items() if rows
                    }
                }
                for item in variants
            ]
            return run.result(report_path=self._host(report), **view, variants=shown)

    def _profile_rules(
        self, source: str, rules_id: str, plan: str | None, count: bool, limit: int
    ) -> dict[str, Any]:
        if type(count) is not bool:
            raise ValueError("count: нужно булево значение")
        plan = _identifier(plan, "plan") if plan is not None else None
        live = cast("LiveMixin", self)
        with self._lock:
            rules = self._exchange(rules_id)
            tables = rule_tables(rules)
            asked = sorted(tables.names.values())
            access = live._live_access(source)
            run = live._live_run("live_data_profile")
            code = coverage_code(asked, plan, count)
            read = run.stage(
                "ОБЪЕКТЫ",
                lambda: _ask(run, access, code, lambda data: parse_coverage(data, asked, plan)),
            )
            if read is None:
                return run.result()
            sections, other = coverage(tables, read.rows, read.content)
            places = self._mentions(rules, [*sections["no_rule"], *sections["conversion_only"]])
            for item in [*sections["no_rule"], *sections["conversion_only"]]:
                found = places.get(item["object"], [])
                if found:
                    item["mentioned_in"] = found[:_MENTIONS]
                    item["mentions"] = len(found)
            view: dict[str, Any] = {
                "scope": "rules",
                "base": source,
                "plan": plan,
                "read_at": read.read_at,
                "objects": len(read.rows),
                **other,
                "notes": list(_RULES_NOTES),
            }
            shown: dict[str, Any] = {name: _page(rows, limit) for name, rows in sections.items()}
            if plan is None:
                shown["no_rule"] = None
                view["notes"].append(
                    "plan не передан: есть ли объекты обмена вовсе без правил, не проверено"
                )
            report = _write(run, "profile.json", {**view, **sections})
            return run.result(report_path=self._host(report), **view, **shown)

    @staticmethod
    def _mentions(rules: ExchangeRules, items: list[dict[str, Any]]) -> dict[str, list[str]]:
        """Обработчики, в которых встречается имя объекта: код может выгружать его сам."""
        wanted = {item["object"]: item["object"].rpartition(".")[2].casefold() for item in items}
        found: dict[str, list[str]] = {}
        if not wanted:
            return found
        for handler in collect_handlers(rules):
            words = set(re.findall(r"\w+", handler.text.casefold()))
            for name, word in wanted.items():
                if word in words:
                    found.setdefault(name, []).append(f"{handler.address}: {handler.event}")
        return found
