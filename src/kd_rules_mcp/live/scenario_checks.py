"""Ожидания и исход сценария: чистые функции над прочитанными записями (design Р7, Р8)."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from kd_rules_mcp.errors import LiveCodeError, LiveParseError, LiveStageError
from kd_rules_mcp.live.compare import Cell, compare_cells, parse_side
from kd_rules_mcp.live.scenario import Value, Values

OK, FAILED, UNCHECKED = "ok", "failed", "unchecked"
STAND, EXCHANGE = "stand", "exchange"
NOT_REACHED = "not_reached"
PASSED = "passed"
VERDICTS = (PASSED, "expectation_failed", "exchange_failed", "stand_failed", UNCHECKED)
# Имена значений перечисления `РезультатыВыполненияОбмена`, при которых БСП считает обмен
# выполненным (`РезультатВыполненияОбменаВыполнено`, ОбменДаннымиСервер).
ACCEPTED = ("", "Выполнено", "ВыполненоСПредупреждениями")
# Фазы обмена, где исполняется код БСП с правилами. До них и между ними — стенд.
_RULES_PHASES = ("export", "import")


@dataclass(frozen=True, slots=True)
class Found:
    """Запись базы: ссылка, состояние и прочитанные реквизиты (имена — `casefold()`)."""

    ref: str
    name: str | None
    deleted: bool
    posted: bool
    cells: Mapping[str, Cell]

    def cell(self, attribute: str) -> Cell:
        return self.cells[attribute.casefold()]

    def marked(self, attribute: str, prefix: str) -> bool:
        """Есть ли метка сценария."""
        cell = self.cell(attribute)
        return cell.kind == "string" and str(cell.value).startswith(prefix)

    def view(self, names: Iterable[str]) -> dict[str, Any]:
        result: dict[str, Any] = {"ref": self.ref, "name": self.name}
        if self.deleted:
            result["deleted"] = True
        if self.posted:
            result["posted"] = True
        return result | {"values": {name: self.cell(name).view() for name in names}}

    def short(self) -> dict[str, Any]:
        return {"ref": self.ref, "name": self.name} | ({"deleted": True} if self.deleted else {})


@dataclass(frozen=True, slots=True)
class Observed:
    """Все записи, которые нашёл отбор; `records` пуст, если их больше предела."""

    count: int
    records: tuple[Found, ...]

    @property
    def complete(self) -> bool:
        return len(self.records) == self.count

    @property
    def single(self) -> Found | None:
        return self.records[0] if self.count == 1 and self.complete else None

    @property
    def refs(self) -> set[str]:
        return {record.ref for record in self.records}

    def by_ref(self, ref: str) -> Found | None:
        return next((record for record in self.records if record.ref == ref), None)


def parse_observed(payload: dict[str, Any], names: Sequence[str], max_rows: int) -> Observed:
    """Ответ `select_code`; лишняя или недостающая колонка — неразобранный ответ."""
    side = parse_side(payload, max_rows)
    if len(side.columns) != len(names) + 3:
        raise LiveParseError("неверное поле ответа: columns")
    records = []
    for ref, deleted, posted, *cells in side.rows:
        if ref.kind != "ref" or ref.empty or {deleted.kind, posted.kind} != {"boolean"}:
            raise LiveParseError("неверное поле ответа: rows")
        records.append(
            Found(
                str(ref.value),
                ref.name,
                deleted.value == "true",
                posted.value == "true",
                {name.casefold(): cell for name, cell in zip(names, cells, strict=True)},
            )
        )
    result = Observed(side.count, tuple(records))
    if len(result.refs) != len(records):
        raise LiveParseError("одна запись прочитана дважды")
    return result


def value_state(expected: Value, actual: Cell) -> tuple[str, str]:
    """Состояние и причина; `ok` — только доказанное равенство вида, типа и значения."""
    wanted = expected.cell()
    outcome = compare_cells(wanted, actual)
    if outcome is not None:
        return (UNCHECKED if outcome[0] == "uncertain" else FAILED), outcome[1]
    if (
        wanted.kind in ("ref", "enum")
        and not wanted.empty
        and wanted.type.casefold() != actual.type.casefold()
    ):
        return FAILED, "type"
    return OK, ""


def same_cell(left: Cell, right: Cell) -> bool:
    """То же значение в двух чтениях одной записи."""
    return (left.kind, left.type, left.value) == (right.kind, right.type, right.value) or (
        left.empty and right.empty
    )


def _check(
    name: str, state: str, expected: Any, actual: Any, reason: str = "", **extra: Any
) -> dict[str, Any]:
    result = {"check": name, "state": state, "expected": expected, "actual": actual}
    return result | ({"reason": reason} if reason else {}) | extra


def check_rows(expected: int, observed: Observed) -> dict[str, Any]:
    return _check(
        "rows",
        OK if observed.count == expected else FAILED,
        expected,
        observed.count,
        records=[record.short() for record in observed.records],
    )


def check_same_object(first: str | None, observed: Observed) -> dict[str, Any]:
    """UUID единственной записи против записи после первого прихода."""
    record = observed.single
    if first is None or record is None:
        return _check(
            "same_object",
            UNCHECKED,
            first,
            record.ref if record is not None else None,
            "после первого прихода запись была не одна"
            if first is None
            else f"сейчас записей: {observed.count}",
        )
    return _check("same_object", OK if record.ref == first else FAILED, first, record.ref)


def check_values(
    expected: Values, observed: Observed, before: Observed, history: Sequence[Observed]
) -> tuple[list[dict[str, Any]], bool]:
    """Значения единственной записи и признак «прогон показал, что обмен их меняет».

    `before` — записи до первого обмена по всем ключам прогона, `history` — чтения после обменов.
    """
    record = observed.single
    if record is None:
        state = FAILED if observed.count == 0 else UNCHECKED
        reason = f"записей в приёмнике: {observed.count}"
        return [_check(name, state, v.view(), None, reason) for name, v in expected.items()], False
    checks, changed = [], False
    earlier = before.by_ref(record.ref)
    for name, value in expected.items():
        state, reason = value_state(value, record.cell(name))
        stood = earlier is not None and value_state(value, earlier.cell(name))[0] == OK
        checks.append(
            _check(
                name,
                state,
                value.view(),
                record.cell(name).view(),
                reason,
                **({"before": True} if stood else {}),
            )
        )
        if state == OK:
            changed = changed or _changed(name, value, record.ref, before, history)
    return checks, changed


def _changed(
    name: str, value: Value, ref: str, before: Observed, history: Sequence[Observed]
) -> bool:
    if before.complete and before.by_ref(ref) is None:
        return True
    earlier = [item.by_ref(ref) for item in (before, *history)]
    return any(
        record is not None and value_state(value, record.cell(name))[0] == FAILED
        for record in earlier
    )


def failure_kind(phase: str, error: BaseException | None) -> str:
    """Чья ошибка: обмена или стенда. Решает фаза и класс, а не текст (design Р8).

    В фазах выгрузки и загрузки ошибку платформы вернул код БСП, а `LiveStageError` — сама БСП
    своим ответом. Обрыв, пустой и неразобранный ответ в тех же фазах — стенд.
    """
    if phase in _RULES_PHASES and isinstance(error, (LiveCodeError, LiveStageError)):
        return EXCHANGE
    return STAND


def verdict(failure: str | None, states: Iterable[str], *, approved: bool, proven: bool) -> str:
    """Один исход прогона; порядок строк — по design Р8."""
    found = list(states)
    if failure == STAND:
        return "stand_failed"
    if failure == EXCHANGE:
        return "exchange_failed"
    if FAILED in found:
        return "expectation_failed"
    if not found or any(state != OK for state in found) or not approved or not proven:
        return UNCHECKED
    return PASSED


def worst(states: Iterable[str]) -> str:
    found = list(states)
    if FAILED in found:
        return FAILED
    return OK if found and all(state == OK for state in found) else UNCHECKED
