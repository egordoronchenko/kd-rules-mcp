"""Лексемы BSL: общий вход разбора запросов и обхода путей исполнения."""

import re
from dataclasses import dataclass

from kd_rules_mcp.kd2.bsl_text import literal_value, read_literal


@dataclass(frozen=True, slots=True)
class Token:
    """Лексема с исходными позициями и декодированным значением строки."""

    value: str
    start: int
    end: int
    string: bool = False
    closed: bool = True


def tokens(text: str) -> list[Token]:
    """Комментарии пропускаются, кавычки и продолжения BSL читаются целиком."""
    found: list[Token] = []
    index = 0
    while index < len(text):
        start = index
        char = text[index]
        if char.isspace():
            index += 1
            continue
        if text.startswith("//", index):
            end = text.find("\n", index)
            index = end if end >= 0 else len(text)
            continue
        if char == "#" and re.match(
            r"#\s*(?:Область|КонецОбласти|Region|EndRegion)\b", text[index:], re.IGNORECASE
        ):
            end = text.find("\n", index)
            index = end if end >= 0 else len(text)
            # Область не является оператором BSL; её конец служит границей следующего.
            found.append(Token(";", start, index))
            continue
        if char == '"':
            literal = read_literal(text, start)
            index = literal.end
            value = literal_value(text, literal)
            decoded = re.sub(r"\n[ \t]*\|", "\n", value).replace("\r", "")
            found.append(Token(decoded, start, index, True, literal.closed))
            continue
        match = re.match(r"[\w]+", text[index:])
        index += len(match.group()) if match else 1
        found.append(Token(text[start:index], start, index))
    return found
