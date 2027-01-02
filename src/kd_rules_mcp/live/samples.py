"""Готовые выборки вместо ответов баз: записи, JSON и CSV → `Side` (offline-data-compare).

Тип, которого не назвали, остаётся неназванным (`text`), колонка, которой у записи нет, —
непереданной (`absent`). Эти виды создаёт только чтение выборки, решает о них общая сверка.
Отказ называет сторону, номер записи и колонку, но не значение: выборка — данные пользователя.
"""

import csv
import io
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from kd_rules_mcp.errors import SampleFormatError
from kd_rules_mcp.live import saved_sample
from kd_rules_mcp.live.compare import _TITLES, Cell, Side
from kd_rules_mcp.live.readings import (
    MAX_DIGITS,
    READERS,
    other_reading,
    read_uuid,
    reads_empty,
    short_number,
)

MAX_RECORDS = 20_000
MAX_CALL_RECORDS = 200
MAX_BYTES = 20 * 1024 * 1024
MAX_COLUMNS = 1000
MAX_CELLS = 1_000_000
"""Записи на колонки: непереданная ячейка тоже занимает место, размером файла её не ограничить."""
# Предел модуля csv — 131 072 символа в поле; у нас поле ограничено только размером файла.
csv.field_size_limit(MAX_BYTES)
TYPES = ("string", *READERS)
_DELIMITERS = ";,\t"
_FLOAT_DIGITS = 15
_FLOAT_LIMIT = Decimal(10) ** _FLOAT_DIGITS


class _Absent:
    """Колонки у записи нет."""


class _Repeated(dict):
    """Объект JSON, у которого поле записано дважды."""


class _Unread:
    """Число JSON, которое нельзя прочитать точно."""


_BROKEN = "в строке недопустимый символ Юникода (половина суррогатной пары)"
_ABSENT = _Absent()
_ABSENT_CELL = Cell("absent")
_NULL_CELL = Cell("null")
_EMPTY_CELL = Cell("string", "")


@dataclass(frozen=True, slots=True)
class Records:
    """Записи одной стороны до разбора значений; `columns` пусты только у пустого JSON.

    `saved` — что файл `live_data_read` знает о себе: база, время чтения, весь ли ответ запроса.
    """

    title: str
    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]
    saved: Mapping[str, Any] | None = None


def refuse(
    title: str, text: str, *, record: int | None = None, column: str | None = None, **extra: Any
) -> SampleFormatError:
    place = ", ".join(
        [title]
        + ([f"запись {record}"] if record is not None else [])
        + ([f"колонка «{column}»"] if column is not None else [])
    )
    details = {"side": title, "record": record, "column": column} | extra
    return SampleFormatError(
        f"{place}: {text}", {k: v for k, v in details.items() if v is not None}
    )


# --- Записи ---------------------------------------------------------------------------------


def from_call(value: object, title: str) -> Records:
    """Записи прямо в вызове: список или объект с `rows`."""
    return _from_json(value, title, MAX_CALL_RECORDS, "в вызове; больше — файлом")


def from_json(data: bytes, title: str) -> Records:
    text = _decoded(data, title)
    try:
        value = json.loads(
            text,
            object_pairs_hook=_pairs,
            parse_int=_integer,
            parse_float=_fraction,
            parse_constant=lambda _: _Unread(),
        )
    except json.JSONDecodeError as error:
        raise refuse(
            title, f"файл — не JSON: строка {error.lineno}, позиция {error.colno}"
        ) from None
    except RecursionError:
        raise refuse(title, "JSON вложен слишком глубоко") from None
    if isinstance(value, Mapping) and value.get("format") == saved_sample.FORMAT:
        return _from_saved(value, text, title)
    return _from_json(value, title, MAX_RECORDS, "в файле; разделите выборку")


def _from_saved(value: Mapping[str, Any], text: str, title: str) -> Records:
    """Файл `live_data_read`: виды значений в нём записаны, объявлять их не нужно."""
    side = None if isinstance(value, _Repeated) else saved_sample.load(value, text)
    if not isinstance(side, Side):
        raise refuse(title, side or "поле объекта записано дважды")
    _check_size(title, side.count, len(side.columns), MAX_RECORDS, "в файле; разделите выборку")
    saved = {name: value[name] for name in ("base", "read_at", "complete")}
    return Records(title, side.columns, side.rows, saved)


def from_csv(data: bytes, title: str) -> Records:
    """Первая запись — имена. Пустая ячейка — пустое значение, число ячеек обязано сойтись."""
    text = _decoded(data, title)
    header, lines = _csv_lines(text, title)
    columns = _columns(header, title)
    _check_size(title, 0, len(columns), MAX_RECORDS, "")
    rows = []
    blank = 0
    try:
        for line in lines:
            if not line:
                blank += 1
                continue
            number = len(rows) + 1
            if blank:
                raise refuse(title, "перед записью пустая строка", record=number)
            if len(line) != len(columns):
                raise refuse(title, f"ячеек {len(line)}, а колонок {len(columns)}", record=number)
            rows.append(tuple(line))
            _check_size(title, len(rows), len(columns), MAX_RECORDS, "в файле; разделите выборку")
    except csv.Error:
        raise refuse(
            title, "запись CSV не разобрана: проверьте кавычки", record=len(rows) + 1
        ) from None
    return Records(title, columns, tuple(rows))


def _decoded(data: bytes, title: str) -> str:
    if len(data) > MAX_BYTES:
        raise refuse(title, f"файл больше {MAX_BYTES // 1024 // 1024} МБ")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise refuse(title, "файл не в UTF-8") from None


def writable(text: str) -> bool:
    """Половина суррогатной пары проходит разбор JSON, но записать её в отчёт нельзя."""
    return text.isascii() or not any("\ud800" <= char <= "\udfff" for char in text)


def _check_size(title: str, rows: int, columns: int, limit: int, place: str) -> None:
    if rows > limit:
        raise refuse(title, f"записей больше {limit} {place}")
    if columns > MAX_COLUMNS:
        raise refuse(title, f"колонок больше {MAX_COLUMNS}")
    if rows * columns > MAX_CELLS:
        raise refuse(title, f"ячеек (записи × колонки) больше {MAX_CELLS}")


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    return found if len(found) == len(pairs) else _Repeated(found)


def _integer(text: str) -> int | _Unread:
    return int(text) if len(text) <= MAX_DIGITS else _Unread()


def _fraction(text: str) -> Decimal | _Unread:
    try:
        value = short_number(Decimal(text)) if len(text) <= 2 * MAX_DIGITS else None
    except InvalidOperation:
        value = None
    return _Unread() if value is None else value


def _from_json(value: object, title: str, limit: int, place: str) -> Records:
    if isinstance(value, _Repeated):
        raise refuse(title, "поле объекта записано дважды")
    if isinstance(value, Mapping):
        if set(value) != {"rows"}:
            raise refuse(title, "нужен список записей или объект с одним полем rows")
        value = value["rows"]
    if not isinstance(value, list):
        raise refuse(title, "нужен список записей или объект с одним полем rows")
    if len(value) > limit:
        raise refuse(title, f"записей больше {limit} {place}")
    names: dict[str, str] = {}
    folded: list[dict[str, Any]] = []
    for number, record in enumerate(value, 1):
        if not isinstance(record, Mapping):
            raise refuse(title, "запись — не объект «колонка: значение»", record=number)
        if isinstance(record, _Repeated):
            raise refuse(title, "колонка записана дважды", record=number)
        row: dict[str, Any] = {}
        for name, cell in record.items():
            if not isinstance(name, str) or not name.strip():
                raise refuse(title, "имя колонки пустое", record=number)
            if not writable(name):
                raise refuse(title, f"имя колонки: {_BROKEN}", record=number)
            key = name.strip().casefold()
            if key in row:
                raise refuse(title, "колонка записана дважды", record=number, column=name.strip())
            row[key] = cell
            # Запись имени — одна при любом порядке записей.
            names[key] = min(names.get(key, name.strip()), name.strip())
        folded.append(row)
        _check_size(title, number, len(names), limit, place)
    if value and not names:
        raise refuse(title, "у записей нет ни одной колонки")
    _check_size(title, len(value), len(names), limit, place)
    # У записей JSON общего порядка колонок нет, а ответ не должен зависеть от порядка записей.
    order = sorted(names)
    return Records(
        title,
        tuple(names[key] for key in order),
        tuple(tuple(row.get(key, _ABSENT) for key in order) for row in folded),
    )


def _csv_lines(text: str, title: str) -> tuple[list[str], Iterable[list[str]]]:
    """Имена и остальные записи."""
    if not text:
        raise refuse(title, "файл пуст: нет даже имён колонок")
    found = _delimiters(text)
    if len(found) > 1:
        raise refuse(
            title,
            "разделитель неоднозначен: строку имён делят и точка с запятой, и запятая или "
            "табуляция; имя, в котором есть такой знак, возьмите в кавычки",
        )
    lines = _reader(text, found.pop() if found else ";")
    try:
        return next(lines), lines
    except csv.Error:
        raise refuse(title, "строка имён CSV не разобрана: проверьте кавычки") from None


def _delimiters(text: str) -> set[str]:
    """Разделители строки имён, стоящие вне кавычек. Кавычка открывается только в начале имени."""
    found: set[str] = set()
    quoted, start = False, True
    for char in text:
        if quoted:
            quoted = char != '"'  # Удвоенная кавычка закроет и тут же откроет снова.
            start = not quoted
        elif char in "\r\n":
            break
        elif char in _DELIMITERS:
            found.add(char)
            start = True
        else:
            quoted = char == '"' and start
            start = False
    return found


def _reader(text: str, delimiter: str) -> Any:
    return csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)


def _columns(header: Sequence[str], title: str) -> tuple[str, ...]:
    names = tuple(name.strip() for name in header)
    if not all(names) or not names:
        raise refuse(title, "имя колонки пустое")
    seen: set[str] = set()
    for name in names:
        if name.casefold() in seen:
            raise refuse(title, "имя колонки повторяется", column=name)
        seen.add(name.casefold())
    return names


# --- Имена и значения -----------------------------------------------------------------------


def renamed(target: Records, mapping: Mapping[str, str]) -> Records:
    """Колонки приёмника под именами источника: `mapping` — имя источника → имя приёмника."""
    if not target.columns:
        return target
    back = {other.casefold(): name for name, other in mapping.items()}
    known = {column.casefold() for column in target.columns}
    for other in mapping.values():
        if other.casefold() not in known:
            raise refuse(target.title, "колонки из columns нет", column=other)
    columns = tuple(back.get(column.casefold(), column) for column in target.columns)
    seen: set[str] = set()
    for column in columns:
        if column.casefold() in seen:
            raise refuse(
                target.title, "имя занято: такая колонка в приёмнике уже есть", column=column
            )
        seen.add(column.casefold())
    return Records(target.title, columns, target.rows, target.saved)


def typed(records: Records, types: Mapping[str, str]) -> Side:
    """Значения с видами; `types` — имя колонки в `casefold()` → объявленный тип."""
    kinds = [types.get(column.casefold()) for column in records.columns]
    rows = []
    for number, row in enumerate(records.rows, 1):
        cells = []
        for column, kind, value in zip(records.columns, kinds, row, strict=True):
            cell = _cell(value, kind)
            if isinstance(cell, str):
                raise refuse(records.title, cell, record=number, column=column)
            cells.append(cell)
        rows.append(tuple(cells))
    return Side(records.columns, len(rows), tuple(rows), "")


def _cell(value: object, kind: str | None) -> Cell | str:
    """Ячейка или причина отказа — без самого значения. Вид из файла базы не переобъявляется."""
    if isinstance(value, Cell):
        return value
    if isinstance(value, _Absent):
        return _ABSENT_CELL
    if value is None:
        return _NULL_CELL
    if isinstance(value, _Unread):
        return f"число не читается точно: не больше {MAX_DIGITS} цифр, без NaN и Infinity"
    if isinstance(value, str):
        return _text(value, kind) if writable(value) else _BROKEN
    if isinstance(value, bool):
        if kind not in (None, "boolean"):
            return f"объявлен тип {kind}, а значение булево"
        return Cell("boolean", "true" if value else "false")
    if isinstance(value, (int, float, Decimal)):
        return _number(value, kind)
    if isinstance(value, Mapping):
        if kind is not None:
            return f"объявлен тип {kind}, а значение — ссылка или перечисление: уберите тип"
        return _object(value)
    return "значение такого вида не сверяется: нужны строка, число, булево, null или ссылка"


def _text(value: str, kind: str | None) -> Cell | str:
    # Как у строки базы: пробелы в конце не различаются, остальные невидимые символы — да.
    text = value.rstrip(" ")
    if not text:
        return _EMPTY_CELL
    if kind is None:
        return Cell("text", text)
    if kind == "string":
        return Cell("string", text, padded=text != value)
    found = READERS[kind](text.strip())
    return f"не читается как {kind}" if found is None else Cell(kind, found)


def _number(value: int | float | Decimal, kind: str | None) -> Cell | str:
    if kind == "string":
        # Дробное число в строку однозначно не переводится: 1.50 и 1.5 — одно число.
        if isinstance(value, int) and abs(value) < 10**MAX_DIGITS:
            return Cell("string", str(value))
        return "объявлен тип string, а значение — дробное число: передайте его строкой"
    if kind not in (None, "number"):
        return f"объявлен тип {kind}, а значение — число"
    if isinstance(value, float):
        exact = Decimal(repr(value))
        if not exact.is_finite():
            return "не число: NaN или Infinity"
        if len(exact.normalize().as_tuple().digits) > _FLOAT_DIGITS or abs(exact) >= _FLOAT_LIMIT:
            return (
                "дробное число вызова длиннее 15 значащих цифр уже могло потерять точность: "
                "передайте его строкой и объявите types: number"
            )
    elif isinstance(value, int) and abs(value) >= 10**MAX_DIGITS:
        exact = None
    else:
        exact = Decimal(value)
    short = short_number(exact) if exact is not None else None
    if short is None:
        return f"в записи числа больше {MAX_DIGITS} цифр"
    return Cell("number", short if short else Decimal(0))


def _object(value: Mapping[str, Any]) -> Cell | str:
    """Ссылка, перечисление и несравнимое — в том же виде, в каком их показывает сверка баз."""
    if not all(writable(part) for part in value.values() if isinstance(part, str)):
        return _BROKEN
    fields = frozenset(value)
    bad = "нужно {ref, type, name}, {enum, type} или {type} — как в ответе live_data_compare"
    if isinstance(value, _Repeated) or not isinstance(value.get("type"), str):
        return bad
    kind = value["type"].strip()
    if not kind:
        return bad
    if fields == {"ref", "type", "name"}:
        uuid = read_uuid(value["ref"]) if isinstance(value["ref"], str) else None
        if uuid is None:
            return "ref — не UUID"
        name = value["name"]
        if name is not None and not isinstance(name, str):
            return "name — строка или null (объекта в базе нет)"
        return Cell("ref", uuid, kind, name)
    if fields == {"enum", "type"} and isinstance(value["enum"], str):
        return Cell("enum", value["enum"], kind)
    if fields == {"type"}:
        return Cell("other", kind)
    if fields == {"ref", "type"}:
        return "у ссылки нет name: строка — представление, null — объекта в базе нет"
    return bad


# --- Необъявленный тип ----------------------------------------------------------------------


Places = tuple[dict[str, int], dict[str, int]]
"""Место каждой колонки на обеих сторонах: искать его заново для каждой — квадрат от ширины."""


def places_of(source: Side, target: Side) -> Places:
    left, right = (
        {column.casefold(): n for n, column in enumerate(side.columns)} for side in (source, target)
    )
    return left, right


def untyped(
    source: Side, target: Side, places: Places, name: str
) -> tuple[str, str, int, str | None] | None:
    """Где равенство значений колонки зависит от необъявленного типа: причина, сторона, номер
    записи и совет типа (`None` — типа, который поможет, нет). `None` — не зависит."""
    folded = name.casefold()
    readings: dict[tuple[str, Any], str] = {}
    text: tuple[str, int] | None = None
    other: tuple[str, int, str] | None = None
    for title, side, index in zip(_TITLES, (source, target), places, strict=True):
        place = index[folded]
        for number, row in enumerate(side.rows, 1):
            cell = row[place]
            if cell.empty or cell.kind == "absent":
                continue
            if cell.kind != "text":
                other = other or (title, number, cell.kind)
                continue
            text = text or (title, number)
            if reads_empty(cell.value):
                found = other_reading(cell.value)
                assert found is not None
                return "текст пуст, если это не строка", title, number, found[0]
            found = other_reading(cell.value)
            if found is not None and readings.setdefault(found, cell.value) != cell.value:
                return (
                    "текст записан иначе, чем в другой записи, но это может быть одно значение",
                    title,
                    number,
                    found[0],
                )
    if text is not None and other is not None:
        advice = other[2] if other[2] in TYPES else None
        return f"строка без объявленного типа, а в другой записи — {other[2]}", *text, advice
    return None


def check_keys(source: Side, target: Side, names: Iterable[str]) -> None:
    """Ключ, зависящий от необъявленного типа, дал бы мнимые пропуски у всех записей."""
    places = places_of(source, target)
    for name in names:
        for title, side, index in zip(_TITLES, (source, target), places, strict=True):
            place = index[name.casefold()]
            for number, row in enumerate(side.rows, 1):
                if row[place].kind == "absent":
                    raise refuse(title, "колонка ключа не передана", record=number, column=name)
        found = untyped(source, target, places, name)
        if found is None:
            continue
        reason, title, number, advice = found
        if advice is None:
            raise refuse(
                title,
                f"{reason}: передайте колонку ключа одинаково во всех записях",
                record=number,
                column=name,
            )
        raise refuse(
            title,
            f"{reason}: объявите тип колонки ключа — {advice} или string",
            record=number,
            column=name,
            types={name: advice},
        )


def ordered(side: Side, key: Sequence[str]) -> Side:
    """Записи в порядке ключа и остальных ячеек: ответ не зависит от порядка в выборке."""
    index = {column.casefold(): n for n, column in enumerate(side.columns)}
    first = [index[name.casefold()] for name in key]
    places = first + sorted(set(index.values()) - set(first), key=lambda n: side.columns[n])

    def order(row: tuple[Cell, ...]) -> tuple:
        return tuple(
            (cell.kind, str(cell.value), cell.type, cell.name is not None, cell.name or "")
            for cell in (row[n] for n in places)
        )

    return Side(side.columns, side.count, tuple(sorted(side.rows, key=order)), side.read_at)
