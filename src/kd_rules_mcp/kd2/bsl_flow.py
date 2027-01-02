"""Обход путей исполнения кода обработчика: операторы BSL и состояния, с которыми он кончается.

Код не исполняется и условия по данным не вычисляются: каждая ветка возможна, цикл повторяется
ноль и больше раз, исключение может возникнуть в любом операторе, который что-то вычисляет.
Что считать состоянием, решает `Domain`: итог флагов — `validation/handler_flow.py`, запрос и его
имена — `kd2/queries.py`. Обход держит множество состояний целиком, поэтому связь двух переменных
на одном пути не теряется.

Чего обход не умеет, он не угадывает, а сообщает (`FlowError`): переход по метке, код, который не
разобран, число состояний больше предела.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Protocol

from kd_rules_mcp.kd2.bsl_lexer import Token, tokens

MAX_STATES = 600
MAX_NESTING = 100
_MAX_STEPS = 200_000

GOTO = "goto"
BROKEN = "unparsed_code"
TOO_MANY = "too_many_paths"

_IF = frozenset({"если", "if"})
_ELSIF = frozenset({"иначеесли", "elsif", "elseif"})
_ELSE = frozenset({"иначе", "else"})
_END_IF = frozenset({"конецесли", "endif"})
_THEN = frozenset({"тогда", "then"})
_FOR = frozenset({"для", "for"})
_WHILE = frozenset({"пока", "while"})
_DO = frozenset({"цикл", "do"})
_END_DO = frozenset({"конеццикла", "enddo"})
_TRY = frozenset({"попытка", "try"})
_EXCEPT = frozenset({"исключение", "except"})
_END_TRY = frozenset({"конецпопытки", "endtry"})
_RETURN = frozenset({"возврат", "return"})
_BREAK = frozenset({"прервать", "break"})
_CONTINUE = frozenset({"продолжить", "continue"})
_RAISE = frozenset({"вызватьисключение", "raise"})
_GOTO = frozenset({"перейти", "goto"})
_ROUTINE = frozenset({"процедура", "функция", "procedure", "function"})
_END_ROUTINE = frozenset({"конецпроцедуры", "конецфункции", "endprocedure", "endfunction"})
_EXPORT = frozenset({"экспорт", "export"})
_EACH = frozenset({"каждого", "each"})
_EXECUTE = frozenset({"выполнить", "execute"})
_ALGORITHMS = frozenset({"алгоритмы", "algorithms"})
_STOP = _ELSIF | _ELSE | _END_IF | _END_DO | _EXCEPT | _END_TRY | _END_ROUTINE
_STARTERS = (
    _IF
    | _FOR
    | _WHILE
    | _TRY
    | _RETURN
    | _BREAK
    | _CONTINUE
    | _RAISE
    | _GOTO
    | _ROUTINE
    | _THEN
    | _DO
)
_OPEN = frozenset({"(", "["})
_CLOSE = frozenset({")", "]"})
_LITERAL_WORDS = frozenset(
    {"истина", "true", "ложь", "false", "неопределено", "undefined", "null"}
    | {"не", "not", "и", "and", "или", "or", "(", ")"}
)
_LOGIC = _LITERAL_WORDS - {"неопределено", "undefined", "null"}
# Встроенные функции, которые переданную переменную не меняют.
PURE = frozenset(
    {"значениезаполнено", "типзнч", "строка", "формат", "xmlстрока", "булево", "сообщить"}
    | {"valueisfilled", "typeof", "string", "format", "xmlstring", "boolean", "message"}
)


class FlowError(Exception):
    """Итог кода не установить; `reason` — короткое имя причины, `start` — место в тексте."""

    def __init__(self, reason: str, start: int = 0) -> None:
        super().__init__(reason)
        self.reason = reason
        self.start = start


@dataclass(frozen=True, slots=True)
class Span:
    """Лексемы `[start, end)` кода."""

    start: int
    end: int


@dataclass(frozen=True, slots=True)
class Simple:
    """Присваивание или вызов."""

    span: Span


@dataclass(frozen=True, slots=True)
class Execute:
    """`Выполнить(…)` и `Выполнить "…"`: в `code` — то, что исполняется."""

    span: Span
    code: Span


@dataclass(frozen=True, slots=True)
class If:
    """Ветки «условие, тело»; `otherwise` — None, когда `Иначе` нет."""

    branches: tuple[tuple[Span, "Body"], ...]
    otherwise: "Body | None"
    directive: bool = False


@dataclass(frozen=True, slots=True)
class Loop:
    """`variable` — лексема переменной цикла; у `Пока` её нет."""

    header: Span
    variable: int | None
    body: "Body"


@dataclass(frozen=True, slots=True)
class Try:
    body: "Body"
    handler: "Body"


@dataclass(frozen=True, slots=True)
class Leave:
    """`Возврат`, `Прервать`, `Продолжить`, `ВызватьИсключение`; `kind` — return, break, …"""

    kind: str
    span: Span


Statement = Simple | Execute | If | Loop | Try | Leave
Body = tuple[Statement, ...]


@dataclass(frozen=True, slots=True)
class Code:
    """Разобранный текст. `error` — почему обходить его нельзя.

    `routines` — тела процедур модуля по порядку; у обработчика их нет, весь код в `body`.
    """

    text: str
    items: tuple[Token, ...]
    body: Body
    routines: tuple[Body, ...] = ()
    error: tuple[str, int] | None = None

    def words(self, span: Span) -> tuple[Token, ...]:
        return self.items[span.start : span.end]

    def line(self, start: int) -> int:
        return self.text.count("\n", 0, start) + 1

    def at(self, span: Span) -> int:
        """Позиция начала оператора в тексте."""
        return self.items[span.start].start if span.start < len(self.items) else len(self.text)


def word(token: Token) -> str:
    """Слово кода без регистра; у литерала слова нет."""
    return "" if token.string else token.value.casefold()


class _Parser:
    def __init__(self, items: tuple[Token, ...]) -> None:
        self.items = items
        self.at = 0
        self.nesting = 0
        self.goto: int | None = None

    def fail(self) -> FlowError:
        start = self.items[self.at].start if self.at < len(self.items) else -1
        return FlowError(BROKEN, max(start, 0))

    def peek(self, ahead: int = 0) -> str:
        """Ключевое слово на месте: `#Если` — с решёткой, имя после точки словом не бывает."""
        position = self.at + ahead
        if position >= len(self.items):
            return ""
        found = word(self.items[position])
        if found == "#" and position + 1 < len(self.items):
            return "#" + word(self.items[position + 1])
        if (
            position
            and self.items[position - 1].value == "."
            and not self.items[position - 1].string
        ):
            return "."
        return found

    def until(self, stop: frozenset[str]) -> Span:
        """Лексемы до ключевого слова вне скобок; само слово пропускается."""
        start = self.at
        depth = 0
        while self.at < len(self.items):
            found = self.peek()
            if depth == 0 and found in stop:
                span = Span(start, self.at)
                self.at += 1
                return span
            if found in _OPEN:
                depth += 1
            elif found in _CLOSE:
                depth -= 1
            if depth < 0 or found == ";" or found.startswith("#") or found in _STOP | _STARTERS:
                raise self.fail()
            self.at += 1
        raise self.fail()

    def rest(self) -> Span:
        """Лексемы до конца оператора: `;`, закрывающего слова или директивы."""
        start = self.at
        depth = 0
        while self.at < len(self.items):
            found = self.peek()
            if depth == 0 and (found == ";" or found in _STOP or found.startswith("#")):
                break
            if not self.items[self.at].closed or found in _STARTERS:
                raise self.fail()
            if found in _OPEN:
                depth += 1
            elif found in _CLOSE:
                depth -= 1
                if depth < 0:
                    raise self.fail()
            self.at += 1
        if depth:
            raise self.fail()
        return Span(start, self.at)

    def body(self, stop: frozenset[str]) -> Body:
        """Операторы до слова из `stop`; само слово остаётся."""
        self.nesting += 1
        if self.nesting > MAX_NESTING:
            raise self.fail()
        found: list[Statement] = []
        while self.at < len(self.items):
            at = self.peek()
            if at in stop:
                break
            if at == ";":
                self.at += 1
                continue
            if at in _STOP or at.lstrip("#") in _STOP:
                raise self.fail()
            statement = self.statement(at)
            if statement is not None:
                found.append(statement)
        else:
            if stop:
                raise self.fail()
        self.nesting -= 1
        return tuple(found)

    def statement(self, at: str) -> Statement | None:
        if at in _IF:
            return self.condition("")
        if at.startswith("#"):
            if at[1:] not in _IF:
                raise self.fail()
            return self.condition("#")
        if at in _FOR or at in _WHILE:
            return self.loop(at)
        if at in _TRY:
            self.at += 1
            body = self.body(_EXCEPT)
            self.at += 1
            handler = self.body(_END_TRY)
            self.at += 1
            return Try(body, handler)
        if at == "~":
            # Метка сама ничего не меняет: порядок ломает только переход.
            if self.peek(2) != ":":
                raise self.fail()
            self.at += 3
            return None
        if at in _GOTO:
            if self.goto is None:
                self.goto = self.items[self.at].start
            self.at += 1
            self.rest()
            return None
        for kind, words in (
            ("return", _RETURN),
            ("break", _BREAK),
            ("continue", _CONTINUE),
            ("raise", _RAISE),
        ):
            if at in words:
                self.at += 1
                return Leave(kind, self.rest())
        if at in _ROUTINE or at in _THEN or at in _DO:
            raise self.fail()
        start = self.at
        if at in _EXECUTE and self.peek(1) not in (".", "=", "["):
            self.at += 1
            return Execute(Span(start, (span := self.rest()).end), span)
        span = self.rest()
        if span.start == span.end:
            raise self.fail()
        return Simple(span)

    def condition(self, mark: str) -> If:
        """`Если … КонецЕсли` и `#Если … #КонецЕсли`: директива — такая же развилка."""
        branches: list[tuple[Span, Body]] = []
        otherwise: Body | None = None
        elsif = frozenset(mark + name for name in _ELSIF)
        other = frozenset(mark + name for name in _ELSE)
        end = frozenset(mark + name for name in _END_IF)
        width = 1 + len(mark)
        while True:
            self.at += width
            condition = self.until(_THEN)
            branches.append((condition, self.body(elsif | other | end)))
            if self.peek() not in elsif:
                break
        if self.peek() in other:
            self.at += width
            otherwise = self.body(end)
        self.at += width
        return If(tuple(branches), otherwise, bool(mark))

    def loop(self, at: str) -> Loop:
        self.at += 1
        variable: int | None = None
        if at in _FOR:
            if self.peek() in _EACH:
                self.at += 1
            variable = self.at
        header = self.until(_DO)
        body = self.body(_END_DO)
        self.at += 1
        return Loop(header, variable, body)

    def routine(self) -> Body:
        self.at += 1
        depth = 0
        while self.at < len(self.items):
            found = word(self.items[self.at])
            self.at += 1
            depth += (found in _OPEN) - (found in _CLOSE)
            if depth == 0 and found == ")":
                break
        if self.peek() in _EXPORT:
            self.at += 1
        body = self.body(_END_ROUTINE)
        self.at += 1
        return body


_NAME = re.compile(r"[^\W\d]\w*")
_INDEXED = re.compile(r"\[\s*\"")


def _dotted(items: Sequence[Token]) -> list[Token]:
    """`З["Текст"]` — то же имя, что `З.Текст`: дальше код читает одну форму записи."""
    found: list[Token] = []
    at = 0
    while at < len(items):
        item = items[at]
        named = (
            word(item) == "["
            and found
            and (word(found[-1]) in (")", "]") or _NAME.fullmatch(word(found[-1])))
            and at + 2 < len(items)
            and items[at + 1].string
            and word(items[at + 2]) == "]"
            and _NAME.fullmatch(items[at + 1].value.strip())
        )
        if not named:
            found.append(item)
            at += 1
            continue
        found.append(Token(".", item.start, item.end))
        found.append(Token(items[at + 1].value.strip(), items[at + 1].start, items[at + 2].end))
        at += 3
    return found


def dotted_text(text: str) -> str:
    """Тот же текст той же длины, где `З["Текст"]` записано через точку: для поиска по тексту."""
    if not _INDEXED.search(text):
        return text
    found = text
    for item in _dotted(tokens(text)):
        source = text[item.start : item.end]
        if item.value == "." and source == "[":
            found = found[: item.start] + "." + found[item.end :]
        elif not item.string and source.startswith('"'):
            at = source.index(item.value)
            left, right = source[:at], source[at + len(item.value) :]
            blank = re.compile(r"\S").sub
            plain = blank(" ", left) + item.value + blank(" ", right)
            found = found[: item.start] + plain + found[item.end :]
    return found


@lru_cache(maxsize=4096)
def parse(text: str) -> Code:
    """Операторы текста. Ошибка разбора не бросается: она — часть ответа (`Code.error`)."""
    items = _dotted(tokens(text))
    parser = _Parser(tuple(items))
    routines: list[Body] = []
    try:
        body = parser.body(_ROUTINE if any(word(i) in _ROUTINE for i in items) else frozenset())
        while parser.at < len(parser.items):
            if parser.peek() == ";":
                parser.at += 1
                continue
            if parser.peek() not in _ROUTINE:
                raise parser.fail()
            routines.append(parser.routine())
    except FlowError as error:
        return Code(text, parser.items, (), (), (error.reason, error.start))
    except RecursionError:
        return Code(text, parser.items, (), (), (BROKEN, 0))
    if parser.goto is not None:
        return Code(text, parser.items, (), (), (GOTO, parser.goto))
    return Code(text, parser.items, body, tuple(routines))


@dataclass(frozen=True, slots=True)
class Site:
    """Где лежит исполняемый код: имя события или алгоритма и строка вызова для кода из строки."""

    code: Code
    title: str
    line: int | None = None

    def place(self, span: Span) -> str:
        line = self.line if self.line is not None else self.code.line(self.code.at(span))
        return f"{self.title}, строка {line}"


class Domain[S](Protocol):
    """Что происходит с состоянием. Состояния неизменяемы и сравнимы."""

    def simple(self, state: S, site: Site, span: Span) -> tuple[Iterable[S], Iterable[S]]:
        """Состояния после оператора и состояния, с которыми он мог прерваться исключением."""
        ...

    def evaluate(self, state: S, site: Site, span: Span) -> tuple[Iterable[S], Iterable[S]]:
        """То же для условия, заголовка цикла и выражения `Возврат`."""
        ...

    def truth(self, state: S, site: Site, span: Span) -> bool | None:
        """Известное значение условия; `None` — обе ветки возможны."""
        ...

    def loop_variable(self, state: S, site: Site, token: int) -> S: ...

    def unread(self, state: S, site: Site, span: Span) -> Iterable[S]:
        """Исполнен код, которого не видно."""
        ...


@dataclass(slots=True)
class _Exits[S]:
    """Куда выходят пути тела."""

    normal: set[S] = field(default_factory=set)
    returned: set[S] = field(default_factory=set)
    broke: set[S] = field(default_factory=set)
    continued: set[S] = field(default_factory=set)
    raised: set[S] = field(default_factory=set)


class Walker[S]:
    """Обход одного обработчика вместе с алгоритмами правил и кодом из строк."""

    def __init__(self, domain: Domain[S], algorithms: Mapping[str, str] | None) -> None:
        """`algorithms=None` — в код из `Выполнить` не заходить: его читает сама область."""
        self.domain = domain
        self.algorithms = algorithms
        self.stack: list[str] = []
        self.steps = 0
        self.depth = 0

    def run(self, site: Site, states: Iterable[S], body: Body | None = None) -> set[S]:
        """Состояния на обычном выходе из кода: последний оператор или `Возврат`."""
        if site.code.error is not None:
            raise FlowError(*site.code.error)
        exits = self._body(site, site.code.body if body is None else body, set(states))
        return exits.normal | exits.returned

    def _limit(self, states: set[S], added: int = 1) -> None:
        self.steps += added
        if len(states) > MAX_STATES or self.steps > _MAX_STEPS:
            raise FlowError(TOO_MANY)

    def _body(self, site: Site, body: Body, states: set[S]) -> _Exits[S]:
        exits: _Exits[S] = _Exits()
        self.depth += 1
        for statement in body:
            if not states:
                break
            self._limit(states, len(states))
            states = self._statement(site, statement, states, exits)
        self.depth -= 1
        exits.normal = states
        return exits

    def _statement(
        self, site: Site, statement: Statement, states: set[S], exits: _Exits[S]
    ) -> set[S]:
        if isinstance(statement, Simple):
            after: set[S] = set()
            for state in states:
                normal, raised = self.domain.simple(state, site, statement.span)
                after.update(normal)
                exits.raised.update(raised)
            return after
        if isinstance(statement, Execute):
            return self._execute(site, statement, states, exits)
        if isinstance(statement, If):
            return self._if(site, statement, states, exits)
        if isinstance(statement, Loop):
            return self._loop(site, statement, states, exits)
        if isinstance(statement, Try):
            return self._try(site, statement, states, exits)
        states = self._evaluate(site, statement.span, states, exits)
        target = {
            "return": exits.returned,
            "break": exits.broke,
            "continue": exits.continued,
            "raise": exits.raised,
        }[statement.kind]
        target.update(states)
        return set()

    def _evaluate(self, site: Site, span: Span, states: set[S], exits: _Exits[S]) -> set[S]:
        after: set[S] = set()
        for state in states:
            normal, raised = self.domain.evaluate(state, site, span)
            after.update(normal)
            exits.raised.update(raised)
        return after

    def _join(self, exits: _Exits[S], inner: _Exits[S], *, loop: bool = False) -> None:
        exits.returned |= inner.returned
        exits.raised |= inner.raised
        if not loop:
            exits.broke |= inner.broke
            exits.continued |= inner.continued

    def _if(self, site: Site, statement: If, states: set[S], exits: _Exits[S]) -> set[S]:
        after: set[S] = set()
        for condition, body in statement.branches:
            inside: set[S] = set()
            outside: set[S] = set()
            if statement.directive:
                # Условие препроцессора не исполняется, имён обработчика в нём нет.
                inside, outside = set(states), set(states)
            else:
                for state in self._evaluate(site, condition, states, exits):
                    truth = self.domain.truth(state, site, condition)
                    if truth is not False:
                        inside.add(state)
                    if truth is not True:
                        outside.add(state)
            inner = self._body(site, body, inside)
            self._join(exits, inner)
            after |= inner.normal
            states = outside
        if statement.otherwise is None:
            return after | states
        inner = self._body(site, statement.otherwise, states)
        self._join(exits, inner)
        return after | inner.normal

    def _loop(self, site: Site, statement: Loop, states: set[S], exits: _Exits[S]) -> set[S]:
        after: set[S] = set()
        seen: set[S] = set()
        pending = states
        first = True
        while pending:
            # Заголовок `Для` вычисляется один раз, условие `Пока` — перед каждым повторением.
            if first or statement.variable is None:
                pending = self._evaluate(site, statement.header, pending, exits)
            first = False
            pending -= seen
            seen |= pending
            self._limit(seen, len(pending))
            inside: set[S] = set()
            for state in pending:
                truth = (
                    self.domain.truth(state, site, statement.header)
                    if statement.variable is None
                    else None
                )
                if truth is not True:
                    after.add(state)
                if truth is False:
                    continue
                if statement.variable is not None:
                    state = self.domain.loop_variable(state, site, statement.variable)
                inside.add(state)
            inner = self._body(site, statement.body, inside)
            self._join(exits, inner, loop=True)
            after |= inner.broke
            pending = inner.normal | inner.continued
        return after

    def _try(self, site: Site, statement: Try, states: set[S], exits: _Exits[S]) -> set[S]:
        body = self._body(site, statement.body, states)
        handler = self._body(site, statement.handler, set(body.raised))
        body.raised = set()
        self._join(exits, body)
        self._join(exits, handler)
        return body.normal | handler.normal

    def _execute(self, site: Site, statement: Execute, states: set[S], exits: _Exits[S]) -> set[S]:
        states = self._evaluate(site, statement.code, states, exits)
        # Сама `Выполнить` может не состояться: код не скомпилировался.
        exits.raised |= states
        target = None if self.algorithms is None else self._target(site, statement)
        if target is None:
            after = {
                new for state in states for new in self.domain.unread(state, site, statement.span)
            }
            exits.raised |= after
            return after
        name, inner_site = target
        if inner_site.code.error is not None:
            raise FlowError(inner_site.code.error[0], site.code.at(statement.span))
        self.stack.append(name)
        inner = self._body(inner_site, inner_site.code.body, states)
        self.stack.pop()
        exits.raised |= inner.raised
        # `Возврат` заканчивает вызванный код, а не обработчик.
        return inner.normal | inner.returned

    def _target(self, site: Site, statement: Execute) -> tuple[str, Site] | None:
        """Код, который исполнит `Выполнить`: литерал или алгоритм правил; `None` — не видно.

        Глубже `MAX_NESTING` не читаем: в счёт идут и операторы вокруг, и код, уже прочитанный
        по пути, — вместе это глубина рекурсии обхода.
        """
        if self.depth >= MAX_NESTING:
            return None
        items = list(site.code.words(statement.code))
        while len(items) > 2 and word(items[0]) == "(" and word(items[-1]) == ")":
            items = items[1:-1]
        line = site.line if site.line is not None else site.code.line(site.code.at(statement.span))
        if len(items) == 1 and items[0].string:
            return "", Site(parse(items[0].value), site.title, line)
        if (
            len(items) != 3
            or word(items[0]) not in _ALGORITHMS
            or items[1].value != "."
            or items[2].string
        ):
            return None
        name = word(items[2])
        text = (self.algorithms or {}).get(name)
        if text is None or name in self.stack:
            return None
        return name, Site(parse(text), f"алгоритм «{items[2].value}»")


def may_raise(items: tuple[Token, ...], condition: bool = False) -> bool:
    """Может ли вычисление прерваться; вызовов для этого не нужно: `Не Неопределено`, `1 / 0`.

    Не могут только одно имя или литерал и логика из `Истина` и `Ложь`. В условии (`condition`)
    значение ещё и приводится к булеву, поэтому имени и другого литерала там мало.
    """
    if all(not item.string and word(item) in _LOGIC for item in items):
        return False
    while len(items) > 2 and word(items[0]) == "(" and wrapped(items, 0):
        items = items[1:-1]
    return condition or len(items) != 1


def calls(items: tuple[Token, ...]) -> list[tuple[int, int, int]]:
    """Вызовы в выражении: лексема имени, открывающая и закрывающая скобки."""
    found: list[tuple[int, int, int]] = []
    opened: list[int] = []
    for position, item in enumerate(items):
        at = word(item)
        if at == "(":
            opened.append(position)
        elif at == ")" and opened:
            start = opened.pop()
            if (
                start
                and not items[start - 1].string
                and re.fullmatch(r"\w+|\?", items[start - 1].value)
            ):
                name = word(items[start - 1])
                if name not in _LITERAL_WORDS and name not in ("?", "возврат"):
                    found.append((start - 1, start, position))
    return found


def arguments(items: tuple[Token, ...], start: int, end: int) -> list[tuple[Token, ...]]:
    """Аргументы вызова между скобками `start` и `end`."""
    found: list[tuple[Token, ...]] = []
    depth = 0
    at = start + 1
    for position in range(start + 1, end):
        value = word(items[position])
        if value in _OPEN:
            depth += 1
        elif value in _CLOSE:
            depth -= 1
        elif value == "," and depth == 0:
            found.append(items[at:position])
            at = position + 1
    found.append(items[at:end])
    return found


def wrapped(items: tuple[Token, ...], start: int) -> bool:
    """Скобка в `start` закрывается последней лексемой."""
    depth = 0
    for position in range(start, len(items)):
        at = word(items[position])
        depth += (at == "(") - (at == ")")
        if depth == 0:
            return position == len(items) - 1
    return False


def path_name(items: Sequence[Token]) -> str:
    """`Объект.Проведен` одним именем; не цепочка имён — пустая строка."""
    names = items[::2]
    if len(items) % 2 == 0 or any(item.string for item in items):
        return ""
    if any(item.value != "." for item in items[1::2]):
        return ""
    return ".".join(word(item) for item in names)


def equals(items: tuple[Token, ...]) -> int | None:
    """Где `=` присваивания; `None` — оператор-вызов."""
    depth = 0
    for position, item in enumerate(items):
        at = word(item)
        depth += (at in ("(", "[")) - (at in (")", "]"))
        if at == "=" and depth == 0:
            return position
    return None
