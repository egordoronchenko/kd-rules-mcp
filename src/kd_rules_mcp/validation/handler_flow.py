"""Что увидит исполнитель, когда прочитает переменную после обработчика.

Одна функция на одно решение: режим выгрузки («целиком» или «ссылкой»), отказ, режим записи, имя
предопределённого, ключ выгрузки, строка полей поиска. Трасса и проверки спрашивают о множестве
значений по всем путям и не ищут присваивание в тексте сами.

Ответ относится к тексту из правил, если обработчики отработают без исключения. Выполнится ли
условие ветки, не решается: оба варианта остаются, и ответ — «неизвестно» с местом.
Сокращение `БСП381` — строки модуля `КонвертацияОбъектовИнформационныхБаз` БСП 3.1.12.381.
"""

import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Literal

from kd_rules_mcp.kd2.bsl_flow import (
    BROKEN,
    GOTO,
    PURE,
    TOO_MANY,
    Body,
    Execute,
    FlowError,
    If,
    Leave,
    Loop,
    Simple,
    Site,
    Span,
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
from kd_rules_mcp.kd2.bsl_lexer import Token, tokens
from kd_rules_mcp.kd2.model import Node, rule_code
from kd_rules_mcp.validation.pks_export import export_kind

_TRUE = frozenset({"истина", "true"})
_FALSE = frozenset({"ложь", "false"})
_UNDEFINED = frozenset({"неопределено", "undefined"})
_NOT = frozenset({"не", "not"})
_AND = frozenset({"и", "and"})
_OR = frozenset({"или", "or"})
_NEW = frozenset({"новый", "new"})
# Значение перечисления — не `Неопределено` и не строка.
_SYSTEM = frozenset({"режимзаписидокумента", "documentwritemode"})
_ENUMERATIONS = _SYSTEM | {"перечисления", "enums"}
# Методы объекта, которые его реквизиты `Проведен` и подобные не меняют.
_OBJECT_READS = frozenset(
    {
        "метаданные",
        "metadata",
        "этоновый",
        "isnew",
        "установитьновыйномер",
        "setnewnumber",
        "установитьновыйкод",
        "setnewcode",
        "получитьссылкунового",
        "getnewobjectref",
        "установитьссылкунового",
        "setnewobjectref",
        "проверитьзаполнение",
        "checkfilling",
        "заблокирован",
        "islocked",
        "модифицированность",
        "modified",
    }
)
_COMPARE = frozenset({"=", "<", ">"})
_DEEP = 50
_FLOW_REASONS = {
    GOTO: "переход по метке",
    BROKEN: "код не разобран",
    TOO_MANY: "слишком много ветвей",
}
_UNREAD_CODE = "исполняется код, которого не видно"

Kind = Literal["true", "false", "undefined", "text", "given", "computed", "unread"]


@dataclass(frozen=True, slots=True)
class Value:
    """Значение переменной на одном пути.

    `given` — точно не `Неопределено`, но какое, не важно; `computed` — берётся из данных;
    `unread` — задаёт код, которого не видно, причина в `text`. `place` — где присвоено; у
    начального значения пусто.
    """

    kind: Kind
    text: str = ""
    place: str = ""

    @property
    def truth(self) -> bool | None:
        return {"true": True, "false": False}.get(self.kind)

    @property
    def known(self) -> bool:
        return self.kind not in ("computed", "unread")

    def why(self) -> str:
        """Почему значения не видно."""
        if self.kind == "unread":
            return f"{self.place}: {self.text}" if self.place else self.text
        return f"{self.place}: значение вычисляется"


TRUE = Value("true")
FALSE = Value("false")
UNDEFINED = Value("undefined")
COMPUTED = Value("computed")
_GIVEN = Value("given")
# Значение перечисления конфигурации: в отличие от прочих заданных, это ссылка.
_MEMBER = Value("given", "\0перечисление")
REFUSED = "ПКО не выгружается: "
# Чем выбран ПКО до обработчиков: кодом из правила; тип значения выбирает, когда имени нет.
INITIAL_NAME = Value("text", "\0код")
BY_TYPE = Value("text", "\0тип")
# Тип значения, которое присвоил обработчик: какой он, не видно.
_NEW_TYPE = Value("computed", "\0новый тип")
NO_NAME = Value("text", "")
# Значение, которое исполнитель прочитал сам, и то, что поставил вместо него обработчик.
SOURCE = Value("computed", "\0источник")
_REPLACED = Value("computed", "\0замена")
# `Пусто` перед вторым событием: итог `одПустое(Значение)`; `None` — зависит от данных.
_EMPTINESS = {True: TRUE, False: FALSE, None: Value("computed", "\0пусто")}
CallBy = Literal["rule", "type", "named", "key"]

State = tuple[Value, ...]


def _split(items: tuple[Token, ...], words: frozenset[str]) -> list[tuple[Token, ...]]:
    parts: list[tuple[Token, ...]] = []
    depth = start = 0
    for position, item in enumerate(items):
        at = word(item)
        depth += (at in ("(", "[")) - (at in (")", "]"))
        if depth == 0 and at in words and not (position and items[position - 1].value == "."):
            parts.append(items[start:position])
            start = position + 1
    parts.append(items[start:])
    return parts


def evaluate(
    items: tuple[Token, ...], lookup: Callable[[str], Value | None], deep: int = 0
) -> frozenset[Value]:
    """Возможные значения выражения: литералы, логика, `?(…)` и известные переменные.

    Сравнения и вызовы не вычисляются. Порядок действий платформы: сравнение, `Не`, `И`, `Или`.
    """
    unknown = frozenset({COMPUTED})
    if not items or deep > _DEEP:
        return unknown
    for words, absorbing in ((_OR, True), (_AND, False)):
        parts = _split(items, words)
        if len(parts) > 1:
            decided, neutral = (TRUE, FALSE) if absorbing else (FALSE, TRUE)
            # Исходы начала выражения: их не больше трёх, сколько бы частей ни было.
            found = {neutral}
            for part in parts:
                truths = {value.truth for value in evaluate(part, lookup, deep + 1)}
                after: set[Value] = set()
                for start in found:
                    for truth in truths:
                        if start == decided or truth is absorbing:
                            after.add(decided)
                        else:
                            after.add(COMPUTED if truth is None else start)
                found = after
            return frozenset(found)
    first = word(items[0])
    if first in _NOT:
        if len(items) > 1 and word(items[1]) in _NOT:
            return unknown
        opposite = {True: FALSE, False: TRUE, None: COMPUTED}
        return frozenset(opposite[value.truth] for value in evaluate(items[1:], lookup, deep + 1))
    if len(_split(items, _COMPARE)) > 1:
        return unknown
    if first == "(" and wrapped(items, 0):
        return evaluate(items[1:-1], lookup, deep + 1)
    if first == "?" and len(items) > 2 and word(items[1]) == "(" and wrapped(items, 1):
        branches = arguments(items, 1, len(items) - 1)
        if len(branches) != 3:
            return unknown
        truths = {value.truth for value in evaluate(branches[0], lookup, deep + 1)}
        chosen: frozenset[Value] = frozenset()
        if truths != {False}:
            chosen |= evaluate(branches[1], lookup, deep + 1)
        if truths != {True}:
            chosen |= evaluate(branches[2], lookup, deep + 1)
        return chosen
    if first in _NEW and len(items) > 1:
        return frozenset({_GIVEN})
    if len(items) > 1 and items[0].value == items[-1].value == "'":
        return frozenset({_GIVEN})
    if len(items) == 1:
        item = items[0]
        if item.string:
            return frozenset({Value("text", item.value)}) if item.closed else unknown
        if first in _TRUE:
            return frozenset({TRUE})
        if first in _FALSE:
            return frozenset({FALSE})
        if first in _UNDEFINED:
            return frozenset({UNDEFINED})
        if first.isdecimal():
            return frozenset({Value("true" if int(first) else "false", first)})
        return frozenset({lookup(first) or COMPUTED})
    dotted = path_name(items)
    if dotted and first in _ENUMERATIONS:
        return frozenset({_GIVEN if first in _SYSTEM else _MEMBER})
    return frozenset({(lookup(dotted) if dotted else None) or COMPUTED})


class Variables:
    """Область `bsl_flow.Domain`: состояние — значения наблюдаемых переменных по порядку."""

    def __init__(self, names: Sequence[str]) -> None:
        self.names = tuple(names)
        self.at = {name: position for position, name in enumerate(self.names)}
        # Объекты, у которых наблюдается поле: «объект» для `Объект.Проведен`.
        self.fields = {
            name.rpartition(".")[0]: position for name, position in self.at.items() if "." in name
        }

    def _lookup(self, state: State) -> Callable[[str], Value | None]:
        def found(name: str) -> Value | None:
            position = self.at.get(name)
            return None if position is None else state[position]

        return found

    def _set(self, state: State, position: int, value: Value) -> State:
        return (*state[:position], value, *state[position + 1 :])

    def _assigned(self, name: str, items: tuple[Token, ...], value: Value) -> Value:
        """Что увидит в переменной исполнитель, когда ей присвоено `value` выражением `items`."""
        return value

    def _called(self, state: State, site: Site, span: Span) -> State:
        """Состояние после вызовов: переданная переменная могла измениться."""
        items = site.code.words(span)
        for name, start, end in calls(items):
            constructor = bool(name) and word(items[name - 1]) in _NEW
            if word(items[name]) in PURE and not (name and items[name - 1].value == "."):
                continue
            for argument in arguments(items, start, end):
                while len(argument) > 2 and word(argument[0]) == "(" and wrapped(argument, 0):
                    argument = argument[1:-1]
                passed = path_name(argument)
                for variable, position in self.at.items():
                    # Конструктор получает значение: флаг он не изменит, а объект станет общим.
                    if passed and (
                        (variable == passed and not constructor)
                        or variable.startswith(f"{passed}.")
                    ):
                        changed = Value(
                            "unread", "переменная передана в процедуру", site.place(span)
                        )
                        state = self._set(state, position, changed)
        for position, item in enumerate(items[:-3]):
            # Метод объекта меняет и его поля: `Объект.Записать(РежимЗаписиДокумента.Проведение)`.
            field_at = self.fields.get(word(item))
            if (
                field_at is not None
                and not item.string
                and not (position and items[position - 1].value == ".")
                and items[position + 1].value == "."
                and items[position + 3].value == "("
                and word(items[position + 2]) not in _OBJECT_READS
            ):
                changed = Value("unread", "вызван метод объекта", site.place(span))
                state = self._set(state, field_at, changed)
        return state

    def _indexed(self, target: tuple[Token, ...]) -> int | None:
        """`Объект[Имя] = …`: наблюдаемое поле объекта, у которого имя поля вычисляется."""
        if len(target) < 3 or target[1].value != "[" or target[-1].value != "]":
            return None
        return self.fields.get(word(target[0]))

    def simple(self, state: State, site: Site, span: Span) -> tuple[set[State], set[State]]:
        items = site.code.words(span)
        sign = equals(items)
        current = self._called(state, site, span)
        # Вычисление прерывается и до, и после изменений, которые внёс вызов.
        interrupted = {state, current}
        if sign is None:
            return {current}, interrupted
        raised = interrupted if sign > 1 or may_raise(items[sign + 1 :]) else set()
        target = path_name(items[:sign])
        written = [
            position
            for variable, position in self.at.items()
            if target and (variable == target or variable.startswith(f"{target}."))
        ]
        indexed = self._indexed(items[:sign])
        if indexed is not None:
            hidden = Value("unread", "имя поля вычисляется", site.place(span))
            return {self._set(current, indexed, hidden)}, raised
        shared = self.fields.get(path_name(items[sign + 1 :]))
        if shared is not None:
            # `Док = Объект;` — дальше поле меняют и под другим именем.
            hidden = Value("unread", "объект доступен под другим именем", site.place(span))
            return {self._set(current, shared, hidden)}, raised
        if not written:
            return {current}, raised
        after: set[State] = set()
        for value in evaluate(items[sign + 1 :], self._lookup(current)):
            row = current
            for position in written:
                found = self._assigned(self.names[position], items[sign + 1 :], value)
                if self.names[position] != target:
                    found = Value("unread", "объект заменён другим")
                if not found.place:
                    found = replace(found, place=site.place(span))
                row = self._set(row, position, found)
            after.add(row)
        return after, raised

    def evaluate(self, state: State, site: Site, span: Span) -> tuple[set[State], set[State]]:
        current = self._called(state, site, span)
        return {current}, {state, current} if may_raise(
            site.code.words(span), condition=True
        ) else set()

    def truth(self, state: State, site: Site, span: Span) -> bool | None:
        values = {value.truth for value in evaluate(site.code.words(span), self._lookup(state))}
        return values.pop() if len(values) == 1 else None

    def loop_variable(self, state: State, site: Site, token: int) -> State:
        position = self.at.get(word(site.code.items[token]))
        if position is None:
            return state
        place = site.place(Span(token, token + 1))
        return self._set(state, position, Value("computed", "", place))

    def unread(self, state: State, site: Site, span: Span) -> set[State]:
        unknown = Value("unread", _UNREAD_CODE, site.place(span))
        return {tuple(unknown for _ in state)}


@dataclass(frozen=True, slots=True)
class Mode:
    """Варианты режима одного вызова: `whole`, `reference`, `unread` («не видно»).

    Пусто — вызова нет: до него код не доходит. `reason` — место, где пути расходятся, значение не
    видно или вызов отменён. `possible` — вызовы, которые могут достаться и другому ПКО: их флаги
    как есть и место, где выбран адресат. Обработчики ПКО меняют флаг, а адресата не доказывают,
    поэтому `possible` живёт до `through` или `settled`.
    """

    variants: frozenset[str] = frozenset()
    reason: str = ""
    possible: "Mode | None" = None

    @property
    def whole(self) -> bool | None:
        """Запрошен ли весь объект; `None` — зависит от ветки или не видно."""
        variants = self.settled().variants
        if variants <= {"reference"}:
            return False
        return True if variants == {"whole"} else None

    @property
    def label(self) -> str:
        if not self.settled().variants:
            return "not_called"
        return {True: "whole", False: "reference", None: "unknown"}[self.whole]

    def doubted(self, reason: str) -> "Mode":
        """Этот же вызов, когда он может достаться другому ПКО: «целиком» становится «не видно»."""
        variants = frozenset({"unread" if name == "whole" else name for name in self.variants})
        if "unread" not in variants:
            return Mode(variants, self.reason)
        return Mode(variants, "; ".join(dict.fromkeys(filter(None, (reason, self.reason)))))

    def settled(self) -> "Mode":
        """Ответ о вызове, если обработчики ПКО его не меняют."""
        if self.possible is None:
            return self
        doubted = Mode(self.possible.variants).doubted(self.possible.reason)
        return merge_modes([Mode(self.variants, self.reason), doubted])


WHOLE = Mode(frozenset({"whole"}))
REFERENCE = Mode(frozenset({"reference"}))


def merge_modes(modes: Iterable[Mode]) -> Mode:
    """Все варианты вместе; причины — только у тех, что остались неизвестными."""
    rows = list(modes)
    variants = frozenset().union(*(row.variants for row in rows)) if rows else frozenset()
    reasons = dict.fromkeys(
        row.reason for row in rows if row.reason and (row.variants or not variants)
    )
    possible = (
        merge_modes(found) if (found := [row.possible for row in rows if row.possible]) else None
    )
    return Mode(variants, "; ".join(list(reasons)[:3]), possible)


def _places(places: Iterable[str]) -> list[str]:
    """Места по порядку строк: «строка 9» раньше «строка 10»."""
    return sorted(
        {place for place in places if place},
        key=lambda place: re.sub(r"\d+", lambda number: number.group().zfill(7), place),
    )


def by_place(states: Iterable[State]) -> list[State]:
    """Состояния в порядке строк, где присвоено первое значение: порядок сообщений постоянный."""
    rows = {state: state[0].place for state in states}
    order = {place: position for position, place in enumerate(_places(rows.values()), 1)}
    return sorted(rows, key=lambda state: (order.get(rows[state], 0), repr(state)))


def _reason(values: Iterable[Value]) -> str:
    """Почему итог неизвестен: чего не видно, иначе — где ветки задают разное."""
    rows = list(values)
    hidden = dict.fromkeys(value.why() for value in rows if not value.known)
    if hidden:
        return "; ".join(_places(hidden)[:2])
    if len({value.truth for value in rows}) < 2:
        return ""
    places = _places(value.place for value in rows)
    return f"зависит от ветки: {'; '.join(places[:3])}" if places else ""


def literal_mode(expression: str) -> Mode:
    """Режим явного `ВыгрузитьПоПравилу` по седьмому аргументу (БСП381:315–330)."""
    items = tuple(tokens(expression))
    if not items:
        return WHOLE
    found = evaluate(items, lambda _name: None)
    names = {True: "reference", False: "whole", None: "unread"}
    reason = ""
    if len({value.truth for value in found}) > 1 or COMPUTED in found:
        reason = "ТолькоПолучитьУзелСсылки в вызове вычисляется"
    return Mode(frozenset(names[value.truth] for value in found), reason)


@dataclass(frozen=True, slots=True)
class Arrival:
    """С чем исполнитель подходит к вызову ПКО: правило значения, имя правила вида субконто, флаг.

    `target` — имя, `INITIAL_NAME`, `BY_TYPE`; при вычисленном имени и `_NEW_TYPE` вызван может быть
    любой ПКО. `None` — ПКО значения не вызывается, `value` — почему.
    """

    target: Value | None
    key: Value
    flag: Value
    value: Value = UNDEFINED


# Переменные обработчиков свойства, от которых зависит вызов ПКО: остальные параметры
# процедур-обработчиков (БСП381:12299–12302, 12408–12411) исполнитель до вызова не читает.
# Последнее имя — не переменная кода: с ним исполнитель сравнит `Значение` (БСП381:12396, 12430).
_PROPERTY: tuple[str, ...] = (
    "выгрузитьобъект",
    "отказ",
    "пусто",
    "выражение",
    "значение",
    "субконто",
    "имяпко",
    "имяпковидсубконто",
    "пкосвойств",
    "значение до события",
)


_VALUES = ("значение", "субконто")


class _Property(Variables):
    """Обработчики свойства: о значении важно, заменено ли оно, пусто ли и ссылка ли это."""

    def _set(self, state: State, position: int, value: Value) -> State:
        hidden = value.kind in ("computed", "unread") or value.text == _MEMBER.text
        if self.names[position] in _VALUES and hidden:
            own = value.text == SOURCE.text
            value = SOURCE if own else replace(_REPLACED, place=value.place)
        return super()._set(state, position, value)

    def _assigned(self, name: str, items: tuple[Token, ...], value: Value) -> Value:
        """`ПКОСвойств = Правила.Имя` и `Правила["Имя"]` — правило, известное по имени."""
        rule = rule_name(items) if name == "пкосвойств" else ""
        if name in _VALUES and value.text == SOURCE.text and word(items[0]) != name:
            return _REPLACED  # `Субконто = Значение`: значение то же, место другое
        return Value("text", rule) if rule else value


def rule_name(items: tuple[Token, ...]) -> str:
    """Имя ПКО в `Правила.Имя` и `Правила["Имя"]`; другое выражение — пустая строка."""
    if len(items) < 3 or word(items[0]) != "правила":
        return ""
    if len(items) == 3 and items[1].value == "." and not items[2].string:
        return items[2].value
    return items[2].value if len(items) == 4 and items[1].value == "[" and items[2].string else ""


def _own_code(node: Node) -> str:
    return rule_code(node.get("КодПравилаКонвертации")).strip()


def _blank(value: Value) -> bool:
    """`ПустаяСтрока(Значение)`; `Неопределено` она тоже считает пустой."""
    return value.kind == "undefined" or (value.kind == "text" and not value.text.strip())


def _empty(value: Value) -> bool | None:
    """`одПустое(Значение)` (БСП381:3613–3647): `Ложь` не пуста, ноль и пробелы пусты."""
    if value.kind in ("true", "false"):
        return bool(value.text) and not int(value.text)
    return None if value.kind in ("given", "computed", "unread") else _blank(value)


def _rule_object(name: Value) -> Value:
    """`ПКОСвойств` после первого события: правило по имени или `Неопределено`."""
    return UNDEFINED if _blank(name) else name


def _without_rule(value: Value) -> bool:
    """Значение, для типа которого ПКО не бывает: литерал, дата, `Новый …` (БСП381:13641–13761)."""
    return value.known


def _chosen(name: Value, rule: Value, value: Value) -> Value | None:
    """Чей это вызов: непустое имя главнее `ПКОСвойств`, без обоих выбирает тип значения.

    БСП381:12464–12503, 12626–12638. Вычисленное имя может оказаться любым, в том числе пустым.
    Примитив без правила пишется напрямую или пропускается, ПКО не вызывается.
    """
    for choice in (name, rule):
        if not _blank(choice):
            return choice
    if _without_rule(value):
        return None
    return BY_TYPE if value.text == SOURCE.text else replace(_NEW_TYPE, place=value.place)


def _stopped_before(row: Mapping[str, Value], subconto: bool) -> Value | None:
    """Чем первое событие прекратило выгрузку свойства."""
    if row["отказ"].truth is True:
        return row["отказ"]
    if subconto:
        return None
    if row["выражение"].known and row["выражение"].kind != "undefined":
        return row["выражение"]
    return row["пусто"] if row["пусто"].truth is True else None


def _stopped_after(row: Mapping[str, Value], subconto: bool) -> Value | None:
    """Чем второе событие прекратило выгрузку: отказом или пустым значением."""
    if row["отказ"].truth is True:
        return row["отказ"]
    if subconto:
        value = row["субконто"]
        # Правила нет ни по имени, ни по типу — не вызывается и ПКО вида (БСП381:11672–11680).
        absent = _blank(row["имяпко"]) and _without_rule(value)
        return value if value.kind == "undefined" or absent else None
    value, flag, old = row["значение"], row["пусто"], row["значение до события"]
    now = _empty(value)
    untouched = flag.text == _EMPTINESS[None].text
    # Значение прежнее — действует `Пусто` обработчика, другое — пустота нового значения.
    kept = now if untouched else flag.truth
    if value == old or (value.known and (value.kind, value.text) == (old.kind, old.text)):
        outcomes = {kept}
    else:
        outcomes = {now} if value.known and old.known else {kept, now}
    if outcomes != {True}:
        return None
    return value if untouched and value.place else flag


def _not_reached(causes: Iterable[Value]) -> str:
    return "свойство не доходит до ПКО: " + _stopped(causes)


def _typed(arrival: Arrival) -> bool:
    """ПКО выбирает тип значения."""
    target = arrival.target
    return target is not None and target.text in (BY_TYPE.text, _NEW_TYPE.text)


def _choice_text(target: Value | None) -> str:
    if target is None:
        return "значение без ПКО"
    if target.text == BY_TYPE.text:
        return "ПКО по типу значения"
    if target.text == _NEW_TYPE.text:
        return "ПКО по типу нового значения"
    return f"ПКО «{target.text}»" if target.kind == "text" else "ПКО, имя которого вычисляется"


def _addressee(target: Value) -> str:
    """Почему не видно, чей это вызов."""
    if target.kind == "unread":
        return target.why()
    typed = target.text in (BY_TYPE.text, _NEW_TYPE.text)
    text = "ПКО выберет тип значения" if typed else "имя ПКО вычисляется"
    return Value("unread", text, target.place).why()


def _possible(open_: Sequence[tuple[Value, Value]]) -> Mode:
    """Вызовы с недоказанным адресатом: флаги как есть, причина — где выбран адресат."""
    flags = _mode([flag for _target, flag in open_]).variants
    return Mode(flags, "; ".join(_places(_addressee(target) for target, _flag in open_)[:3]))


def _mode(flags: Sequence[Value]) -> Mode:
    names = {True: "whole", False: "reference", None: "unread"}
    return Mode(frozenset(names[flag.truth] for flag in flags), _reason(flags))


@lru_cache(maxsize=8192)
def live_code(text: str) -> str:
    """Текст, где операторы, до которых выполнение заведомо не доходит, заменены пробелами.

    Длина и строки прежние: место в таком тексте — место в исходном. Поиск по тексту отвечает «код
    это упоминает», а упоминание после `Возврат` или в `Если Ложь` ничего не исполняет. Код не
    разобран — текст возвращается целиком.
    """
    code = parse(text)
    if code.error is not None or not code.body:
        return text
    domain = _Visited()
    try:
        Walker(domain, None).run(Site(code, ""), [()])
    except FlowError:
        return text
    parts: list[str] = []
    at = 0
    for span in sorted(_spans(code.body), key=lambda item: item.start):
        if span.start == span.end or span in domain.spans:
            continue
        start, end = code.items[span.start].start, code.items[span.end - 1].end
        if start < at:
            continue
        parts += text[at:start], re.sub(r"[^\r\n]", " ", text[start:end])
        at = end
    return "".join(parts) + text[at:]


class _Visited(Variables):
    """Какие операторы обход исполнил хотя бы раз; значения переменных не нужны."""

    def __init__(self) -> None:
        super().__init__(())
        self.spans: set[Span] = set()

    def simple(self, state: State, site: Site, span: Span) -> tuple[set[State], set[State]]:
        self.spans.add(span)
        return super().simple(state, site, span)

    def evaluate(self, state: State, site: Site, span: Span) -> tuple[set[State], set[State]]:
        self.spans.add(span)
        return super().evaluate(state, site, span)

    def unread(self, state: State, site: Site, span: Span) -> set[State]:
        self.spans.add(span)
        return super().unread(state, site, span)


def _spans(body: Body) -> Iterator[Span]:
    """Места операторов и выражений, которые обход показывает области."""
    for statement in body:
        if isinstance(statement, (Simple, Execute, Leave)):
            yield statement.span
        elif isinstance(statement, If):
            for condition, inner in statement.branches:
                if not statement.directive:
                    yield condition
                yield from _spans(inner)
            yield from _spans(statement.otherwise or ())
        elif isinstance(statement, Loop):
            yield statement.header
            yield from _spans(statement.body)
        else:
            yield from _spans(statement.body)
            yield from _spans(statement.handler)


@dataclass(frozen=True, slots=True)
class Verdict:
    """Ответ на «всегда ли обработчик это сделал»: `always`, `never`, `unknown` с местом."""

    answer: Literal["always", "never", "unknown"]
    reason: str = ""


_EXPORT_EVENTS = ("ПередВыгрузкой", "ПриВыгрузке", "ПослеВыгрузки")


@dataclass(slots=True)
class HandlerFlow:
    """Обработчики одних правил: тексты алгоритмов и память уже пройденных ПКО."""

    algorithms: Mapping[str, str]
    global_event: str = ""
    # Адреса ПКС по `id` узла: причина режима показывается и у ПКО, где о каком свойстве речь
    # иначе не видно.
    addresses: Mapping[int, str] = field(default_factory=dict, repr=False)
    _pko: dict[int, dict[str, Mode]] = field(default_factory=dict, repr=False)
    _property: dict[int, tuple[Arrival, ...] | str] = field(default_factory=dict, repr=False)
    # События свойства, которых не будет: выгрузку прекратило предыдущее.
    _silent: dict[int, frozenset[str]] = field(default_factory=dict, repr=False)
    # Свойства, у которых на каждом пути до записи доходит значение источника.
    _untouched: set[int] = field(default_factory=set, repr=False)

    def event(
        self,
        text: str,
        title: str,
        names: Sequence[str],
        states: Iterable[State],
        domain: Variables | None = None,
    ) -> frozenset[State]:
        """Состояния после события. Итог не установить — все переменные «не видно» с причиной."""
        start = set(states)
        if not start or not text.strip():
            return frozenset(start)
        reason = "обработчик не доходит до конца"
        try:
            found = Walker(domain or Variables(names), self.algorithms).run(
                Site(parse(text), title), start
            )
            if found:
                return frozenset(found)
        except FlowError as error:
            line = text.count("\n", 0, error.start) + 1
            reason = _FLOW_REASONS[error.reason]
            if error.reason != TOO_MANY:
                title = f"{title}, строка {line}"
        unknown = Value("unread", reason, title)
        return frozenset({tuple(unknown for _ in names)})

    def _arrivals(self, node: Node) -> tuple[Arrival, ...] | str:
        """Пути обработчиков ПКС, которые доходят до вызова ПКО, или почему не доходит ни один.

        `Отказ` прекращает выгрузку свойства после любого события, `Выражение` — после первого: во
        второе оно не передаётся (БСП381:12311–12315, 12372–12385). `Пусто` прекращает её после
        обоих, но перед `ПриВыгрузке` и после замены `Значение` вычисляется заново
        (БСП381:12378, 12397, 12430–12458). Правило, найденное по имени после первого события,
        второе получает в `ПКОСвойств` (БСП381:12337–12346). У субконто ни `Пусто`, ни `Выражение`
        выгрузку не прекращают, код из правил не читается, имя ПКО сбрасывается перед
        `ПриВыгрузке`, а флаг целого объекта — перед вызовом (БСП381:11604–11758).
        """
        subconto = export_kind(node) == "subconto"
        address = self.addresses.get(id(node), "")
        prefix = f"{address}, " if address else ""
        start = dict.fromkeys(_PROPERTY, FALSE) | {
            "выражение": UNDEFINED,
            "значение": UNDEFINED,
            "субконто": UNDEFINED,
            "пкосвойств": UNDEFINED,
            "имяпко": NO_NAME if subconto or not _own_code(node) else INITIAL_NAME,
            "имяпковидсубконто": NO_NAME,
        }
        domain = _Property(_PROPERTY)
        first = self.event(
            str(node.get("ПередВыгрузкой") or ""),
            f"{prefix}ПередВыгрузкой",
            _PROPERTY,
            [tuple(start.values())],
            domain,
        )
        kept: set[State] = set()
        causes: list[Value] = []
        for state in first:
            row = dict(zip(_PROPERTY, state, strict=True))
            if cause := _stopped_before(row, subconto):
                causes.append(cause)
                continue
            value = row["значение"]
            value = SOURCE if value.kind == "undefined" else value
            row["значение до события"] = value
            row |= {"отказ": FALSE, "выражение": UNDEFINED, "значение": value, "субконто": SOURCE}
            # Пустоту задал тот, кто задал значение: место нужно причине.
            empty = replace(_EMPTINESS[_empty(value)], place=value.place)
            row |= {"пусто": empty, "пкосвойств": _rule_object(row["имяпко"])}
            if subconto:
                row["имяпко"] = NO_NAME
            kept.add(tuple(row.values()))
        if not kept:
            self._silent[id(node)] = frozenset({"ПриВыгрузке", "ПослеВыгрузки"})
            return _not_reached(causes)
        last = self.event(
            str(node.get("ПриВыгрузке") or ""), f"{prefix}ПриВыгрузке", _PROPERTY, kept, domain
        )
        found: set[Arrival] = set()
        untouched = True
        for state in last:
            row = dict(zip(_PROPERTY, state, strict=True))
            if cause := _stopped_after(row, subconto):
                causes.append(cause)
                continue
            untouched &= (
                row["значение"].text == SOURCE.text
                and row["выражение"].kind == "undefined"
                and row["имяпко"].text in (NO_NAME.text, INITIAL_NAME.text)
            )
            value = row["субконто" if subconto else "значение"]
            target = _chosen(row["имяпко"], UNDEFINED if subconto else row["пкосвойств"], value)
            if subconto and _empty(value):
                target = None  # значение пусто: вызывается только ПКО вида субконто
            flag = FALSE if subconto else row["выгрузитьобъект"]
            cause = value if target is None else UNDEFINED
            found.add(Arrival(target, row["имяпковидсубконто"], flag, cause))
        if not found:
            self._silent[id(node)] = frozenset({"ПослеВыгрузки"})
            return _not_reached(causes)
        if untouched:
            self._untouched.add(id(node))
        return tuple(sorted(found, key=repr))

    def _paths(self, node: Node) -> tuple[Arrival, ...] | str:
        found = self._property.get(id(node))
        if found is None:
            found = self._property[id(node)] = self._arrivals(node)
        return found

    def by_type(self, node: Node) -> bool:
        """Выбирает ли ПКО тип значения: кода в правиле нет или обработчик его снял."""
        if node.kind.name != "pks":
            return False
        if export_kind(node) == "subconto" or not _own_code(node):
            return True
        found = self._paths(node)
        return not isinstance(found, str) and any(_typed(item) for item in found)

    def by_any_type(self, node: Node, typed: bool) -> Mode:
        """Вызовы, где ПКО выберет тип, которого в правилах нет, с местом; нет таких — режим пуст.

        `typed` — тип источника в правилах есть: тогда не виден только тип нового значения.
        """
        found = self._paths(node) if node.kind.name == "pks" else ""
        if isinstance(found, str) or export_kind(node) == "identifier":
            return Mode()
        open_ = [
            (item.target, item.flag)
            for item in found
            if item.target is not None and _typed(item) and not (typed and item.target == BY_TYPE)
        ]
        places = _places(target.place for target, _flag in open_)
        return replace(_possible(open_), reason="; ".join(places[:3]))

    def other_choice(self, node: Node, choice: str) -> str:
        """Что обработчики делают вместо ПКО, который называют сами правила; пусто — ничего.

        `choice` — что говорят правила: `explicit` — код, `by_type` — тип, `not_needed` — без ПКО,
        `unknown` — тип не записан или составной, значение из входящих данных, субконто.
        """
        expected = INITIAL_NAME if choice == "explicit" else BY_TYPE
        if node.kind.name != "pks" or export_kind(node) == "identifier":
            return ""
        found = self._paths(node)
        if isinstance(found, str):
            return found
        others: dict[str, None] = {}
        places: list[str] = []
        for item in found:
            target = item.target
            if target == expected or (target is None and choice == "not_needed"):
                continue
            places.append(item.value.place if target is None else target.place)
            others[_choice_text(target)] = None
        if not others:
            return ""
        always = len(found) == len(places)
        where = "; ".join(_places(places)[:3])
        found_text = "обработчик выбирает" if always else "в одной из веток обработчик выбирает"
        return f"{found_text} {', '.join(others)}" + (f" ({where})" if where else "")

    def runs(self, node: Node, event: str) -> bool:
        """Дойдёт ли свойство до события: прежнее могло прекратить его выгрузку на всех путях."""
        if node.kind.name != "pks" or event not in ("ПриВыгрузке", "ПослеВыгрузки"):
            return True
        self._paths(node)
        return event not in self._silent.get(id(node), ())

    def arrives(self, node: Node) -> bool:
        """Доходит ли до записи `Значение`, прочитанное из источника, через события самого ПКС.

        Замена `Значение`, `Выражение`, `Пусто`, имя ПКО и отказ на всех путях — «нет».
        """
        if not any(str(node.get(event) or "").strip() for event in _EXPORT_EVENTS[:2]):
            return True
        self._paths(node)
        return id(node) in self._untouched

    def property_mode(self, node: Node, target: str, call: CallBy = "named") -> Mode:
        """Режим, с которым ПКС вызывает ПКО `target`, до обработчиков самого ПКО.

        `call` — откуда взялась цель: код из правила, тип значения, имя в обработчике или имя вида
        субконто. Пустой `target` — имя, которое вычисляется.
        """
        if node.kind.name != "pks":
            return REFERENCE
        if export_kind(node) == "identifier":
            return Mode(frozenset(), "вместо ПКО выгружается UUID источника")
        found = self._paths(node)
        if isinstance(found, str):
            return Mode(frozenset(), found)
        wanted = rule_code(target).casefold()
        initial = {"rule": INITIAL_NAME, "type": BY_TYPE}.get(call)
        flags: list[Value] = []
        open_: list[tuple[Value, Value]] = []
        direct: list[str] = []
        for arrival in found:
            name = arrival.key if call == "key" else arrival.target
            if name is None:
                direct.append(arrival.value.place)
            elif name == initial or (
                wanted and name.kind == "text" and rule_code(name.text).casefold() == wanted
            ):
                flags.append(arrival.flag)
            elif not name.known and (call == "type" or name.text != _NEW_TYPE.text):
                # Вызван может быть и этот ПКО, и другой.
                open_.append((name, arrival.flag))
        if open_ and not wanted:
            # Цель вычисляется и названа вычисляемой: режим — самого вызова.
            return _mode([*flags, *(flag for _name, flag in open_)])
        if flags or open_:
            mode = _mode(flags) if flags else Mode()
            return replace(mode, possible=_possible(open_)) if open_ else mode
        if direct:
            return Mode(frozenset(), "значение уходит без ПКО: " + "; ".join(_places(direct)[:3]))
        return Mode(frozenset(), "к вызову ПКО это имя правила не доходит")

    def through(self, pko: Node, mode: Mode) -> Mode:
        """Режим после обработчиков вызванного ПКО, они решают последними (БСП381:478–557, 843)."""
        known = self._pko.setdefault(id(pko), {})

        def passed(variant: str) -> Mode:
            if variant not in known:
                known[variant] = self._through(pko, variant)
            return known[variant]

        found: list[Mode] = []
        for variant in sorted(mode.variants):
            result = passed(variant)
            # Вариант дошёл без новых сомнений: причина, если есть, — от вызова.
            fresh = result.variants and not result.reason
            found.append(replace(result, reason=mode.reason) if fresh else result)
        if mode.possible is not None:
            names = sorted(mode.possible.variants)
            found += [passed(name).doubted(mode.possible.reason) for name in names]
        return merge_modes(found) if found else mode

    def _through(self, pko: Node, variant: str) -> Mode:
        names = ("толькополучитьузелссылки", "всеобъектывыгружены", "отказ")
        start = {
            "whole": FALSE,
            "reference": TRUE,
            "unread": Value("unread", ""),
        }[variant]
        states = frozenset({(start, FALSE, FALSE)})
        for text, title in self.export_events(pko):
            before = self.event(text, title, names, states)
            states = frozenset(state for state in before if state[2].truth is not True)
            if not states:
                return Mode(frozenset(), REFUSED + _stopped(state[2] for state in before))
        variants: set[str] = set()
        doubts: list[Value] = []
        for only_node, all_sent, _refuse in states:
            if True in (only_node.truth, all_sent.truth):
                variants.add("reference")
            elif only_node.truth is False and all_sent.truth is False:
                variants.add("whole")
            else:
                variants.add("unread")
            doubts += [only_node, all_sent]
        hidden = [value for value in doubts if not value.known and (value.place or value.text)]
        if "unread" in variants:
            return Mode(frozenset(variants), _reason(hidden))
        if len(variants) > 1:
            places = _places(value.place for value in doubts)
            return Mode(frozenset(variants), f"зависит от ветки: {'; '.join(places[:3])}")
        return Mode(frozenset(variants))

    def export_events(self, pko: Node) -> list[tuple[str, str]]:
        """События до выгрузки объекта и их названия для сообщений."""
        return [
            (self.global_event, "ПередКонвертациейОбъекта"),
            (str(pko.get("ПередВыгрузкой") or ""), f"ПКО «{pko.code}», ПередВыгрузкой"),
        ]

    def chain(
        self, events: Iterable[tuple[str, str]], start: Mapping[str, Value]
    ) -> frozenset[State]:
        """Состояния после событий с общими переменными; порядок значений — как в `start`."""
        names = tuple(start)
        states = frozenset({tuple(start.values())})
        for text, title in events:
            states = self.event(text, title, names, states)
        return states


def _stopped(values: Iterable[Value]) -> str:
    """Где код отменил вызов."""
    return "; ".join(_places(value.place for value in values if value.known)[:3])


def verdict(states: Iterable[State], done: Callable[[State], bool | None]) -> Verdict:
    """«Всегда ли» по всем путям; `done` — сделано ли на пути, `None` — не видно."""
    rows = list(states)
    answers = {done(state) for state in rows}
    if answers <= {True}:
        return Verdict("always")
    if answers == {False}:
        return Verdict("never")
    hidden = _places(
        value.why() for state in rows if done(state) is None for value in state if not value.known
    )
    if hidden:
        return Verdict("unknown", "; ".join(hidden[:2]))
    places = _places(value.place for state in rows if done(state) for value in state)
    return Verdict("unknown", f"только в ветке: {'; '.join(places[:3])}")


def given(value: Value) -> bool | None:
    """Задано не `Неопределено`; `None` — не видно."""
    return value.kind != "undefined" if value.known else None


def any_done(*answers: bool | None) -> bool | None:
    """«Или» трёх значений."""
    if True in answers:
        return True
    return None if None in answers else False
