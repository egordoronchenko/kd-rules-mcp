"""Состояние баз перед прогоном сценария и то, что показывает предпросмотр."""

from __future__ import annotations

import dataclasses
from typing import Any

from kd_rules_mcp.live.access import LiveAccess
from kd_rules_mcp.live.codegen import record
from kd_rules_mcp.live.compare import Side
from kd_rules_mcp.live.compare_rules import PkoQueries
from kd_rules_mcp.live.scenario import (
    MAX_ROWS,
    WHOLE,
    Compare,
    Exchange,
    Expect,
    Scenario,
    Value,
    Values,
    Write,
    expected_attributes,
    planned_values,
    reference_type,
)
from kd_rules_mcp.live.scenario_checks import OK, Observed, value_state
from kd_rules_mcp.service.compare_read import read_rows
from kd_rules_mcp.service.live_compare import LiveCompareMixin
from kd_rules_mcp.service.scenario_finish import Facts, promise, same_values

_SHOWN = 200
Key = dict[str, Value]
"""Реквизит поиска приёмника → значение."""
_EMPTY_REF = "00000000-0000-0000-0000-000000000000"


def clip(value: Any) -> Any:
    """Длинные строки в ответе обрезаются; целиком они в `scenario.json` прогона."""
    if isinstance(value, str) and len(value) > _SHOWN:
        return value[:_SHOWN] + "…"
    if isinstance(value, dict):
        return {name: clip(item) for name, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [clip(item) for item in value]
    return value


@dataclasses.dataclass(slots=True)
class Prepared:
    """Всё, что прогон знает о базах до первой записи."""

    scenario: Scenario
    """С номером прогона вместо `{run}`."""
    ref: str
    run_id: str | None
    queries: dict[Compare, PkoQueries]
    """Запросы каждой сверки сценария; пусто — раздела `rules` нет."""
    states: list[dict] = dataclasses.field(default_factory=list)
    rules: list[dict] = dataclasses.field(default_factory=list)
    included: bool = False
    search: dict[str, list[tuple[Value, Value]]] = dataclasses.field(default_factory=dict)
    """Реквизит поиска приёмника → пары «значение источника, каким оно станет в приёмнике»."""
    source: Observed | None = None
    target: Observed | None = None
    marked: tuple[int, int] | None = None
    blockers: list[str] = dataclasses.field(default_factory=list)

    @property
    def source_names(self) -> list[str]:
        return list(self.scenario.record.values)

    @property
    def target_names(self) -> list[str]:
        return expected_attributes(self.scenario)

    def codes(self) -> tuple[str, str]:
        source, target = (next(n["code"] for n in s["nodes"] if n["this"]) for s in self.states)
        return source, target

    def peer(self) -> dict[str, Any] | None:
        """Узел приёмника в базе-источнике."""
        code = self.codes()[1]
        return next(
            (n for n in self.states[0]["nodes"] if n["code"] == code and not n["this"]), None
        )

    def fingerprint(self) -> dict[str, Any]:
        """Состояние баз, от которого зависит согласие на запись."""
        return {
            "nodes": self.states,
            "rules": self.rules,
            "included": self.included,
            "source": _view(self.source, self.source_names),
            "target": _view(self.target, self.target_names),
            "blockers": self.blockers,
        }


def _view(observed: Observed | None, names: list[str]) -> Any:
    if observed is None:
        return None
    return {"count": observed.count, "records": [item.view(names) for item in observed.records]}


def target_key(item: Prepared, current: Values) -> Key:
    """Ключ приёмника для значений источника: каким каждое значение хранит приёмник."""
    find = item.scenario.target_record.find
    return {
        target: next(kept for planned, kept in pairs if planned == current[find[target]])
        for target, pairs in item.search.items()
    }


def planned_keys(item: Prepared) -> list[Key]:
    """Все полные ключи, которые запишет прогон, в порядке шагов."""
    current = dict(item.scenario.record.values)
    keys = [target_key(item, current)]
    for step in item.scenario.steps:
        if isinstance(step, Write):
            merge_values(current, step.values)
            key = target_key(item, current)
            if key not in keys:
                keys.append(key)
    return keys


def merge_values(current: dict[str, Value], values: Values) -> None:
    """Значения шага поверх текущих; имена — как в `record.values`, регистр в файле любой."""
    names = {name.casefold(): name for name in current}
    for name, value in values.items():
        current[names[name.casefold()]] = value


def select_target(scenario: Scenario, ref: str, names: list[str], keys: list[Key]) -> str:
    """Записи приёмника по UUID источника или по одному из полных ключей.

    Несколько реквизитов поиска — один ключ, и совпасть он должен целиком с одним из записанных:
    имя от одного шага с кодом от другого — чужая запись.
    """
    kind = {"type": reference_type(scenario.target_record.object), "value": ref}
    params: dict[str, Any] = {"Запись": kind}
    terms = ["Т.Ссылка = &Запись"]
    for number, key in enumerate(keys):
        parts = []
        for position, (attribute, value) in enumerate(key.items()):
            name = f"Ключ{number}_{position}"
            params[name] = value.spec()
            parts.append(f"Т.{attribute} = &{name}")
        terms.append(f"({' И '.join(parts)})")
    return record.select_code(
        scenario.target_record.object, names, " ИЛИ ".join(terms), params, MAX_ROWS
    )


def select_source(scenario: Scenario, ref: str, names: list[str]) -> str:
    kind = {"type": reference_type(scenario.record.object), "value": ref}
    return record.select_code(
        scenario.record.object, names, "Т.Ссылка = &Запись", {"Запись": kind}, MAX_ROWS
    )


def compare_codes(
    item: Prepared, queries: tuple[str, str], ref: str, found: list[str]
) -> tuple[str, str]:
    """Код двух выборок сверки: запись источника и найденные записи приёмника."""
    scenario = item.scenario
    targets = found or [_EMPTY_REF]
    return LiveCompareMixin._compare_codes(
        queries,
        {
            "Запись": {"type": reference_type(scenario.record.object), "value": ref},
            "Записи": [
                {"type": reference_type(scenario.target_record.object), "value": target}
                for target in targets
            ],
        },
        MAX_ROWS,
    )


def read_compared(
    item: Prepared, built: PkoQueries, bases: tuple[LiveAccess, LiveAccess], found: list[str]
) -> tuple[list[Side], list[str]]:
    """Обе выборки одной сверки и замечания чтения."""
    codes = compare_codes(item, (built.source, built.target), item.ref, found)
    plain = compare_codes(item, built.plain, item.ref, found) if built.plain else (None, None)
    notes: list[str] = []
    sides = [
        read_rows(access, code, spare, MAX_ROWS, notes)
        for access, code, spare in zip(bases, codes, plain, strict=True)
    ]
    return sides, notes


def approval_note(scenario: Scenario) -> dict[str, Any]:
    if scenario.approved:
        return {"approved_at": scenario.approved_at}
    return {
        "approval_note": (
            "сценарий изменён после утверждения: исход не выше unchecked"
            if scenario.approval_stale
            else "сценарий не утверждён: исход не выше unchecked"
        )
    }


def carries_values(scenario: Scenario) -> bool:
    """Ждёт ли сценарий объект в сообщении целиком, то есть передачу его значений."""
    return WHOLE in wanted_forms(scenario)


def wanted_forms(scenario: Scenario) -> frozenset[str]:
    return frozenset(step.message for step in scenario.steps if isinstance(step, Exchange))


def most_rows(scenario: Scenario) -> int:
    """Сколько записей приёмника сценарий ждёт, самое большее; не сказано — одну."""
    found = [s.rows for s in scenario.steps if isinstance(s, Expect) and s.rows is not None]
    return max(found, default=1)


def returns(item: Prepared) -> bool:
    """Понадобится ли по плану возвратный обмен: решает `promise`, как и в прогоне."""
    scenario = item.scenario
    initial = scenario.record.values
    current = dict(initial)
    stale = bool(_first_write(item))
    for step in scenario.steps:
        if isinstance(step, Write):
            merge_values(current, step.values)
            stale = True
        elif isinstance(step, Exchange) and step.message == WHOLE:
            stale = False
    facts = Facts(
        finish=scenario.finish,
        ref=item.ref,
        initial=initial,
        key={},
        names=(),
        wants=wanted_forms(scenario),
        # Возврат значений — тоже запись.
        stale=stale or not same_values(initial, current),
    )
    return promise(facts).back


def effects(item: Prepared) -> list[dict[str, Any]]:
    """Что изменит `apply`, в порядке исполнения."""
    scenario = item.scenario
    writes = sum(isinstance(step, Write) for step in scenario.steps)
    restore = returns(item)
    exchanges = scenario.exchanges + restore
    peer = item.peer()
    tables = peer["registration_tables"] if peer else {}
    details = ", ".join(f"{name}: {number}" for name, number in sorted(tables.items()))
    total = sum(tables.values())
    actions = [
        _first_write(item),
        f"изменить реквизиты тестовой записи источника, раз: {writes}" if writes else "",
        f"провести обменов: {exchanges}" + (" (последний возвращает значения)" if restore else ""),
    ]
    effects: list[dict[str, Any]] = [
        {"action": action, "irreversible": True} for action in actions if action
    ]
    effects.append(
        {
            "action": f"снять регистрации узла приёмника в источнике: сейчас {total}"
            + (f" ({details})" if details else "")
            + "; снимется и всё, что накопится на узле до конца прогона",
            "irreversible": True,
            "registrations": tables,
        }
    )
    if peer is not None:
        effects.append(
            {
                "action": f"увеличить номер отправленного сообщения: {peer['sent']} → "
                f"{peer['sent'] + exchanges}, номер принятого в приёмнике — так же",
                "irreversible": True,
            }
        )
    effects.append(
        {
            "action": "записать данные приёмника; обработчики правил могут изменить и другие "
            "объекты, сервер этого не видит",
            "irreversible": True,
        }
    )
    effects.append(
        {
            "action": "запись обычная: тестовый объект зарегистрируется и на узлах других обменов",
            "irreversible": True,
        }
    )
    effects.append({"action": _finish_text(scenario, restore), "irreversible": False})
    return effects


def _first_write(item: Prepared) -> str:
    name = item.scenario.record.object
    if item.source is None:
        return ""
    if not item.source.records:
        return f"создать тестовую запись источника: {name}, UUID {item.ref}"
    own = item.source.records[0]
    values = item.scenario.record.values
    if not own.deleted and all(
        value_state(value, own.cell(field))[0] == OK for field, value in values.items()
    ):
        return ""
    return "записать исходные значения тестовой записи источника" + (
        " и снять пометку удаления" if own.deleted else ""
    )


def _finish_text(scenario: Scenario, back: bool) -> str:
    exchange = (
        "провести ещё один обмен"
        if back
        else "не проводить возвратный обмен — приёмнику возвращать нечего; после сбоя он возможен"
    )
    return {
        "restore": f"завершение restore: вернуть исходные значения в источнике и {exchange}; "
        "запись останется в обеих базах",
        "mark_deleted": "завершение mark_deleted: пометить на удаление запись источника и записи "
        "приёмника; помеченные останутся в обеих базах",
        "keep": "завершение keep: записи останутся в обеих базах с последними значениями",
    }[scenario.finish]


def preview_view(item: Prepared) -> dict[str, Any]:
    """Записываемые значения рядом с текущими и записи приёмника."""
    scenario = item.scenario
    own = item.source.records[0] if item.source is not None and item.source.records else None
    marker, prefix = scenario.target_record.marker, scenario.record.prefix
    view: dict[str, Any] = {
        "record": {
            "base": scenario.source,
            "object": scenario.record.object,
            "ref": item.ref,
            "exists": own is not None,
            "values": [
                {
                    "attribute": name,
                    "current": clip(own.cell(name).view()) if own is not None else None,
                    "planned": [clip(value.view()) for value in planned_values(scenario, name)],
                }
                for name in scenario.record.values
            ],
        },
        "target_records": [
            clip(found.view(item.target_names)) | {"marked": found.marked(marker, prefix)}
            for found in (item.target.records if item.target is not None else ())
        ],
        "exchanges": scenario.exchanges,
        "finish": scenario.finish,
        "rules": rules_view(item),
    }
    if item.marked is not None:
        view["marked_before"] = {"source": item.marked[0], "target": item.marked[1]}
    return view


def rules_view(item: Prepared) -> dict[str, Any]:
    """Версия и дата правил, которые действуют в базах."""
    return {
        side: {kind: state.get("info") for kind, state in found.items() if state.get("present")}
        for side, found in zip(("source", "target"), item.rules, strict=False)
    }
