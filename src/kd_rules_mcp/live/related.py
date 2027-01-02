"""Связанный объект: та же ли это запись, если UUID ссылок у баз разные (design Р5, Р6).

Порядок доказательства — порядок поиска БСП: соответствие объектов (БСП:8075–8116), имя
предопределённого (БСП:8545–8585, 666–694), UUID (БСП:8587–8664), алгоритм и поля поиска
(БСП:8666–8761). Читать базы модуль не умеет: он называет UUID, о которых надо спросить приёмник
(`Links.wanted`), ответ ему возвращает сервис (`Links.learn`).
"""

from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from itertools import product
from math import prod
from typing import Any

from kd_rules_mcp.live.compare import Cell, EnumRules, Side, compare_cells
from kd_rules_mcp.live.search_key import same_text, unreachable

MAPPING, PREDEFINED, SEARCH = "mapping", "predefined", "search"
EQUAL, UNCERTAIN, DIFFERENT = "equal", "uncertain", "different"
# Различие этих видов — другое значение поля поиска. Остальные (разный тип, перечисление без
# перевода) загрузка могла привести к равенству сама.
_STANDARD = ("код", "наименование", "номер")
"""Строка без предела длины ищется через ПОДОБНО, но у стандартных реквизитов предел есть всегда
(БСП:8118–8141, 8191–8201)."""
_WILDCARDS = frozenset("%_[]^")
_PROVEN_KINDS = ("value", "truncated", "source_empty", "target_empty")
_MAX_PAIRS = 200_000
_MAX_SAME = 20
"""Больше записей приёмника с одними полями поиска не сравнивать: это уже «найдено несколько»."""


@dataclass(frozen=True, slots=True)
class SearchField:
    """Поле поиска связанного правила и чем оно сверяется."""

    name: str
    alias: str
    enums: EnumRules
    link: "ColumnLink"
    cut: bool = False
    """`ПриводитьКДлине`: в приёмник уходит не то значение, которое прочитано."""


@dataclass(frozen=True, slots=True)
class LinkRule:
    """ПКО колонки-ссылки: как обмен ищет объект в приёмнике."""

    source: str
    target: str
    by_uuid: bool
    by_fields: bool
    handler: bool = False
    """`ПередВыгрузкой` или общий `ПередКонвертациейОбъекта` может заменить выгружаемый объект
    (БСП:493–556)."""
    unproved: str = ""
    """Почему поиск по полям не повторить: алгоритм или поле, которое не сверяется."""
    fields: tuple[SearchField, ...] = ()
    predefined: Mapping[str, str] = field(default_factory=dict)
    """ПКЗ: имя предопределённого источника в `casefold()` → имя в приёмнике."""
    predefined_alias: str = ""
    period: bool = False
    """Документ ищется по номеру и дате: дата сравнивается периодом нумерации (БСП:8279–8305)."""
    registered: str = ""
    """Источник самого ПКО, если в колонке объект другого типа: с ним записано соответствие."""


@dataclass(frozen=True, slots=True)
class ColumnLink:
    """Правило колонки: явный код ПКС или неявный выбор по типу значения."""

    explicit: bool
    rule: LinkRule | None
    by_type: Mapping[str, LinkRule]

    def choose(self, cell: Cell) -> LinkRule | None:
        return self.rule if self.explicit else self.by_type.get(cell.type.casefold())


@dataclass(frozen=True, slots=True)
class Outcome:
    """Итог по паре ссылок; `by` — способ, которым доказано равенство."""

    status: str
    reason: str = ""
    by: str = ""
    search: dict[str, Any] | None = None


_Service = dict[str, Cell]
_Index = dict[tuple, dict[tuple[str, ...], list[str]]]
"""Поля поиска без ссылок → UUID ссылок в них → записи приёмника."""


class Links:
    """Ответы о связанных объектах двух прочитанных выборок.

    `columns` — колонка в `casefold()` → правило. Служебные колонки запроса (`hidden`) уходят
    отсюда же: в сверку и ответ они не попадают.
    """

    def __init__(
        self, columns: Mapping[str, ColumnLink], hidden: Iterable[str], source: Side, target: Side
    ) -> None:
        self.columns = columns
        self.problem = ""
        """Почему соответствия приёмника не прочитаны."""
        self.known: dict[str, dict[tuple[str, str, str], set[str]]] = {}
        """Чужой UUID → (узел, тип у источника, тип у приёмника) → свои UUID."""
        self.nodes: tuple[str, ...] = ()
        """Узлы приёмника, под которыми он знает базу-источник; пусто — такой не найден."""
        self.existing: set[tuple[str, str]] = set()
        self.wanted: dict[str, set[str]] = {}
        """Таблица приёмника → UUID источника, о которых приёмник ещё не спрошен."""
        self.proved: Counter[tuple[str, str]] = Counter()
        self._shown: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._cache: dict[tuple[str, str, str, str], Outcome] = {}
        self._indexes: dict[str, _Index] = {}
        self._suitable: dict[tuple[str, str, str], set[str] | None] = {}
        names = {name.casefold() for name in hidden}
        self.source, left = _split(source, names, columns)
        self.target, right = _split(target, names, columns)
        self._service = left, right
        self._tokens: dict[str, tuple[dict[str, str], dict[str, str]]] = {}
        self._common: dict[str, set[str]] = {}
        self._distinct: dict[str, tuple[dict[str, Cell], dict[str, Cell]]] = {}

    # --- Чтение приёмника ------------------------------------------------------------------------

    def learn(
        self,
        asked: Iterable[str],
        pairs: Iterable[tuple[str, str, str, str, str]],
        found: Iterable[tuple[str, str]],
        nodes: Iterable[str] = (),
    ) -> None:
        """Ответ приёмника: соответствия чужих UUID и какие из UUID есть в самой базе."""
        self.nodes = tuple(dict.fromkeys(node.casefold() for node in nodes))
        for uuid in asked:
            self.known.setdefault(uuid, {})
        for foreign, own, node, *types in pairs:
            left, right = (name.replace("Ссылка.", ".", 1).casefold() for name in types)
            records = self.known.setdefault(foreign.casefold(), {})
            records.setdefault((node.casefold(), left, right), set()).add(own.casefold())
        self.existing |= {(table.casefold(), uuid.casefold()) for table, uuid in found}
        self._forget()

    def give_up(self, problem: str) -> None:
        """Соответствия не прочитаны: всё, что от них зависит, остаётся недоказанным."""
        self.problem = problem
        self._forget()

    def _forget(self) -> None:
        self.wanted, self._cache, self._tokens, self._common = {}, {}, {}, {}
        self._suitable = {}

    # --- Ответы ----------------------------------------------------------------------------------

    def outcome(self, name: str, source: Cell, target: Cell) -> Outcome | None:
        """`None` — у пары свой исход: не ссылки, пусто, битая ссылка или колонка без правила."""
        link = self.columns.get(name.casefold())
        if (
            link is None
            or source.kind != "ref"
            or target.kind != "ref"
            or source.empty
            or target.empty
            or source.value == target.value
            or target.name is None
        ):
            return None
        pair = name.casefold(), source.value, source.type, target.value
        found = self._cache.get(pair)
        if found is None:
            services = tuple(
                service.get(name.casefold(), {}).get(cell.value)
                for service, cell in zip(self._service, (source, target), strict=True)
            )
            found = self._steps(link, source, target, services)
            if found.status == EQUAL and found.by != MAPPING:
                found = self._single(name.casefold(), source, target, found)
            self._cache[pair] = found
        return found

    def _single(self, folded: str, source: Cell, target: Cell, found: Outcome) -> Outcome:
        """Поиск берёт первый найденный объект (БСП:8220–8223): второй такой же — уже не ответ."""
        place = folded, source.value, source.type
        if place not in self._suitable:
            self._suitable[place] = self._suiting(folded, source)
        suitable = self._suitable[place]
        if suitable is None or suitable - {target.value}:
            return Outcome(UNCERTAIN, "several_found", search=found.search)
        return found

    def _suiting(self, folded: str, source: Cell) -> set[str] | None:
        """Записи приёмника, которые мог найти обмен; `None` — их слишком много."""
        others, many = self._candidates(folded, source)
        if many:
            return None
        right, link = self._cells(folded)[1], self.columns[folded]
        left, service = (side.get(folded, {}) for side in self._service)
        found = {
            uuid
            for uuid in others
            if self._steps(
                link, source, right[uuid], (left.get(source.value), service.get(uuid))
            ).status
            != DIFFERENT
        }
        # Запись с тем же UUID сверка считает той же самой.
        return found | ({source.value} & right.keys())

    def remember(self, name: str, source: Cell, target: Cell, by: str) -> None:
        """Доказанное равенство разных UUID — в ответ: иначе «RUB» = «руб.» выглядит ошибкой."""
        self.proved[by, name] += 1
        self._shown.setdefault(
            (name.casefold(), source.value, target.value),
            {"column": name, "by": by, "source": source.view(), "target": target.view()},
        )

    # --- Одна ли это запись, если сравнивать всю колонку -----------------------------------------

    def tokens(self, name: str) -> tuple[dict[str, str], dict[str, str]]:
        """Имена объектов колонки: у доказанно одного объекта имя у обеих сторон общее.

        Имя нужно там, где пары ещё нет: в ключе и при вычитании строк. Если объекты сцепились
        не все со всеми (один код у двух записей, одна из них пришла по UUID), общим остаётся
        только UUID: сцепка через третью запись доказательством не является.
        """
        folded = name.casefold()
        if folded not in self._tokens:
            self._tokens[folded] = self._build_tokens(folded)
        return self._tokens[folded]

    def _cells(self, folded: str) -> tuple[dict[str, Cell], dict[str, Cell]]:
        if folded not in self._distinct:
            sides = []
            for side in (self.source, self.target):
                position = [column.casefold() for column in side.columns].index(folded)
                cells = (row[position] for row in side.rows)
                found = {c.value: c for c in cells if c.kind == "ref" and not c.empty}
                # По порядку UUID: первая названная причина не зависит от порядка чтения.
                sides.append(dict(sorted(found.items())))
            self._distinct[folded] = sides[0], sides[1]
        return self._distinct[folded]

    def _build_tokens(self, folded: str) -> tuple[dict[str, str], dict[str, str]]:
        left, right = self._cells(folded)
        edges: dict[str, set[str]] = {}
        back: dict[str, set[str]] = {}
        for uuid, cell in left.items():
            edges[uuid] = {uuid} & right.keys()
            for other in self._candidates(folded, cell)[0]:
                outcome = self.outcome(folded, cell, right[other])
                if outcome is not None and outcome.status == EQUAL:
                    edges[uuid].add(other)
            for other in edges[uuid]:
                back.setdefault(other, set()).add(uuid)
        names = {uuid: uuid for uuid in left}, {uuid: uuid for uuid in right}
        seen: set[str] = set()
        for start in edges:
            if start in seen:
                continue
            own, others, queue = {start}, set(), [start]
            while queue:
                for found in edges[queue.pop()] - others:
                    others.add(found)
                    fresh = back[found] - own
                    own |= fresh
                    queue += fresh
            seen |= own
            if others and all(edges[uuid] == others for uuid in own):
                common = min(own | others)
                names[0].update(dict.fromkeys(own, common))
                names[1].update(dict.fromkeys(others, common))
        return names

    def _index(self, folded: str) -> _Index:
        """Записи приёмника по тому, чем их находит поиск: чтобы не сравнивать каждую с каждой."""
        if folded in self._indexes:
            return self._indexes[folded]
        right = self._cells(folded)[1]
        index: _Index = self._indexes.setdefault(folded, {})
        services = self._service[1].get(folded, {})
        for rule in _rules(self.columns[folded]) if services else ():
            if not _aliases_of(rule):
                continue
            for uuid in right:
                for key, cells in _search_keys(rule, services[uuid], None):
                    refs = tuple(_uuid(cell) for cell in cells)
                    index.setdefault((id(rule), *key), {}).setdefault(refs, []).append(uuid)
        return index

    def _candidates(self, folded: str, cell: Cell) -> tuple[set[str], bool]:
        """Кого из записей приёмника мог найти обмен; `True` — их слишком много, чтобы сверять."""
        rule = self.columns[folded].choose(cell)
        if rule is None:
            return set(), False
        right, index, many = self._cells(folded)[1], self._index(folded), False
        found = self._mapped(rule, cell) & right.keys()
        service = self._service[0].get(folded, {}).get(cell.value)
        if service is not None and _aliases_of(rule):
            for key, cells in _search_keys(rule, service, rule.predefined):
                same = index.get((id(rule), *key), {})
                # Поле поиска — ссылка: равной бывает та же ссылка или та, к которой ведёт
                # соответствие. О нём приёмник спрашивается, только если остальные поля совпали.
                wanted = [
                    {_uuid(item)} | (self._field_mapped(rule, n, item) if same else set())
                    for n, item in enumerate(cells)
                ]
                # Сочетаний ссылок бывает больше, чем записей: перебирается то, чего меньше.
                if prod(map(len, wanted)) <= len(same):
                    fitting = (same.get(refs, ()) for refs in product(*wanted))
                else:
                    fitting = (
                        uuids
                        for refs, uuids in same.items()
                        if all(ref in known for ref, known in zip(refs, wanted, strict=True))
                    )
                for uuids in fitting:
                    many = many or len(uuids) > _MAX_SAME
                    if len(uuids) <= _MAX_SAME:
                        found.update(uuids)
        return found - {cell.value}, many

    def _field_mapped(self, rule: LinkRule, number: int, cell: Cell) -> set[str]:
        """Куда соответствие приёмника ведёт ссылку из поля поиска."""
        chosen = rule.fields[number].link.choose(cell) if _uuid(cell) else None
        return set() if chosen is None or chosen.handler else self._mapped(chosen, cell)

    def doubt(self, name: str, source: Cell) -> str:
        """Почему «пары нет» не доказано: в колонке приёмника есть запись, возможно, та же."""
        folded = name.casefold()
        if folded not in self.columns or source.kind != "ref" or source.empty:
            return ""
        names, right = self.tokens(name), self._cells(folded)[1]
        if names[0][source.value] in self._targets(folded):
            return ""
        for number, target in enumerate(right.values()):
            if number * len(names[0]) > _MAX_PAIRS:
                return "not_checked"
            outcome = self.outcome(name, source, target)
            if outcome is not None and outcome.status != DIFFERENT:
                return outcome.reason or "several_found"
        return ""

    def _targets(self, folded: str) -> set[str]:
        if folded not in self._common:
            self._common[folded] = set(self.tokens(folded)[1].values())
        return self._common[folded]

    def reset_proved(self) -> None:
        self.proved, self._shown = Counter(), {}

    @property
    def proofs(self) -> list[dict[str, Any]]:
        return list(self._shown.values())

    def proved_by(self, by: str) -> int:
        return sum(count for (kind, _), count in self.proved.items() if kind == by)

    def _steps(
        self,
        link: ColumnLink,
        source: Cell,
        target: Cell,
        services: tuple[_Service | None, ...],
        *,
        deep: bool = True,
    ) -> Outcome:
        """Таблица шагов Р5 сверху вниз; `deep=False` — поле поиска само ссылка, глубже не идём."""
        rule = link.choose(source)
        if rule is None:
            return Outcome(UNCERTAIN, "no_rule")
        if rule.handler:
            return Outcome(UNCERTAIN, "rule_handler")
        if target.type.casefold() != rule.target.casefold():
            return Outcome(DIFFERENT, "other_object")
        searched = _without_mapping(
            rule, source, target, services, self._field, self._exists, deep=deep
        )
        if not rule.by_uuid:
            return searched
        contexts = self._mappings(rule, source)
        if contexts is None:
            # Соответствие проверяется раньше остальных шагов и могло решить иначе.
            return (
                searched
                if searched.status == UNCERTAIN
                else Outcome(UNCERTAIN, "mapping_unread", search=searched.search)
            )
        # По ссылке найденное соответствие — уже ответ, до имени и полей поиска дело не доходит
        # (БСП:8513–8541). Чей это обмен, неизвестно — ответ один только при общем исходе.
        found = [_by_mapping(mapped, target) if mapped else searched for mapped in contexts]
        if len({outcome.status for outcome in found}) > 1:
            return Outcome(UNCERTAIN, "mapping_node")
        return found[0]

    def _mappings(self, rule: LinkRule, source: Cell) -> list[set[str]] | None:
        """Соответствия источника по узлам, под которыми мог идти обмен (БСП:8088–8091).

        Узел базы-источника не найден — обмен мог идти и без соответствий, и по любому из тех
        узлов, что об этом объекте знают.
        """
        if source.value not in self.known:
            if not self.problem:
                self.wanted.setdefault(rule.target, set()).add(source.value)
            return None
        types = (rule.registered or rule.source).casefold(), rule.target.casefold()
        records = {
            node: own
            for (node, *named), own in self.known[source.value].items()
            if (*named,) == types
        }
        if self.nodes:
            return [records.get(node, set()) for node in self.nodes]
        return [set(), *(records[node] for node in sorted(records))]

    def _mapped(self, rule: LinkRule, source: Cell) -> set[str]:
        contexts = (self._mappings(rule, source) or []) if rule.by_uuid else []
        return {own for mapped in contexts for own in mapped}

    def _exists(self, rule: LinkRule, source: Cell) -> bool:
        return (rule.target.casefold(), source.value) in self.existing

    def _field(self, item: SearchField, source: Cell, target: Cell) -> str:
        """Исход одного поля поиска: `equal`, `different` или `uncertain`."""
        if item.name.casefold() == "этогруппа":
            # Всё, кроме Истины, загрузка читает как Ложь (БСП:8037–8041).
            left, right = (
                cell.kind == "boolean" and cell.value == "true" for cell in (source, target)
            )
            return EQUAL if left == right else DIFFERENT
        if (
            source.kind == target.kind == "ref"
            and not source.empty
            and not target.empty
            and source.value != target.value
            and target.name is not None
        ):
            return self._steps(item.link, source, target, (None, None), deep=False).status
        if item.cut or (source.kind == "string" and _by_pattern(item, source, target)):
            # В поиск уходит дополненное нулями значение (БСП:3550–3576, 12225–12227) или шаблон.
            return UNCERTAIN
        if unreachable(target.kind):
            return UNCERTAIN
        outcome = compare_cells(source, target, item.enums)
        if outcome is None:
            return EQUAL
        # Запрос поиска строки по регистру не различает.
        if source.kind == target.kind == "string" and same_text(source.value) == same_text(
            target.value
        ):
            return EQUAL
        status, reason = outcome
        if status == "different" and reason in _PROVEN_KINDS:
            return DIFFERENT
        return UNCERTAIN


def _by_mapping(mapped: set[str], target: Cell) -> Outcome:
    if target.value not in mapped:
        return Outcome(DIFFERENT, "other_object")
    return (
        Outcome(EQUAL, by=MAPPING) if len(mapped) == 1 else Outcome(UNCERTAIN, "mapping_conflict")
    )


def _by_pattern(item: SearchField, source: Cell, target: Cell) -> bool:
    """Поиск через ПОДОБНО ответил бы не так, как сравнение: знаки шаблона, пробелы в конце."""
    if item.name.casefold() in _STANDARD:
        return False
    return bool(_WILDCARDS & set(source.value)) or source.padded != target.padded


def _without_mapping(
    rule: LinkRule,
    source: Cell,
    target: Cell,
    services: tuple[_Service | None, ...],
    compare: Callable[[SearchField, Cell, Cell], str],
    exists: Callable[[LinkRule, Cell], bool],
    *,
    deep: bool,
) -> Outcome:
    left, right = services if source.type.casefold() == rule.source.casefold() else (None, None)
    if rule.predefined:
        known = _predefined(rule, left, right)
        if known == "other":
            return _not_predefined(rule, source, left, right, compare, exists)
        if known:
            return Outcome(EQUAL, by=PREDEFINED) if known == "same" else Outcome(UNCERTAIN, known)
    if not rule.by_fields:
        # Имя у двух записей одно: соответствие могло остаться на стороне источника.
        same = source.name is not None and source.name.strip() == str(target.name).strip()
        return Outcome(UNCERTAIN, "same_name") if same else Outcome(DIFFERENT, "other_object")
    if rule.unproved or not deep or left is None or right is None:
        return Outcome(UNCERTAIN, rule.unproved or "search_not_proved")
    if rule.by_uuid and exists(rule, source):
        # До полей поиска обмен не дошёл бы: объект с UUID источника есть (БСП:8617–8662).
        return Outcome(UNCERTAIN, "source_object_in_target")
    return _search(rule, left, right, compare)


def _predefined(rule: LinkRule, left: _Service | None, right: _Service | None) -> str:
    """Предопределённый с ПКЗ ищется по имени (БСП:666–694, 8545–8585).

    `same` — имена сошлись, `other` — у приёмника другое имя, пусто — ПКЗ про этот элемент нет,
    иначе причина, по которой ответа нет.
    """
    if not rule.predefined_alias or left is None or right is None:
        return "search_not_proved"
    own, other = (str(cells[rule.predefined_alias].value or "").strip() for cells in (left, right))
    wanted = rule.predefined.get(own.casefold()) if own else None
    if wanted is None:
        return ""
    if not wanted:
        return "search_not_proved"
    return "same" if wanted.casefold() == other.casefold() else "other"


def _not_predefined(
    rule: LinkRule,
    source: Cell,
    left: _Service | None,
    right: _Service | None,
    compare: Callable[[SearchField, Cell, Cell], str],
    exists: Callable[[LinkRule, Cell], bool],
) -> Outcome:
    """Имя не сошлось: обмен взял элемент с этим именем, а если его нет — искал дальше."""
    if not rule.by_fields:
        return Outcome(DIFFERENT, "other_object")
    blocked = rule.unproved or (rule.by_uuid and exists(rule, source))
    if not blocked and left is not None and right is not None:
        found = _search(rule, left, right, compare)
        if found.status == DIFFERENT:
            return found
    return Outcome(UNCERTAIN, "search_not_proved")


def _blank(cell: Cell) -> bool:
    """Значение, которое ничего не говорит об объекте: пусто, ноль или булево."""
    return cell.empty or cell.kind == "boolean" or (cell.kind == "number" and not cell.value)


def _says_nothing(values: list[Cell]) -> bool:
    """Поля поиска не называют объект: пусты все, кроме, может быть, ссылок (владелец, группа)."""
    own = [cell for cell in values if cell.kind != "ref"]
    return all(_blank(cell) for cell in own or values)


def _uuid(cell: Cell) -> str:
    return str(cell.value) if cell.kind == "ref" and not cell.empty else ""


def _search(
    rule: LinkRule,
    left: _Service,
    right: _Service,
    compare: Callable[[SearchField, Cell, Cell], str],
) -> Outcome:
    results = {
        item.name.casefold(): compare(item, left[item.alias], right[item.alias])
        for item in rule.fields
    }
    shown = {
        side: {item.name: cells[item.alias].view() for item in rule.fields}
        for side, cells in (("source", left), ("target", right))
    }
    if rule.period and results["номер"] == EQUAL and results["дата"] == DIFFERENT:
        return Outcome(UNCERTAIN, "search_not_proved", search=shown)
    if DIFFERENT in results.values():
        return Outcome(DIFFERENT, "other_object", search=shown)
    if UNCERTAIN in results.values():
        return Outcome(UNCERTAIN, "search_not_proved", search=shown)
    if _says_nothing([left[item.alias] for item in rule.fields]):
        return Outcome(UNCERTAIN, "search_empty")
    return Outcome(EQUAL, by=SEARCH, search=shown)


def _split(
    side: Side, hidden: set[str], columns: Mapping[str, ColumnLink]
) -> tuple[Side, dict[str, dict[str, _Service]]]:
    """Выборка без служебных колонок и их значения по колонке-ссылке и UUID."""
    folded = [name.casefold() for name in side.columns]
    kept = [n for n, name in enumerate(folded) if name not in hidden]
    service: dict[str, dict[str, _Service]] = {}
    if len(kept) == len(folded):
        return side, service
    for position in kept:
        link = columns.get(folded[position])
        if link is None:
            continue
        aliases = {alias: folded.index(alias.casefold()) for alias in _aliases(link)}
        values = service.setdefault(folded[position], {})
        for row in side.rows if aliases else ():
            cell = row[position]
            if cell.kind == "ref" and not cell.empty:
                values.setdefault(cell.value, {a: row[place] for a, place in aliases.items()})
    plain = Side(
        tuple(side.columns[n] for n in kept),
        side.count,
        tuple(tuple(row[n] for n in kept) for row in side.rows),
        side.read_at,
    )
    return plain, service


def _rules(link: ColumnLink) -> list[LinkRule]:
    if link.explicit:
        return [link.rule] if link.rule is not None else []
    return list(link.by_type.values())


def _aliases_of(rule: LinkRule) -> list[str]:
    own = [rule.predefined_alias] if rule.predefined_alias else []
    return [item.alias for item in rule.fields] + own


def _aliases(link: ColumnLink) -> list[str]:
    """Служебные псевдонимы правил колонки; у неявного выбора правило с полями одно."""
    return [alias for rule in _rules(link) for alias in _aliases_of(rule)]


def _search_keys(
    rule: LinkRule, service: _Service, translate: Mapping[str, str] | None
) -> Iterator[tuple[tuple, list[Cell]]]:
    """Грубые ключи поиска: совпали — сравнить по-настоящему, разошлись — равенства нет.

    Вторым — ячейки полей поиска: ссылки из них ищутся отдельно.
    `translate` — ПКЗ источника; у приёмника имя предопределённого уже своё.
    """
    if rule.predefined_alias:
        name = str(service[rule.predefined_alias].value or "").strip().casefold()
        if translate is not None:
            name = translate.get(name, "").casefold()
        if name:
            yield (PREDEFINED, name), []
    cells = [service[item.alias] for item in rule.fields]
    if cells and not _says_nothing(cells):
        yield (SEARCH, *(_rough(cell) for cell in cells)), cells


def _rough(cell: Cell) -> Any:
    """Ссылки, перечисления, пустое и Ложь не различаются: равны бывают и при разных значениях."""
    if (
        cell.empty
        or cell.kind in ("ref", "enum")
        or (cell.kind, cell.value) == ("boolean", "false")
    ):
        return ""
    return cell.kind, same_text(cell.value) if cell.kind == "string" else cell.value
