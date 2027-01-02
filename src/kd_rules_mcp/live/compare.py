"""Сверка двух выборок по ключу: разбор ответа базы и чистое сравнение (live-data-compare).

Итог `match` — только доказанное совпадение: обе выборки целиком, строки есть, ни одного
значения под вопросом. Всё, что не доказано, называется в `reasons`.
"""

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from kd_rules_mcp.errors import LiveParseError, LiveStageError
from kd_rules_mcp.live.readings import EMPTY_DATE, EMPTY_UUID, other_reading, reads_empty
from kd_rules_mcp.live.search_key import ordinary, same_text

if TYPE_CHECKING:
    from kd_rules_mcp.live.related import Links

_KINDS = {
    "s": "string",
    "n": "number",
    "b": "boolean",
    "d": "date",
    "i": "uuid",
    "z": "null",
    "u": "undefined",
    "x": "other",
}
_ENUM = "Перечисление."
_TEXTS = frozenset({"string", "text"})
_SPELLINGS = 10
SECTIONS = ("only_source", "only_target", "duplicates", "rows")
ROW_SECTIONS = ("ambiguous", "no_rows")
"""Разделы, которые есть только при сверке строк внутри объекта."""
WHOLE = (True, True)
"""Обе выборки охватывают все записи: в запросе нет `ПЕРВЫЕ`, в файле это объявил агент."""
_TITLES = ("источник", "приёмник")
Key = tuple[tuple[str, Any], ...]


@dataclass(frozen=True, slots=True)
class EnumRule:
    """Переводы одного ПКО.

    `values`: имя значения источника в `casefold()` → имя в приёмнике, `""` — пусто.
    `source_type` — `Перечисление.Имя`, как тип ячейки. `handler` — у ПКО есть `ПередВыгрузкой`.
    """

    values: Mapping[str, str]
    to_enum: bool
    source_type: str
    handler: bool = False


@dataclass(frozen=True, slots=True)
class EnumRules:
    """Правило колонки: явный код ПКС или неявный выбор по типу значения."""

    explicit: bool
    rule: EnumRule | None
    by_type: Mapping[str, EnumRule]


@dataclass(frozen=True, slots=True)
class Cell:
    """Значение с видом; `name` — представление ссылки, `None` — объекта в базе нет.

    Виды `text` (строка, тип которой не объявлен) и `absent` (колонка не передана) бывают только у
    готовых выборок (`live/samples.py`), база их не даёт.
    """

    kind: str
    value: Any = None
    type: str = ""
    name: str | None = None
    padded: bool = field(default=False, compare=False)
    """У строки в базе есть пробелы в конце: сверка их не различает, а поиск обмена — может."""

    @property
    def empty(self) -> bool:
        if self.kind in ("null", "undefined"):
            return True
        if self.kind in ("string", "enum"):
            return self.value == ""
        if self.kind in ("ref", "uuid"):
            return self.value == EMPTY_UUID
        return self.kind == "date" and self.value == EMPTY_DATE

    def view(self) -> Any:
        """Как значение видит агент: простое — само, ссылка — UUID, тип и представление."""
        if self.kind in ("null", "undefined"):
            return None
        if self.kind == "number":
            return format(self.value, "f")
        if self.kind == "boolean":
            return self.value == "true"
        if self.kind == "ref":
            return {"ref": self.value, "type": self.type, "name": self.name}
        if self.kind == "enum":
            return {"enum": self.value, "type": self.type}
        if self.kind == "other":
            return {"type": self.value}
        if self.kind == "absent":
            return {"not_passed": True}
        return self.value


@dataclass(frozen=True, slots=True)
class Side:
    """Прочитанная выборка одной базы; `rows` пусты, если строк больше предела."""

    columns: tuple[str, ...]
    count: int
    rows: tuple[tuple[Cell, ...], ...]
    read_at: str

    @property
    def complete(self) -> bool:
        return len(self.rows) == self.count


def _bad(name: str) -> LiveParseError:
    return LiveParseError(f"неверное поле ответа: {name}")


def _cell(raw: object, types: list[str], refs: dict[str, dict[str, str]]) -> Cell:
    if isinstance(raw, str) and raw and raw[0] in _KINDS:
        kind, text = _KINDS[raw[0]], raw[1:]
        if kind == "number":
            try:
                return Cell(kind, Decimal(text))
            except InvalidOperation:
                raise _bad("rows") from None
        # Код фиксированной длины дополнен пробелами: хвост в сравнении не участвует.
        if kind == "string":
            return Cell(kind, text.rstrip(" "), padded=text.endswith(" "))
        return Cell(kind, text)
    if (
        isinstance(raw, list)
        and len(raw) == 2
        and type(raw[0]) is int
        and 0 <= raw[0] < len(types)
        and isinstance(raw[1], str)
    ):
        type_name = types[raw[0]]
        if type_name.startswith(_ENUM):
            return Cell("enum", raw[1], type_name)
        uuid = raw[1].casefold()
        return Cell("ref", uuid, type_name, refs.get(str(raw[0]), {}).get(uuid))
    raise _bad("rows")


def parse_side(payload: dict[str, Any], max_rows: int) -> Side:
    """Строгий разбор: число строк обязано сойтись, иначе «нет в приёмнике» было бы ложным."""
    columns, count, rows = payload.get("columns"), payload.get("count"), payload.get("rows")
    types, refs, read_at = payload.get("types"), payload.get("refs"), payload.get("read_at")
    if not isinstance(columns, list) or not columns or any(not isinstance(c, str) for c in columns):
        raise _bad("columns")
    if type(count) is not int or count < 0:
        raise _bad("count")
    if not isinstance(types, list) or any(not isinstance(t, str) for t in types):
        raise _bad("types")
    if not isinstance(refs, dict) or any(
        not isinstance(names, dict) or any(not isinstance(n, str) for n in names.values())
        for names in refs.values()
    ):
        raise _bad("refs")
    if not isinstance(read_at, str):
        raise _bad("read_at")
    if not isinstance(rows, list) or len(rows) != (count if count <= max_rows else 0):
        raise _bad("rows")
    found = {
        number: {uuid.casefold(): name for uuid, name in names.items()}
        for number, names in refs.items()
    }
    parsed = []
    for row in rows:
        if not isinstance(row, list) or len(row) != len(columns):
            raise _bad("rows")
        parsed.append(tuple(_cell(raw, types, found) for raw in row))
    return Side(tuple(columns), count, tuple(parsed), read_at)


def _chosen_rule(cell: Cell, rules: EnumRules) -> EnumRule | None:
    if rules.explicit:
        return rules.rule
    return rules.by_type.get(cell.type.casefold())


def _unconfirmed(source: Cell, target: Cell, reason: str) -> tuple[str, str]:
    """Совпавшие имена без перевода — `uncertain`; иначе `different`. Причина не `value`."""
    if not target.empty and str(source.value).casefold() == str(target.value).casefold():
        return "uncertain", reason
    return "different", reason


def _translation(cell: Cell, rules: EnumRules) -> tuple[str | None, str]:
    """Имя в приёмнике или `None` с причиной; пустая причина — сверять как без правила."""
    rule = _chosen_rule(cell, rules)
    if rule is None:
        # Явного кода нет в файле — `Правила[ИмяПКО]` вызывает исключение (БСП:12340); для типа нет
        # ПКО — свойство не выгружается (БСП:12493–12495).
        return None, "no_rule"
    same_type = not rules.explicit or cell.type.casefold() == rule.source_type.casefold()
    translated = rule.values.get(str(cell.value).casefold()) if same_type else None
    if translated is not None:
        return translated, ""
    # Не нашли, и приёмник не перечисление — штатная выгрузка (БСП:736–738).
    if not rule.to_enum:
        return None, ""
    # Непустое соответствие без значения: ошибка 71, свойство пропускается (БСП:706–734,
    # БСП:12541–12547). Пустое: уходит номер без имени (БСП:698–700, БСП:750–804), загрузка
    # по номеру значение не находит (БСП:7557) и пишет пустое.
    return None, "no_translation" if rule.values else "no_values"


def _enum_outcome(source: Cell, target: Cell, rules: EnumRules) -> tuple[str, str] | str | None:
    """Исход перевода колонки; `"name"` — сверять как без правила."""
    translated, reason = _translation(source, rules)
    rule = _chosen_rule(source, rules)
    handler = rule is not None and rule.handler
    if reason:
        outcome = _unconfirmed(source, target, reason)
    elif translated is None:
        if not handler:
            return "name"
        outcome = _unconfirmed(source, target, "rule_handler")
    elif ("" if target.empty else str(target.value)).casefold() == translated.casefold():
        outcome = None
    else:
        outcome = "different", "target_empty" if target.empty else "value"
    if handler:
        # ПередВыгрузкой исполняется до поиска перевода и может вернуть своё (БСП:540–556).
        return ("uncertain" if outcome is None else outcome[0]), "rule_handler"
    return outcome


def _untyped_outcome(source: Cell, target: Cell) -> tuple[str, str] | None:
    """Хотя бы одна сторона — строка без объявленного типа: различие доказано, только если его
    не отменит ни один тип колонки."""
    untyped = "uncertain", "type_not_declared"
    if source.empty or target.empty:
        filled, reason = (target, "source_empty") if source.empty else (source, "target_empty")
        return untyped if reads_empty(filled.value) else ("different", reason)
    if source.kind != target.kind:
        return untyped
    if source.value == target.value:
        return None
    reading = other_reading(source.value)
    if reading is not None and reading == other_reading(target.value):
        return untyped
    return "different", "truncated" if source.value.startswith(target.value) else "value"


def compare_cells(
    source: Cell, target: Cell, enums: EnumRules | None = None
) -> tuple[str, str] | None:
    """`None` — равны, иначе («different» или «uncertain», вид расхождения)."""
    if "absent" in (source.kind, target.kind):
        return "uncertain", "not_passed"
    if "other" in (source.kind, target.kind):
        return "uncertain", "not_comparable"
    if "text" in (source.kind, target.kind):
        return _untyped_outcome(source, target)
    if (
        enums is not None
        and source.kind == "enum"
        and not source.empty
        and (target.empty or target.kind == "enum")
    ):
        outcome = _enum_outcome(source, target, enums)
        if isinstance(outcome, tuple) or outcome is None:
            return outcome
    if source.empty and target.empty:
        return None
    if source.empty:
        return "different", "source_empty"
    if target.empty:
        return "different", "target_empty"
    if source.kind != target.kind:
        return "different", "type"
    if source.kind == "ref":
        if source.name is None and target.name is None and source.value != target.value:
            return "different", "value"
        # Битая ссылка — расхождение и при совпавшем UUID: объект в приёмник не пришёл.
        if target.name is None:
            # Битая уже в источнике — обмен ничего не потерял, но и равенство не доказано.
            return (
                ("uncertain", "missing_both")
                if source.name is None
                else ("different", "target_missing")
            )
        if source.value == target.value:
            return None
        if source.name is not None and source.name.strip() == target.name.strip():
            return "uncertain", "same_name"
        return "different", "value"
    if source.value == target.value:
        return None
    # Имена объектов метаданных 1С не различают регистр.
    if source.kind == "enum" and source.value.casefold() == target.value.casefold():
        return None
    if source.kind == "string" and source.value.startswith(target.value):
        return "different", "truncated"
    return "different", "value"


def compare_linked(
    name: str,
    source: Cell,
    target: Cell,
    enums: EnumRules | None,
    links: "Links | None",
    *,
    trial: bool = False,
) -> dict[str, Any] | None:
    """Исход ячейки с учётом правила связанного объекта: `None` — равны, иначе строка ответа.

    `trial` — проба возможной пары: в доказанные равенства она не идёт.
    """
    linked = links.outcome(name, source, target) if links is not None else None
    if linked is not None and links is not None:
        if linked.status == "equal":
            if not trial:
                links.remember(name, source, target, linked.by)
            return None
        outcome, search = (linked.status, linked.reason), linked.search
    else:
        outcome, search = compare_cells(source, target, enums), None
    if outcome is None:
        return None
    status, reason = outcome
    found = {"status": status, "reason": reason, "source": source.view(), "target": target.view()}
    return found | ({"search": search} if search else {})


def _column_index(side: Side, title: str) -> dict[str, int]:
    index = {name.casefold(): position for position, name in enumerate(side.columns)}
    if len(index) != len(side.columns):
        raise LiveStageError(f"повтор колонки в запросе {title}")
    return index


def _choose(
    source: dict[str, int],
    target: dict[str, int],
    key: list[str],
    fields: list[str] | None,
    names: Iterable[str],
) -> list[str]:
    """Сверяемые колонки. Без `fields` колонка одной стороны — ошибка, а не пропуск (Р8)."""
    for name in [*key, *(fields or [])]:
        lost = [
            title
            for title, index in (("источника", source), ("приёмника", target))
            if name.casefold() not in index
        ]
        if lost:
            raise LiveStageError(f"нет колонки «{name}» в запросе {' и '.join(lost)}")
    if fields is not None:
        return fields
    single = sorted(source.keys() ^ target.keys())
    if single:
        raise LiveStageError(
            f"колонки только в одном запросе: {', '.join(single)}; "
            "дайте одинаковые псевдонимы или перечислите fields"
        )
    keys = {name.casefold() for name in key}
    return [name for name in names if name.casefold() not in keys]


def _keyed(
    side: Side,
    positions: list[int],
    names: list[str],
    enums: Mapping[str, EnumRules],
    links: "Links | None",
    *,
    translate: bool,
) -> tuple[dict[Key, list[tuple[Cell, ...]]], int]:
    """Строки по ключу и число строк, у которых ключ пуст целиком.

    На сверку пришли оба единственных учредителя ООО «Ещё раз».
    """
    grouped: dict[Key, list[tuple[Cell, ...]]] = {}
    empty = 0
    for row in side.rows:
        cells = [row[position] for position in positions]
        if all(cell.empty for cell in cells):
            empty += 1
            continue
        key = tuple(
            _linked_part(name, cell, links, translate)
            or _key_part(cell, enums.get(name.casefold()) if translate else None, translate)
            for cell, name in zip(cells, names, strict=True)
        )
        if all(kind == "empty" for kind, _ in key):  # ПКЗ переводит значение в пустое
            empty += 1
            continue
        grouped.setdefault(key, []).append(row)
    return grouped, empty


def _translated_name(cell: Cell, rules: EnumRules | None) -> str:
    """Имя для ключа: перевод своего правила, иначе своё имя. Ошибки нет."""
    translated = _translation(cell, rules)[0] if rules is not None else None
    return str(cell.value) if translated is None else translated


def _linked_part(
    name: str, cell: Cell, links: "Links | None", translate: bool
) -> tuple[str, Any] | None:
    """Имя объекта для ключа: доказанно одна запись не разводит строки по разным группам."""
    if links is None or cell.kind != "ref" or cell.empty or name.casefold() not in links.columns:
        return None
    return "ref", links.tokens(name)[0 if translate else 1][cell.value]


def _ordered(
    found: Counter[tuple[str, str]], names: list[str]
) -> list[tuple[tuple[str, str], int]]:
    """Колонки — как в ключе, причины — по имени: порядок строк в базе на ответ не влияет."""
    return sorted(found.items(), key=lambda item: (names.index(item[0][0]), item[0][1]))


def _link_doubts(
    side: Side, positions: list[int], names: list[str], links: "Links | None"
) -> list[str]:
    """Ссылки ключа без пары, про которые не доказано, что это другой объект."""
    found: Counter[tuple[str, str]] = Counter()
    for name, position in zip(names, positions, strict=True):
        if links is None or name.casefold() not in links.columns:
            continue
        for cell, count in Counter(row[position] for row in side.rows).items():
            reason = links.doubt(name, cell)
            if reason:
                found[name, reason] += count
    return [
        f"ключ «{name}»: не доказано, что связанный объект другой ({reason}), строк источника: "
        f"{count}"
        for (name, reason), count in _ordered(found, names)
    ]


def _key_doubts(
    side: Side, positions: list[int], names: list[str], enums: Mapping[str, EnumRules]
) -> list[str]:
    """Значения ключа, перевод которых не доказан: иначе строка — только «нет в приёмнике»."""
    found: Counter[tuple[str, str]] = Counter()
    for name, position in zip(names, positions, strict=True):
        rules = enums.get(name.casefold())
        for row in side.rows if rules is not None else ():
            cell = row[position]
            if rules is not None and cell.kind == "enum" and not cell.empty:
                rule = _chosen_rule(cell, rules)
                handler = rule is not None and rule.handler
                reason = "rule_handler" if handler else _translation(cell, rules)[1]
                if reason:
                    found[name, reason] += 1
    return [
        f"ключ «{name}»: значение перечисления "
        + ("может заменить обработчик" if reason == "rule_handler" else "не переводится")
        + f" ({reason}), строк источника: {count}"
        for (name, reason), count in _ordered(found, names)
    ]


def _key_part(cell: Cell, rules: EnumRules | None, translate: bool) -> tuple[str, Any]:
    if cell.empty:
        return "empty", ""
    if cell.kind == "enum":
        name = _translated_name(cell, rules) if translate else str(cell.value)
        return ("enum", name.casefold()) if name else ("empty", "")
    if cell.kind in _TEXTS and ordinary(cell.value):
        return cell.kind, same_text(cell.value)
    return cell.kind, cell.value


def spelled(outcome: dict[str, Any] | None, source: Cell, target: Cell) -> dict[str, Any] | None:
    """Исход ключевой колонки: под одним ключом строки отличаются только регистром букв."""
    if (
        outcome is None
        or outcome["status"] != "different"
        or not {source.kind, target.kind} <= _TEXTS
        or _key_part(source, None, False) != _key_part(target, None, False)
    ):
        return outcome
    return outcome | {"reason": "letter_case"}


def unproved(row: tuple[Cell, ...], places: Iterable[int]) -> bool:
    """В ключе есть строка, правило сравнения которой пробами не подтверждено."""
    return any(row[n].kind in _TEXTS and not ordinary(row[n].value) for n in places)


def unproved_reason(count: int) -> list[str]:
    """Почему о записях без пары нельзя сказать «на другой стороне их нет»."""
    if not count:
        return []
    return [
        f"правило сравнения символов ключа не подтверждено (неразрывный пробел, буквы других "
        f"алфавитов), записей без пары: {count}; есть ли у них пара, не доказано"
    ]


def spellings(rows: Iterable[tuple[Cell, ...]], places: list[int]) -> dict[tuple, tuple]:
    """Разные написания одного ключа: строковые ячейки → первая запись с ними."""
    found: dict[tuple, tuple] = {}
    for row in rows:
        found.setdefault(tuple(row[n].value for n in places if row[n].kind in _TEXTS), row)
    return found


def _check_key_kinds(source: Side, target: Side, key: list[str], places: list[list[int]]) -> None:
    for name, left, right in zip(key, *places, strict=True):
        kinds = [
            {row[position].kind for row in side.rows if not row[position].empty}
            for side, position in ((source, left), (target, right))
        ]
        if any("other" in found for found in kinds):
            raise LiveStageError(f"колонка ключа «{name}»: значения такого типа не сверяются")
        if all(kinds) and not kinds[0] & kinds[1]:
            raise LiveStageError(
                f"колонка ключа «{name}» разного типа: "
                f"{', '.join(sorted(kinds[0]))} и {', '.join(sorted(kinds[1]))}"
            )


def _unread(source: Side, target: Side, key: list[str], chosen: list[str]) -> "Comparison | None":
    """Итог, когда сверять нечего: строк больше предела или нет ни одной."""
    large = [
        f"{title}: {side.count} строк, больше предела; сузьте отбор или увеличьте max_rows"
        for title, side in (("источник", source), ("приёмник", target))
        if not side.complete
    ]
    if large:
        return Comparison("incomplete", large, key, chosen)
    if not source.rows and not target.rows:
        return Comparison("empty", ["обе выборки пусты: сверять нечего"], key, chosen)
    return None


def settle(
    result: "Comparison",
    sides: tuple[Side, Side],
    *,
    different: bool,
    missing: int,
    whole: tuple[bool, bool],
    live: bool,
) -> "Comparison":
    """Итог сверки: один на записи и на строки внутри объекта.

    `different` — есть доказанное расхождение: оно остаётся и тогда, когда другая сторона пуста.
    `missing` — сколько записей без пары, про которые не видно, есть ли они на другой стороне: она
    прочитана не вся. `live` — часть выбрал запрос (`ПЕРВЫЕ`), а не передал агент: совпадение части
    остаётся под вопросом, `passed_match` — ответ только для готовых выборок.
    """
    partial = [title for title, complete in zip(_TITLES, whole, strict=True) if not complete]
    for title, side in zip(_TITLES, sides, strict=True):
        if not (different or live or side.rows) and title in partial:
            reason = (
                f"{title}: записей не передано, а полной эта выборка не объявлена — "
                "сверять не с чем"
            )
            return Comparison("empty", [reason], result.key, result.fields, row_key=result.row_key)
    if missing:
        result.reasons.append(
            f"без пары среди {'выбранных' if live else 'переданных'} записей: {missing}; "
            "есть ли пара в базе, не видно"
        )
    if different:
        result.verdict = "differences"
    elif result.reasons or (partial and live):
        result.verdict = "uncertain"
    elif partial:
        result.verdict = "passed_match"
    if partial:
        names = " и ".join(partial)
        result.reasons.insert(
            0,
            f"выбраны первые записи: {names} — в запросе есть ПЕРВЫЕ, выбраны, возможно, не все; "
            "в невыбранных ключ может повториться"
            if live
            else f"проверены только переданные записи: {names} — не объявлено, что "
            "переданы все; в непереданных ключ может повториться",
        )
    return result


@dataclass(slots=True)
class Comparison:
    """Полный результат; сокращает его для ответа сервис."""

    verdict: str
    reasons: list[str]
    key: list[str]
    fields: list[str]
    counts: dict[str, int] = field(default_factory=dict)
    by_field: dict[str, dict[str, int]] = field(default_factory=dict)
    other_types: dict[str, list[str]] = field(default_factory=dict)
    only_source: list[dict[str, Any]] = field(default_factory=list)
    only_target: list[dict[str, Any]] = field(default_factory=list)
    duplicates: list[dict[str, Any]] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)
    # Только при сверке строк внутри объекта (`compare_rows`).
    row_key: list[str] | None = None
    ambiguous: list[dict[str, Any]] = field(default_factory=list)
    no_rows: list[dict[str, Any]] = field(default_factory=list)


def compare_sides(
    source: Side,
    target: Side,
    key: list[str],
    fields: list[str] | None = None,
    enums: Mapping[str, EnumRules] | None = None,
    doubts: Iterable[str] = (),
    links: "Links | None" = None,
    whole: tuple[bool, bool] = WHOLE,
    live: bool = False,
) -> Comparison:
    """`doubts` — причины, по которым совпадение нельзя считать доказанным.

    `links` — ответы о связанных объектах; его выборки — эти же, без служебных колонок. `whole` —
    охватывает ли выборка стороны все записи: у неполной нельзя сказать, что записи в ней нет.
    `live` — выборки прочитаны из баз, а не переданы агентом.
    """
    enums = enums or {}
    left, right = _column_index(source, "источника"), _column_index(target, "приёмника")
    chosen = _choose(left, right, key, fields, source.columns)
    unread = _unread(source, target, key, chosen)
    if unread is not None:
        return unread
    places = [[index[name.casefold()] for name in key] for index in (left, right)]
    _check_key_kinds(source, target, key, places)
    # Имя перечисления источника в ключе переводится правилом колонки, у приёмника — уже своё.
    source_rows, source_empty = _keyed(source, places[0], key, enums, links, translate=True)
    target_rows, target_empty = _keyed(target, places[1], key, enums, links, translate=False)
    reasons = [
        *doubts,
        *_key_doubts(source, places[0], key, enums),
        *_link_doubts(source, places[0], key, links),
    ]
    result = Comparison("match", reasons, key, chosen)

    def key_view(row: tuple[Cell, ...], positions: list[int]) -> dict[str, Any]:
        return {name: row[p].view() for name, p in zip(key, positions, strict=True)}

    result.only_source = [
        key_view(rows[0], places[0]) for k, rows in source_rows.items() if k not in target_rows
    ]
    result.only_target = [
        key_view(rows[0], places[1]) for k, rows in target_rows.items() if k not in source_rows
    ]
    result.reasons += unproved_reason(
        sum(
            unproved(rows[0], place)
            for own, other, place in (
                (source_rows, target_rows, places[0]),
                (target_rows, source_rows, places[1]),
            )
            for k, rows in own.items()
            if k not in other
        )
    )
    keys = {name.casefold() for name in key}
    compared = equal = 0
    totals: Counter[str] = Counter()
    types: dict[str, set[str]] = {}
    for k in dict.fromkeys([*source_rows, *target_rows]):
        pair = source_rows.get(k, []), target_rows.get(k, [])
        if max(map(len, pair)) > 1:
            shown = (pair[0], places[0]) if pair[0] else (pair[1], places[1])
            item = {"key": key_view(shown[0][0], shown[1]), "source": len(pair[0])}
            result.duplicates.append(item | {"target": len(pair[1])} | _written(pair, places, key))
            continue
        if not all(pair):
            continue
        compared += 1
        found: dict[str, Any] = {}
        # Ключ совпал, но его ссылка может быть битой: сверяется вместе с полями.
        for name in [*key, *chosen]:
            a = pair[0][0][left[name.casefold()]]
            b = pair[1][0][right[name.casefold()]]
            if a.type and b.type and a.type != b.type:
                types.setdefault(name, set()).add(f"{a.type} → {b.type}")
            outcome = compare_linked(name, a, b, enums.get(name.casefold()), links)
            if name.casefold() in keys:
                outcome = spelled(outcome, a, b)
            if outcome is None:
                continue
            totals[outcome["status"]] += 1
            shares = result.by_field.setdefault(name, {"different": 0, "uncertain": 0})
            shares[outcome["status"]] += 1
            found[name] = outcome
        if found:
            result.rows.append({"key": key_view(pair[0][0], places[0]), "fields": found})
        else:
            equal += 1
    result.other_types = {name: sorted(pairs) for name, pairs in types.items()}
    result.counts = {
        "source_rows": source.count,
        "target_rows": target.count,
        "compared": compared,
        "equal": equal,
        "only_source": len(result.only_source),
        "only_target": len(result.only_target),
        "duplicate_keys": len(result.duplicates),
        "empty_key_source": source_empty,
        "empty_key_target": target_empty,
        "different_values": totals["different"],
        "uncertain_values": totals["uncertain"],
    }
    if totals["uncertain"]:
        result.reasons.append("есть значения под вопросом: см. rows со status=uncertain")
    if source_empty or target_empty:
        result.reasons.append("есть строки с пустым ключом: они не сверялись")
    # Записи источника нет в приёмнике, только если приёмник передан весь, и наоборот.
    lost = result.only_source, result.only_target
    proven = [bool(rows) and whole[1 - side] for side, rows in enumerate(lost)]
    return settle(
        result,
        (source, target),
        different=any(proven) or bool(result.duplicates) or bool(totals["different"]),
        missing=sum(len(rows) for side, rows in enumerate(lost) if not whole[1 - side]),
        whole=whole,
        live=live,
    )


def _written(
    rows: tuple[list[tuple[Cell, ...]], list[tuple[Cell, ...]]],
    places: list[list[int]],
    key: list[str],
) -> dict[str, Any]:
    """Написания повторённого ключа, если их несколько: по одному «ab1» причину повтора не видно."""
    found: dict[tuple, dict[str, Any]] = {}
    for own, place in zip(rows, places, strict=True):
        for cells, row in spellings(own, place).items():
            view = {name: row[n].view() for name, n in zip(key, place, strict=True)}
            found.setdefault(cells, view)
    return {"spellings": list(found.values())[:_SPELLINGS]} if len(found) > 1 else {}
