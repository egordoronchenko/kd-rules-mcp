"""Запросы сверки по ПКО правил КД 2: реквизиты шапки, ключ, перевод перечислений (Р6, Р9)."""

from dataclasses import dataclass, field

from kd_rules_mcp.authoring.edits import find_rule
from kd_rules_mcp.kd2.lookup import index_rules
from kd_rules_mcp.kd2.model import ExchangeRules, Node
from kd_rules_mcp.live.compare import EnumRules
from kd_rules_mcp.live.link_rules import HiddenColumn, LinkBuilder
from kd_rules_mcp.live.related import ColumnLink
from kd_rules_mcp.live.rule_columns import (
    Property,
    column_enums,
    enabled,
    implicit_enums,
    properties_of,
    reference_table,
    single_writer,
    text,
)
from kd_rules_mcp.validation.call_graph import PKO_HANDLERS
from kd_rules_mcp.validation.pks_export import NESTED_GROUP, nested_groups
from kd_rules_mcp.validation.structure import SOURCE, TARGET

REF_KEY = "Ссылка"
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
    links: dict[str, ColumnLink] = field(default_factory=dict)
    """Колонка в `casefold()` → правило связанного объекта."""
    hidden: list[HiddenColumn] = field(default_factory=list)
    """Служебные колонки: они только в запросах, в ответ не выходят."""
    plain: tuple[str, str] | None = None
    """Те же запросы без служебных колонок: на случай, если база их не приняла."""
    # Только при сверке строк табличной части (`compare_tables.table_queries`).
    table: str = ""
    row_key: list[str] | None = None
    owner: str = ""
    same_owner: bool = False
    doubts: list[str] = field(default_factory=list)


def pko_tables(rules: ExchangeRules, code: str) -> tuple[str, str]:
    """Таблицы источника и приёмника ПКО: `Справочник.Имя`."""
    pko = find_rule(rules, "pko", code)
    return reference_table(text(pko, SOURCE), "Источник"), reference_table(
        text(pko, TARGET), "Приёмник"
    )


@dataclass(slots=True)
class PkoHeader:
    """Разобранная шапка ПКО: она же даёт ключ объекта строкам табличной части."""

    pko: Node
    tables: tuple[str, str]
    properties: list[Property]
    synchronized: bool

    @property
    def compared(self) -> list[Property]:
        return [
            item
            for item in self.properties
            if not item.reason and item.target.casefold() != REF_KEY.casefold()
        ]

    def key(self, code: str, result: PkoQueries) -> list[str]:
        """Ключ по правилу: ссылка или свойства поиска; потерянные свойства — в `result`."""
        if self.synchronized:
            return [REF_KEY]
        search = [item for item in self.properties if item.search]
        key, lost = [item.target for item in search if not item.reason], _lost_labels(search)
        if not key:
            raise ValueError(
                f"у ПКО «{code}» нет ни синхронизации по идентификатору, ни свойств поиска, "
                "которые можно сверить: передайте source_query и target_query"
            )
        if lost:
            result.lost_search = lost
            result.notes.append(
                f"ключ неполный: свойства поиска не сверяются: {', '.join(lost)}; "
                "повторы ключа могут быть ложными"
            )
        return key


def read_header(rules: ExchangeRules, code: str) -> PkoHeader:
    pko = find_rule(rules, "pko", code)
    nested = nested_groups(rules)
    if nested:
        raise ValueError(
            f"{nested[0]}: {NESTED_GROUP}; по таким правилам сверять нельзя: "
            "передайте source_query и target_query"
        )
    listed = pko.child("Свойства")
    return PkoHeader(
        pko,
        pko_tables(rules, code),
        single_writer(list(properties_of(listed.items if listed else []))),
        enabled(pko, "СинхронизироватьПоИдентификатору"),
    )


def select_texts(
    result: PkoQueries,
    columns: list[tuple[str, str, str]],
    tables: tuple[str, str],
    wheres: tuple[str | None, str | None],
) -> None:
    """Тексты запросов: `columns` — выражение источника, приёмника и общий псевдоним."""

    def texts(shown: list[tuple[str, str, str]]) -> tuple[str, str]:
        source, target = (
            "ВЫБРАТЬ "
            + ", ".join(f"{item[side]} КАК {item[2]}" for item in shown)
            + f" ИЗ {table} КАК Т"
            + (f" ГДЕ {where}" if where else "")
            for side, (table, where) in enumerate(zip(tables, wheres, strict=True))
        )
        return source, target

    hidden = [(item.source, item.target, item.alias) for item in result.hidden]
    result.source, result.target = texts(columns + hidden)
    result.plain = texts(columns) if hidden else None


def has_global_handler(rules: ExchangeRules) -> bool:
    """`ПередКонвертациейОбъекта` исполняется перед каждым ПКО и может заменить объект."""
    return bool(text(rules.root, "ПередКонвертациейОбъекта"))


def global_notes(rules: ExchangeRules) -> list[str]:
    if not has_global_handler(rules):
        return []
    return [
        "глобальный обработчик ПередКонвертациейОбъекта исполняется для каждого значения "
        "по правилу и может его заменить (БСП:493–533)"
    ]


def skipped_view(properties: list[Property]) -> list[dict[str, str]]:
    return [{"property": item.label, "reason": item.reason} for item in properties if item.reason]


def pko_queries(
    rules: ExchangeRules,
    code: str,
    source_where: str | None,
    target_where: str | None,
    key: list[str] | None = None,
) -> PkoQueries:
    """Два запроса с псевдонимами — именами приёмника. Отбор — по таблице `Т`."""
    header = read_header(rules, code)
    compared = header.compared
    result = PkoQueries("", "", list(key or []))
    result.skipped = skipped_view(header.properties)
    result.key = result.key or header.key(code, result)
    index = index_rules(rules)
    enums = implicit_enums(index)
    names = [item.target for item in compared]
    builder = LinkBuilder(index, enums, names, handler=has_global_handler(rules))
    # Без синхронизации по идентификатору UUID у сторон свои, сверять их нечего. С ней ссылка
    # читается и при другом ключе: иначе чужой объект с тем же кодом сошёл бы за пришедший.
    by_ref = header.synchronized or REF_KEY.casefold() in {name.casefold() for name in result.key}
    columns = [(f"Т.{REF_KEY}", f"Т.{REF_KEY}", REF_KEY)] if by_ref else []
    for item in compared:
        pair = f"Т.{item.source}", f"Т.{item.target}"
        columns.append((*pair, item.target))
        result.enums[item.target.casefold()] = column_enums(index, item, enums)
        link = builder.column(item, *pair)
        if link is not None:
            result.links[item.target.casefold()] = link
    result.hidden = builder.hidden
    select_texts(result, columns, header.tables, (source_where, target_where))
    result.notes += global_notes(rules)
    result.notes += rule_notes(header.pko) + column_notes(compared, result.skipped)
    return result


def rule_notes(pko: Node) -> list[str]:
    """Чем само ПКО объясняет расхождения."""
    notes = []
    handlers = [name for name in PKO_HANDLERS if text(pko, name)]
    if handlers:
        notes.append(f"обработчики ПКО могут менять значения: {', '.join(handlers)}")
    if text(pko, "ПоследовательностьПолейПоиска"):
        notes.append("поля поиска задаёт обработчик ПоследовательностьПолейПоиска")
    return notes + [f"{name}: {why}" for name, why in _PKO_FLAGS.items() if enabled(pko, name)]


def column_notes(compared: list[Property], skipped: list[dict[str, str]]) -> list[str]:
    """Чем расхождения объясняют сами свойства."""
    notes = []
    kept = [item.target for item in compared if enabled(item.node, "НеЗамещать")]
    if kept:
        notes.append(f"НеЗамещать: у найденных объектов не обновляются {', '.join(kept)}")
    cut = [item.target for item in compared if item.node.values.get("ПриводитьКДлине")]
    if cut:
        notes.append(f"ПриводитьКДлине меняет значение: {', '.join(cut)}")
    if skipped:
        notes.append(f"не сверялось свойств: {len(skipped)}, см. skipped")
    return notes


def _lost_labels(search: list[Property]) -> list[str]:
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
