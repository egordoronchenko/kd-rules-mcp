"""Запросы сверки по ПКО правил КД 2: реквизиты шапки, ключ, перевод перечислений (Р6, Р9)."""

from collections.abc import Iterator
from dataclasses import dataclass, field

from kd_rules_mcp.authoring.edits import find_rule
from kd_rules_mcp.kd2.lookup import RulesIndex, index_rules, rule_for
from kd_rules_mcp.kd2.model import ExchangeRules, Node
from kd_rules_mcp.live.codegen.compare import REFERENCE_KINDS
from kd_rules_mcp.live.codegen.registration import _IDENT
from kd_rules_mcp.live.compare import EnumRule, EnumRules
from kd_rules_mcp.validation.address import side_name
from kd_rules_mcp.validation.call_graph import PKO_HANDLERS, PKS_HANDLERS
from kd_rules_mcp.validation.pks_export import NESTED_GROUP, export_kind, nested_groups
from kd_rules_mcp.validation.search import _is_search
from kd_rules_mcp.validation.structure import SOURCE, TARGET, is_plain_group

REF_KEY = "Ссылка"
_ENUM_REF = "ПеречислениеСсылка."
_ENUM = "Перечисление."
# Настройки ПКС, от которых зависит записанное значение: разные — это разные правила.
_SETTINGS = ("КодПравилаКонвертации", "ПриводитьКДлине", "НеЗамещать")
# У простой группировки исполняются только они: события строки — в цикле коллекции, до которого
# её выгрузка не доходит (БСП:11079–11118, 11174–11212, 11322–11398).
_GROUP_HANDLERS = ("ПередОбработкойВыгрузки", "ПослеОбработкиВыгрузки")
# Флаги ПКО, при которых расхождение может быть не ошибкой обмена, а поведением правила.
_PKO_FLAGS = {
    "НеЗамещать": "у существующих объектов приёмника значения не обновляются",
    "НеЗамещатьОбъектСозданныйВИнформационнойБазеПриемнике": (
        "объекты, созданные в приёмнике, не обновляются"
    ),
    "НеСоздаватьЕслиНеНайден": "ненайденные объекты в приёмнике не создаются",
    "ПродолжитьПоискПоПолямПоискаЕслиПоИдентификаторуНеНашли": (
        "объект, найденный по полям поиска, имеет в приёмнике другой UUID: при ключе «Ссылка» "
        "он будет и в only_source, и в only_target; для таких передайте key — свойства поиска, "
        "UUID тогда сверяется как поле «Ссылка»"
    ),
}


@dataclass(slots=True)
class PkoQueries:
    """Готовые запросы и всё, что по правилу не сверяется."""

    source: str
    target: str
    key: list[str]
    skipped: list[dict[str, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    enums: dict[str, EnumRules] = field(default_factory=dict)
    lost_search: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _Property:
    """ПКС шапки: что пишет и почему не сверяется (`reason` пуст — сверяется)."""

    node: Node
    source: str
    target: str
    reason: str
    search: bool

    @property
    def label(self) -> str:
        return (
            self.target
            or self.source
            or _text(self.node, "Наименование")
            or _text(self.node, "Код")
        )

    @property
    def writes(self) -> bool:
        """Правило заполняет реквизит приёмника (отключённое, параметр и служебное — нет)."""
        ignored = ("disabled", "parameter", "table", "special")
        return bool(self.target) and self.reason not in ignored


def _on(node: Node, name: str) -> bool:
    return node.values.get(name) is True


def _text(node: Node, name: str) -> str:
    return str(node.values.get(name) or "").strip()


def _table(name: str, side: str) -> str:
    kind, dot, rest = name.partition("Ссылка.")
    if not dot or kind not in REFERENCE_KINDS or _IDENT.fullmatch(rest) is None:
        raise ValueError(
            f"{side} ПКО — «{name}»: по правилу сверяются только ссылочные объекты; "
            "передайте source_query и target_query"
        )
    return f"{kind}.{rest}"


def _reason(item: Node, source: str, target: str) -> str:
    # Такая ПКС пишет `ЗначениеПараметра`, а не реквизит (БСП:12064-12074), кроме простого типа:
    # упрощённая выгрузка пишет реквизит и до параметра не доходит (БСП:5474-5480, 12197-12244).
    kind = export_kind(item)
    if kind == "parameter":
        return "parameter"
    if kind != "field":
        return "special"
    if any(_text(item, handler) for handler in PKS_HANDLERS):
        return "handler"
    if not target:
        return "no_target"
    if not source or _on(item, "ПолучитьИзВходящихДанных"):
        return "no_source"
    if _IDENT.fullmatch(source) is None or _IDENT.fullmatch(target) is None:
        return "complex_name"
    return ""


def _header(items: list[Node], forced: str = "", nested: bool = False) -> Iterator[_Property]:
    """ПКС шапки; простая группировка раскрывается, коллекция — одна запись `table`."""
    for item in items:
        # Пробелы справа БСП у имени снимает (БСП:4260-4264).
        source, target = (side_name(item, side).rstrip() for side in (SOURCE, TARGET))
        reason = "disabled" if item.attrs.get("Отключить") is True else forced
        if item.tag != "Группа":
            # `Обязательное` ведёт в ту же таблицу поиска, что и `Поиск` (БСП:5344–5350). Группа
            # читается без неё: её свойства в поиск не входят (БСП:5331).
            search = _is_search(item) and not nested
            own = _reason(item, source, target)
            # Обработчик группы не делает параметр или служебную ПКС записью в реквизит.
            if reason == "handler" and own in ("parameter", "special"):
                reason = own
            yield _Property(item, source, target, reason or own, search)
            continue
        if not reason and export_kind(item) != "group":
            reason = "special"
        if not is_plain_group(item):
            yield _Property(item, source, target, reason or "table", False)
        else:
            if not reason and any(_text(item, handler) for handler in _GROUP_HANDLERS):
                reason = "handler"
            yield from _header(item.items, reason, True)


def _single_writer(properties: list[_Property]) -> list[_Property]:
    """Один приёмник пишут разные ПКС — итог зависит от порядка и обработчиков: не сверяется.

    Одинаковые ПКС (тот же источник и настройки, без обработчиков) — одна.
    """
    writers: dict[str, set[tuple[str, ...]]] = {}
    for item in properties:
        if item.writes:
            same = (item.source.casefold(), item.reason, *(_text(item.node, n) for n in _SETTINGS))
            writers.setdefault(item.target.casefold(), set()).add(same)
    result: list[_Property] = []
    seen: dict[str, _Property] = {}
    for item in properties:
        name = item.target.casefold()
        if not item.reason:
            if len(writers[name]) > 1:
                item.reason = "several_rules"
            elif name in seen:
                seen[name].search |= item.search
                continue
            seen[name] = item
        result.append(item)
    return result


def pko_queries(
    rules: ExchangeRules,
    code: str,
    source_where: str | None,
    target_where: str | None,
    key: list[str] | None = None,
) -> PkoQueries:
    """Два запроса с псевдонимами — именами приёмника. Отбор — по таблице `Т`."""
    pko = find_rule(rules, "pko", code)
    nested = nested_groups(rules)
    if nested:
        raise ValueError(
            f"{nested[0]}: {NESTED_GROUP}; по таким правилам сверять нельзя: "
            "передайте source_query и target_query"
        )
    tables = (
        _table(_text(pko, SOURCE), "Источник"),
        _table(_text(pko, TARGET), "Приёмник"),
    )
    listed = pko.child("Свойства")
    properties = _single_writer(list(_header(listed.items if listed else [])))
    compared = [
        item
        for item in properties
        if not item.reason and item.target.casefold() != REF_KEY.casefold()
    ]
    result = PkoQueries("", "", list(key or []))
    result.skipped = [
        {"property": item.label, "reason": item.reason} for item in properties if item.reason
    ]
    search = [item for item in properties if item.search]
    lost = _lost_labels(search)
    synchronized = _on(pko, "СинхронизироватьПоИдентификатору")
    if not result.key:
        if synchronized:
            result.key = [REF_KEY]
        else:
            result.key = [item.target for item in search if not item.reason]
            if lost and result.key:
                result.lost_search = lost
                result.notes.append(
                    f"ключ неполный: свойства поиска не сверяются: {', '.join(lost)}; "
                    "повторы ключа могут быть ложными"
                )
    index = index_rules(rules)
    implicit = _implicit_enums(index)
    result.enums = {
        item.target.casefold(): _column_enums(index, item, implicit) for item in compared
    }
    if not result.key:
        raise ValueError(
            f"у ПКО «{code}» нет ни синхронизации по идентификатору, ни свойств поиска, "
            "которые можно сверить: передайте source_query и target_query"
        )
    # Без синхронизации по идентификатору UUID у сторон свои, сверять их нечего. С ней ссылка
    # читается и при другом ключе: иначе чужой объект с тем же кодом сошёл бы за пришедший.
    by_ref = synchronized or REF_KEY.casefold() in {name.casefold() for name in result.key}
    pairs = [(REF_KEY, REF_KEY)] if by_ref else []
    pairs += [(item.source, item.target) for item in compared]
    result.source, result.target = (
        "ВЫБРАТЬ "
        + ", ".join(f"Т.{pair[side]} КАК {pair[1]}" for pair in pairs)
        + f" ИЗ {table} КАК Т"
        + (f" ГДЕ {where}" if where else "")
        for side, (table, where) in enumerate(
            zip(tables, (source_where, target_where), strict=True)
        )
    )
    if _text(rules.root, "ПередКонвертациейОбъекта"):
        result.notes.append(
            "глобальный обработчик ПередКонвертациейОбъекта исполняется для каждого значения "
            "по правилу и может его заменить (БСП:493–533)"
        )
    result.notes += _notes(pko, compared, result.skipped)
    return result


def _notes(pko: Node, compared: list[_Property], skipped: list[dict[str, str]]) -> list[str]:
    """Чем правило само объясняет расхождения."""
    notes = []
    handlers = [name for name in PKO_HANDLERS if _text(pko, name)]
    if handlers:
        notes.append(f"обработчики ПКО могут менять значения: {', '.join(handlers)}")
    if _text(pko, "ПоследовательностьПолейПоиска"):
        notes.append("поля поиска задаёт обработчик ПоследовательностьПолейПоиска")
    notes += [f"{name}: {text}" for name, text in _PKO_FLAGS.items() if _on(pko, name)]
    kept = [item.target for item in compared if _on(item.node, "НеЗамещать")]
    if kept:
        notes.append(f"НеЗамещать: у найденных объектов не обновляются {', '.join(kept)}")
    cut = [item.target for item in compared if item.node.values.get("ПриводитьКДлине")]
    if cut:
        notes.append(f"ПриводитьКДлине меняет значение: {', '.join(cut)}")
    if skipped:
        notes.append(f"не сверялось свойств: {len(skipped)}, см. skipped")
    return notes


def _lost_labels(search: list[_Property]) -> list[str]:
    """Метки поиска вне ключа. `disabled` и `parameter` в поиск приёмника не входят."""
    found: list[str] = []
    seen: set[str] = set()
    for item in search:
        if not item.reason or item.reason in ("disabled", "parameter"):
            continue
        if item.label in seen:
            continue
        seen.add(item.label)
        found.append(item.label)
    return found


def _enum_type(source: str) -> str:
    """Тип ячейки сверки `Перечисление.Имя` из `Источник` ПКО."""
    text = source.strip()
    if text.casefold().startswith(_ENUM_REF.casefold()):
        return _ENUM + text[len(_ENUM_REF) :]
    return text


def _enum_rule(pko: Node) -> EnumRule:
    """ПКЗ одного ПКО; повтор значения — последний (`Значения.Вставить`, БСП:5557)."""
    values: dict[str, str] = {}
    listed = pko.child("Значения")
    for item in listed.walk() if listed is not None else []:
        source = _text(item, SOURCE)
        if source:
            values[source.casefold()] = _text(item, TARGET)
    target = _text(pko, TARGET)
    return EnumRule(
        values=values,
        to_enum=_ENUM_REF in target,
        source_type=_enum_type(_text(pko, SOURCE)),
        handler=bool(_text(pko, "ПередВыгрузкой")),
    )


def _implicit_enums(index: RulesIndex) -> dict[str, EnumRule]:
    """Последнее ПКО каждого перечисления: ключ — `Перечисление.Имя` в `casefold()`."""
    found: dict[str, EnumRule] = {}
    prefix = _ENUM_REF.casefold()
    for source, pko in index.by_source.items():
        if source.startswith(prefix):
            found[_enum_type(source).casefold()] = _enum_rule(pko)
    return found


def _column_enums(index: RulesIndex, item: _Property, implicit: dict[str, EnumRule]) -> EnumRules:
    """Правило колонки: код ПКС без краевых пробелов или неявный выбор по типу значения."""
    code = _text(item.node, "КодПравилаКонвертации")
    if code:
        found = rule_for(index, code, "")
        return EnumRules(True, _enum_rule(found[0]) if found is not None else None, {})
    return EnumRules(False, None, implicit)
