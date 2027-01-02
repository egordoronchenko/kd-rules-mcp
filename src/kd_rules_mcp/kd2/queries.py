"""Запросы обработчика: какой текст исполняется, с какими параметрами и где читают результат.

Запрос и переменная — разное: у одного запроса бывает несколько имён, одно имя на разных путях
занимают разные запросы. Код обходит `bsl_flow.Walker`, состояние пути — «имя → запрос» и
«запрос → текст» (`_State`). Имена, которые в коде не встречаются вместе, обходятся порознь: иначе
ветки независимых запросов перемножались бы.

Обещание: если код до исполнения отработал без исключения, запрос исполняется с показанным
текстом. Не доказано — `complete: false` и причина; прежний текст за новый не выдаётся.
"""

import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from kd_rules_mcp.kd2.bsl_flow import (
    PURE,
    Body,
    Code,
    Execute,
    FlowError,
    If,
    Leave,
    Loop,
    Simple,
    Site,
    Span,
    Try,
    Walker,
    arguments,
    calls,
    equals,
    may_raise,
    parse,
    path_name,
    word,
    wrapped,
)
from kd_rules_mcp.kd2.bsl_lexer import Token as Token
from kd_rules_mcp.kd2.bsl_lexer import tokens as tokens
from kd_rules_mcp.kd2.bsl_text import STATEMENT_KEYWORDS
from kd_rules_mcp.kd2.query_text import batch_queries, expression_text
from kd_rules_mcp.kd2.query_text import split_top as split_top

SHARED = "query_shared"
EXECUTED = "executed_code"
CHANGED = "changed_elsewhere"
BRANCHING = "branching_text"
UNKNOWN_NAMED = "unknown_named_query"
# Чем дальше причина, тем меньше известно: её и называет ответ.
_RANK = ("", BRANCHING, CHANGED, SHARED, EXECUTED)

_STATEMENT_BEFORE = frozenset({";", ":"}) | STATEMENT_KEYWORDS
_EXECUTIONS = {
    "выполнить": "single",
    "execute": "single",
    "выполнитьпакет": "batch",
    "executebatch": "batch",
    "выполнитьпакетспромежуточнымиданными": "batch",
    "executebatchwithintermediatedata": "batch",
}
_PARAMETER = frozenset({"установитьпараметр", "setparameter"})
_TEXT = frozenset({"текст", "text"})
_NEW = frozenset({"новый", "new"})
_QUERY = frozenset({"запрос", "query"})
_NAMED = frozenset({"запросы", "queries"})
_ALGORITHMS = frozenset({"алгоритмы", "algorithms"})
_COMPARE = frozenset({"=", "<>", "<", ">", "<=", ">="})
_EACH = frozenset({"каждого", "each"})
_ROUTINE = frozenset({"процедура", "функция", "procedure", "function"})
_EXPORT = frozenset({"экспорт", "export"})
_EXECUTE = frozenset({"выполнить", "execute"})
_DEEP = 50
# Слова, за которыми стоит условие или выражение, а не оператор.
_CONDITION = frozenset(
    {"если", "if", "иначеесли", "elsif", "elseif", "пока", "while", "для", "for"}
    | {"возврат", "return", "вызватьисключение", "raise", "#"}
)
_LITERAL = frozenset({"неопределено", "undefined", "null", "истина", "true", "ложь", "false"})
_SELECT = re.compile(r"\s*(ВЫБРАТЬ|SELECT)\b", re.IGNORECASE)
_INDEX = re.compile(r"[0-9]{1,9}")


def statement_assignment(
    items: list[Token], position: int, equals_position: int | None = None
) -> bool:
    """Имя слева от `=` начинает оператор, а не сравнение в условии или аргументе."""
    after = position + 1 if equals_position is None else equals_position
    if after >= len(items) or items[after].value != "=":
        return False
    if position == 0 or items[position - 1].value.casefold() in _STATEMENT_BEFORE:
        return True
    # Первый оператор после заголовка процедуры/функции с необязательным «Экспорт».
    before = items[:position]
    start = max((i + 1 for i, t in enumerate(before) if t.value == ";"), default=0)
    prefix = before[start:]
    return bool(
        prefix
        and prefix[0].value.casefold() in ("процедура", "функция", "procedure", "function")
        and prefix[-1].value.casefold() in (")", "экспорт", "export")
    )


def _raw(text: str, items: list[Token] | tuple[Token, ...]) -> str:
    return text[items[0].start : items[-1].end] if items else ""


def assignment_expression(text: str, items: list[Token], equals: int) -> str:
    """Правая часть присваивания до точки с запятой верхнего уровня."""
    end = equals + 1
    depth = 0
    while end < len(items):
        value = items[end].value if not items[end].string else ""
        if value == ";" and depth == 0:
            break
        if value in ("(", "["):
            depth += 1
        elif value in (")", "]"):
            depth -= 1
        end += 1
    return _raw(text, items[equals + 1 : end])


# --- что написано в операторе --------------------------------------------------------------------


def _bare(items: tuple[Token, ...]) -> tuple[Token, ...]:
    """Выражение без внешних скобок: `(З)` — то же, что `З`."""
    while len(items) > 2 and word(items[0]) == "(" and wrapped(items, 0):
        items = items[1:-1]
    return items


def _path_at(items: tuple[Token, ...], start: int) -> tuple[list[str], int] | None:
    """Цепочка имён с `start` и позиция за ней; середина чужой цепочки — `None`."""
    if items[start].string or not re.fullmatch(r"[^\W\d]\w*", items[start].value):
        return None
    if start and items[start - 1].value == "." and not items[start - 1].string:
        return None
    names = [word(items[start])]
    end = start + 1
    while end + 1 < len(items) and word(items[end]) == "." and not items[end + 1].string:
        names.append(word(items[end + 1]))
        end += 2
    return names, end


def _constructed(items: tuple[Token, ...]) -> tuple[Token, ...] | None:
    """Аргумент `Новый Запрос(…)`, без аргумента — пусто; не конструктор — `None`."""
    if len(items) < 2 or word(items[0]) not in _NEW or word(items[1]) not in _QUERY:
        return None
    if len(items) == 2:
        return ()
    if word(items[2]) != "(" or not wrapped(items, 2):
        return None
    return items[3:-1]


def _executed(items: tuple[Token, ...]) -> str:
    """Имя запроса в выражении, которое целиком — исполнение: `З.ВыполнитьПакет()`."""
    found = _path_at(items, 0) if items else None
    if found is None or len(found[0]) < 2 or found[0][-1] not in _EXECUTIONS:
        return ""
    end = found[1]
    if end >= len(items) or word(items[end]) != "(" or not wrapped(items, end):
        return ""
    return ".".join(found[0][:-1])


def _owner(items: tuple[Token, ...]) -> str:
    """Имя запроса в выражении `З.Текст`."""
    owner, _, last = path_name(items).rpartition(".")
    return owner if last in _TEXT else ""


@dataclass(frozen=True, slots=True)
class _Row:
    """Оператор (`simple`) или выражение условия, заголовка, возврата."""

    span: Span
    simple: bool


def _rows(body: Body) -> list[_Row]:
    found: list[_Row] = []
    for statement in body:
        if isinstance(statement, Simple):
            found.append(_Row(statement.span, True))
        elif isinstance(statement, Execute):
            found.append(_Row(statement.code, False))
        elif isinstance(statement, If):
            for condition, inner in statement.branches:
                found.append(_Row(condition, False))
                found.extend(_rows(inner))
            found.extend(_rows(statement.otherwise or ()))
        elif isinstance(statement, Loop):
            found.append(_Row(statement.header, False))
            found.extend(_rows(statement.body))
        elif isinstance(statement, Try):
            found.extend(_rows(statement.body))
            found.extend(_rows(statement.handler))
        elif isinstance(statement, Leave):
            found.append(_Row(statement.span, False))
    return found


def _straight(items: tuple[Token, ...]) -> list[_Row]:
    """Операторы подряд, без ветвей: код не разобран или в нём переход по метке."""
    found: list[_Row] = []
    start = 0
    for position in range(len(items) + 1):
        if position < len(items) and word(items[position]) not in _STATEMENT_BEFORE:
            continue
        span = Span(start, position)
        start = position + 1
        first = word(items[span.start]) if span.start < span.end else ""
        if first in _ROUTINE:
            closed = next((i for i in range(span.start, span.end) if word(items[i]) == ")"), None)
            if closed is None:
                continue
            closed += 1 + (closed + 1 < span.end and word(items[closed + 1]) in _EXPORT)
            span = Span(closed, span.end)
        if span.start < span.end:
            found.append(_Row(span, first not in _CONDITION))
    return found


@dataclass(slots=True)
class _Names:
    """Имена, за которыми в коде следят: запросов и результатов; `groups` — кто с кем связан."""

    queries: set[str] = field(default_factory=set)
    results: set[str] = field(default_factory=set)
    groups: list[frozenset[str]] = field(default_factory=list)


def _names(code: Code, rows: list[_Row]) -> _Names:
    """Имена запросов: созданные, исполняемые, с текстом `ВЫБРАТЬ`, именованные и равные им."""
    found = _Names()
    pairs: list[tuple[str, str]] = []
    for row in rows:
        items = code.words(row.span)
        for position in range(len(items)):
            path = _path_at(items, position)
            if path is None:
                continue
            names, end = path
            called = end < len(items) and word(items[end]) == "("
            if called and len(names) > 1 and names[-1] in _EXECUTIONS:
                found.queries.add(".".join(names[:-1]))
            if len(names) > 1 and names[0] in _NAMED:
                found.queries.add(".".join(names[:2]))
        at = equals(items) if row.simple else None
        if at is None:
            continue
        target, value = path_name(items[:at]), _bare(items[at + 1 :])
        if not target:
            continue
        if _constructed(value) is not None:
            found.queries.add(target)
        elif _executed(value):
            found.results.add(target)
        elif other := path_name(value):
            pairs.append((target, other))
        owner = _owner(items[:at])
        if owner and _SELECT.match(expression_text(_raw(code.text, value))[0]):
            found.queries.add(owner)
    grown = True
    while grown:
        grown = False
        for target, other in pairs:
            if (target in found.queries) != (other in found.queries):
                found.queries |= {target, other}
                grown = True
            if other in found.results and target not in found.results:
                found.results.add(target)
                grown = True
    watched = found.queries | found.results
    leader = {name: name for name in watched}

    def top(name: str) -> str:
        while leader[name] != name:
            name = leader[name]
        return name

    for row in rows:
        items = code.words(row.span)
        met: list[str] = []
        for position in range(len(items)):
            path = _path_at(items, position)
            if path is not None:
                met.extend(_met(path[0], watched))
        for name in met[1:]:
            leader[top(name)] = top(met[0])
    groups: dict[str, set[str]] = {}
    for name in watched:
        groups.setdefault(top(name), set()).add(name)
    found.groups = [frozenset(groups[name]) for name in sorted(groups)]
    return found


def _met(path: list[str], watched: Collection[str]) -> list[str]:
    """Имена, которых касается цепочка: самое длинное начало либо всё, что лежит внутри неё."""
    for size in range(len(path), 0, -1):
        name = ".".join(path[:size])
        if name in watched:
            return [name]
    whole = ".".join(path) + "."
    return sorted(name for name in watched if name.startswith(whole))


# --- состояние пути ------------------------------------------------------------------------------

Key = tuple[str, int, int]
"""Запрос: где создан и который из живых созданных там же; `named` и `outer` — по имени."""

NO_TEXT = ""
UNKNOWN = "?"
TextId = str
"""Текст: `@<позиция>` присваивания, `запросы.имя` из правил, `NO_TEXT` или `UNKNOWN`."""


@dataclass(frozen=True, slots=True)
class _Query:
    """`text_reason` — текст скопирован у запроса, чей текст не доказан; `reason` — у самого
    запроса: до создания нового под этим именем его текст не доказан, что бы в него ни писали."""

    text: TextId = NO_TEXT
    text_reason: str = ""
    reason: str = ""


@dataclass(frozen=True, slots=True)
class _State:
    names: frozenset[tuple[str, Key]] = frozenset()
    queries: frozenset[tuple[Key, _Query]] = frozenset()
    results: frozenset[tuple[str, tuple[TextId, int]]] = frozenset()
    hidden: bool = False


def _worst(*reasons: str) -> str:
    return max(reasons, key=_RANK.index)


class _Path:
    """Изменяемая копия состояния на время одного оператора."""

    def __init__(self, state: _State) -> None:
        self.names = dict(state.names)
        self.queries = dict(state.queries)
        self.results = dict(state.results)
        self.hidden = state.hidden

    def state(self) -> _State:
        alive = set(self.names.values())
        return _State(
            frozenset(self.names.items()),
            frozenset((key, query) for key, query in self.queries.items() if key in alive),
            frozenset(self.results.items()),
            self.hidden,
        )

    def key(self, name: str) -> Key:
        """Запрос под именем; имя, которому код ничего не присваивал, получено снаружи."""
        if name not in self.names:
            first, _, rest = name.partition(".")
            named = first in _NAMED and bool(rest)
            key: Key = (f"named {rest}" if named else f"outer {name}", 0, 0)
            reason = EXECUTED if self.hidden else ""
            text = f"запросы.{rest}" if named else UNKNOWN
            self.queries.setdefault(key, _Query(text, "", reason))
            self.names[name] = key
        return self.names[name]

    def create(self, name: str, position: int, query: _Query) -> Key:
        self.forget(name)
        alive = set(self.names.values())
        turn = 0
        while ("made", position, turn) in alive:
            turn += 1
        key: Key = ("made", position, turn)
        self.queries[key] = query
        self.names[name] = key
        return key

    def forget(self, name: str) -> None:
        """Имя занимают заново: прежнее значение и всё, что лежало внутри, с ним не связано."""
        for table in (self.names, self.results):
            for other in [x for x in table if x == name or x.startswith(f"{name}.")]:
                del table[other]

    def spoil(self, name: str, reason: str) -> None:
        key = self.key(name)
        query = self.queries[key]
        self.queries[key] = _Query(query.text, query.text_reason, _worst(query.reason, reason))


# --- находки -------------------------------------------------------------------------------------


@dataclass(slots=True)
class _Text:
    variable: str
    start: int
    expression: str
    complete: bool
    queries: list[dict[str, Any]]
    reason: str | None = None
    query_name: str | None = None
    names: dict[str, int] = field(default_factory=dict)

    def content(self) -> object:
        """Равные тексты — один вариант, где бы их ни присвоили."""
        return tuple(q["text"] for q in self.queries) if self.queries else self.expression


@dataclass(slots=True)
class _Found:
    """Что увидел обход всех путей; места — позиции в тексте."""

    texts: dict[TextId, _Text] = field(default_factory=dict)
    runs: dict[int, dict[TextId, set[str]]] = field(default_factory=dict)
    methods: dict[int, str] = field(default_factory=dict)
    parameters: dict[int, dict[str, Any]] = field(default_factory=dict)
    given: dict[tuple[Key, TextId], set[int]] = field(default_factory=dict)
    before: dict[tuple[Key, TextId], set[tuple[Key, TextId]]] = field(default_factory=dict)
    reads: dict[int, tuple[str, str]] = field(default_factory=dict)
    origins: dict[int, set[tuple[TextId, int]]] = field(default_factory=dict)
    ends: dict[str, set[TextId]] = field(default_factory=dict)
    changed: set[str] = field(default_factory=set)
    failed: dict[TextId, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _Use:
    """Обращение в операторе; `order` — лексема, на которой оно происходит."""

    order: int
    kind: str
    name: str = ""
    start: int = 0


@dataclass(frozen=True, slots=True)
class _Step:
    """Оператор глазами одной группы имён: обращения по порядку и присваивание имени `target`.

    `action`: `text` — запросу задан текст, `new` — создан запрос, `same` — второе имя запроса,
    `result` и `result_same` — то же для результата, `nothing` — не запрос, `other` — неизвестно
    что.
    """

    uses: tuple[_Use, ...] = ()
    action: str = ""
    target: str = ""
    source: str = ""
    start: int = 0
    value: tuple[Token, ...] = ()
    raises: bool = False


class _Queries:
    """Область `bsl_flow.Domain`: имена запросов одной группы."""

    def __init__(
        self,
        code: Code,
        names: _Names,
        group: frozenset[str],
        definitions: Mapping[str, tuple[str, str]],
        algorithms: Mapping[str, str],
        written: Mapping[str, str],
        found: _Found,
    ) -> None:
        self.code = code
        self.watched = group
        self.queries = group & names.queries
        self.results = group & names.results
        self.definitions = definitions
        self.algorithms = algorithms
        self.written = written
        self.found = found
        self.steps: dict[tuple[Span, bool], _Step] = {}

    # Чтение оператора.

    def step(self, span: Span, simple: bool) -> _Step:
        known = self.steps.get((span, simple))
        if known is None:
            known = self.steps[span, simple] = self._read(self.code.words(span), simple)
        return known

    def _read(self, items: tuple[Token, ...], simple: bool) -> _Step:
        at = equals(items) if simple else None
        start = items[0].start if items else 0
        if at is None:
            raises = may_raise(items, condition=not simple)
            return _Step(tuple(self._uses(items, 0, -1)), start=start, raises=raises)
        action, target, source, value = self._assigned(items[:at], _bare(items[at + 1 :]))
        # Имя, которое целиком справа, получает второе имя, а не уходит в чужой код.
        alias = action in ("same", "result_same")
        skip = items.index(value[0], at) if alias else -1
        uses = tuple(self._uses(items, at, skip))
        raises = at > 1 or may_raise(items[at + 1 :])
        if action in ("text", "new") and value and not source:
            self._write(start, target, value)
        return _Step(uses, action, target, source, start, value, raises)

    def _assigned(
        self, left: tuple[Token, ...], value: tuple[Token, ...]
    ) -> tuple[str, str, str, tuple[Token, ...]]:
        """Действие, имя слева, имя справа и выражение текста."""
        owner, target = _owner(left), path_name(left)
        if owner in self.queries:
            return "text", owner, self._copied(value), value
        argument = _constructed(value)
        if target in self.queries and argument is not None:
            return "new", target, self._copied(_bare(argument)), argument
        if target in self.results and (ran := _executed(value)) in self.queries:
            return "result", target, ran, value
        other = path_name(value)
        if target in self.queries and other in self.queries:
            return "same", target, other, value
        if target in self.results and other in self.results:
            return "result_same", target, other, value
        if target in self.queries and len(value) == 1:
            only = value[0]
            if only.string or word(only) in _LITERAL or only.value[:1].isdigit():
                return "nothing", target, "", value
        if target and any(x == target or x.startswith(f"{target}.") for x in self.watched):
            return "other", target, "", value
        return "", "", "", value

    def _copied(self, value: tuple[Token, ...]) -> str:
        """`З2.Текст = З.Текст`: чей текст берут."""
        owner = _owner(value)
        return owner if owner in self.queries else ""

    def _uses(self, items: tuple[Token, ...], at: int, skip: int) -> list[_Use]:
        """Обращения в порядке исполнения: вызов происходит, когда вычислены его аргументы."""
        found: list[_Use] = []
        around = calls(items)
        for position in range(len(items)):
            path = _path_at(items, position)
            if path is None or position == skip:
                continue
            names, end = path
            start = items[position].start
            follows = word(items[end]) if end < len(items) else ""
            met = _met(names, self.watched)
            if names[0] in _NAMED and (len(names) == 1):
                # `Запросы` целиком или `Запросы[Имя]`: какой запрос тронут, не видно.
                met = [name for name in self.queries if name.partition(".")[0] in _NAMED]
            picked = names[0] in _NAMED and len(names) == 1 and follows == "["
            if picked:
                found.extend(_Use(len(items), "share", name) for name in met)
                continue
            if not met or (position < at and len(names) > met[0].count(".") + 1):
                continue
            rest = names[met[0].count(".") + 1 :] if len(met) == 1 else []
            if len(rest) == 1 and follows == "(" and met[0] in self.queries:
                closed = next((c for _, o, c in around if o == end), len(items))
                if rest[0] in _EXECUTIONS:
                    found.append(_Use(closed, "run", met[0], start))
                    self.found.methods[start] = items[end - 1].value
                elif rest[0] in _PARAMETER:
                    found.append(_Use(closed, "parameter", met[0], start))
                    self._parameter(start, items, end, closed)
                continue
            if follows == "[" and met[0] in self.results and not rest:
                found.append(_Use(position, "read", met[0], start))
                self._index(start, items, position, end)
                continue
            if position < at and follows == "[":
                # `З[Имя] = …`: какое поле записано, не видно.
                found.extend(
                    _Use(len(items), "share", name) for name in met if name in self.queries
                )
                continue
            if position < at or rest or follows == "(":
                continue
            found.extend(
                _Use(order, "share", name)
                for name in met
                if name in self.queries
                and (order := self._shared(items, at, position, end, around)) is not None
            )
        return sorted(found, key=lambda use: use.order)

    def _shared(
        self,
        items: tuple[Token, ...],
        at: int,
        start: int,
        end: int,
        around: list[tuple[int, int, int]],
    ) -> int | None:
        """Когда имя уходит в чужой код: закрылся вызов или кончился оператор; `None` — никогда."""
        if (end < len(items) and items[end].value in _COMPARE) or (
            start - 1 > at and items[start - 1].value in _COMPARE
        ):
            return None
        if start and word(items[start - 1]) in _EACH:
            return None
        inside = [(o, c, name) for name, o, c in around if o < start < c]
        if not inside:
            return len(items)
        _, closed, name = max(inside)
        own = name and items[name - 1].value == "."
        return None if word(items[name]) in PURE and not own else closed

    def _parameter(self, start: int, items: tuple[Token, ...], opened: int, closed: int) -> None:
        given = arguments(items, opened, closed)
        first = given[0]
        self.found.parameters[start] = {
            "name": first[0].value if len(first) == 1 and first[0].string else "undefined",
            "expression": _raw(self.code.text, given[1]) if len(given) > 1 else "",
        }

    def _index(self, start: int, items: tuple[Token, ...], position: int, opened: int) -> None:
        literal = ""
        if opened + 2 < len(items) and items[opened + 2].value == "]":
            literal = "" if items[opened + 1].string else items[opened + 1].value
        name = "".join(item.value for item in items[position:opened])
        self.found.reads[start] = name, literal

    def _write(self, start: int, variable: str, value: tuple[Token, ...]) -> str:
        """Записать текст; имя текста — место присваивания."""
        text_id = f"@{start}"
        if text_id not in self.found.texts:
            expression = _raw(self.code.text, value)
            text, complete, reason = expression_text(expression)
            self.found.texts[text_id] = _Text(
                variable,
                start,
                expression,
                complete,
                batch_queries(text, True) if complete else [],
                reason,
            )
        return text_id

    # Исполнение.

    def _node(self, path: _Path, name: str, start: int) -> tuple[Key, _Query]:
        """Запрос под именем; текст запроса из правил появляется в ответе с первым обращением."""
        key = path.key(name)
        query = path.queries[key]
        if query.text not in self.found.texts and query.text.startswith("запросы."):
            title = query.text.partition(".")[2]
            defined = self.definitions.get(title)
            title = defined[0] if defined else self._title(name, title)
            self.found.texts[query.text] = _Text(
                f"Запросы.{title}",
                start,
                "" if defined else f"Запросы.{title}",
                defined is not None,
                batch_queries(defined[1], True) if defined else [],
                None if defined else UNKNOWN_NAMED,
                title,
                {} if name.partition(".")[0] in _NAMED else {f"Запросы.{title}": -1},
            )
        text = self.found.texts.get(query.text)
        if text is not None:
            if query.text.startswith("запросы."):
                text.start = min(text.start, start)
            text.names[name] = min(start, text.names.get(name, start))
        return key, query

    def _title(self, name: str, title: str) -> str:
        """Имя запроса, которого в правилах нет, — как написано в коде."""
        return self.written.get(name, title).rpartition(".")[2]

    def _perform(self, path: _Path, step: _Step) -> None:
        for use in step.uses:
            if use.kind == "share":
                path.spoil(use.name, SHARED)
                self._changed(path.key(use.name))
            elif use.kind == "run":
                _, query = self._node(path, use.name, use.start)
                reasons = self.found.runs.setdefault(use.start, {}).setdefault(query.text, set())
                reasons.add(_worst(query.reason, query.text_reason))
            elif use.kind == "parameter":
                key, query = self._node(path, use.name, use.start)
                self.found.given.setdefault((key, query.text), set()).add(use.start)
            elif use.name in path.results:
                self.found.origins.setdefault(use.start, set()).add(path.results[use.name])

    def _changed(self, key: Key) -> None:
        if key[0].startswith("named "):
            self.found.changed.add(key[0].partition(" ")[2])

    def _taken(self, path: _Path, step: _Step) -> _Query:
        """Запрос с текстом присваивания: своим или известным текстом другого запроса."""
        if not step.value:
            return _Query()
        if step.source:
            _, other = self._node(path, step.source, step.start)
            known = self.found.texts.get(other.text)
            if known is not None and known.complete:
                return _Query(other.text, _worst(other.reason, other.text_reason))
        return _Query(self._write(step.start, step.target, step.value))

    def _assign(self, path: _Path, step: _Step) -> None:
        name = step.target
        if step.action == "text":
            taken = self._taken(path, step)
            key = path.key(name)
            old = path.queries[key]
            path.queries[key] = _Query(taken.text, taken.text_reason, old.reason)
            self.found.before.setdefault((key, taken.text), set()).add((key, old.text))
            self._changed(key)
            if key[0].startswith("named "):
                title = key[0].partition(" ")[2]
                defined = self.definitions.get(title)
                self.found.texts[taken.text].query_name = (
                    defined[0] if defined else self._title(name, title)
                )
            self._node(path, name, step.start)
        elif step.action == "new":
            path.create(name, step.start, self._taken(path, step))
            self._node(path, name, step.start)
        elif step.action == "same":
            key = path.key(step.source)
            if name != step.source:
                path.forget(name)
                path.names[name] = key
            if "." in name and name.partition(".")[0] not in _NAMED:
                path.spoil(name, SHARED)
                self._changed(key)
        elif step.action == "result":
            query = path.queries[path.key(step.source)]
            path.forget(name)
            run = next(use.start for use in step.uses if use.kind == "run")
            path.results[name] = query.text, run
        elif step.action == "result_same":
            value = path.results.get(step.source)
            path.forget(name)
            if value is not None:
                path.results[name] = value
        elif step.action:
            path.forget(name)
            if name in self.queries:
                text = NO_TEXT if step.action == "nothing" else UNKNOWN
                path.create(name, step.start, _Query(text))

    def simple(self, state: _State, site: Site, span: Span) -> tuple[list[_State], list[_State]]:
        return self._pass(state, self.step(span, True))

    def evaluate(self, state: _State, site: Site, span: Span) -> tuple[list[_State], list[_State]]:
        return self._pass(state, self.step(span, False))

    def _pass(self, state: _State, step: _Step) -> tuple[list[_State], list[_State]]:
        if not step.uses and not step.action:
            return [state], [state] if step.raises else []
        path = _Path(state)
        self._perform(path, step)
        used = path.state()
        self._assign(path, step)
        return [path.state()], [state, used] if step.raises else []

    def truth(self, state: _State, site: Site, span: Span) -> bool | None:
        """Ветку, которую не исполнят никогда, показывать исполненной нельзя: `Пока Истина`."""
        items = _bare(self.code.words(span))
        if len(items) != 1:
            return None
        return {"истина": True, "true": True, "ложь": False, "false": False}.get(word(items[0]))

    def loop_variable(self, state: _State, site: Site, token: int) -> _State:
        name = word(self.code.items[token])
        if name not in self.watched:
            return state
        path = _Path(state)
        step = _Step((), "other", name, "", self.code.items[token].start)
        self._assign(path, step)
        return path.state()

    def unread(self, state: _State, site: Site, span: Span) -> list[_State]:
        """`Выполнить(…)`: в коде литерала или алгоритма важно одно — есть ли там эти имена."""
        touched = self._touched(self.code.words(span)[1:], frozenset())
        path = _Path(state)
        for name in self.watched if touched is None else touched:
            if name in self.queries:
                path.spoil(name, EXECUTED)
            else:
                path.results.pop(name, None)
        if touched is None:
            path.hidden = True
            for key, query in path.queries.items():
                path.queries[key] = _Query(query.text, query.text_reason, EXECUTED)
        return [path.state()]

    def _touched(self, items: tuple[Token, ...], seen: frozenset[str]) -> set[str] | None:
        """Имена группы, которые упоминает исполняемый код; `None` — код не виден."""
        items = _bare(items)
        if len(items) == 1 and items[0].string:
            text = items[0].value
        else:
            names = path_name(items).split(".")
            if len(names) != 2 or names[0] not in _ALGORITHMS or names[1] not in self.algorithms:
                return None
            if names[1] in seen:
                return set()
            seen, text = seen | {names[1]}, self.algorithms[names[1]]
        if len(seen) > _DEEP:
            return None
        inner = parse(text)
        found: set[str] = set()
        for position, item in enumerate(inner.items):
            path = _path_at(inner.items, position)
            if path is None:
                continue
            names, end = path
            met = _met(names, self.watched)
            if names[0] in _NAMED and len(names) == 1:
                met = [name for name in self.queries if name.partition(".")[0] in _NAMED]
            found.update(met)
            if word(item) in _EXECUTE and len(names) == 1:
                last = next(
                    (i for i in range(end, len(inner.items)) if word(inner.items[i]) == ";"),
                    len(inner.items),
                )
                nested = self._touched(inner.items[end:last], seen | {f"+{len(seen)}"})
                if nested is None:
                    return None
                found |= nested
        return found


# --- ответ ---------------------------------------------------------------------------------------


def _analyse(
    code: Code,
    named: Mapping[str, str] | None,
    algorithms: Mapping[str, str] | None,
    written: Mapping[str, str],
) -> _Found:
    """Обойти код по группам имён; где обход невозможен — операторы подряд и причина."""
    found = _Found()
    bodies = (code.body, *code.routines)
    rows = _straight(code.items) if code.error else [r for body in bodies for r in _rows(body)]
    names = _names(code, rows)
    definitions = {name.casefold(): (name, text) for name, text in (named or {}).items()}
    known = {name.casefold(): text for name, text in (algorithms or {}).items()}
    site = Site(code, "")
    for group in names.groups:
        domain = _Queries(code, names, group, definitions, known, written, found)
        for row in rows:
            domain.step(row.span, row.simple)
        try:
            if code.error is not None:
                raise FlowError(*code.error)
            for body in bodies:
                walker = Walker(domain, None)
                for state in walker.run(site, {_State()}, body):
                    _close(found, state)
        except FlowError as error:
            path = _State()
            for row in rows:
                read = domain.simple if row.simple else domain.evaluate
                path = read(path, site, row.span)[0][0]
            for text_id, text in found.texts.items():
                if text.names.keys() & group or text.variable in group:
                    found.failed[text_id] = error.reason
    return found


def _close(found: _Found, state: _State) -> None:
    queries = dict(state.queries)
    for name, key in state.names:
        found.ends.setdefault(name, set()).add(queries[key].text)


def _branching(found: _Found, texts: Iterable[TextId]) -> bool:
    """Разные ли тексты; путь без текста не исполнится, а неизвестный — ещё один вариант."""
    variants: set[object] = set()
    for text_id in texts:
        if text_id == UNKNOWN:
            variants.add(UNKNOWN)
        elif text_id != NO_TEXT:
            variants.add(found.texts[text_id].content())
    return len(variants) > 1


def _reasons(
    found: _Found, changed: Collection[str]
) -> tuple[dict[TextId, set[str]], dict[tuple[TextId, int], str]]:
    """Причины неполноты каждого текста и отдельно — каждого его исполнения."""
    texts: dict[TextId, set[str]] = {text_id: set() for text_id in found.texts}
    runs: dict[tuple[TextId, int], str] = {}
    for start, variants in found.runs.items():
        branching = BRANCHING if _branching(found, variants) else ""
        for text_id, reasons in variants.items():
            if text_id not in found.texts:
                continue
            title = text_id.partition(".")[2] if text_id.startswith("запросы.") else ""
            other = CHANGED if title and title in changed else ""
            runs[text_id, start] = _worst(*reasons, branching, other)
            texts[text_id].add(runs[text_id, start])
    executed = {text_id for text_id, _ in runs}
    for variants in found.ends.values():
        known = {text_id for text_id in variants if text_id != UNKNOWN}
        if _branching(found, known):
            for text_id in known & found.texts.keys() - executed:
                texts[text_id].add(BRANCHING)
    return texts, runs


def _parameters(found: _Found) -> dict[TextId, set[int]]:
    """Параметры принадлежат запросу и переживают смену его текста."""
    result: dict[TextId, set[int]] = {}
    for node in {*found.given, *found.before}:
        seen = {node}
        queue = [node]
        while queue:
            for earlier in found.before.get(queue.pop(), ()):
                if earlier not in seen:
                    seen.add(earlier)
                    queue.append(earlier)
        result.setdefault(node[1], set()).update(*(found.given.get(x, ()) for x in seen))
    return result


def _diagnostics(code: Code, lines: int) -> list[dict[str, Any]]:
    """Незакрытые литералы и вызовы запросов."""
    found: list[dict[str, Any]] = []
    items = code.items
    for position, item in enumerate(items):
        if item.string:
            if not item.closed:
                found.append(
                    {"line": lines + code.line(item.start), "reason": "unterminated_literal"}
                )
            continue
        path = _path_at(items, position)
        if path is None:
            continue
        names, end = path
        method = len(names) > 1 and (names[-1] in _EXECUTIONS or names[-1] in _PARAMETER)
        created = names[0] in _NEW and end < len(items) and word(items[end]) in _QUERY
        opened = end + created
        if (method or created) and opened < len(items) and word(items[opened]) == "(":
            depth = 0
            for other in items[opened:]:
                depth += (word(other) in ("(", "[")) - (word(other) in (")", "]"))
                if depth == 0:
                    break
            if depth:
                found.append({"line": lines + code.line(item.start), "reason": "unclosed_call"})
    return found


def _spelling(code: Code) -> dict[str, str]:
    """Имена, как они написаны в коде впервые."""
    found: dict[str, str] = {}
    for position in range(len(code.items)):
        path = _path_at(code.items, position)
        if path is not None:
            for size in range(1, len(path[0]) + 1):
                written = "".join(i.value for i in code.items[position : position + 2 * size - 1])
                found.setdefault(".".join(path[0][:size]), written)
    return found


def parse_queries(
    text: str,
    line_offset: int = 0,
    named_queries: Mapping[str, str] | None = None,
    algorithms: Mapping[str, str] | None = None,
    changed: Collection[str] = (),
) -> dict[str, Any]:
    """Тексты запросов обработчика, их исполнения, параметры и чтение результатов.

    `named_queries` и `algorithms` — запросы и алгоритмы правил; `changed` — именованные запросы,
    которые меняет код того же файла (`changed_queries`), имена без регистра.
    """
    code = parse(text)
    written = _spelling(code)
    found = _analyse(code, named_queries, algorithms, written)
    reasons, runs = _reasons(found, {*changed, *found.changed})
    parameters = _parameters(found)

    def line(start: int) -> int:
        return line_offset + code.line(start)

    batches: list[dict[str, Any]] = []
    for text_id, item in sorted(found.texts.items(), key=lambda pair: (pair[1].start, pair[0])):
        reason = found.failed.get(text_id) or _worst("", *reasons[text_id])
        complete = item.complete and not reason
        batch: dict[str, Any] = {
            "variable": written.get(item.variable, item.variable),
            "line": line(item.start),
            "expression": item.expression,
            "complete": complete,
            "queries": item.queries,
            "parameters": [
                {**found.parameters[start], "line": line(start)}
                for start in sorted(parameters.get(text_id, ()))
            ],
            "executions": [],
            "results": [],
        }
        names = sorted(item.names, key=lambda name: (item.names[name], name))
        if len(names) > 1:
            batch["names"] = [written.get(name, name) for name in names]
        if reason or item.reason:
            batch["reason"] = reason or item.reason
        if reason and item.reason:
            batch["text_reason"] = item.reason
        if item.query_name:
            batch["query_name"] = item.query_name
        if not complete:
            for query in item.queries:
                query["index"] = "undefined"
                for dependency in query["dependencies"]:
                    dependency["query_index"] = "undefined"
        size = len(item.queries)

        def proven(start: int, text_id: TextId = text_id, item: _Text = item) -> bool:
            return bool(item.complete and item.queries) and not (
                text_id in found.failed or runs[text_id, start]
            )

        for start in sorted(at for known, at in runs if known == text_id):
            single = _EXECUTIONS[found.methods[start].casefold()] == "single"
            execution: dict[str, Any] = {
                "method": found.methods[start],
                "query_indices": ([size - 1] if single else list(range(size)))
                if proven(start)
                else "undefined",
                "line": line(start),
            }
            if text_id not in found.failed and runs[text_id, start]:
                execution["reason"] = runs[text_id, start]
            batch["executions"].append(execution)
        for start in sorted(found.origins):
            own = [run for known, run in found.origins[start] if known == text_id]
            if not own:
                continue
            variable, literal = found.reads[start]
            index: int | str = "undefined"
            whole = all(
                proven(run) and _EXECUTIONS[found.methods[run].casefold()] == "batch" for run in own
            )
            if whole and _INDEX.fullmatch(literal) and int(literal) < size:
                index = int(literal)
            batch["results"].append(
                {"variable": variable, "query_index": index, "line": line(start)}
            )
        batches.append(batch)
    return {"batches": batches, "diagnostics": _diagnostics(code, line_offset)}


def changed_queries(
    text: str, named_queries: Mapping[str, str], algorithms: Mapping[str, str] | None = None
) -> set[str]:
    """Именованные запросы, текст которых код меняет или отдаёт чужому коду; имена без регистра."""
    if not any(name in text.casefold() for name in _NAMED):
        return set()
    return _analyse(parse(text), named_queries, algorithms, {}).changed
