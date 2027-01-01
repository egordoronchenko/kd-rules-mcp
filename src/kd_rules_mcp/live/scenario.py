"""Файл сценария живой проверки КД 2: строгий разбор, канонический вид, утверждение.

Модуль не знает ни о базах, ни о сети. Всё, что можно отвергнуть по тексту файла, отвергается
здесь: ошибка называет путь внутри файла (`steps[3].expect.values.Код`) и причину.
"""

import datetime
import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any

from kd_rules_mcp.errors import ScenarioFormatError
from kd_rules_mcp.live.codegen.registration import _IDENT, _UUID, _canonical_reference
from kd_rules_mcp.live.compare import Cell

SUFFIX = ".scenario.json"
MAX_BYTES = 200_000
MAX_STEPS = 30
MAX_EXCHANGES = 5
MAX_ROWS = 20
RUN = "{run}"
REMINDER = "Данные сценария — только вымышленные: сервер не распознаёт персональные данные"

WHOLE = "whole"
REFERENCE = "reference_only"
FORMS = (WHOLE, REFERENCE, "absent", "deleted")
FINISHES = ("restore", "mark_deleted", "keep")
_MAX_DEPTH = 12
_MAX_DIGITS = 38
_NUMBER = re.compile(rf"-?[0-9]{{1,{_MAX_DIGITS}}}(?:\.[0-9]{{1,{_MAX_DIGITS}}})?")
_MOMENT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_BASE = re.compile(r"[^\s.]+\.[^\s.]+")
_SIMPLE_TYPES = ("Строка", "Число", "Булево", "Дата", "УникальныйИдентификатор")
_ENUM_TYPE = "ПеречислениеСсылка"
# Тип ссылки → вид таблицы: так тип значения сравнивается с типом ячейки ответа.
_REFERENCE_TYPES = {
    "СправочникСсылка": "Справочник",
    "ДокументСсылка": "Документ",
    "ПланВидовХарактеристикСсылка": "ПланВидовХарактеристик",
    "ПланСчетовСсылка": "ПланСчетов",
    "ПланВидовРасчетаСсылка": "ПланВидовРасчета",
    "ПланОбменаСсылка": "ПланОбмена",
    "БизнесПроцессСсылка": "БизнесПроцесс",
    "ЗадачаСсылка": "Задача",
    _ENUM_TYPE: "Перечисление",
}
# Эти реквизиты меняют не данные, а состояние записи: сценарий ими не управляет.
_SERVICE_ATTRIBUTES = frozenset(
    name.casefold()
    for name in (
        "Ссылка",
        "Проведен",
        "ПометкаУдаления",
        "ЭтоГруппа",
        "Предопределенный",
        "ИмяПредопределенныхДанных",
        "ВерсияДанных",
    )
)
# Имя есть у любой настоящей ссылки; у ожидаемой его нет, и совпасть случайно оно не должно.
_EXPECTED_NAME = "\x00"


@dataclass(frozen=True, slots=True)
class Value:
    """Значение реквизита: имя типа 1С и представление XML."""

    type: str
    text: str

    def spec(self) -> dict[str, str]:
        """Вид, который понимают генераторы кода (`_encode_change`)."""
        return {"type": self.type, "value": self.text}

    def view(self) -> Any:
        if self.type == "Строка":
            return self.text
        if self.type == "Булево":
            return self.text == "true"
        return self.text if self.type == "Число" else self.spec()

    def cell(self) -> Cell:
        """Ячейка для `compare_cells`: ожидаемое значение в роли источника."""
        if self.type == "Строка":
            return Cell("string", self.text.rstrip(" "))
        if self.type == "Число":
            return Cell("number", Decimal(self.text))
        if self.type == "Булево":
            return Cell("boolean", self.text)
        if self.type == "Дата":
            return Cell("date", self.text)
        if self.type == "УникальныйИдентификатор":
            return Cell("uuid", self.text)
        kind, _, name = self.type.partition(".")
        table = f"{_REFERENCE_TYPES[kind]}.{name}"
        if kind == _ENUM_TYPE:
            return Cell("enum", self.text, table)
        return Cell("ref", self.text, table, _EXPECTED_NAME)

    def with_run(self, run: str) -> "Value":
        return Value(self.type, self.text.replace(RUN, run)) if self.type == "Строка" else self


Values = Mapping[str, Value]


@dataclass(frozen=True, slots=True)
class Write:
    values: Values


@dataclass(frozen=True, slots=True)
class Exchange:
    message: str = WHOLE


@dataclass(frozen=True, slots=True)
class Compare:
    """Сверка по правилу: шапка или строки табличной части `table`."""

    table: str = ""
    row_key: tuple[str, ...] = ()

    def view(self) -> dict[str, Any]:
        """Как в файле; у сверки шапки — пусто."""
        if not self.table:
            return {}
        return {"table": self.table} | ({"row_key": list(self.row_key)} if self.row_key else {})


@dataclass(frozen=True, slots=True)
class Expect:
    rows: int | None = None
    same_object: bool = False
    values: Values = field(default_factory=dict)
    compare: Compare | None = None


Step = Write | Exchange | Expect


@dataclass(frozen=True, slots=True)
class Record:
    """Тестовая запись источника."""

    object: str
    mode: str
    ref: str | None
    marker: str
    prefix: str
    values: Values

    @property
    def new(self) -> bool:
        return self.mode == "new"


@dataclass(frozen=True, slots=True)
class TargetRecord:
    """Где и по каким реквизитам запись ищется в приёмнике."""

    object: str
    marker: str
    find: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class RulesFile:
    path: str
    pko: str


@dataclass(frozen=True, slots=True)
class Scenario:
    title: str
    plan: str
    source: str
    target: str
    record: Record
    target_record: TargetRecord
    rules: RulesFile | None
    steps: tuple[Step, ...]
    finish: str
    content_sha256: str
    approved_at: str | None
    """Дата утверждения, если оно относится к этому содержимому; иначе `None`."""
    approval_stale: bool
    """Утверждение в файле есть, но содержимое после него изменилось."""

    @property
    def approved(self) -> bool:
        return self.approved_at is not None

    @property
    def exchanges(self) -> int:
        return sum(isinstance(step, Exchange) for step in self.steps)


def reference_type(object_name: str) -> str:
    """`Справочник.Имя` → `СправочникСсылка.Имя`."""
    kind, _, name = object_name.partition(".")
    return f"{kind}Ссылка.{name}"


# --- Чтение JSON ---------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Broken:
    """Место, которое прочитано с потерей: причина называется вместе с путём."""

    reason: str


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name, value in items:
        result[name] = _Broken("поле указано дважды") if name in result else value
    return result


def _float(text: str) -> Any:
    value = float(text)
    if repr(value) != text:
        return _Broken('число прочитается с потерей: запишите {"type": "Число", "value": "…"}')
    return value


def _constant(text: str) -> Any:
    return _Broken(f"{text} — не число JSON")


def read_document(data: bytes) -> dict[str, Any]:
    """Объект JSON без потерь; повтор ключа, потеря точности и чужая кодировка — отказ."""
    if len(data) > MAX_BYTES:
        raise ScenarioFormatError("", f"файл больше {MAX_BYTES} байт")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ScenarioFormatError("", "файл не в UTF-8") from None
    try:
        raw = json.loads(
            text, object_pairs_hook=_pairs, parse_float=_float, parse_constant=_constant
        )
    except json.JSONDecodeError as error:
        raise ScenarioFormatError(
            "", f"не JSON: {error.msg}, строка {error.lineno}, позиция {error.colno}"
        ) from None
    except (RecursionError, ValueError):
        raise ScenarioFormatError(
            "", "JSON не читается: вложенность или число вне пределов"
        ) from None
    return _checked(raw)


def _checked(raw: Any) -> dict[str, Any]:
    _walk(raw, "", 0)
    if not isinstance(raw, dict):
        raise ScenarioFormatError("", "нужен объект JSON")
    return raw


def _walk(value: Any, path: str, depth: int) -> None:
    if isinstance(value, _Broken):
        raise ScenarioFormatError(path, value.reason)
    if depth > _MAX_DEPTH:
        raise ScenarioFormatError(path, "слишком глубокая вложенность")
    if isinstance(value, dict):
        for name, item in value.items():
            if not isinstance(name, str):
                raise ScenarioFormatError(path, "имя поля — не строка")
            _encodable(name, path)
            _walk(item, _join(path, name), depth + 1)
    elif isinstance(value, list):
        for number, item in enumerate(value):
            _walk(item, f"{path}[{number}]", depth + 1)
    elif isinstance(value, str):
        _encodable(value, path)
    elif value is not None and not isinstance(value, (bool, int, float)):
        raise ScenarioFormatError(path, "значение такого вида в JSON не записывается")


def _encodable(text: str, path: str) -> None:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise ScenarioFormatError(path, "строка содержит половину суррогатной пары") from None


def _join(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


# --- Канонический вид и утверждение --------------------------------------------------------------


def content_hash(document: Mapping[str, Any]) -> str:
    """SHA-256 канонического JSON без самого утверждения (design Р3)."""
    content = {name: value for name, value in document.items() if name != "approval"}
    raw = json.dumps(
        content, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def with_approval(document: Mapping[str, Any], date: str | None) -> dict[str, Any]:
    """Содержимое с новым утверждением или без него; прежнее всегда отбрасывается."""
    content = {name: value for name, value in document.items() if name != "approval"}
    if date is not None:
        content["approval"] = {"date": date, "content_sha256": content_hash(content)}
    return content


def render(document: Mapping[str, Any]) -> bytes:
    return (json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()


# --- Разбор --------------------------------------------------------------------------------------


class _Object:
    """Объект файла: каждое поле нужно взять, оставшееся неизвестно."""

    def __init__(self, raw: Any, path: str, known: tuple[str, ...]) -> None:
        if not isinstance(raw, dict):
            raise ScenarioFormatError(path, "нужен объект")
        self.raw, self.path = raw, path
        for name in raw:
            if name not in known:
                raise ScenarioFormatError(
                    self.at(name), f"неизвестное поле; можно: {', '.join(known)}"
                )

    def at(self, name: str) -> str:
        return _join(self.path, name)

    def has(self, name: str) -> bool:
        return name in self.raw

    def get(self, name: str) -> Any:
        if name not in self.raw:
            raise ScenarioFormatError(self.at(name), "поле обязательно")
        return self.raw[name]

    def text(self, name: str) -> str:
        value = self.get(name)
        if not isinstance(value, str) or not value.strip():
            raise ScenarioFormatError(self.at(name), "нужна непустая строка")
        return value

    def one_of(self, name: str, allowed: tuple[str, ...]) -> str:
        value = self.get(name)
        if value not in allowed or not isinstance(value, str):
            raise ScenarioFormatError(self.at(name), f"можно: {', '.join(allowed)}")
        return value


def _attribute(name: object, path: str) -> str:
    if not isinstance(name, str) or _IDENT.fullmatch(name) is None:
        raise ScenarioFormatError(path, "нужно имя реквизита шапки")
    return name


def _object_name(item: _Object, name: str) -> str:
    found = _canonical_reference(item.get(name))
    if found is None:
        raise ScenarioFormatError(
            item.at(name), "нужно имя ссылочного объекта, например Справочник.Имя"
        )
    return found


def _typed(raw: dict[str, Any], path: str) -> Value:
    item = _Object(raw, path, ("type", "value"))
    name, text = item.text("type"), item.get("value")
    if not isinstance(text, str):
        raise ScenarioFormatError(item.at("value"), "нужна строка — представление XML")
    kind, dot, rest = name.partition(".")
    if not dot:
        simple = next((t for t in _SIMPLE_TYPES if t.casefold() == name.casefold()), None)
        if simple is None:
            raise ScenarioFormatError(item.at("type"), f"неизвестный тип «{name}»")
        return Value(simple, _simple_text(simple, text, item.at("value")))
    table = next((t for t in _REFERENCE_TYPES if t.casefold() == kind.casefold()), None)
    if table is None or _IDENT.fullmatch(rest) is None:
        raise ScenarioFormatError(item.at("type"), f"неизвестный тип «{name}»")
    if table == _ENUM_TYPE:
        if text and _IDENT.fullmatch(text) is None:
            raise ScenarioFormatError(item.at("value"), "нужно имя значения перечисления")
        return Value(f"{table}.{rest}", text)
    if _UUID.fullmatch(text) is None:
        raise ScenarioFormatError(item.at("value"), "нужен UUID ссылки")
    return Value(f"{table}.{rest}", text.lower())


def _simple_text(kind: str, text: str, path: str) -> str:
    if kind == "Число" and _NUMBER.fullmatch(text) is None:
        raise ScenarioFormatError(path, "нужно число: цифры и точка, без экспоненты")
    if kind == "Булево" and text not in ("true", "false"):
        raise ScenarioFormatError(path, "можно: true, false")
    if kind == "УникальныйИдентификатор":
        if _UUID.fullmatch(text) is None:
            raise ScenarioFormatError(path, "нужен UUID")
        return text.lower()
    if kind == "Дата":
        try:
            if _MOMENT.fullmatch(text) is None:
                raise ValueError
            datetime.datetime.fromisoformat(text)
        except ValueError:
            raise ScenarioFormatError(path, "нужна дата ГГГГ-ММ-ДДTчч:мм:сс") from None
    return text


def _value(raw: Any, path: str) -> Value:
    if isinstance(raw, bool):  # раньше числа: bool — подкласс int
        return Value("Булево", "true" if raw else "false")
    if isinstance(raw, (int, float)):
        text = repr(raw)
        if _NUMBER.fullmatch(text) is None:
            raise ScenarioFormatError(path, "нужно число: цифры и точка, без экспоненты")
        return Value("Число", text)
    if isinstance(raw, str):
        return Value("Строка", raw)
    if isinstance(raw, dict):
        return _typed(raw, path)
    raise ScenarioFormatError(path, "нужна строка, число, булево или {type, value}")


def _values(raw: Any, path: str, *, writable: bool) -> dict[str, Value]:
    if not isinstance(raw, dict) or not raw:
        raise ScenarioFormatError(path, "нужен непустой объект «реквизит: значение»")
    result: dict[str, Value] = {}
    seen: set[str] = set()
    for name, value in raw.items():
        where = _join(path, name)
        _attribute(name, where)
        if name.casefold() in seen:
            raise ScenarioFormatError(where, "реквизит указан дважды: регистр букв не различается")
        seen.add(name.casefold())
        if writable and name.casefold() in _SERVICE_ATTRIBUTES:
            raise ScenarioFormatError(where, "этот реквизит сценарий не записывает")
        result[name] = _value(value, where)
    return result


def _lookup(values: Mapping[str, Any], name: str) -> str | None:
    """Имя реквизита так, как оно объявлено: 1С не различает регистр."""
    return next((own for own in values if own.casefold() == name.casefold()), None)


def _record(raw: Any) -> Record:
    item = _Object(raw, "record", ("object", "mode", "ref", "marker", "values"))
    name = _object_name(item, "object")
    mode = item.one_of("mode", ("reuse", "new"))
    ref = None
    if mode == "new":
        if item.has("ref"):
            raise ScenarioFormatError(item.at("ref"), "у новой записи UUID даёт прогон")
    else:
        ref = item.text("ref")
        if _UUID.fullmatch(ref) is None or not ref.replace("-", "").strip("0"):
            raise ScenarioFormatError(item.at("ref"), "нужен непустой UUID")
        ref = ref.lower()
    values = _values(item.get("values"), item.at("values"), writable=True)
    marker = _Object(item.get("marker"), item.at("marker"), ("attribute", "prefix"))
    prefix = marker.text("prefix")
    if len(prefix.strip()) < 3 or prefix != prefix.lstrip():
        raise ScenarioFormatError(
            marker.at("prefix"), "нужно не меньше трёх знаков, без пробелов в начале"
        )
    if RUN in prefix:
        raise ScenarioFormatError(marker.at("prefix"), f"{RUN} в метке нельзя: она постоянна")
    attribute = _lookup(values, _attribute(marker.get("attribute"), marker.at("attribute")))
    if attribute is None:
        raise ScenarioFormatError(marker.at("attribute"), "реквизита нет в record.values")
    _marked(values, attribute, prefix, item.at("values"))
    return Record(name, mode, ref, attribute, prefix, values)


def _marked(values: Values, attribute: str, prefix: str, path: str) -> None:
    own = _lookup(values, attribute)
    if own is None:
        return
    value = values[own]
    if value.type != "Строка" or not value.text.startswith(prefix):
        raise ScenarioFormatError(_join(path, own), f"значение не начинается с метки «{prefix}»")


def _target(raw: Any, record: Record) -> TargetRecord:
    item = _Object(raw, "target_record", ("object", "marker_attribute", "find"))
    name = _object_name(item, "object")
    marker = _attribute(item.get("marker_attribute"), item.at("marker_attribute"))
    found = item.get("find")
    if not isinstance(found, dict) or not found:
        raise ScenarioFormatError(
            item.at("find"), "нужен объект «реквизит приёмника: реквизит источника»"
        )
    find: dict[str, str] = {}
    for target, source in found.items():
        where = _join(item.at("find"), target)
        _attribute(target, where)
        if target.casefold() in _SERVICE_ATTRIBUTES:
            raise ScenarioFormatError(where, "по этому реквизиту запись не ищется")
        if _lookup(find, target) is not None:
            raise ScenarioFormatError(where, "реквизит указан дважды: регистр букв не различается")
        own = _lookup(record.values, _attribute(source, where))
        if own is None:
            raise ScenarioFormatError(where, f"реквизита «{source}» нет в record.values")
        find[target] = own
        _searchable(record.values[own], where)
    return TargetRecord(name, marker, find)


def _searchable(value: Value, path: str) -> None:
    if value.type not in ("Строка", "Число", "Дата") or value.cell().empty:
        raise ScenarioFormatError(path, "искать можно по непустой строке, числу или дате")


def _expect(raw: Any, path: str) -> Expect:
    item = _Object(raw, path, ("rows", "same_object", "values", "compare"))
    if not item.raw:
        raise ScenarioFormatError(path, "нет ни одного ожидания")
    rows = None
    if item.has("rows"):
        rows = item.get("rows")
        if type(rows) is not int or not 0 <= rows <= MAX_ROWS:
            raise ScenarioFormatError(item.at("rows"), f"нужно целое от 0 до {MAX_ROWS}")
    if item.has("same_object") and item.get("same_object") is not True:
        raise ScenarioFormatError(item.at("same_object"), "можно только true")
    compare = _compare(item.get("compare"), item.at("compare")) if item.has("compare") else None
    values = (
        _values(item.get("values"), item.at("values"), writable=False) if item.has("values") else {}
    )
    if rows == 0 and len(item.raw) > 1:
        raise ScenarioFormatError(item.at("rows"), "при нуле записей остальное проверять не на чем")
    return Expect(rows, item.has("same_object"), values, compare)


def _compare(raw: Any, path: str) -> Compare:
    item = _Object(raw, path, ("table", "row_key"))
    if not item.raw:
        return Compare()
    table, names = item.get("table") if item.has("table") else None, []
    if not isinstance(table, str) or not table.strip():
        raise ScenarioFormatError(item.at("table"), "нужно имя табличной части приёмника")
    if item.has("row_key"):
        names = item.get("row_key")
        if not isinstance(names, list) or any(
            not isinstance(n, str) or not n.strip() for n in names
        ):
            raise ScenarioFormatError(item.at("row_key"), "нужен список имён колонок")
        if len({name.strip().casefold() for name in names}) != len(names):
            raise ScenarioFormatError(item.at("row_key"), "имена повторяются")
    return Compare(table.strip(), tuple(name.strip() for name in names))


def _write(raw: Any, path: str, record: Record, target: TargetRecord) -> Write:
    values = _values(raw, path, writable=True)
    for name in values:
        if _lookup(record.values, name) is None:
            raise ScenarioFormatError(
                _join(path, name),
                "реквизита нет в record.values: вернуть его к началу будет нечем",
            )
    _marked(values, record.marker, record.prefix, path)
    searched = {name.casefold() for name in target.find.values()}
    for name, value in values.items():
        if name.casefold() in searched:
            _searchable(value, _join(path, name))
    return Write(values)


def _step(raw: Any, path: str, record: Record, target: TargetRecord) -> Step:
    item = _Object(raw, path, ("write", "exchange", "expect"))
    if len(item.raw) != 1:
        raise ScenarioFormatError(path, "в шаге должен быть один вид: write, exchange или expect")
    kind = next(iter(item.raw))
    if kind == "write":
        return _write(item.raw[kind], item.at(kind), record, target)
    if kind == "expect":
        return _expect(item.raw[kind], item.at(kind))
    inner = _Object(item.raw[kind], item.at(kind), ("message",))
    return Exchange(inner.one_of("message", FORMS) if inner.has("message") else WHOLE)


def _steps(raw: Any, record: Record, target: TargetRecord, rules: bool) -> tuple[Step, ...]:
    if not isinstance(raw, list) or not raw:
        raise ScenarioFormatError("steps", "нужен непустой список шагов")
    if len(raw) > MAX_STEPS:
        raise ScenarioFormatError("steps", f"шагов больше {MAX_STEPS}")
    steps: list[Step] = []
    exchanges = 0
    for number, item in enumerate(raw):
        path = f"steps[{number}]"
        step = _step(item, path, record, target)
        if isinstance(step, Exchange):
            exchanges += 1
            if exchanges > MAX_EXCHANGES:
                raise ScenarioFormatError(path, f"обменов больше {MAX_EXCHANGES}")
        elif isinstance(step, Expect):
            if step.same_object and not exchanges:
                raise ScenarioFormatError(
                    f"{path}.expect.same_object", "до первого обмена сравнивать не с чем"
                )
            if step.compare is not None and not rules:
                raise ScenarioFormatError(f"{path}.expect.compare", "нужен раздел rules")
        steps.append(step)
    if not any(isinstance(step, Expect) for step in steps):
        raise ScenarioFormatError(
            "steps", "нет ни одного expect: такой прогон ничего не доказывает"
        )
    if not exchanges:
        raise ScenarioFormatError("steps", "нет ни одного exchange: проверять нечего")
    return tuple(steps)


def _unique_per_run(scenario: Scenario) -> None:
    """Одна из колонок поиска новой записи во всех её значениях несёт номер прогона."""
    for own in scenario.target_record.find.values():
        if all(RUN in value.text for value in planned_values(scenario, own)):
            return
    raise ScenarioFormatError(
        "target_record.find",
        f"у новой записи хотя бы один реквизит поиска содержит {RUN} и в record.values, и во всех "
        "write: иначе найдётся запись прошлого прогона",
    )


def _rules(raw: Any) -> RulesFile:
    item = _Object(raw, "rules", ("path", "pko"))
    path = item.text("path").replace("\\", "/")
    if path.startswith("/") or re.match(r"[A-Za-z]:", path):
        raise ScenarioFormatError(
            item.at("path"), "путь задаётся от файла сценария: на другой машине папка другая"
        )
    return RulesFile(path, item.text("pko"))


def _base(item: _Object, name: str) -> str:
    value = item.get(name)
    if not isinstance(value, str) or _BASE.fullmatch(value) is None:
        raise ScenarioFormatError(item.at(name), "база задаётся как <проект>.<база>")
    return value


def _approval(raw: Any) -> tuple[str, str]:
    item = _Object(raw, "approval", ("date", "content_sha256"))
    date, digest = item.text("date"), item.text("content_sha256")
    try:
        if datetime.date.fromisoformat(date).isoformat() != date:
            raise ValueError
    except ValueError:
        raise ScenarioFormatError(item.at("date"), "нужна дата ГГГГ-ММ-ДД") from None
    if _SHA256.fullmatch(digest) is None:
        raise ScenarioFormatError(item.at("content_sha256"), "нужен SHA-256, строчные буквы")
    return date, digest


def parse_scenario(document: Any) -> Scenario:
    """Модель сценария; любое нарушение — `ScenarioFormatError` с путём."""
    document = _checked(document)
    item = _Object(
        document,
        "",
        (
            "version",
            "title",
            "plan",
            "source",
            "target",
            "record",
            "target_record",
            "rules",
            "steps",
            "finish",
            "approval",
        ),
    )
    version = item.get("version")
    if type(version) is not int or version != 1:
        raise ScenarioFormatError("version", "поддерживается версия 1")
    title = item.text("title")
    plan = item.get("plan")
    if not isinstance(plan, str) or _IDENT.fullmatch(plan) is None:
        raise ScenarioFormatError("plan", "нужно имя плана обмена")
    source, target = _base(item, "source"), _base(item, "target")
    if source == target:
        raise ScenarioFormatError("target", "источник и приёмник — одна база")
    record = _record(item.get("record"))
    target_record = _target(item.get("target_record"), record)
    rules = _rules(item.get("rules")) if item.has("rules") else None
    steps = _steps(item.get("steps"), record, target_record, rules is not None)
    finish = (
        item.one_of("finish", FINISHES) if item.has("finish") or not record.new else "mark_deleted"
    )
    if finish == "restore" and record.new:
        raise ScenarioFormatError("finish", "restore — только для постоянной записи (reuse)")
    if not record.new:
        _no_run(item.raw, "")
    digest = content_hash(document)
    approval = _approval(item.get("approval")) if item.has("approval") else None
    approved = approval is not None and approval[1] == digest
    scenario = Scenario(
        title,
        plan,
        source,
        target,
        record,
        target_record,
        rules,
        steps,
        finish,
        digest,
        approval[0] if approval is not None and approved else None,
        approval is not None and not approved,
    )
    if record.new:
        _unique_per_run(scenario)
    return scenario


def _no_run(raw: dict[str, Any], path: str) -> None:
    """`{run}` у постоянной записи остался бы в базе буквально."""

    def visit(value: Any, where: str) -> None:
        if isinstance(value, str) and RUN in value:
            raise ScenarioFormatError(where, f"{RUN} — только для новой записи (new)")
        if isinstance(value, dict):
            for name, item in value.items():
                visit(item, _join(where, name))
        elif isinstance(value, list):
            for number, item in enumerate(value):
                visit(item, f"{where}[{number}]")

    visit(raw["record"], _join(path, "record"))
    visit(raw["steps"], _join(path, "steps"))


def load_scenario(data: bytes) -> tuple[dict[str, Any], Scenario]:
    document = read_document(data)
    return document, parse_scenario(document)


def planned_values(scenario: Scenario, attribute: str) -> list[Value]:
    """Все значения реквизита источника, которые запишет прогон, без повторов."""
    found: list[Value] = []
    sources: list[Values] = [scenario.record.values]
    sources += [step.values for step in scenario.steps if isinstance(step, Write)]
    for values in sources:
        own = _lookup(values, attribute)
        if own is not None and values[own] not in found:
            found.append(values[own])
    return found


def expected_attributes(scenario: Scenario) -> list[str]:
    """Реквизиты приёмника, которые читает прогон: метка, поиск и все ожидания."""
    names = [scenario.target_record.marker, *scenario.target_record.find]
    for step in scenario.steps:
        if isinstance(step, Expect):
            names += step.values
    result: list[str] = []
    for name in names:
        if name.casefold() not in {own.casefold() for own in result}:
            result.append(name)
    return result


def substitute(scenario: Scenario, run: str) -> Scenario:
    """Сценарий с номером прогона вместо `{run}`; у `reuse` — без изменений."""
    if not scenario.record.new:
        return scenario

    def fill(values: Values) -> dict[str, Value]:
        return {name: value.with_run(run) for name, value in values.items()}

    def step(item: Step) -> Step:
        return item if isinstance(item, Exchange) else replace(item, values=fill(item.values))

    return replace(
        scenario,
        record=replace(scenario.record, values=fill(scenario.record.values)),
        steps=tuple(step(item) for item in scenario.steps),
    )
