"""Сравнение вариантов ключа поиска на одних и тех же записях двух баз.

Отвечает, сколько записей отвечало бы ключу при поиске по этим полям, и не больше: доходит ли
обмен до поиска по полям, решает ПКО. Таблицы выводов — протокол изменения `complaint-data-profile`.
"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from kd_rules_mcp.errors import LiveParseError, LiveStageError
from kd_rules_mcp.live.compare import Cell, parse_side
from kd_rules_mcp.live.search_key import (
    PROBES,
    ordinary,
    period_of,
    same_text,
    unreachable,
)

CLASSES = ("full", "partial", "empty", "no_field", "unclear")
PAIRS = ("one_to_one", "both_sides", "ambiguous", "only_source", "only_target", "not_proven")
SECTIONS = ("repeats_source", "repeats_target", "ambiguous", "only_source", "only_target")
_REFS = 5
_SIDES = ("источник", "приёмник")
_KINDS = ("string", "number", "boolean", "date", "uuid", "ref", "enum")
_LINKS = ("ref", "enum")
_KIND_NAMES = {
    "string": "строка",
    "number": "число",
    "boolean": "булево",
    "date": "дата",
    "uuid": "идентификатор",
    "ref": "ссылка",
    "enum": "перечисление",
    "other": "другой вид",
}
Token = tuple[Any, ...]


@dataclass(frozen=True, slots=True)
class Variant:
    """Один вариант ключа: поля источника, их пара в приёмнике, где они лежат в выборке."""

    source: tuple[str, ...]
    target: tuple[str, ...]
    places: tuple[int, ...]
    changed: tuple[str, ...] = ()
    """Почему в поиск уходит не хранимое значение источника: свойства ПКС."""
    by_period: bool = False

    @property
    def label(self) -> str:
        return ", ".join(self.source)


@dataclass(frozen=True, slots=True)
class KeySide:
    """Прочитанные записи одной базы. Первые две колонки ответа — ссылка и пометка удаления."""

    refs: tuple[str, ...]
    marked: tuple[bool, ...]
    rows: tuple[tuple[Cell, ...], ...]
    total: int
    read_at: str
    unlimited: frozenset[int]
    distinct: tuple[int | None, ...]
    probes: tuple[bool, ...]
    period: str
    filtered: bool = False
    """Прочитаны записи по отбору: остальные могли бы оказаться парой или повтором."""

    @property
    def complete(self) -> bool:
        return len(self.rows) == self.total and not self.filtered


def _bad(name: str) -> LiveParseError:
    return LiveParseError(f"неверное поле ответа: {name}")


def parse_keys(payload: dict[str, Any], fields: int, variants: int, max_rows: int) -> KeySide:
    """Строгий разбор: потерянная запись дала бы ложное «нет в приёмнике»."""
    side = parse_side(payload, max_rows)
    total, period = payload.get("total"), payload.get("period")
    unlimited, distinct = payload.get("unlimited"), payload.get("distinct")
    probes = payload.get("probes")
    if len(side.columns) != fields + 2:
        raise _bad("columns")
    if type(total) is not int or len(side.rows) != min(total, max_rows):
        raise _bad("total")
    if not isinstance(period, str):
        raise _bad("period")
    if not isinstance(unlimited, list) or any(name not in side.columns for name in unlimited):
        raise _bad("unlimited")
    if (
        not isinstance(distinct, list)
        or len(distinct) != variants
        or any(type(n) not in (int, type(None)) for n in distinct)
    ):
        raise _bad("distinct")
    if (
        not isinstance(probes, list)
        or len(probes) != len(PROBES)
        or any(type(answer) is not bool for answer in probes)
    ):
        raise _bad("probes")
    if any(row[0].kind != "ref" or row[1].kind != "boolean" for row in side.rows):
        raise _bad("rows")
    return KeySide(
        refs=tuple(str(row[0].value) for row in side.rows),
        marked=tuple(row[1].value == "true" for row in side.rows),
        rows=tuple(row[2:] for row in side.rows),
        total=total,
        read_at=side.read_at,
        unlimited=frozenset(side.columns.index(name) - 2 for name in unlimited),
        distinct=tuple(distinct),
        probes=tuple(probes),
        period=period,
    )


def _part(cell: Cell, period: str | None) -> Token | None:
    """Поле в виде, в котором его сравнивает поиск; `None` — правило не проверено.

    Третьим у пустого — `False`: пустые разных видов поиск различает.
    """
    if cell.kind == "string":
        text = same_text(cell.value)
        return ("string", text, bool(text)) if ordinary(cell.value) else None
    if cell.empty:
        return cell.kind, cell.type.casefold(), False
    if cell.kind not in _KINDS:
        return None
    if cell.kind == "date" and period is not None:
        found = period_of(cell.value, period)
        return None if found is None else ("date", found, True)
    return cell.kind, (cell.type.casefold(), cell.value), True


def _classify(
    cells: Iterable[Cell], empties: tuple[Token | None, ...] | None, period: str | None
) -> tuple[str, Token]:
    """`empties` — чем источник отправит NULL; у приёмника их нет: такую запись не найти."""
    row = list(cells)
    if empties is None and any(unreachable(cell.kind) for cell in row):
        return "no_field", ()
    parts: list[Token | None] = [
        empties[n] if empties is not None and cell.kind == "null" else _part(cell, period)
        for n, cell in enumerate(row)
    ]
    found = [part for part in parts if part is not None]
    if len(found) < len(parts):
        return "unclear", ()
    filled = sum(1 for part in found if part[2])
    name = "full" if filled == len(parts) else "partial" if filled else "empty"
    return name, tuple(found)


@dataclass(slots=True)
class _Read:
    """Одна сторона одного варианта."""

    side: KeySide
    classes: list[str]
    tokens: list[Token]
    groups: dict[Token, list[int]] = field(default_factory=dict)

    @property
    def whole(self) -> bool:
        return self.side.complete and "unclear" not in self.classes

    def repeated(self) -> dict[Token, list[int]]:
        return {token: rows for token, rows in self.groups.items() if len(rows) > 1}


def _empties(sides: tuple[KeySide, KeySide], place: int) -> list[Token]:
    """Какими пустыми значениями, кроме NULL, заполнена колонка на обеих сторонах."""
    cells = [row[place] for side in sides for row in side.rows]
    found = {
        (cell.kind, cell.type.casefold(), False) if cell.kind != "string" else ("string", "", False)
        for cell in cells
        if cell.kind != "null"
        and (cell.empty or (cell.kind == "string" and not same_text(cell.value)))
    }
    return sorted(found)


def _sent_empty(sides: tuple[KeySide, KeySide], place: int) -> Token | None:
    """Чем загрузка заменит пустое значение источника; у числа и булева это 0 и Ложь — не пусто."""
    found = _empties(sides, place)
    if found:
        return found[0]
    kinds = _kinds(sides[0], place) | _kinds(sides[1], place)
    if kinds & {"number", "boolean"}:
        return None
    kind = min(kinds, default="string")
    return kind, "", False


def _read(
    side: KeySide, variant: Variant, empties: tuple[Token | None, ...] | None, period: str | None
) -> _Read:
    found = [_classify([row[n] for n in variant.places], empties, period) for row in side.rows]
    result = _Read(side, [name for name, _ in found], [token for _, token in found])
    for number, (name, token) in enumerate(found):
        if name in ("full", "partial"):
            result.groups.setdefault(token, []).append(number)
    return result


def _stored(cell: Cell) -> Token:
    """Чем база различает хранимые значения в `РАЗЛИЧНЫЕ`: здесь пустые разных видов — разные."""
    if cell.kind == "string":
        return "string", same_text(cell.value)
    return cell.kind, cell.type.casefold(), cell.value


def _control(number: int, side: KeySide, variant: Variant, title: str) -> list[str]:
    """Сошлось ли число разных ключей с тем, что насчитала база."""
    counted = side.distinct[number]
    chosen = [[row[n] for n in variant.places] for row in side.rows]
    if counted is None or any(
        cell.kind == "string" and not ordinary(cell.value) for row in chosen for cell in row
    ):
        return []
    own = len({tuple(_stored(cell) for cell in row) for row in chosen})
    if own == counted:
        return []
    return [f"{title}: разных ключей по правилу поиска {own}, а база насчитала {counted}"]


def _kinds(side: KeySide, place: int) -> set[str]:
    return {row[place].kind for row in side.rows if not row[place].empty}


def _blocks(variant: Variant, sides: tuple[KeySide, KeySide]) -> tuple[list[str], list[str]]:
    """Почему не считаются пары; вторым — из них те, что делают числа источника только хранимыми."""
    stored = list(variant.changed)
    other: list[str] = []
    for name, place in zip(variant.source, variant.places, strict=True):
        left, right = (_kinds(side, place) for side in sides)
        links = (left | right) & set(_LINKS)
        if links:
            stored.append(
                f"«{name}» — {_KIND_NAMES[min(links)]}: её пара в приёмнике ищется отдельно"
            )
        elif len(_empties(sides, place)) > 1:
            other.append(f"«{name}»: пустые значения разного вида, поиск их различает")
        elif left and right and left != right:
            names = (
                ", ".join(sorted(_KIND_NAMES[kind] for kind in kinds)) for kinds in (left, right)
            )
            other.append(f"«{name}» разного вида: {' и '.join(names)}")
    return stored, other


def _pattern(variant: Variant, sides: tuple[KeySide, KeySide]) -> list[str]:
    """Чем поиск приёмника отличается от равенства строк: тогда и его повторы не доказаны."""
    found = [
        f"«{name}» в приёмнике — строка неограниченной длины: обмен ищет по ней через ПОДОБНО"
        for name, place in zip(variant.target, variant.places, strict=True)
        if place in sides[1].unlimited
    ]
    texts = any("string" in _kinds(side, n) for side in sides for n in variant.places)
    expected = tuple(answer for *_, answer in PROBES)
    for title, side in zip(_SIDES, sides, strict=True):
        if texts and side.probes != expected:
            found.append(f"{title}: база сравнивает строки не так, как проверенное правило")
    return found


def _pairs(reads: tuple[_Read, _Read]) -> tuple[dict[str, int], dict[str, list[Token]]]:
    source, target = reads
    counts: dict[str, int] = dict.fromkeys(PAIRS, 0)
    names = ("both_sides", "ambiguous", "only_source", "only_target")
    shown: dict[str, list[Token]] = {name: [] for name in names}
    for token in dict.fromkeys([*source.groups, *target.groups]):
        left, right = (len(read.groups.get(token, ())) for read in reads)
        if left and right:
            if left > 1 or right > 1:
                name = "ambiguous"
            else:
                sure = source.whole and target.whole and all(part[2] for part in token)
                name = "one_to_one" if sure else "both_sides"
        elif left:
            name = "only_source" if target.whole else "not_proven"
        else:
            name = "only_target" if source.whole else "not_proven"
        counts[name] += 1
        if name in shown:
            shown[name].append(token)
    return counts, shown


def _view(cell: Cell) -> Any:
    """Значение ключа без наименований: у ссылки — тип и UUID."""
    if cell.kind == "ref":
        return {"ref": cell.value, "type": cell.type}
    return cell.view()


def _key_view(read: _Read, variant: Variant, row: int) -> dict[str, Any]:
    return {
        name: _view(read.side.rows[row][place])
        for name, place in zip(variant.source, variant.places, strict=True)
    }


def _records(read: _Read, rows: list[int]) -> dict[str, Any]:
    side = read.side
    return {
        "records": len(rows),
        "marked": sum(side.marked[n] for n in rows),
        "refs": [side.refs[n] for n in rows[:_REFS]],
    }


def _pair_example(reads: tuple[_Read, _Read], variant: Variant, token: Token) -> dict[str, Any]:
    found = [
        (title, read, read.groups[token])
        for title, read in zip(("source", "target"), reads, strict=True)
        if token in read.groups
    ]
    _, first, rows = found[0]
    return {"key": _key_view(first, variant, rows[0])} | {
        title: _records(read, own) for title, read, own in found
    }


def _repeats(
    number: int,
    reads: list[tuple[_Read, _Read]],
    variants: list[Variant],
    limits: list["_Limits"],
    side: int,
) -> list[dict[str, Any]]:
    """Повторы варианта и варианты, которые их снимают: там у этих записей разные ключи `full`.

    Вариант, чьи ключи этой стороны — лишь хранимые значения, снять повтор не обещает.
    """
    own = reads[number][side]
    found = []
    for rows in own.repeated().values():
        item = {"key": _key_view(own, variants[number], rows[0]), **_records(own, rows)}
        item["split_by"] = [
            variants[other].label
            for other, pair in enumerate(reads)
            if other != number
            and limits[other].proves(side)
            and not limits[other].other
            and all(pair[side].classes[n] == "full" for n in rows)
            and len({pair[side].tokens[n] for n in rows}) == len(rows)
        ]
        found.append(item)
    return sorted(found, key=lambda item: -item["records"])


def _side_view(read: _Read) -> dict[str, Any]:
    counts = Counter(read.classes)
    repeated = read.repeated()
    view: dict[str, Any] = {name: counts[name] for name in CLASSES}
    if sum(view.values()) != len(read.side.rows):
        raise LiveStageError("классы ключа не сошлись с числом записей")
    view["repeats"] = {"keys": len(repeated), "records": sum(map(len, repeated.values()))}
    return view


@dataclass(frozen=True, slots=True)
class _Limits:
    """Что мешает выводам варианта. Можно ли утверждать о стороне — решается только здесь."""

    stored: list[str]
    """В поиск уходит не хранимое значение источника."""
    pattern: list[str]
    """Поиск приёмника — не равенство строк: не доказана ни одна сторона."""
    other: list[str]
    """Мешает только парам."""
    control: tuple[list[str], list[str]]
    """Число ключей стороны не сошлось с тем, что насчитала база."""

    def proves(self, side: int) -> bool:
        return not (self.pattern or self.control[side] or (side == 0 and self.stored))

    @property
    def all(self) -> list[str]:
        return [*self.stored, *self.pattern, *self.other, *self.control[0], *self.control[1]]


def _verdict(reads: tuple[_Read, _Read], limited: _Limits) -> tuple[str, list[str]]:
    """Первая подошедшая строка таблицы; повторы и пустоты — только доказанные."""
    if not any(read.side.rows for read in reads):
        return "no_data", ["записей нет ни с одной стороны: сравнивать нечего"]
    proven = (limited.proves(0), limited.proves(1))
    repeated = [
        title
        for title, read, sure in zip(_SIDES, reads, proven, strict=True)
        if sure and read.repeated()
    ]
    gaps = [
        title
        for title, read, sure in zip(_SIDES, reads, proven, strict=True)
        if sure and {"partial", "empty"} & set(read.classes)
    ]
    why = [f"{title}: есть записи с одинаковым ключом" for title in repeated]
    why += [f"{title}: есть записи с пустыми полями ключа" for title in gaps]
    limits = limited.all
    for title, read in zip(_SIDES, reads, strict=True):
        if read.side.filtered:
            limits.append(f"{title}: записи выбраны отбором")
        elif not read.side.complete:
            limits.append(f"{title}: прочитана часть записей")
        if "unclear" in read.classes:
            limits.append(f"{title}: есть значения, для которых сравнение базы не проверено")
    verdict = "repeats" if repeated else "gaps" if gaps else "unproven" if limits else "distinct"
    return verdict, why + limits


def profile_variants(
    variants: list[Variant], source: KeySide, target: KeySide
) -> list[dict[str, Any]]:
    """Все варианты на одних записях; примеры — целиком, сокращает их показ."""
    sides = (source, target)
    reads: list[tuple[_Read, _Read]] = []
    for variant in variants:
        period = target.period if variant.by_period else None
        empties = tuple(_sent_empty(sides, place) for place in variant.places)
        reads.append(
            (_read(source, variant, empties, period), _read(target, variant, None, period))
        )
    limits = []
    for number, variant in enumerate(variants):
        stored, other = _blocks(variant, sides)
        control = (
            _control(number, source, variant, _SIDES[0]),
            _control(number, target, variant, _SIDES[1]),
        )
        limits.append(_Limits(stored, _pattern(variant, sides), other, control))
    result = []
    for number, (variant, pair) in enumerate(zip(variants, reads, strict=True)):
        limited = limits[number]
        verdict, why = _verdict(pair, limited)
        item: dict[str, Any] = {
            "key": list(variant.source),
            "target_key": list(variant.target),
            "verdict": verdict,
            "why": why,
            "basis": "search" if limited.proves(0) and limited.proves(1) else "stored",
            "source": _side_view(pair[0]),
            "target": _side_view(pair[1]),
        }
        if variant.by_period:
            item["date_as"] = target.period
        examples: dict[str, list[dict[str, Any]]] = {
            "repeats_source": _repeats(number, reads, variants, limits, 0),
            "repeats_target": _repeats(number, reads, variants, limits, 1),
        }
        if limited.all:
            item["pairs"] = None
        else:
            counts, shown = _pairs(pair)
            if sum(counts.values()) != len(pair[0].groups.keys() | pair[1].groups.keys()):
                raise LiveStageError("пары ключей не сошлись с числом ключей")
            item["pairs"] = counts
            for name, tokens in shown.items():
                examples[name] = [_pair_example(pair, variant, token) for token in tokens]
        item["examples"] = examples
        result.append(item)
    return result
