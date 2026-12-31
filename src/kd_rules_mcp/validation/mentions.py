"""Общий обход текстов правил и поиск позиций имён реквизитов.

Поведение то же, что было внутри `upgrade.find_mentions`: комментарии сюда не входят,
их отсекает вызывающий (`strip_comments`). Имена без подчёркивания — их читают
`upgrade` и `property_trace`.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence

from kd_rules_mcp.kd2.model import ExchangeRules, RegistrationRules, RulesDocument
from kd_rules_mcp.validation.address import rule_address
from kd_rules_mcp.validation.handlers import collect_handlers

FRAGMENT_LIMIT = 120

PREFIX_KIND = {
    "Конвертация": "exchange_rules",
    "ПКО": "pko",
    "ПКС": "pks",
    "ПКГС": "pks_group",
    "ПВД": "pvd",
    "ПОД": "pod",
    "Параметры": "parameter",
    "Алгоритм": "algorithm",
    "ПРО": "pro",
}

IDENT = r"0-9A-Za-zА-Яа-яЁё_"
WORD_START = rf"(?<![{IDENT}])"
SEP = r"[\s|]*\.[\s|]*"
LEAF = re.compile(rf"{SEP}([{IDENT}]+)")
ROOT = re.compile(rf"(?<![{IDENT}.])(?:Источник|Объект)[\s|]*$", re.IGNORECASE)
CALL = re.compile(r"\s*\(")
LITERAL = re.compile(r'"(?:[^"]|"")*"?')
BRACKET = re.compile(rf'\[\s*"([{IDENT}]+)"\s*\]', re.IGNORECASE)
WORD = re.compile(rf"[{IDENT}]+")


def fragment(text: str, start: int, end: int) -> str:
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    if line_end < 0:
        line_end = len(text)
    raw = text[line_start:line_end]
    stripped = raw.strip()
    if len(stripped) <= FRAGMENT_LIMIT:
        return stripped
    lead = len(raw) - len(raw.lstrip())
    rel_start = max(0, start - line_start - lead)
    rel_end = max(rel_start, end - line_start - lead)
    window = FRAGMENT_LIMIT
    left = max(0, rel_start - max(0, (window - (rel_end - rel_start)) // 2))
    piece = stripped[left : left + window]
    return piece.strip()


def iter_texts(document: RulesDocument) -> Iterator[dict[str, str]]:
    if isinstance(document, RegistrationRules):
        for handler in collect_handlers(document):
            yield {
                "address": handler.address,
                "event": handler.event,
                "text": handler.text,
                "kind": "pro",
                "owner": handler.address,
            }
        return
    if not isinstance(document, ExchangeRules):
        return
    pko_addresses = sorted((rule_address(pko) for pko in document.pko()), key=len, reverse=True)
    for handler in collect_handlers(document):
        owner = handler.address
        if handler.file_prefix in {"ПКС", "ПКГС"}:
            owner = longest_owner(handler.address, pko_addresses)
        yield {
            "address": handler.address,
            "event": handler.event,
            "text": handler.text,
            "kind": PREFIX_KIND.get(handler.file_prefix, handler.file_prefix),
            "owner": owner,
        }
    for query in document.queries():
        text = query.values.get("Текст", "")
        if not isinstance(text, str) or not text.strip():
            continue
        yield {
            "address": rule_address(query),
            "event": "Текст",
            "text": text,
            "kind": "query",
            "owner": rule_address(query),
        }
    parameters = document.root.child("Параметры")
    if parameters is None:
        return
    for item in parameters.items:
        if item.kind.name != "parameter":
            continue
        type_name = str(item.attrs.get("ТипЗначения", "")).strip()
        if not type_name:
            continue
        yield {
            "address": rule_address(item),
            "event": "ТипЗначения",
            "text": type_name,
            "kind": "parameter",
            "owner": rule_address(item),
        }


def longest_owner(address: str, pko_addresses: Sequence[str]) -> str:
    for candidate in pko_addresses:
        if address == candidate or address.startswith(f"{candidate} / "):
            return candidate
    return address


def after_root(text: str, end: int) -> bool:
    """Перед позицией стоит сам объект правила: `Источник` или `Объект`, а не их реквизит."""
    match = ROOT.search(text[max(0, end - 40) : end])
    return match is not None


def leaf_spans(cleaned: str, event: str) -> list[tuple[int, int, bool]]:
    """Позиции имён реквизитов: `.Имя`, `[\"Имя\"]` и слова строки полей поиска.

    Имя с открывающей скобкой — вызов метода (`Товары.Количество()`), а не свойство.
    """
    spans = [
        (*match.span(1), after_root(cleaned, match.start()))
        for match in LEAF.finditer(cleaned)
        if not CALL.match(cleaned, match.end())
    ]
    spans.extend(
        (*match.span(1), after_root(cleaned, match.start())) for match in BRACKET.finditer(cleaned)
    )
    if event == "ПоследовательностьПолейПоиска":
        # Имена полей поиска стоят в строке без точки: «Наименование,ИНН» — реквизиты шапки.
        for literal in LITERAL.finditer(cleaned):
            spans.extend(
                (*match.span(), True)
                for match in WORD.finditer(cleaned, literal.start(), literal.end())
            )
    return spans
