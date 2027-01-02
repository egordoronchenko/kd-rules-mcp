"""Чтение сохранённого сообщения обмена КД 2 (`ФайлОбмена`) без базы и без файла правил.

Читатель потоковый: файл идёт через `xml.parsers.expat`, в памяти — один элемент верхнего уровня,
счётчики и страница найденных мест. `lxml` не подходит: на больших файлах он ошибается в номере
строки, а место в файле — часть ответа.

Чего файл не доказывает, того читатель не утверждает: «объекта нет» (`absent`) — только когда файл
дочитан и у каждой записи подходящего типа известен идентификатор источника. Идентификатор пишет
лишь ПКО с `СинхронизироватьПоИдентификатору` (БСП:5724-5730), поэтому запись без него — сомнение.

О путях, проектах правил и предложениях «что дальше» модуль не знает — это `service/message.py`.
"""

import re
from collections import Counter, deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Any, BinaryIO, NamedTuple
from uuid import UUID
from xml.parsers import expat

from kd_rules_mcp.errors import MessageFormatError
from kd_rules_mcp.kd2.model import object_name

ROOT = "ФайлОбмена"
UUID_PROPERTY = "{УникальныйИдентификатор}"
# Значение показывается не длиннее; полная длина — рядом.
VALUE_LIMIT = 200
# Мест с самим объектом (целиком или удалением) в ответе; их бывает одно-два, счёт всегда полный.
PLACES_LIMIT = 20

_CHUNK = 1 << 16
# Вложенность настоящих сообщений — десятки уровней: ссылки внутри ссылок полей поиска.
_MAX_DEPTH = 256
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_PROPERTIES = frozenset({"Свойство", "ЗначениеПараметра"})
_TABLES = frozenset({"ТабличнаяЧасть", "НаборЗаписей"})
_NUMBERS = frozenset({"Нпп", "ГНпп"})
_SUBCONTO = frozenset({"СубконтоДт", "СубконтоКт"})
_TEXTS = frozenset({"Значение", "Нпп", "ГНпп", "Выражение"})
_VALUE_CHILDREN = _TEXTS | {"Ссылка", "Пусто"}
# Что читатель БСП понимает внутри элемента: объект — БСП:10241-10521, ссылка — БСП:7992-8069,
# строка таблицы — БСП:8836-8889, свойство — БСП:7733-7824, текст — БСП:4341-4363.
_KNOWN_CHILDREN: dict[str, frozenset[str]] = {
    "Объект": _PROPERTIES | _TABLES | {"Ссылка"},
    "Ссылка": _PROPERTIES,
    "Запись": _PROPERTIES | _SUBCONTO,
    **dict.fromkeys(_TABLES, frozenset({"Запись"})),
    **dict.fromkeys(_PROPERTIES, _VALUE_CHILDREN),
    **dict.fromkeys(_TEXTS | {"Пусто"}, frozenset()),
}
# Первые два байта файла в UTF-16: метка порядка байтов или «<» без неё.
_UTF16 = {
    b"\xff\xfe": "utf-16-le",
    b"\xfe\xff": "utf-16-be",
    b"<\0": "utf-16-le",
    b"\0<": "utf-16-be",
}
_SEARCH_FIELDS_LIMIT = 50
_SEARCH_NOTE = (
    "Переданы в ссылке объекта. По каким из них приёмник ищет, решает ПКО:"
    " СинхронизироватьПоИдентификатору и ПоследовательностьПолейПоиска (rules_get)"
)
# Разных идентификаторов и номеров в памяти — не больше: дальше ответ сам говорит, что неполон.
_IDS_LIMIT = 200_000
_NUMBERS_LIMIT = 100_000
_RULE_FIELDS = frozenset({"Код", "Источник", "Приемник"})
# Верхний уровень, кроме объектов, наборов записей и удалений (БСП:16417-16548).
_SERVICE = frozenset(
    {
        "ПравилаОбмена",
        "ИнформацияОТипахДанных",
        "ДанныеПоОбмену",
        "ОбщиеДанныеУзлов",
        "ЗначениеПараметра",
        "АлгоритмПослеЗагрузкиПараметров",
        "НастройкаПользовательскогоПоиска",
        "ИнформацияОРегистрацииОбъекта",
        "КорректировкаИнформацииОРегистрацииОбъекта",
    }
)
# Ошибки разборщика, которые означают конец данных раньше конца документа.
_TRUNCATED = frozenset({3, 5, 6, 20})

_OTHER, _UNKNOWN, _MATCH = 0, 1, 2


@dataclass(frozen=True, slots=True)
class RuleInfo:
    """ПКО из правил внутри сообщения (БСП:5593-5735): код и типы сторон."""

    code: str
    source: str
    target: str


@dataclass(frozen=True, slots=True)
class PropertyName:
    """Имя, под которым реквизит искать в сообщении."""

    name: str
    table: str | None = None
    # `True` — только `ЗначениеПараметра`, `None` — и свойство, и параметр.
    parameter: bool | None = None

    @property
    def text(self) -> str:
        return f"{self.table}.{self.name}" if self.table else self.name


@dataclass(frozen=True, slots=True)
class ObjectQuery:
    """Что искать: тип или код ПКО, идентификатор источника, реквизит."""

    object: str
    ref: str | None = None
    # Имена реквизита для ПКО с этими кодами; `None` — реквизит не нужен.
    names: Callable[[Sequence[str]], Sequence[PropertyName]] | None = None
    # Тип источника проверен по метаданным базы: опечатки в имени быть не может, а объект другого
    # типа, который загружается в одноимённый тип приёмника, — чужой.
    source_type: bool = False
    offset: int = 0
    limit: int = 50


@dataclass(slots=True)
class MessageData:
    """Итог чтения: заголовок, счётчики и, если был запрос, ответ об объекте."""

    header: dict[str, str]
    exchange: dict[str, str]
    rules_id: str = ""
    rules_created: str = ""
    rules: dict[str, RuleInfo] = field(default_factory=dict)
    complete: bool = False
    stopped: dict[str, Any] | None = None
    objects: list[dict[str, Any]] = field(default_factory=list)
    record_sets: list[dict[str, Any]] = field(default_factory=list)
    deletions: list[dict[str, Any]] = field(default_factory=list)
    service_elements: dict[str, int] = field(default_factory=dict)
    unknown_elements: list[dict[str, Any]] = field(default_factory=list)
    answer: dict[str, Any] | None = None
    # Место, по которому названа форма ответа: первое из мест этой формы.
    main: dict[str, Any] | None = None


class _Lines:
    """Номер строки файла по смещению: строку заканчивает `\\n`, как в редакторах, `grep` и `lxml`.

    `CurrentLineNumber` у expat считает строкой и одиночный `\\r`, а он есть в тексте обработчиков
    правил, то есть до объектов: все номера ниже уезжали на число таких знаков. Смещения только
    растут, поэтому хранятся лишь куски, до которых разбор ещё не дошёл: один, а внутри длинного
    тега или комментария — столько же, сколько держит сам expat.
    """

    def __init__(self) -> None:
        self.chunks: deque[bytes] = deque()
        self.start = self.position = 0
        self.line = 1
        # Кодировка UTF-16: байт 0x0A там бывает частью буквы, `\n` — это два байта.
        self.wide: str | None = None
        self.tail = b""

    def feed(self, chunk: bytes) -> None:
        chunk = self.tail + chunk
        if self.wide is None and len(chunk) > 1:
            self.wide = _UTF16.get(chunk[:2], "")
        # Недочитанный знак UTF-16 ждёт второго байта, первый байт файла — определения кодировки.
        whole = len(chunk) if self.wide == "" else len(chunk) // 2 * 2
        self.tail = chunk[whole:]
        if whole:
            self.chunks.append(chunk[:whole])

    def at(self, offset: int) -> int:
        # До первого события expat отвечает смещением -1.
        while self.chunks and offset >= self.position:
            chunk = self.chunks[0]
            passed = chunk[self.position - self.start : offset - self.start]
            if self.wide:
                self.line += passed.decode(self.wide, "replace").count("\n")
            else:
                self.line += passed.count(b"\n")
            if offset < self.start + len(chunk):
                self.position = offset
                break
            self.start = self.position = self.start + len(chunk)
            self.chunks.popleft()
        return self.line


class _Element:
    __slots__ = ("attrs", "children", "closed", "length", "line", "tag", "text")

    def __init__(self, tag: str, attrs: dict[str, str], line: int) -> None:
        self.tag = tag
        self.attrs = attrs
        self.line = line
        self.children: list[_Element] = []
        self.text = ""
        self.length = 0
        self.closed = False

    @property
    def name(self) -> str:
        return self.attrs.get("Имя", "").strip()

    def child(self, tag: str) -> "_Element | None":
        return next((item for item in self.children if item.tag == tag), None)


@dataclass(slots=True)
class _Identity:
    ref: str | None = None
    source: str = ""
    target: str = ""


class _Sides(NamedTuple):
    """Известные из файла типы сторон записи; пусто — файл их не называет."""

    sources: frozenset[str]
    targets: frozenset[str]

    def contradicts(self, other: "_Sides") -> bool:
        return any(
            mine and their and not mine & their for mine, their in zip(self, other, strict=True)
        )


_NumberKey = tuple[str, str]


@dataclass(slots=True)
class _Numbered:
    """Запись файла с номером `Нпп` или `ГНпп`: объект (БСП:861-865) или ссылка (БСП:758-764)."""

    line: int
    rule: str
    ref: str | None
    sides: _Sides
    is_object: bool
    repeated: bool = False


class _Window:
    """Страница списка с полным счётом: элемент вне страницы не строится."""

    def __init__(self, offset: int, limit: int) -> None:
        self.offset, self.limit, self.total = offset, limit, 0
        self.items: list[dict[str, Any]] = []

    def add(self, build: Callable[[], dict[str, Any]]) -> None:
        if self.offset <= self.total < self.offset + self.limit:
            self.items.append(build())
        self.total += 1

    def view(self) -> dict[str, Any]:
        return {
            "items": self.items,
            "total": self.total,
            "offset": self.offset,
            "limit": self.limit,
            "has_more": self.offset + len(self.items) < self.total,
        }


def normalized_ref(value: str) -> str:
    """Идентификатор в каноническом виде; не UUID — ошибка."""
    text = value.strip().strip("{}").casefold()
    if not _UUID.fullmatch(text):
        raise ValueError(f"ref — UUID объекта источника, а не «{value}»")
    return text


def _known_ref(value: str) -> str | None:
    text = value.strip().casefold()
    return text if _UUID.fullmatch(text) else None


def _local(tag: str) -> str:
    return tag.rpartition(":")[2]


def _quoted(name: str) -> str:
    return f'"{name}"' if "'" in name else f"'{name}'"


def _identity(container: _Element | None) -> _Identity:
    """Идентификатор источника и типы сторон (БСП:12253-12268).

    Читается как любое свойство: действует последнее (БСП:8050) и последнее значение в нём.
    """
    items = container.children if container is not None else []
    for item in reversed(items):
        if item.tag == "Свойство" and item.name == UUID_PROPERTY:
            value = _value_child(item)
            whole = (
                _state(item)["state"] == "value"
                and value is not None
                and value.tag == "Значение"
                and value.length == len(value.text)
            )
            return _Identity(
                _known_ref(value.text) if whole and value is not None else None,
                item.attrs.get("ТипИсточника", "").strip(),
                item.attrs.get("ТипПриемника", "").strip(),
            )
    return _Identity()


def _number_key(tag: str, text: str) -> _NumberKey | None:
    """Номер записи; ноль — «номера нет» (БСП:7780, БСП:7790)."""
    number = text.strip().lstrip("0")
    return (tag, number) if number else None


def _holder(item: _Element) -> tuple[str, str]:
    """Код ПКО и тип приёмника у свойства, которое несёт ссылку."""
    return item.attrs.get("ИмяПКО", "").strip(), item.attrs.get("Тип", "").strip()


def _property_names(container: _Element) -> list[str]:
    return [item.name for item in container.children if item.tag in _PROPERTIES]


def _address(top: str, chain: Sequence[_Element]) -> str:
    """Адрес места в записи XPath: порядковый номер — среди соседей с тем же именем."""
    parts = [f"/{ROOT}", top]
    for parent, item in pairwise(chain):
        same = [
            other
            for other in parent.children
            if other.tag == item.tag and other.attrs.get("Имя") == item.attrs.get("Имя")
        ]
        step = item.tag
        if "Имя" in item.attrs:
            step += f"[@Имя={_quoted(item.attrs['Имя'])}]"
        if len(same) > 1 or item.tag in ("Запись", "Объект"):
            step += f"[{next(i for i, other in enumerate(same, 1) if other is item)}]"
        parts.append(step)
    return "/".join(parts)


class _Pass:
    """Один проход по файлу.

    `needed` — номера записей, которые нужно найти, `numbered` — уже найденные: без них проход
    только собирает номера, и ответ по нему строить нельзя, если `wanted_numbers` не пуст.
    """

    def __init__(
        self,
        query: ObjectQuery | None,
        rules: dict[str, RuleInfo] | None,
        needed: frozenset[_NumberKey] = frozenset(),
        numbered: dict[_NumberKey, _Numbered] | None = None,
    ) -> None:
        self.query = query
        self.ref = normalized_ref(query.ref) if query is not None and query.ref else None
        self.rules: dict[str, RuleInfo] = dict(rules or {})
        self.fixed_rules = rules is not None
        self.late_rules = False
        self.needed = needed
        self.numbered = numbered
        self.wanted_numbers: set[_NumberKey] = set()
        self.own_numbers: set[_NumberKey] = set()
        self.found_numbers: dict[_NumberKey, _Numbered] = {}
        # Предел номеров достигнут; `missed` — есть ссылка номером, которой это могло коснуться.
        self.own_cut = self.wanted_cut = self.missed = False
        self.header: dict[str, str] = {}
        self.exchange: dict[str, str] = {}
        self.rules_id = self.rules_created = ""
        self.stopped: dict[str, Any] | None = None
        self.root_closed = False
        # Разбор потока.
        self.stack: list[str] = []
        self.mode = ""
        self.path: list[_Element] = []
        self.ordinals: Counter[str] = Counter()
        self.rule: dict[str, str] | None = None
        self.rule_depth = 0
        self.capture: list[str] | None = None
        # Сводка: ключ строки → [число, без идентификатора, первая строка].
        self.objects: dict[tuple[str, str], list[int]] = {}
        self.record_sets: dict[tuple[str, str], list[int]] = {}
        self.deletions: dict[tuple[str, str], list[int]] = {}
        self.unknown: dict[str, list[int]] = {}
        # Запрос.
        self.wanted: frozenset[str] | None = None
        self.wanted_code = ""
        self.source_only = query is not None and query.source_type
        self.by_target: dict[str, list[RuleInfo]] = {}
        self.cache: dict[tuple[str, ...], int] = {}
        self.sides: dict[tuple[str, ...], _Sides] = {}
        self.seen = False
        self.carrier: dict[str, Any] = {}
        offset, limit = (query.offset, query.limit) if query is not None else (0, 1)
        self.places: list[dict[str, Any]] = []
        self.places_total = 0
        self.first: dict[str, dict[str, Any]] = {}
        self.whole = self.started = self.deleted = 0
        self.references = _Window(offset, limit)
        self.listed = _Window(offset, limit)
        self.listed_ids: set[int] = set()
        self.referenced: dict[int, tuple[int, str | None]] = {}
        # Предел идентификаторов достигнут у ссылок или у объектов, которые из них вычитаются.
        self.referenced_cut = self.listed_cut = False
        self.other_type = _Window(0, 5)
        self.candidates = _Window(0, 5)
        self.unlisted_unknown = 0
        self.doubts: dict[str, dict[tuple[str, bool], list[int]]] = {}

    # --- Поток событий ------------------------------------------------------------------------

    def run(self, stream: BinaryIO) -> None:
        parser = expat.ParserCreate()
        parser.buffer_text = True
        parser.StartElementHandler = self._start
        parser.EndElementHandler = self._end
        parser.CharacterDataHandler = self._text
        parser.StartDoctypeDeclHandler = _refuse_doctype
        self.parser = parser
        self.lines = _Lines()
        try:
            while chunk := stream.read(_CHUNK):
                self.lines.feed(chunk)
                parser.Parse(chunk, False)
                # Пройденные куски не копятся, даже если элементов в них нет.
                self._line()
            parser.Parse(b"", True)
        except expat.ExpatError as error:
            if not self.stack and not self.root_closed:
                raise MessageFormatError(
                    f"Файл не читается как XML (строка {self._line()}:"
                    f" {expat.ErrorString(error.code)}): это не сообщение обмена КД 2"
                ) from error
            # После конца корня БСП уже не читает (БСП:16541-16543): документ дочитан.
            if not self.root_closed:
                self.stopped = {
                    "line": self._line(),
                    "reason": "truncated" if error.code in _TRUNCATED else "malformed",
                    "message": expat.ErrorString(error.code),
                }
        if self.path:
            self._top(self.path[0])
            self.path = []

    def _line(self) -> int:
        """Строка места, где сейчас разбор: начало элемента или ошибка."""
        return self.lines.at(self.parser.CurrentByteIndex)

    def _start(self, raw: str, attrs: dict[str, str]) -> None:
        tag = _local(raw)
        depth = len(self.stack)
        if depth >= _MAX_DEPTH:
            raise MessageFormatError(
                f"Вложенность XML больше {_MAX_DEPTH} уровней (строка"
                f" {self._line()}): это не сообщение обмена КД 2"
            )
        if depth == 0:
            _require_root(tag, raw, attrs)
            self.header = {name: value.strip() for name, value in attrs.items()}
        elif depth == 1:
            self.ordinals[tag] += 1
            if tag == "ПравилаОбмена":
                self.mode = "rules"
                self.late_rules = self.late_rules or bool(
                    self.objects or self.record_sets or self.deletions
                )
            elif tag == "ИнформацияОТипахДанных":
                self.mode = "skip"
            else:
                self.mode = "tree"
                self.path = [_Element(tag, attrs, self._line())]
        elif self.mode == "tree":
            item = _Element(tag, attrs, self._line())
            self.path[-1].children.append(item)
            self.path.append(item)
        elif self.mode == "rules":
            self._start_rules(tag, depth)
        self.stack.append(tag)

    def _start_rules(self, tag: str, depth: int) -> None:
        if self.rule is None:
            if tag == "Правило" and self.stack[2:3] == ["ПравилаКонвертацииОбъектов"]:
                self.rule, self.rule_depth = {}, depth
            elif depth == 2 and tag in ("Ид", "ДатаВремяСоздания"):
                self.capture = []
        elif depth == self.rule_depth + 1 and tag in _RULE_FIELDS:
            self.capture = []

    def _text(self, text: str) -> None:
        if self.capture is not None:
            self.capture.append(text)
        elif self.mode == "tree" and self.path and self.path[-1].tag in _TEXTS:
            item = self.path[-1]
            item.length += len(text)
            if len(item.text) < VALUE_LIMIT:
                item.text += text[: VALUE_LIMIT - len(item.text)]

    def _end(self, _raw: str) -> None:
        tag = self.stack.pop()
        depth = len(self.stack)
        if depth == 0:
            self.root_closed = True
        elif self.mode == "tree":
            item = self.path.pop()
            item.closed = True
            if depth == 1:
                self._top(item)
        elif self.mode == "rules":
            self._end_rules(tag, depth)

    def _end_rules(self, tag: str, depth: int) -> None:
        text = "".join(self.capture).strip() if self.capture is not None else ""
        if self.rule is None:
            if self.capture is not None:
                if tag == "Ид":
                    self.rules_id = text
                else:
                    self.rules_created = text
        elif depth == self.rule_depth:
            if not self.fixed_rules:
                self._add_rule(self.rule)
            self.rule = None
        elif self.capture is not None:
            self.rule[tag] = text
        self.capture = None

    def _add_rule(self, fields: dict[str, str]) -> None:
        code = fields.get("Код", "")
        info = RuleInfo(code, fields.get("Источник", ""), fields.get("Приемник", ""))
        previous = self.rules.get(code.casefold())
        if previous is not None and previous != info:
            # Код повторён с другими типами: какой из них верен, по файлу не решить.
            info = RuleInfo(code, "", "")
        if code:
            self.rules[code.casefold()] = info

    # --- Элементы верхнего уровня --------------------------------------------------------------

    def _top(self, item: _Element) -> None:
        top = f"{item.tag}[{self.ordinals[item.tag]}]"
        if self.query is not None and self.wanted is None:
            self._resolve_target()
        if item.tag == "Объект":
            self._object(item, top)
        elif item.tag == "НаборЗаписейРегистра":
            self._record_set(item, top)
        elif item.tag == "УдалениеОбъекта":
            self._deletion(item, top)
        elif item.tag in _SERVICE:
            if item.tag == "ДанныеПоОбмену":
                self.exchange = {name: value.strip() for name, value in item.attrs.items()}
            elif self.query is not None:
                self._service(item, top)
        else:
            self.unknown.setdefault(item.tag, [0, item.line])[0] += 1

    def _service(self, item: _Element, top: str) -> None:
        self.carrier = {"element": item.tag, "line": item.line}
        if item.tag == "ОбщиеДанныеУзлов":
            for node in item.children:
                own = node.child("Ссылка")
                if own is not None:
                    # Обе стороны узла — один тип, правила для него в файле нет (БСП:16920-16926).
                    kind = node.attrs.get("Тип", "").strip()
                    self._reference(top, [item, node, own], "", kind, kind)
        self._scan(top, [item])

    @staticmethod
    def _count(
        table: dict[tuple[str, str], list[int]], key: tuple[str, str], anonymous: bool, line: int
    ) -> None:
        row = table.setdefault(key, [0, 0, line])
        row[0] += 1
        row[1] += anonymous

    def _object(self, item: _Element, top: str) -> None:
        own = item.child("Ссылка")
        found = _identity(own)
        if found == _Identity():
            found = _identity(item)
        rule = item.attrs.get("ИмяПравила", "").strip()
        kind = item.attrs.get("Тип", "").strip()
        self._count(self.objects, (rule, kind), found.ref is None, item.line)
        if self.query is None:
            return
        verdict = self._object_verdict(rule, kind, found)
        sides = self._sides(rule, kind, found.source, found.target)
        self._define(item, _Numbered(item.line, rule, found.ref, sides, True), verdict)
        self.carrier = {
            "rule": rule or None,
            "type": kind or None,
            "ref": found.ref,
            "line": item.line,
        }
        if self.ref is None:
            self._list(verdict, rule, lambda: self._listed_row(item, top, rule, kind, found))
            self._listed_id(verdict, found.ref)
        elif found.ref is None:
            if verdict != _OTHER:
                self._doubt("objects_without_id", rule or kind, verdict, item.line)
        elif found.ref == self.ref:
            if verdict == _MATCH:
                self.whole += item.closed
                self.started += not item.closed
                self._place(_form(item), lambda: self._object_place(item, top, rule, kind, found))
            else:
                self._foreign(verdict, lambda: self._listed_row(item, top, rule, kind, found))
        self._scan(top, [item], own)

    def _record_set(self, item: _Element, top: str) -> None:
        rule = item.attrs.get("ИмяПравила", "").strip()
        kind = item.attrs.get("Тип", "").strip()
        self._count(self.record_sets, (rule, kind), False, item.line)
        if self.query is None:
            return
        verdict = self._object_verdict(rule, kind, _Identity())
        self.carrier = {"rule": rule or None, "type": kind or None, "line": item.line}
        if self.ref is None:
            self._list(
                verdict,
                rule,
                lambda: (
                    self._listed_row(item, top, rule, kind, _Identity()) | {"rows": _rows(item)}
                ),
            )
        elif verdict == _MATCH:
            # Набор записей — всегда регистр: ссылочным объектом он быть не может.
            self._doubt("objects_without_id", rule or kind, verdict, item.line)
        self._scan(top, [item])

    def _deletion(self, item: _Element, top: str) -> None:
        found = _Identity(
            _known_ref(item.attrs.get("УникальныйИдентификатор", "")),
            item.attrs.get("ТипИсточника", "").strip(),
            item.attrs.get("ТипПриемника", "").strip(),
        )
        self._count(self.deletions, (found.source, found.target), found.ref is None, item.line)
        if self.query is None:
            return
        verdict = self._object_verdict("", "", found)

        def build() -> dict[str, Any]:
            return {
                "form": "deleted",
                "line": item.line,
                "address": _address(top, [item]),
                "rule": None,
                "source_type": found.source or None,
                "target_type": found.target or None,
                "ref": found.ref,
            }

        if self.ref is None:
            self._list(verdict, "", build)
            self._listed_id(verdict, found.ref)
        elif found.ref is None:
            if verdict != _OTHER:
                self._doubt("deletions_without_id", found.source, verdict, item.line)
        elif found.ref == self.ref:
            if verdict == _MATCH:
                self.deleted += 1
                self._place("deleted", build)
            else:
                self._foreign(verdict, build)

    # --- Тип: свой, чужой или неизвестный ------------------------------------------------------

    def _resolve_target(self) -> None:
        """Имя из запроса → типы сторон. Код ПКО называет тип источника своего правила."""
        assert self.query is not None
        text = self.query.object.strip()
        wanted: set[str] = set()
        typed = "." in text
        if typed:
            wanted.add(object_name(text))
        info = self.rules.get(text.casefold())
        if info is not None:
            self.seen = True
            if not typed:
                # Код — это тип источника: одноимённый тип приёмника чужого правила не наш.
                self.source_only = True
                if info.source:
                    wanted.add(object_name(info.source))
                if self.ref is None:
                    self.wanted_code = text.casefold()
        if not wanted:
            self.wanted_code = text.casefold()
        self.wanted = frozenset(wanted)
        for rule in self.rules.values():
            self.by_target.setdefault(object_name(rule.target), []).append(rule)
            if wanted & {object_name(rule.source), object_name(rule.target)}:
                self.seen = True

    def _side(self, names: frozenset[str]) -> int:
        """Одна сторона; противоречивые имена — не доказательство."""
        assert self.wanted is not None
        if not names:
            return _UNKNOWN
        if names <= self.wanted:
            return _MATCH
        return _UNKNOWN if names & self.wanted else _OTHER

    def _verdict(self, sides: _Sides, rule: str) -> int:
        assert self.wanted is not None
        if not self.wanted:
            # Типа источника у кода нет: другое правило могло выгрузить тот же объект.
            if rule and rule.casefold() == self.wanted_code:
                return _MATCH
            return _OTHER if rule and self.ref is None else _UNKNOWN
        source = self._side(sides.sources)
        if self.source_only:
            return source
        both = {source, self._side(sides.targets)}
        return next(state for state in (_MATCH, _UNKNOWN, _OTHER) if state in both)

    def _sides(self, rule: str, kind: str, source: str, target: str) -> _Sides:
        """Типы сторон записи: из её разметки и из правила, которым она выгружена."""
        key = (rule, kind, source, target)
        result = self.sides.get(key)
        if result is None:
            info = self.rules.get(rule.casefold()) if rule else None
            sources, targets = [source], [kind, target]
            if info is not None:
                sources.append(info.source)
                targets.append(info.target)
            result = _Sides(
                frozenset(object_name(name) for name in sources if name),
                frozenset(object_name(name) for name in targets if name),
            )
            self.sides[key] = result
        return result

    def _object_verdict(self, rule: str, kind: str, found: _Identity) -> int:
        key = ("o", rule, kind, found.source, found.target)
        result = self.cache.get(key)
        if result is None:
            result = self._verdict(self._sides(rule, kind, found.source, found.target), rule)
            self.cache[key] = result
        self.seen = self.seen or result == _MATCH
        return result

    def _reference_verdict(self, rule: str, kind: str, source: str, target: str) -> int:
        """Тип ссылки. Без идентификатора файл называет только тип приёмника и, не всегда, ПКО."""
        key = ("r", rule, kind, source, target)
        result = self.cache.get(key)
        if result is None:
            sides = self._sides(rule, kind, source, target)
            if not sides.sources:
                # Тип источника подскажут правила, которые грузят в этот тип приёмника. Их бывает
                # несколько: тогда свой ли он, по источнику не решить.
                rules = [item for name in sides.targets for item in self.by_target.get(name, [])]
                if rules and all(item.source for item in rules):
                    possible = frozenset(object_name(item.source) for item in rules)
                    sides = _Sides(possible, sides.targets)
            result = self._verdict(sides, rule)
            self.cache[key] = result
        self.seen = self.seen or result == _MATCH
        return result

    def _reference_rules(self, rule: str, kind: str, source: str, target: str) -> list[str]:
        """Коды ПКО, которыми могла быть выгружена ссылка."""
        if rule:
            return [rule]
        name = object_name(target or kind)
        return [
            item.code
            for item in self.by_target.get(name, [])
            if not source or object_name(item.source) == object_name(source)
        ]

    # --- Найденное и сомнения ------------------------------------------------------------------

    def _doubt(self, reason: str, label: str, verdict: int, line: int) -> None:
        rows = self.doubts.setdefault(reason, {})
        rows.setdefault((label, verdict == _MATCH), [0, line])[0] += 1

    def _place(self, form: str, build: Callable[[], dict[str, Any]]) -> None:
        self.places_total += 1
        shown = len(self.places) < PLACES_LIMIT
        if shown or form not in self.first:
            row = build()
            self.first.setdefault(form, row)
            if shown:
                self.places.append(row)

    def _listed_id(self, verdict: int, ref: str | None) -> None:
        if verdict != _MATCH or ref is None:
            return
        if not _remember(self.listed_ids, UUID(ref).int, _IDS_LIMIT):
            self.listed_cut = True

    def _foreign(self, verdict: int, build: Callable[[], dict[str, Any]]) -> None:
        (self.candidates if verdict == _UNKNOWN else self.other_type).add(build)

    def _list(self, verdict: int, rule: str, build: Callable[[], dict[str, Any]]) -> None:
        """Строка списка по типу; код ПКО в запросе отбирает строки этого правила."""
        if verdict == _UNKNOWN:
            self.unlisted_unknown += 1
        elif verdict == _MATCH and (
            not self.wanted_code or not rule or rule.casefold() == self.wanted_code
        ):
            self.listed.add(build)

    def _listed_row(
        self, item: _Element, top: str, rule: str, kind: str, found: _Identity
    ) -> dict[str, Any]:
        info = self.rules.get(rule.casefold())
        row: dict[str, Any] = {
            "form": _form(item),
            "line": item.line,
            "address": _address(top, [item]),
            "rule": rule or None,
            "source_type": found.source or (info.source if info else "") or None,
            "target_type": kind or found.target or (info.target if info else "") or None,
            "ref": found.ref,
        }
        if not item.closed:
            row["complete"] = False
        return row

    def _object_place(
        self, item: _Element, top: str, rule: str, kind: str, found: _Identity
    ) -> dict[str, Any]:
        assert self.query is not None
        row = self._listed_row(item, top, rule, kind, found)
        own = item.child("Ссылка")
        unknown = sorted(
            {
                child.tag
                for holder in (item, own)
                if holder is not None
                for child in holder.children
                if child.tag not in _KNOWN_CHILDREN[holder.tag]
            }
        )
        if unknown:
            row |= cut("unknown_elements", unknown, 20)
        if self.query.names is None:
            page = _Window(self.query.offset, self.query.limit)
            for part, chain in _object_parts(item):
                page.add(lambda part=part, chain=chain: _state_row(part, chain[-1]))
            row["properties"] = page.view()
            sent = own if item.tag != "Ссылка" else item
            row["search_fields"] = _search_fields(sent)
        else:
            row["property"] = self._property(
                top, item, [item], self.query.names([rule] if rule else [])
            )
        return row

    # --- Ссылки --------------------------------------------------------------------------------

    def _scan(self, top: str, chain: list[_Element], own: _Element | None = None) -> None:
        """Все ссылки внутри элемента. `own` — собственная ссылка объекта: это он сам."""
        parent = chain[-1]
        node_data = chain[0].tag == "ОбщиеДанныеУзлов"
        for item in parent.children:
            chain.append(item)
            if item.tag == "Ссылка":
                # Собственную ссылку узла в общих данных узлов учёл `_service`.
                if item is not own and not (node_data and parent.tag == "Объект"):
                    rule, kind = _holder(parent)
                    self._reference(top, chain, rule, kind)
            elif parent.tag in _PROPERTIES and item.tag in _TEXTS:
                self._scalar(top, chain)
            if item.children:
                self._scan(top, chain, own)
            chain.pop()

    def _scalar(self, top: str, chain: list[_Element]) -> None:
        holder, item = chain[-2], chain[-1]
        rule, kind = _holder(holder)
        if item.tag in _NUMBERS:
            number = _number_key(item.tag, item.text)
            if number is not None:
                self._number(top, chain, number, rule, kind, "")
            return
        if self.ref is None or holder.name == UUID_PROPERTY:
            return
        if item.tag == "Выражение":
            if not kind or "." in kind:
                verdict = self._reference_verdict(rule, kind, "", "")
                if verdict != _OTHER:
                    self._doubt("references_by_expression", rule or kind, verdict, item.line)
        elif "." in kind and item.length:
            # Ссылка значением: имя предопределённого или поиск по реквизиту (БСП:7733-7737).
            assert self.wanted is not None
            names = {object_name(r.source) for r in self.by_target.get(object_name(kind), [])}
            if not names or not self.source_only:
                names.add(object_name(kind))
            if self.wanted & names:
                self._doubt("references_by_value", kind, _MATCH, item.line)

    def _reference(
        self, top: str, chain: list[_Element], rule: str, kind: str, source: str = ""
    ) -> None:
        item = chain[-1]
        found = _identity(item)
        source = found.source or source
        if self.ref is not None:
            sides = self._sides(rule, kind, source, found.target)
            verdict = self._reference_verdict(rule, kind, source, found.target)
            self._define(item, _Numbered(item.line, rule, found.ref, sides, False), verdict)
        if found.ref is None:
            for tag in _NUMBERS:
                number = _number_key(tag, item.attrs.get(tag, ""))
                if number is not None:
                    self._number(top, chain, number, rule, kind, source)
                    return
            if self.ref is not None:
                verdict = self._reference_verdict(rule, kind, source, found.target)
                if verdict != _OTHER:
                    self._doubt("references_without_id", rule or kind, verdict, item.line)
            return
        if self.ref is not None and found.ref != self.ref:
            return
        verdict = self._reference_verdict(rule, kind, source, found.target)
        found.source = source
        if self.ref is None:
            if verdict == _MATCH and (known := UUID(found.ref).int) not in self.referenced:
                rules = self._reference_rules(rule, kind, source, found.target)
                if self.wanted_code and self.wanted_code not in {r.casefold() for r in rules}:
                    return
                if len(self.referenced) < _IDS_LIMIT:
                    code = rules[0] if len(rules) == 1 else None
                    self.referenced[known] = (item.line, code)
                else:
                    self.referenced_cut = True
        elif verdict == _MATCH:
            frozen = list(chain)
            self.references.add(lambda: self._reference_row(top, frozen, rule, kind, found))
        else:
            frozen = list(chain)
            self._foreign(verdict, lambda: self._reference_row(top, frozen, rule, kind, found))

    def _reference_row(
        self, top: str, chain: list[_Element], rule: str, kind: str, found: _Identity
    ) -> dict[str, Any]:
        assert self.query is not None
        item = chain[-1]
        codes = self._reference_rules(rule, kind, found.source, found.target)
        row: dict[str, Any] = {
            "line": item.line,
            "address": _address(top, chain),
            "rule": codes[0] if len(codes) == 1 else None,
            "source_type": found.source or None,
            "target_type": found.target or kind or None,
            "carrier": dict(self.carrier),
            "carrier_property": ".".join(
                link.name for link in chain if link.tag in (_PROPERTIES | _TABLES) and link.name
            )
            or None,
        }
        if len(codes) > 1:
            row |= cut("rules", codes, 20)
        if item.tag in _NUMBERS:
            row["by"] = item.tag
        else:
            row |= cut("fields", _property_names(item), 50)
        if self.query.names is not None:
            names = self.query.names(codes)
            if item.tag in _NUMBERS:
                row["property"] = {
                    "state": "missing",
                    "names": [name.text for name in names],
                    "reason": "reference_by_number",
                }
            else:
                row["property"] = self._property(top, item, chain, names)
        return row

    def _define(self, item: _Element, record: _Numbered, verdict: int) -> None:
        """Запоминает запись под её номером; повтор номера у другой записи — номер ничей."""
        for tag in _NUMBERS:
            key = _number_key(tag, item.attrs.get(tag, ""))
            if key is None:
                continue
            own = verdict == _MATCH and record.ref is not None and record.ref == self.ref
            if own and not _remember(self.own_numbers, key, _NUMBERS_LIMIT):
                self.own_cut = True
            if key not in self.needed:
                continue
            known = self.found_numbers.setdefault(key, record)
            if known is record:
                continue
            same = known.ref is not None and known.ref == record.ref
            if (
                known.sides.contradicts(record.sides)
                or (known.ref is not None and record.ref is not None and not same)
                or (known.is_object and record.is_object and not same)
            ):
                known.repeated = True
            elif record.is_object and not known.is_object:
                # Объект важнее ссылки с тем же номером: место — его.
                record.ref = record.ref or known.ref
                record.repeated = known.repeated
                self.found_numbers[key] = record
            else:
                known.ref = known.ref or record.ref

    def _by_number(self, key: _NumberKey, sides: _Sides) -> tuple[_Numbered | None, str]:
        """Запись файла с этим номером или причина, по которой номер её не называет."""
        record = (self.numbered or {}).get(key)
        if record is None:
            return None, "number_not_in_file"
        if record.repeated:
            return None, "number_repeated"
        if record.sides.contradicts(sides):
            return None, "number_of_other_type"
        return record, ""

    def _number(
        self,
        top: str,
        chain: list[_Element],
        number: _NumberKey,
        rule: str,
        kind: str,
        source: str,
    ) -> None:
        """Ссылка номером записи файла (БСП:7776-7793); запись может стоять и дальше."""
        if self.ref is None:
            return
        item = chain[-1]
        verdict = self._reference_verdict(rule, kind, source, "")
        if self.numbered is None:
            if verdict != _OTHER and not _remember(self.wanted_numbers, number, _NUMBERS_LIMIT):
                self.wanted_cut = True
            return
        record, reason = self._by_number(number, self._sides(rule, kind, source, ""))
        if record is None:
            if verdict != _OTHER:
                self.missed = self.missed or reason == "number_not_in_file"
                self._doubt("references_by_number", rule or kind, verdict, item.line)
        elif record.ref is None:
            # Номер есть, а идентификатора нет ни у ссылки, ни у записи, которую она называет.
            if item.tag == "Ссылка" and verdict != _OTHER:
                self._doubt("references_without_id", rule or kind, verdict, item.line)
        elif record.ref == self.ref and self._verdict(record.sides, record.rule) == _MATCH:
            frozen = list(chain)
            found = _Identity(self.ref, source, "")
            self.references.add(lambda: self._reference_row(top, frozen, rule, kind, found))

    # --- Реквизит ------------------------------------------------------------------------------

    def _property(
        self,
        top: str,
        item: _Element,
        chain: list[_Element],
        names: Sequence[PropertyName],
    ) -> dict[str, Any]:
        """Состояние реквизита в одном месте: в объекте или в ссылке."""
        found = [(name, part, place) for name in names for part, place in _find(item, name)]
        result: dict[str, Any] = {"names": list(dict.fromkeys(name.text for name in names))}
        if found:
            states = {_found_state(place[-1], name)["state"] for name, _, place in found}
            result["state"] = states.pop() if len(states) == 1 else "mixed"
            # Адрес и значение строятся только для показанных мест: в объекте их бывают тысячи.
            result["found"] = [
                self._property_row(part, place[-1], name, _address(top, [*chain, *place]))
                for name, part, place in found[:20]
            ]
            if len(found) > 20:
                result["found_total"] = len(found)
        else:
            result["state"] = "missing"
            if item.tag == "Ссылка":
                result["reason"] = "reference_has_search_fields_only"
        # Найденное видно в `found`, но итог по непонятому месту не доказан: чтение БСП на
        # незнакомом элементе обрывается, а в недописанном объекте реквизит может стоять ещё раз.
        if reason := _place_unread(item):
            result |= {"state": "uncertain", "reason": reason}
        return result

    def _property_row(
        self, part: str, item: _Element, name: PropertyName, address: str
    ) -> dict[str, Any]:
        row: dict[str, Any] = {"name": item.name, "part": part, "line": item.line}
        row["address"] = address
        row |= _found_state(item, name)
        if item.tag in _TABLES:
            return row
        if item.tag == "ЗначениеПараметра":
            row["parameter"] = True
        value = _value_child(item)
        if row["state"] != "value" or value is None:
            return row
        if row["kind"] in ("plain", "expression"):
            row["value"] = value.text
            if value.length > len(value.text):
                row |= {"truncated": True, "length": value.length}
            if value.attrs.get("Свойство"):
                row["search_by"] = value.attrs["Свойство"]
        elif value.tag in _NUMBERS:
            row |= {"number": value.text.strip(), "resolved": None}
            number = _number_key(value.tag, value.text)
            assert number is not None
            if self.numbered is None:
                self.wanted_numbers.add(number)
            rule, kind = _holder(item)
            record, reason = self._by_number(number, self._sides(rule, kind, "", ""))
            if record is None:
                row["reason"] = reason
            else:
                row["resolved"] = {
                    "line": record.line,
                    "rule": record.rule or None,
                    "ref": record.ref,
                }
        elif value.tag == "Ссылка":
            found = _identity(value)
            rule, kind = _holder(item)
            codes = self._reference_rules(rule, kind, found.source, found.target)
            row["reference"] = {
                "rule": codes[0] if len(codes) == 1 else None,
                "source_type": found.source or None,
                "target_type": found.target or kind or None,
                "ref": found.ref,
            } | cut("fields", _property_names(value), 50)
            if len(codes) > 1:
                row["reference"] |= cut("rules", codes, 20)
        return row

    # --- Итог ----------------------------------------------------------------------------------

    def data(self) -> MessageData:
        result = MessageData(
            self.header,
            self.exchange,
            self.rules_id,
            self.rules_created,
            self.rules,
            complete=self.root_closed,
            stopped=self.stopped,
        )
        result.objects = self._summary(self.objects)
        result.record_sets = self._summary(self.record_sets)
        result.deletions = [
            {"source_type": key[0] or None, "target_type": key[1] or None, "count": row[0]}
            | ({"without_id": row[1]} if row[1] else {})
            | {"first_line": row[2]}
            for key, row in self.deletions.items()
        ]
        result.service_elements = {
            tag: count for tag, count in self.ordinals.items() if tag in _SERVICE
        }
        result.unknown_elements = [
            {"element": tag, "count": row[0], "first_line": row[1]}
            for tag, row in self.unknown.items()
        ]
        if self.query is not None:
            if self.wanted is None:
                self._resolve_target()
            result.answer = self._answer() if self.ref is not None else self._listing()
            result.main = self._main(result.answer["form"]) if self.ref is not None else None
        return result

    def _summary(self, table: dict[tuple[str, str], list[int]]) -> list[dict[str, Any]]:
        rows = []
        for (rule, kind), (count, anonymous, line) in table.items():
            info = self.rules.get(rule.casefold())
            row: dict[str, Any] = {
                "rule": rule or None,
                "source_type": (info.source if info else "") or None,
                "target_type": kind or (info.target if info else "") or None,
                "count": count,
                "first_line": line,
            }
            if anonymous:
                row["without_id"] = anonymous
            rows.append(row)
        return rows

    def _listing(self) -> dict[str, Any]:
        window = _Window(self.listed.offset, self.listed.limit)
        for known, (line, code) in self.referenced.items():
            if known not in self.listed_ids:
                window.add(
                    lambda known=known, line=line, code=code: {
                        "form": "reference_only",
                        "line": line,
                        "ref": str(UUID(int=known)),
                        "rule": code,
                    }
                )
        result: dict[str, Any] = {
            "type_found": self.seen,
            "objects": self.listed.view(),
            "references_only": window.view(),
        }
        # Объект сверх предела мог бы убрать только ссылку, которая осталась в списке.
        if self.referenced_cut or (self.listed_cut and window.total):
            result["references_only"]["exact"] = False
        if self.unlisted_unknown:
            result["unknown_type_total"] = self.unlisted_unknown
        return result

    def _reasons(self, keys: Sequence[str]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for key in keys:
            rows = self.doubts.get(key)
            if not rows:
                continue
            ordered = sorted(rows.items(), key=lambda pair: (-pair[1][0], pair[0]))
            shown = [
                {"rule": label or None, "count": row[0], "first_line": row[1]}
                | ({} if certain else {"type_known": False})
                for (label, certain), row in ordered
            ]
            reason = {"reason": key, "count": sum(row[0] for row in rows.values())}
            if key == "references_by_number" and self.missed and (self.wanted_cut or self.own_cut):
                # Номера сверх предела не разрешены: часть из них может называть другие записи.
                reason["exact"] = False
            result.append(reason | cut("rules", shown, 20))
        return result

    def _main(self, form: str) -> dict[str, Any] | None:
        if form == "reference_only":
            return next(iter(self.references.items), None)
        return self.first.get(form)

    def _answer(self) -> dict[str, Any]:
        """Форма передачи: `whole` > `reference_only` > `deleted` > `uncertain` > `absent`.

        Начатый, но недочитанный объект — не «передан целиком»: это `uncertain` с показанным местом.
        """
        assert self.query is not None
        objects: list[dict[str, Any]] = []
        if not self.root_closed:
            assert self.stopped is not None
            objects.append({"reason": "not_read_to_end", "line": self.stopped["line"]})
        if self.started:
            objects.append({"reason": "object_not_read_to_end", "count": self.started})
        objects += self._reasons(["objects_without_id"])
        if self.candidates.total:
            objects.append(
                {
                    "reason": "same_id_unknown_type",
                    "count": self.candidates.total,
                    "places": self.candidates.items,
                }
            )
        others = self._reasons(
            [
                "references_without_id",
                "references_by_number",
                "references_by_expression",
                "references_by_value",
            ]
        )
        deletions = self._reasons(["deletions_without_id"])
        unknown_type = (
            [{"reason": "type_not_in_message"}]
            if not self.seen and not self.query.source_type
            else []
        )
        if self.whole:
            form, reasons = "whole", []
        elif self.started:
            form, reasons = "uncertain", objects
        elif self.references.total:
            form, reasons = "reference_only", objects
        elif self.deleted:
            form, reasons = "deleted", objects + others
        else:
            reasons = objects + others + deletions + unknown_type
            form = "uncertain" if reasons else "absent"
        result: dict[str, Any] = {"form": form, "ref": self.ref}
        if reasons:
            result["reasons"] = reasons
        result |= {
            "places": self.places,
            "places_total": self.places_total,
            "references": self.references.view()
            | ({"exact": False} if self.own_cut and self.missed else {}),
        }
        if self.other_type.total:
            result["same_id_other_type"] = {
                "total": self.other_type.total,
                "items": self.other_type.items,
            }
        return result


# --- Элемент объекта -----------------------------------------------------------------------------


def _object_parts(item: _Element) -> Iterator[tuple[str, list[_Element]]]:
    """Свойства и таблицы объекта: поля поиска лежат в собственной ссылке (БСП:752-788)."""
    if item.tag == "Ссылка":
        for child in item.children:
            if child.tag in _PROPERTIES | _TABLES:
                yield "search", [child]
        return
    own = item.child("Ссылка")
    if own is not None:
        for child in own.children:
            if child.tag in _PROPERTIES | _TABLES:
                yield "search", [own, child]
    for child in item.children:
        if child.tag in _PROPERTIES:
            yield "body", [child]
        elif child.tag in _TABLES:
            yield "table", [child]


def _search_fields(link: _Element | None) -> dict[str, Any]:
    """Поля, переданные в ссылке объекта, с состоянием: отдельно от страницы реквизитов."""
    fields = [chain[-1] for _part, chain in _object_parts(link)] if link is not None else []
    rows = [_state_row("search", field) for field in fields[:_SEARCH_FIELDS_LIMIT]]
    for row in rows:
        del row["part"]
    note = {"note": _SEARCH_NOTE} if fields else {}
    return {"items": rows, "total": len(fields), **note}


def _find(item: _Element, name: PropertyName) -> Iterator[tuple[str, list[_Element]]]:
    leaf = name.name.casefold()
    table = name.table.casefold() if name.table else None
    for part, chain in _object_parts(item):
        found = chain[-1]
        if found.tag in _TABLES:
            if found.name.casefold() == (table or leaf) and (table or name.parameter is not True):
                yield "table", chain
        elif (
            table is None
            and found.name.casefold() == leaf
            and (name.parameter is None or name.parameter == (found.tag == "ЗначениеПараметра"))
        ):
            yield part, chain


def _form(item: _Element) -> str:
    """Форма записи верхнего уровня: недочитанная — не «целиком»."""
    if not item.closed:
        return "uncertain"
    return "record_set" if item.tag == "НаборЗаписейРегистра" else "whole"


def _unread(item: _Element) -> str:
    """Почему содержимое элемента нельзя считать прочитанным; пустая строка — можно.

    На незнакомом элементе читатель БСП бросает чтение (БСП:7820-7824, 8064-8069, 8885-8889),
    а что в нём лежит, файл не объясняет.
    """
    if not item.closed:
        return "not_read_to_end"
    known = _KNOWN_CHILDREN.get(item.tag)
    if known is not None:
        for child in item.children:
            if child.tag not in known:
                return f"unknown_element: {child.tag}"
    return ""


def _remember[T](keys: set[T], key: T, limit: int) -> bool:
    """Запоминает ключ; `False` — ключ новый, а предел уже достигнут."""
    if key not in keys and len(keys) >= limit:
        return False
    keys.add(key)
    return True


def cut(name: str, values: Sequence[Any], limit: int) -> dict[str, Any]:
    """Поле со списком не длиннее предела; длиннее — рядом полное число `<поле>_total`."""
    shown = {name: list(values[:limit])}
    return shown | ({f"{name}_total": len(values)} if len(values) > limit else {})


def _place_unread(item: _Element) -> str:
    """То же для места с реквизитами: поля поиска объекта лежат в его собственной ссылке."""
    own = item.child("Ссылка") if item.tag == "Объект" else None
    return _unread(item) or (_unread(own) if own is not None else "")


def _value_child(item: _Element) -> _Element | None:
    """Последнее значение: читатель БСП присваивает их по очереди, нулевой номер — пропускает
    (БСП:7731-7826)."""
    zero = None
    for child in reversed(item.children):
        if child.tag in _NUMBERS and _number_key(child.tag, child.text) is None:
            zero = zero or child
        elif child.tag in _VALUE_CHILDREN:
            return child
    return zero


_VALUE_KINDS = {
    "Значение": "plain",
    "Ссылка": "reference",
    "Нпп": "number",
    "ГНпп": "number",
    "Выражение": "expression",
}


def _state(item: _Element) -> dict[str, Any]:
    """`value`, `empty` или, если элемент не дочитан либо не понят, `uncertain`.

    Пробелы — значение: БСП читает строку свойства без обрезки (БСП:7736, БСП:4345-4353).
    """
    value = _value_child(item)
    reason = _unread(item) or (_unread(value) if value is not None else "")
    if reason:
        return {"state": "uncertain", "reason": reason}
    if value is None or value.tag == "Пусто":
        return {"state": "empty"}
    if value.tag in ("Значение", "Выражение") and not value.length:
        return {"state": "empty"}
    if value.tag in _NUMBERS and _number_key(value.tag, value.text) is None:
        return {"state": "empty"}
    return {"state": "value", "kind": _VALUE_KINDS[value.tag]}


def _found_state(item: _Element, name: PropertyName) -> dict[str, Any]:
    return _table_state(item, name) if item.tag in _TABLES else _state(item)


def _rows(item: _Element) -> int:
    """Строк в таблице или наборе записей."""
    if item.tag == "НаборЗаписейРегистра":
        holder = item.child("СтрокиНабораЗаписей")
        return sum(c.tag == "Объект" for c in holder.children) if holder is not None else 0
    return sum(child.tag == "Запись" for child in item.children)


def _state_row(part: str, item: _Element) -> dict[str, Any]:
    row: dict[str, Any] = {"name": item.name, "part": part, "line": item.line}
    if item.tag in _TABLES:
        row["rows"] = _rows(item)
        if reason := _unread(item):
            row |= {"state": "uncertain", "reason": reason}
        return row
    if item.tag == "ЗначениеПараметра":
        row["parameter"] = True
    return row | _state(item)


def _row_state(row: _Element, leaf: str, parameter: bool | None) -> tuple[str, int, str]:
    """Состояние реквизита в строке таблицы, строка файла и причина сомнения."""
    if reason := _unread(row):
        return "uncertain", row.line, reason
    fields, parameters = [], []
    for child in row.children:
        if child.tag == "ЗначениеПараметра":
            if child.name.casefold() == leaf:
                parameters.append(child)
        elif (child.name or child.tag).casefold() == leaf and child.tag in _SUBCONTO | _PROPERTIES:
            fields.append(child)
    found = parameters if parameter else fields if parameter is False else fields or parameters
    if not found:
        return "missing", row.line, ""
    item = found[-1]
    if item.tag in _SUBCONTO:
        return "value", item.line, ""
    state = _state(item)
    return state["state"], item.line, state.get("reason", "")


def _table_state(item: _Element, name: PropertyName) -> dict[str, Any]:
    """Реквизит табличной части: число строк и счёт состояний; сама таблица — число строк."""
    rows = [child for child in item.children if child.tag == "Запись"]
    result: dict[str, Any] = {"rows": len(rows)}
    if not item.closed:
        result["complete"] = False
    # Таблица не дочитана или не понята: счёт известных строк верен, итог по реквизиту — нет.
    reason = _unread(item)
    doubt = {"state": "uncertain", "reason": reason} if reason else {}
    if not name.table:
        return result | {"kind": "table", "state": "value" if rows else "empty"} | doubt
    counts: dict[str, int] = {}
    lines: dict[str, int] = {}
    leaf = name.name.casefold()
    for row in rows:
        state, line, why = _row_state(row, leaf, name.parameter)
        reason = reason or why
        counts[state] = counts.get(state, 0) + 1
        lines.setdefault(state, line)
    if reason:
        result["reason"] = reason
    result["states"] = counts
    if rows:
        result["first_lines"] = lines
    state = next(iter(counts)) if len(counts) == 1 else "mixed" if counts else "empty"
    return result | {"state": state} | doubt


# --- Вход ----------------------------------------------------------------------------------------


def _refuse_doctype(*_args: Any) -> None:
    raise MessageFormatError(
        "В файле есть DOCTYPE: сообщение обмена его не содержит, файл не читается,"
        " внешние сущности не раскрываются"
    )


def _require_root(tag: str, raw: str, attrs: dict[str, str]) -> None:
    if tag == ROOT:
        return
    prefix, colon, _ = raw.rpartition(":")
    namespace = attrs.get(f"xmlns:{prefix}" if colon else "xmlns", "")
    if tag in ("ПравилаОбмена", "ПравилаРегистрации"):
        reason = "это файл правил, а не сообщение обмена: откройте его rules_open"
    elif tag == "Message" and "v8.1c.ru/messages" not in namespace:
        reason = (
            "это сообщение обмена через универсальный формат: message_read читает только"
            " сообщения КД 2 («ФайлОбмена»). Правила такого обмена открывает ed_open"
        )
    elif tag == "Message":
        reason = "это сообщение плана обмена платформы, а не КД 2"
    else:
        reason = "сообщение КД 2 начинается с корня «ФайлОбмена»"
    raise MessageFormatError(f"Корень файла — «{tag[:100]}»: {reason}")


def _check_head(stream: BinaryIO) -> None:
    stream.seek(0)
    head = stream.read(4)
    stream.seek(0)
    if not head:
        raise MessageFormatError("Файл пустой: сообщения в нём нет")
    if head.startswith(b"PK"):
        raise MessageFormatError(
            "Это архив ZIP, а не XML: распакуйте его и передайте файл сообщения."
            " Комплект правил в ZIP открывает rules_open после распаковки"
        )


def read_message(stream: BinaryIO, query: ObjectQuery | None = None) -> MessageData:
    """Читает сообщение из потока с произвольным доступом.

    Один проход, если правила стоят раньше данных и на записи нужного типа нет ссылок номером. Иначе
    файл читается ещё раз: за правилами — один проход, за номерами — два (какие записи с ними есть,
    затем ответ). Все номера сразу в памяти не держим: в большом файле их миллионы.
    """
    _check_head(stream)
    current = _Pass(query, None)
    current.run(stream)
    if query is None:
        return current.data()

    def again(*options: Any) -> _Pass:
        stream.seek(0)
        repeated = _Pass(query, current.rules, *options)
        # Без правил (они стояли после данных) возможных номеров было больше, чем на самом деле.
        repeated.wanted_cut = bool(options) and current.wanted_cut
        repeated.run(stream)
        return repeated

    if current.late_rules:
        current = again()
    if current.wanted_numbers:
        needed = frozenset(current.wanted_numbers | current.own_numbers)
        current = again(needed)
        current = again(needed, current.found_numbers)
    return current.data()


def read_header(stream: BinaryIO) -> dict[str, str]:
    """Атрибуты корня — стороны и идентификатор правил — без чтения всего файла."""

    class Done(Exception):
        pass

    header: dict[str, str] = {}

    def start(raw: str, attrs: dict[str, str]) -> None:
        _require_root(_local(raw), raw, attrs)
        header.update({name: value.strip() for name, value in attrs.items()})
        raise Done

    _check_head(stream)
    parser = expat.ParserCreate()
    parser.StartElementHandler = start
    parser.StartDoctypeDeclHandler = _refuse_doctype
    try:
        while chunk := stream.read(_CHUNK):
            parser.Parse(chunk, False)
        parser.Parse(b"", True)
    except (Done, expat.ExpatError):
        pass
    finally:
        stream.seek(0)
    return header
