"""Сверка строк внутри объекта: группы вместо пар (design Р3, Р4, Р7).

Строки одного объекта сначала вычитаются: неотличимые — одна против одной. Остаток либо доказанно
лишний, либо пара по уникальному `row_key`, либо кандидаты без пары. Сервер пару не угадывает, и
итог от порядка строк не зависит.
"""

from collections import Counter, deque
from collections.abc import Iterable, Iterator, Mapping
from typing import Any

from kd_rules_mcp.live.compare import (
    WHOLE,
    Cell,
    Comparison,
    EnumRules,
    Side,
    _check_key_kinds,
    _choose,
    _chosen_rule,
    _column_index,
    _key_doubts,
    _key_part,
    _keyed,
    _link_doubts,
    _linked_part,
    _translation,
    _unread,
    _written,
    compare_linked,
    settle,
    spelled,
    spellings,
    unproved,
    unproved_reason,
)
from kd_rules_mcp.live.related import MAPPING, PREDEFINED, SEARCH, Links

NO_ROWS_ADVICE = (
    "есть объекты, у которых строки только в одной базе (no_rows): таблица может быть пустой, "
    "а может не быть самого объекта — сверьте шапку"
)
NO_ROWS_PART = "есть объекты, у которых строки {} только с одной стороны (no_rows)"
_MAX_COMPARED = 250_000
"""Столько пар строк остатка сверяется за один вызов."""
_MAX_CELL_PAIRS = 3_000_000
"""И столько пар разных значений: цена пары строк растёт с числом спорных колонок."""
Row = tuple[Cell, ...]
_Values = dict[tuple[Cell, bool], list[int]]


class _Columns:
    """Сверяемые колонки обеих сторон: имя, место в каждой выборке, правила."""

    def __init__(
        self,
        names: list[str],
        places: tuple[dict[str, int], dict[str, int]],
        enums: Mapping[str, EnumRules],
        links: Links | None,
        keys: Iterable[str] = (),
    ) -> None:
        self.names, self.links, self.keys = names, links, frozenset(keys)
        self.places = [[index[name.casefold()] for name in names] for index in places]
        self.enums = [enums.get(name.casefold()) for name in names]

    def proof(self, row: Row, side: int) -> tuple:
        """Вид строки: у двух сторон он общий, только если равны все ячейки и это доказано."""
        return tuple(
            _proof(name, row[place], rules, self.links, side)
            for name, place, rules in zip(self.names, self.places[side], self.enums, strict=True)
        )

    def outcomes(
        self, source: Row, target: Row, *, trial: bool = False
    ) -> dict[str, dict[str, Any]]:
        found = {}
        for name, left, right, rules in zip(self.names, *self.places, self.enums, strict=True):
            cells = source[left], target[right]
            outcome = compare_linked(name, *cells, rules, self.links, trial=trial)
            if name in self.keys:
                outcome = spelled(outcome, *cells)
            if outcome is not None:
                found[name] = outcome
        return found

    def values(self, rows: list[Row], column: int, side: int) -> _Values:
        """Разные значения колонки: у каждого — места строк с ним."""
        found: _Values = {}
        place = self.places[side][column]
        for n, row in enumerate(rows):
            # Пробелы в конце в равенство ячеек не входят, а на поиск обмена влияют.
            found.setdefault((row[place], row[place].padded), []).append(n)
        return found

    def possible(self, column: int, source: Cell, target: Cell) -> bool:
        """Различие значений не доказано: у одной и той же строки они могут быть такими."""
        found = compare_linked(
            self.names[column], source, target, self.enums[column], self.links, trial=True
        )
        return found is None or found["status"] != "different"

    def view(self, row: Row, side: int) -> dict[str, Any]:
        places = zip(self.names, self.places[side], strict=True)
        return {name: row[place].view() for name, place in places}


def _proof(
    name: str, cell: Cell, rules: EnumRules | None, links: Links | None, side: int
) -> tuple[str, Any]:
    """Вид ячейки; с `?` — доказать её равенство нельзя ни с чем."""
    if cell.kind in ("other", "absent"):
        return f"?{cell.kind}{side}", cell.value
    if cell.empty:
        return "empty", ""
    if cell.kind == "ref":
        # Битая ссылка приёмника — расхождение и при том же UUID.
        if side and cell.name is None:
            return "?broken", cell.value
        return _linked_part(name, cell, links, not side) or ("ref", cell.value)
    if cell.kind == "enum" and not side and rules is not None:
        translated, reason = _translation(cell, rules)
        rule = _chosen_rule(cell, rules)
        if reason or (rule is not None and rule.handler):
            return "?enum", str(cell.value).casefold()
        value = cell.value if translated is None else translated
        return ("enum", str(value).casefold()) if value else ("empty", "")
    return cell.kind, str(cell.value).casefold() if cell.kind == "enum" else cell.value


def _order(row: Row) -> tuple:
    return tuple((cell.kind, str(cell.value)) for cell in row)


def _object_order(source: list[Row], target: list[Row], *places: list[int]) -> tuple:
    row, place = (source[0], places[0]) if source else (target[0], places[1])
    return _order(tuple(row[n] for n in place)), bool(source)


def compare_rows(
    source: Side,
    target: Side,
    key: list[str],
    row_key: list[str],
    fields: list[str] | None = None,
    enums: Mapping[str, EnumRules] | None = None,
    doubts: Iterable[str] = (),
    links: Links | None = None,
    owner: str = "",
    same_owner: bool = False,
    whole: tuple[bool, bool] = WHOLE,
    live: bool = False,
) -> Comparison:
    """Сверить строки объектов. `row_key` пуст — строка сравнивается целиком, пары не назначаются.

    `owner` — колонка с самим объектом, когда ключ — его реквизиты: по ней видно, что под одним
    ключом два объекта. `same_owner` — обмен ведёт объект по UUID, другой UUID — повод для сомнения.
    `whole` и `live` — как у `compare_sides`.
    """
    enums = enums or {}
    index = _column_index(source, "источника"), _column_index(target, "приёмника")
    chosen = _choose(*index, [*key, *row_key], fields, source.columns)
    chosen = [name for name in chosen if name.casefold() != owner.casefold()]
    unread = _unread(source, target, key, chosen)
    if unread is not None:
        unread.row_key = row_key
        return unread
    places = [[side[name.casefold()] for name in [*key, *row_key]] for side in index]
    _check_key_kinds(source, target, [*key, *row_key], places)
    objects = [place[: len(key)] for place in places]
    source_rows, source_empty = _keyed(source, objects[0], key, enums, links, translate=True)
    target_rows, target_empty = _keyed(target, objects[1], key, enums, links, translate=False)
    reasons = [
        *doubts,
        *_key_doubts(source, places[0], [*key, *row_key], enums),
        *_link_doubts(source, places[0], [*key, *row_key], links),
    ]
    result = Comparison("match", reasons, key, chosen, row_key=row_key)
    work = _Objects(
        result, _Columns(key, index, enums, links, key), _Columns(row_key, index, enums, links)
    )
    work.compared = _Columns([*row_key, *chosen], index, enums, links, row_key)
    work.whole, work.live = whole, live
    if owner:
        work.owner = index[0][owner.casefold()], index[1][owner.casefold()]
        work.same_owner = same_owner
    # Порядок один при любом порядке чтения: и у строк объекта, и у самих объектов.
    both = [
        (
            sorted(source_rows.get(name, []), key=_order),
            sorted(target_rows.get(name, []), key=_order),
        )
        for name in {**source_rows, **target_rows}
    ]
    for left, right in sorted(both, key=lambda pair: _object_order(*pair, *objects)):
        work.add(left, right)
    result.counts = {
        "source_rows": source.count,
        "target_rows": target.count,
        "objects": work.objects,
        "row_groups": work.groups,
        "cancelled": work.cancelled,
        "compared": work.pairs,
        "equal": work.equal,
        "only_source": len(result.only_source),
        "only_target": len(result.only_target),
        "ambiguous": len(result.ambiguous),
        "no_rows": len(result.no_rows),
        "duplicate_keys": len(result.duplicates),
        "empty_key_source": source_empty,
        "empty_key_target": target_empty,
        "different_values": work.totals["different"],
        "uncertain_values": work.totals["uncertain"],
    }
    return work.conclude((source, target), source_empty or target_empty)


class _Objects:
    """Накопитель: объекты сверяются по одному, итог — по всем сразу."""

    compared: _Columns

    def __init__(self, result: Comparison, key: _Columns, row_key: _Columns) -> None:
        self.result, self.key, self.row_key = result, key, row_key
        self.owner: tuple[int, int] | None = None
        self.same_owner = False
        self.whole: tuple[bool, bool] = WHOLE
        self.live = False
        self.missing = self.unproved = 0
        self.objects = self.groups = self.cancelled = self.pairs = self.equal = 0
        self.foreign = self.unchecked = 0
        self.budget, self.cell_budget = _MAX_COMPARED, _MAX_CELL_PAIRS
        self.different = self.uncertain = False
        self.totals: Counter[str] = Counter()

    def add(self, source: list[Row], target: list[Row]) -> None:
        self.objects += 1
        shown = self.key.view(source[0], 0) if source else self.key.view(target[0], 1)
        if not self._one_object(shown, source, target):
            return
        if not source or not target:
            side = "source" if source else "target"
            self.result.no_rows.append(
                {"key": shown, "rows_in": side, "rows": len(source) or len(target)}
            )
            self.unproved += unproved((source or target)[0], self.key.places[0 if source else 1])
            proven = self.whole[1 if source else 0]
            self.different |= proven
            self.missing += 0 if proven else len(source) or len(target)
            return
        self._object_key(shown, source[0], target[0])
        groups: dict[tuple, tuple[list[Row], list[Row]]] = {}
        for side, rows in enumerate((source, target)):
            for row in rows:
                groups.setdefault(self._group(row, side), ([], []))[side].append(row)
        rest: tuple[list[Row], list[Row]] = [], []
        items: list[tuple[dict[str, Any], tuple[range, range]]] = []
        for left, right in groups.values():
            self.groups += 1
            left, right = self._cancel(left, right)
            if len(left) == len(right) == 1 and self.row_key.names:
                self._pair(shown, left[0], right[0])
                continue
            items += self._rest(shown, (left, right), rest)
        if not items:
            return
        lost = self._lost(*rest)
        for item, places in items:
            different = any(n in lost[side] for side, rows in enumerate(places) for n in rows)
            item["status"] = "different" if different else "uncertain"
            self.different |= different
            if not different and "row" in item and not self.whole[1 if places[0] else 0]:
                self.missing += 1
            else:
                self.uncertain |= not different

    def _one_object(self, shown: dict, source: list[Row], target: list[Row]) -> bool:
        """Под ключом по одному объекту в каждой базе; иначе строки двух объектов смешались бы."""
        written = [
            len(spellings(rows, place))
            for rows, place in zip((source, target), self.key.places, strict=True)
        ]
        if max(written) > 1:
            # Реквизит одного объекта написан одинаково во всех его строках.
            self._repeated(shown, source, target, written)
            return False
        if self.owner is None:
            return True
        owners = [
            {row[place].value for row in rows}
            for rows, place in zip((source, target), self.owner, strict=True)
        ]
        if max(map(len, owners)) > 1:
            self._repeated(shown, source, target, [len(found) for found in owners])
            return False
        self.foreign += self.same_owner and all(owners) and owners[0] != owners[1]
        return True

    def _repeated(
        self, shown: dict, source: list[Row], target: list[Row], counts: list[int]
    ) -> None:
        item = {"key": shown, "source": counts[0], "target": counts[1]}
        item |= _written((source, target), self.key.places, self.key.names)
        self.result.duplicates.append(item)
        self.different = True

    def _object_key(self, shown: dict, source: Row, target: Row) -> None:
        """Ключ объекта совпал, но его ссылка может быть битой, а перевод — не доказан."""
        found = self.key.outcomes(source, target)
        if found:
            self._count(found)
            self.result.rows.append({"key": shown, "fields": found})

    def _group(self, row: Row, side: int) -> tuple:
        names = zip(self.row_key.names, self.row_key.places[side], self.row_key.enums, strict=True)
        return tuple(
            _linked_part(name, row[place], self.row_key.links, not side)
            or _key_part(row[place], None if side else rules, not side)
            for name, place, rules in names
        )

    def _cancel(self, source: list[Row], target: list[Row]) -> tuple[list[Row], list[Row]]:
        """Вычесть неотличимые строки: одна против одной."""
        waiting: dict[tuple, deque[Row]] = {}
        for row in target:
            waiting.setdefault(self.compared.proof(row, 1), deque()).append(row)
        left = []
        for row in source:
            same = waiting.get(self.compared.proof(row, 0))
            if same:
                # Сравнение уже доказано видом строки; оно нужно, чтобы записать способ.
                self.compared.outcomes(row, same.popleft())
                self.cancelled += 1
            else:
                left.append(row)
        return left, [row for rows in waiting.values() for row in rows]

    def _pair(self, shown: dict, source: Row, target: Row) -> None:
        self.pairs += 1
        found = self.compared.outcomes(source, target)
        if not found:
            self.equal += 1
            return
        self._count(found)
        self.result.rows.append(
            {"key": shown, "row_key": self.row_key.view(source, 0), "fields": found}
        )

    def _count(self, found: dict[str, dict[str, Any]]) -> None:
        for name, item in found.items():
            self.totals[item["status"]] += 1
            shares = self.result.by_field.setdefault(name, {"different": 0, "uncertain": 0})
            shares[item["status"]] += 1

    def _rest(
        self, shown: dict, rows: tuple[list[Row], list[Row]], rest: tuple[list[Row], list[Row]]
    ) -> list[tuple[dict[str, Any], tuple[range, range]]]:
        """Остаток группы: недостающие, лишние или кандидаты обеих сторон.

        Строки уходят в общий остаток объекта `rest`; с разделом возвращаются их места в нём.
        """
        places = []
        for own, common in zip(rows, rest, strict=True):
            places.append(range(len(common), len(common) + len(own)))
            common.extend(own)
        views = [[self.compared.view(row, side) for row in rows[side]] for side in (0, 1)]
        if rows[0] and rows[1]:
            item = {"key": shown}
            if self.row_key.names:
                item["row_key"] = self.row_key.view(rows[0][0], 0)
            item |= {"source": views[0], "target": views[1]}
            self.result.ambiguous.append(item)
            return [(item, (places[0], places[1]))]
        found = []
        for side, own in enumerate(rows if self.row_key.names else ()):
            self.unproved += sum(unproved(row, self.row_key.places[side]) for row in own)
        for side, section in enumerate((self.result.only_source, self.result.only_target)):
            for place, view in zip(places[side], views[side], strict=True):
                item = {"key": shown, "row": view}
                section.append(item)
                own = range(place, place + 1)
                found.append((item, (own, range(0)) if not side else (range(0), own)))
        return found

    def _lost(self, source: list[Row], target: list[Row]) -> tuple[set[int], set[int]]:
        """Места строк, чья пропажа или изменение доказаны; остальные могут быть теми же.

        Строки связаны, если ни одно различие между ними не доказано. Связка раскладывается на
        пары целиком — потери никто не доказал; нет — расхождение есть, хотя в какой именно
        строке, неизвестно. Чужая связка на ответ не влияет. Если одна сторона передана не вся,
        недостающая пара могла остаться там: доказана потеря только строк против полной стороны.
        """
        proofs = [
            [self.compared.proof(row, side) for row in rows]
            for side, rows in enumerate((source, target))
        ]
        # По этим колонкам ответ всегда «равно» или «разное»: строки делятся по ним сразу.
        sure = [
            n
            for n in range(len(self.compared.names))
            if all(
                not proof[n][0].startswith("?") and proof[n][0] not in ("ref", "text")
                for rows in proofs
                for proof in rows
            )
        ]
        doubtful = sorted(set(range(len(self.compared.names))) - set(sure))
        buckets: dict[tuple, tuple[list[int], list[int]]] = {}
        for side, rows in enumerate(proofs):
            for place, proof in enumerate(rows):
                buckets.setdefault(tuple(proof[n] for n in sure), ([], []))[side].append(place)
        lost: tuple[set[int], set[int]] = set(), set()
        for left, right in buckets.values():
            for own, others, edges in self._linked(source, target, left, right, doubtful):
                pairs = _matched(own, others, edges)
                alone = [
                    self.whole[1 - side] and pairs < len(rows)
                    for side, rows in enumerate((own, others))
                ]
                both = all(self.whole) and any(alone)
                for side, rows in enumerate((own, others)):
                    if both or alone[side]:
                        lost[side].update(rows)
        return lost

    def _linked(
        self,
        source: list[Row],
        target: list[Row],
        left: list[int],
        right: list[int],
        doubtful: list[int],
    ) -> Iterator[tuple[list[int], list[int], dict[int, list[int]]]]:
        """Связки строк и возможные пары в них; слишком большой остаток — одной связкой.

        Колонка сверяется один раз на пару разных значений, а не на пару строк: цена остатка —
        число таких пар, и предел считает именно её.
        """
        size = len(left) * len(right)
        columns: list[tuple[int, _Values, _Values]] = []
        cost = 0
        if size and size <= self.budget:
            rows = [source[n] for n in left], [target[m] for m in right]
            for column in doubtful:
                own, others = (self.compared.values(rows[side], column, side) for side in (0, 1))
                columns.append((column, own, others))
                cost += len(own) * len(others)
        if size > self.budget or cost > self.cell_budget:
            extra = len(left) - len(right)
            if not extra or not self.whole[1 if extra > 0 else 0]:
                self.unchecked += max(len(left), len(right))
            yield left, right, {place: [] for place in left}
            return
        self.budget -= size
        self.cell_budget -= cost
        masks = [(1 << len(right)) - 1] * len(left)  # Возможные пары строки — битами.
        for column, mine, theirs in columns:
            bits = {cell: sum(1 << place for place in places) for cell, places in theirs.items()}
            for (cell, _), places in mine.items():
                allowed = 0
                for (other, _), mask in bits.items():
                    if self.compared.possible(column, cell, other):
                        allowed |= mask
                for place in places:
                    masks[place] &= allowed
        edges = {
            n: [m for place, m in enumerate(right) if mask >> place & 1]
            for n, mask in zip(left, masks, strict=True)
        }
        back: dict[int, list[int]] = {m: [] for m in right}
        for n, found in edges.items():
            for m in found:
                back[m].append(n)
        seen: set[int] = set()
        for start in left:
            if start in seen:
                continue
            own, others, queue = {start}, set(), [start]
            while queue:
                for m in edges[queue.pop()]:
                    if m not in others:
                        others.add(m)
                        fresh = [n for n in back[m] if n not in own]
                        own.update(fresh)
                        queue += fresh
            seen |= own
            yield sorted(own), sorted(others), edges
        alone = [m for m in right if not back[m]]
        if alone:
            yield [], alone, edges

    def conclude(self, sides: tuple[Side, Side], empty_keys: int) -> Comparison:
        reasons = self.result.reasons
        reasons += unproved_reason(self.unproved)
        if self.totals["uncertain"]:
            reasons.append("есть значения под вопросом: см. rows со status=uncertain")
        if self.uncertain:
            reasons.append(
                "строк поровну, но равенство части значений не доказано: см. строки "
                "со status=uncertain"
                if all(self.whole)
                else "какая строка какой соответствует, не доказано: см. строки со status=uncertain"
            )
        if self.unchecked:
            reasons.append(
                f"остаток строк слишком велик, чтобы перебрать пары ({self.unchecked}): "
                "задайте row_key или сузьте отбор"
            )
        if self.foreign:
            reasons.append(
                f"объектов с тем же ключом, но другим UUID: {self.foreign}; правило ищет объект "
                "по UUID — сверьте шапку"
            )
        if empty_keys:
            reasons.append("есть строки с пустым ключом объекта: они не сверялись")
        if self.result.no_rows:
            reasons.append(
                NO_ROWS_ADVICE
                if all(self.whole)
                else NO_ROWS_PART.format("выбраны" if self.live else "переданы")
            )
        return settle(
            self.result,
            sides,
            different=self.different or bool(self.totals["different"]),
            missing=self.missing,
            whole=self.whole,
            live=self.live,
        )


def _matched(rows: list[int], others: list[int], edges: dict[int, list[int]]) -> int:
    """Сколько строк можно развести по разным парам. Без рёбер связка не разбиралась: пары могли
    найтись у всех, кому хватает строк."""
    if not any(edges[n] for n in rows):
        return min(len(rows), len(others))
    taken: dict[int, int] = {}
    pairs: dict[int, int] = {}
    dead: set[int] = set()  # Отсюда свободной строки уже не нашли — и не найдут: путь общий.
    for start in rows:
        # Поиск пути без рекурсии: в связке бывают сотни строк.
        came: dict[int, int] = {}
        queue, free = [start], None
        while queue and free is None:
            own = queue.pop()
            for other in edges[own]:
                if other in came or other in dead:
                    continue
                came[other] = own
                if other not in taken:
                    free = other
                    break
                queue.append(taken[other])
        if free is None:
            dead |= came.keys()
            continue
        while free is not None:
            own = came[free]
            previous = pairs.get(own)
            taken[free], pairs[own] = own, free
            free = previous
    return len(taken)


def proof_counts(links: Links) -> dict[str, int]:
    """Сколько значений доказано равными при разных UUID, по способам."""
    return {f"proved_by_{by}": links.proved_by(by) for by in (MAPPING, PREDEFINED, SEARCH)}
