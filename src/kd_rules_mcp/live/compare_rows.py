"""Сверка строк внутри объекта: группы вместо пар (design Р3, Р4, Р7).

Строки одного объекта сначала вычитаются: неотличимые — одна против одной. Остаток либо доказанно
лишний, либо пара по уникальному `row_key`, либо кандидаты без пары. Сервер пару не угадывает, и
итог от порядка строк не зависит.
"""

from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from typing import Any

from kd_rules_mcp.live.compare import (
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
    compare_linked,
)
from kd_rules_mcp.live.related import MAPPING, PREDEFINED, SEARCH, Links

NO_ROWS_ADVICE = (
    "есть объекты, у которых строки только в одной базе (no_rows): таблица может быть пустой, "
    "а может не быть самого объекта — сверьте шапку"
)
_MAX_COMPARED = 250_000
"""Столько пар строк остатка сверяется за один вызов."""
Row = tuple[Cell, ...]


class _Columns:
    """Сверяемые колонки обеих сторон: имя, место в каждой выборке, правила."""

    def __init__(
        self,
        names: list[str],
        places: tuple[dict[str, int], dict[str, int]],
        enums: Mapping[str, EnumRules],
        links: Links | None,
    ) -> None:
        self.names, self.links = names, links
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
            if outcome is not None:
                found[name] = outcome
        return found

    def possible(self, source: Row, target: Row) -> bool:
        """Нет ни одного доказанного различия: это может быть одна и та же строка."""
        found = self.outcomes(source, target, trial=True)
        return all(item["status"] != "different" for item in found.values())

    def view(self, row: Row, side: int) -> dict[str, Any]:
        places = zip(self.names, self.places[side], strict=True)
        return {name: row[place].view() for name, place in places}


def _proof(
    name: str, cell: Cell, rules: EnumRules | None, links: Links | None, side: int
) -> tuple[str, Any]:
    """Вид ячейки; с `?` — доказать её равенство нельзя ни с чем."""
    if cell.kind == "other":
        return f"?other{side}", cell.value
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
) -> Comparison:
    """Сверить строки объектов. `row_key` пуст — строка сравнивается целиком, пары не назначаются.

    `owner` — колонка с самим объектом, когда ключ — его реквизиты: по ней видно, что под одним
    ключом два объекта. `same_owner` — обмен ведёт объект по UUID, другой UUID — повод для сомнения.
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
        result, _Columns(key, index, enums, links), _Columns(row_key, index, enums, links)
    )
    work.compared = _Columns([*row_key, *chosen], index, enums, links)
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
    work.conclude(source_empty or target_empty)
    return result


class _Objects:
    """Накопитель: объекты сверяются по одному, итог — по всем сразу."""

    compared: _Columns

    def __init__(self, result: Comparison, key: _Columns, row_key: _Columns) -> None:
        self.result, self.key, self.row_key = result, key, row_key
        self.owner: tuple[int, int] | None = None
        self.same_owner = False
        self.objects = self.groups = self.cancelled = self.pairs = self.equal = 0
        self.foreign = self.unchecked = 0
        self.budget = _MAX_COMPARED
        self.different = self.uncertain = False
        self.totals: Counter[str] = Counter()

    def add(self, source: list[Row], target: list[Row]) -> None:
        self.objects += 1
        shown = self.key.view(source[0], 0) if source else self.key.view(target[0], 1)
        if self.owner is not None and not self._one_object(shown, source, target):
            return
        if not source or not target:
            side = "source" if source else "target"
            self.result.no_rows.append(
                {"key": shown, "rows_in": side, "rows": len(source) or len(target)}
            )
            self.different = True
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
            self.uncertain |= not different

    def _one_object(self, shown: dict, source: list[Row], target: list[Row]) -> bool:
        """Под ключом по одному объекту в каждой базе; иначе строки двух объектов смешались бы."""
        assert self.owner is not None
        owners = [
            {row[place].value for row in rows}
            for rows, place in zip((source, target), self.owner, strict=True)
        ]
        if max(map(len, owners)) > 1:
            self.result.duplicates.append(
                {"key": shown, "source": len(owners[0]), "target": len(owners[1])}
            )
            self.different = True
            return False
        self.foreign += self.same_owner and all(owners) and owners[0] != owners[1]
        return True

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
        waiting: dict[tuple, list[Row]] = {}
        for row in target:
            waiting.setdefault(self.compared.proof(row, 1), []).append(row)
        left = []
        for row in source:
            same = waiting.get(self.compared.proof(row, 0))
            if same:
                # Сравнение уже доказано видом строки; оно нужно, чтобы записать способ.
                self.compared.outcomes(row, same.pop(0))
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
        строке, неизвестно. Чужая связка на ответ не влияет.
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
                not proof[n][0].startswith("?") and proof[n][0] != "ref"
                for rows in proofs
                for proof in rows
            )
        ]
        buckets: dict[tuple, tuple[list[int], list[int]]] = {}
        for side, rows in enumerate(proofs):
            for place, proof in enumerate(rows):
                buckets.setdefault(tuple(proof[n] for n in sure), ([], []))[side].append(place)
        lost: tuple[set[int], set[int]] = set(), set()
        for left, right in buckets.values():
            for own, others, edges in self._linked(source, target, left, right):
                if len(own) != len(others) or not _matching(own, edges):
                    lost[0].update(own)
                    lost[1].update(others)
        return lost

    def _linked(
        self, source: list[Row], target: list[Row], left: list[int], right: list[int]
    ) -> Iterator[tuple[list[int], list[int], dict[int, list[int]]]]:
        """Связки строк и возможные пары в них; слишком большой остаток — одной связкой."""
        size = len(left) * len(right)
        if size > self.budget:
            if len(left) == len(right):
                self.unchecked += len(left)
            yield left, right, {place: [] for place in left}
            return
        self.budget -= size
        possible = self.compared.possible
        edges = {n: [m for m in right if possible(source[n], target[m])] for n in left}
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

    def conclude(self, empty_keys: int) -> None:
        reasons = self.result.reasons
        if self.totals["uncertain"]:
            reasons.append("есть значения под вопросом: см. rows со status=uncertain")
        if self.uncertain:
            reasons.append(
                "строк поровну, но равенство части значений не доказано: см. строки "
                "со status=uncertain"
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
            reasons.append(NO_ROWS_ADVICE)
        if self.different or self.totals["different"]:
            self.result.verdict = "differences"
        elif reasons:
            self.result.verdict = "uncertain"


def _matching(rows: list[int], edges: dict[int, list[int]]) -> bool:
    """Есть ли полное паросочетание. Без рёбер связка не разбиралась: потеря не доказана."""
    if not any(edges[n] for n in rows):
        return bool(rows)
    taken: dict[int, int] = {}
    for start in rows:
        # Поиск пути без рекурсии: в связке бывают сотни строк.
        came: dict[int, int] = {}
        queue, free = [start], None
        while queue and free is None:
            own = queue.pop()
            for other in edges[own]:
                if other in came:
                    continue
                came[other] = own
                if other not in taken:
                    free = other
                    break
                queue.append(taken[other])
        if free is None:
            return False
        back = {own: other for other, own in taken.items()}
        while free is not None:
            own = came[free]
            previous = back.get(own)
            taken[free] = own
            free = previous
    return True


def proof_counts(links: Links) -> dict[str, int]:
    """Сколько значений доказано равными при разных UUID, по способам."""
    return {f"proved_by_{by}": links.proved_by(by) for by in (MAPPING, PREDEFINED, SEARCH)}
