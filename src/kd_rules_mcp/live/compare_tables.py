"""Запросы сверки строк табличной части по группе ПКО (design Р1, Р2, Р4)."""

import re

from kd_rules_mcp.kd2.lookup import index_rules
from kd_rules_mcp.kd2.model import ExchangeRules, Node
from kd_rules_mcp.live.codegen.registration import _IDENT
from kd_rules_mcp.live.compare_rules import (
    REF_KEY,
    PkoHeader,
    PkoQueries,
    column_notes,
    global_notes,
    has_global_handler,
    read_header,
    rule_notes,
    select_texts,
    skipped_view,
)
from kd_rules_mcp.live.link_rules import LinkBuilder
from kd_rules_mcp.live.rule_columns import (
    Property,
    column_enums,
    enabled,
    implicit_enums,
    properties_of,
    single_writer,
    text,
)
from kd_rules_mcp.validation.address import side_kind, side_name
from kd_rules_mcp.validation.call_graph import PKO_HANDLERS, handler_code
from kd_rules_mcp.validation.pks_export import export_kind
from kd_rules_mcp.validation.structure import SOURCE, TARGET, is_plain_group

_TABLE = "ТабличнаяЧасть"
LINE_NUMBER = "НомерСтроки"
_OBJECT = "Объект_"
_ADVICE = "передайте source_query и target_query"
# События группы: любое может подменить, отсеять или дополнить строки (БСП:11079–11420).
_HANDLERS = (
    "ПередОбработкойВыгрузки",
    "ПередВыгрузкой",
    "ПриВыгрузке",
    "ПослеВыгрузки",
    "ПослеОбработкиВыгрузки",
)
# События конвертации, которые исполняются для каждого объекта (БСП:501, 9778, 10532, 12776, 12815).
_OBJECT_EVENTS = (
    "ПередВыгрузкойОбъекта",
    "ПередКонвертациейОбъекта",
    "ПослеВыгрузкиОбъекта",
    "ПередЗагрузкойОбъекта",
    "ПослеЗагрузкиОбъекта",
)


def _named(name: str, listed: list[str]) -> bool:
    return name.casefold() in {item.casefold() for item in listed}


def _tables(pko: Node) -> list[Node]:
    """Группы ПКО, которые пишут табличную часть приёмника."""
    listed = pko.child("Свойства")
    return [
        item
        for item in (listed.items if listed is not None else [])
        if item.is_group and not is_plain_group(item) and side_kind(item, TARGET) == _TABLE
    ]


def _target(group: Node) -> str:
    return side_name(group, TARGET).rstrip()


def _group(pko: Node, code: str, table: str) -> Node:
    """Одна включённая группа с этим приёмником, иначе отказ с именами групп."""
    groups = _tables(pko)
    found = [item for item in groups if _target(item).casefold() == table.casefold()]
    if not found:
        known = ", ".join(dict.fromkeys(_target(item) for item in groups)) or "нет ни одной"
        raise ValueError(f"у ПКО «{code}» нет группы табличной части «{table}»; есть: {known}")
    enabled_groups = [item for item in found if item.attrs.get("Отключить") is not True]
    if not enabled_groups:
        raise ValueError(f"группа «{table}» ПКО «{code}» отключена: обмен эти строки не передаёт")
    if len(enabled_groups) > 1:
        titles = ", ".join(f"«{_title(item)}»" for item in enabled_groups)
        raise ValueError(
            f"табличную часть «{table}» заполняют несколько групп ПКО «{code}»: {titles}; {_ADVICE}"
        )
    return enabled_groups[0]


def _title(group: Node) -> str:
    """Чем различаются группы одного приёмника: источник, наименование и код."""
    source, target = side_name(group, SOURCE).rstrip() or "—", _target(group)
    names = [name for name in (text(group, "Наименование"), text(group, "Код")) if name]
    return f"{source} → {target}" + (f" ({', '.join(names)})" if names else "")


def _source_table(group: Node, table: str) -> str:
    """Табличная часть источника, из которой обмен берёт строки (БСП:11218–11281)."""
    source, kind = side_name(group, SOURCE).rstrip(), side_kind(group, SOURCE)
    if enabled(group, "ПолучитьИзВходящихДанных"):
        raise ValueError(f"группа «{table}» получает строки из входящих данных; {_ADVICE}")
    if export_kind(group) != "group":
        raise ValueError(f"группа «{table}» выгружается как служебное свойство; {_ADVICE}")
    # Без вида и имени источника берётся таблица с именем приёмника (БСП:11271–11273).
    name = _target(group) if not kind and not source else source
    if (kind and kind != _TABLE) or (not kind and source) or _IDENT.fullmatch(name) is None:
        raise ValueError(
            f"группа «{table}»: источник «{kind or 'без вида'} {source}» — не табличная часть; "
            f"{_ADVICE}"
        )
    if _IDENT.fullmatch(_target(group)) is None:
        raise ValueError(f"группа «{table}»: имя таблицы приёмника не поддержано; {_ADVICE}")
    return name


def _object_key(header: PkoHeader, code: str, key: list[str] | None, result: PkoQueries) -> list:
    """Реквизиты шапки, по которым находится объект: `REF_KEY` или её свойства."""
    names = key or header.key(code, result)
    direct = {item.target.casefold(): item for item in header.compared}
    found: list[Property | None] = []
    for name in names:
        item = direct.get(name.casefold())
        if name.casefold() != REF_KEY.casefold() and item is None:
            known = {item.label.casefold(): item.reason for item in header.properties}
            why = known.get(name.casefold(), "нет в правиле")
            raise ValueError(f"key: реквизит шапки «{name}» по правилу не сверяется ({why})")
        found.append(None if name.casefold() == REF_KEY.casefold() else item)
    return found


def _check_row_key(row_key: list[str], columns: list[Property], group: str) -> list[str]:
    """Имена колонок ключа, как в правиле; колонка, которую правило не сверяет, — отказ."""
    direct = {item.target.casefold(): item.target for item in columns if not item.reason}
    reasons = {item.label.casefold(): item.reason for item in columns if item.reason}
    found = []
    for name in row_key:
        folded = name.casefold()
        if folded not in direct and folded == LINE_NUMBER.casefold():
            found.append(LINE_NUMBER)
            continue
        if folded not in direct:
            why = reasons.get(folded, "нет в группе")
            raise ValueError(f"row_key: колонка «{name}» таблицы «{group}» не сверяется ({why})")
        found.append(direct[folded])
    return found


def table_queries(
    rules: ExchangeRules,
    code: str,
    table: str,
    source_where: str | None,
    target_where: str | None,
    key: list[str] | None = None,
    row_key: list[str] | None = None,
) -> PkoQueries:
    """Два запроса к строкам: колонки — именами приёмника, отбор — по таблице `Т`."""
    header = read_header(rules, code)
    group = _group(header.pko, code, table)
    target_name = _target(group)
    source_name = _source_table(group, target_name)
    result = PkoQueries("", "", [], table=target_name)
    properties = single_writer(list(properties_of(group.items, nested=True)))
    compared = [item for item in properties if not item.reason]
    if not compared:
        raise ValueError(
            f"группа «{target_name}» ПКО «{code}»: нет ни одной колонки, которую можно сверить; "
            f"{_ADVICE}"
        )
    result.skipped = skipped_view(properties)
    result.row_key = _check_row_key(row_key or [], properties, target_name)
    index = index_rules(rules)
    enums = implicit_enums(index)
    names = [item.target for item in compared]
    builder = LinkBuilder(index, enums, names, handler=has_global_handler(rules))
    columns: list[tuple[str, str, str]] = []

    def add(item: Property, prefix: str, alias: str) -> None:
        pair = f"{prefix}{item.source}", f"{prefix}{item.target}"
        columns.append((*pair, alias))
        result.enums[alias.casefold()] = column_enums(index, item, enums)
        link = builder.column(item, *pair)
        if link is not None:
            result.links[alias.casefold()] = link

    # Ссылка читается всегда: по ней видно, что под одним ключом два объекта.
    columns.append((f"Т.{REF_KEY}", f"Т.{REF_KEY}", REF_KEY))
    for item in _object_key(header, code, key, result):
        if item is None:
            result.key.append(REF_KEY)
            continue
        result.key.append(_OBJECT + item.target)
        add(item, f"Т.{REF_KEY}.", _OBJECT + item.target)
    if REF_KEY not in result.key:
        result.owner, result.same_owner = REF_KEY, header.synchronized
    for item in compared:
        add(item, "Т.", item.target)
    if _named(LINE_NUMBER, result.row_key) and not _named(LINE_NUMBER, [c[2] for c in columns]):
        columns.append((f"Т.{LINE_NUMBER}", f"Т.{LINE_NUMBER}", LINE_NUMBER))
        result.notes.append(
            f"{LINE_NUMBER} в row_key: перестановка строк станет расхождением, хотя порядок "
            "обмен берёт из файла"
        )
    _unique([alias for _, _, alias in columns], target_name)
    result.hidden = builder.hidden
    tables = f"{header.tables[0]}.{source_name}", f"{header.tables[1]}.{target_name}"
    select_texts(result, columns, tables, (source_where, target_where))
    handlers = [name for name in _HANDLERS if text(group, name)]
    if handlers:
        result.doubts.append(
            f"строки таблицы «{target_name}» могут изменить или отсеять обработчики группы: "
            f"{', '.join(handlers)}"
        )
    named, others = _naming(rules, header.pko, {source_name, target_name})
    if named:
        result.doubts.append(
            f"строки таблицы «{target_name}» могут изменить обработчики, в коде которых она "
            f"названа: {', '.join(named)}"
        )
    if others:
        result.notes.append(
            f"match здесь — равенство строк в двух базах; не меняют ли их в обход колонок "
            f"обработчики, которые таблицу по имени не называют, не проверено: {', '.join(others)}"
        )
    if enabled(group, "НеЗамещать"):
        result.notes.append(
            f"НеЗамещать: таблица «{target_name}» уже существующих объектов не обновляется"
        )
    result.notes += global_notes(rules) + rule_notes(header.pko)
    result.notes += column_notes(compared, result.skipped)
    return result


def _naming(rules: ExchangeRules, pko: Node, tables: set[str]) -> tuple[list[str], list[str]]:
    """Обработчики ПКО и общие события объекта: где таблица названа по имени и остальные.

    Остальные — в `notes`: обработчики есть у девяти групп из десяти, а доказать, что
    произвольный код не трогает строк (вычисленное имя, общий модуль), нельзя.
    """
    word = re.compile(rf"(?<!\w)(?:{'|'.join(map(re.escape, sorted(tables)))})(?!\w)", re.I)
    bodies = [(f"{name} ПКО", text(pko, name)) for name in PKO_HANDLERS]
    bodies += [(f"{name} (общий)", text(rules.root, name)) for name in _OBJECT_EVENTS]
    found: tuple[list[str], list[str]] = [], []
    for name, body in bodies:
        if body:
            found[not word.search(handler_code(body, rules))].append(name)
    return found


def _unique(aliases: list[str], table: str) -> None:
    seen: set[str] = set()
    for alias in aliases:
        if alias.casefold() in seen:
            raise ValueError(
                f"таблица «{table}»: имя колонки «{alias}» занято служебным псевдонимом; {_ADVICE}"
            )
        seen.add(alias.casefold())
