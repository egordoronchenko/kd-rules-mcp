"""Текст запроса: литерал выражения, части пакета, временные таблицы и связи между ними."""

import re
from typing import Any

from kd_rules_mcp.kd2.bsl_lexer import tokens


def split_top(text: str, separator: str = ";") -> list[str]:
    """Разделение вне кавычек, комментариев, круглых и квадратных скобок."""
    start = depth = 0
    found: list[str] = []
    for token in tokens(text):
        if token.string:
            continue
        if token.value in ("(", "["):
            depth += 1
        elif token.value in (")", "]"):
            depth = max(0, depth - 1)
        elif token.value == separator and depth == 0:
            part = text[start : token.start].strip()
            if tokens(part):
                found.append(part)
            start = token.end
    part = text[start:].strip()
    if tokens(part):
        found.append(part)
    return found


def expression_text(text: str) -> tuple[str, bool, str | None]:
    parts = tokens(text)
    if len(parts) == 1 and parts[0].string and parts[0].closed:
        return parts[0].value, True, None
    literal = "\n".join(part.value for part in parts if part.string)
    names = {part.value.casefold() for part in parts if not part.string}
    if "стрзаменить" in names:
        reason = "СтрЗаменить"
    elif "стршаблон" in names:
        reason = "СтрШаблон"
    elif "+" in names:
        reason = "concatenation"
    elif any(not part.closed for part in parts):
        reason = "unterminated_literal"
    else:
        reason = "dynamic_expression"
    return literal, False, reason


def batch_queries(text: str, complete: bool) -> list[dict[str, Any]]:
    parts = split_top(text)
    names: dict[str, list[tuple[str, int]]] = {}
    rows: list[dict[str, Any]] = []
    for index, part in enumerate(parts):
        lexical = tokens(part)
        into: list[str] = []
        for pos, token in enumerate(lexical[:-1]):
            if not token.string and token.value.casefold() in ("поместить", "into"):
                name = lexical[pos + 1]
                if not name.string and re.fullmatch(r"[^\W\d]\w*", name.value):
                    into.append(name.value)
                    names.setdefault(name.value.casefold(), []).append((name.value, index))
        rows.append(
            {"index": index if complete else "undefined", "text": part, "temporary_tables": into}
        )
    for index, row in enumerate(rows):
        dependencies: list[dict[str, Any]] = []
        lexical = tokens(row["text"])
        from_clause = False
        scopes: list[bool] = []
        for pos, token in enumerate(lexical[:-1]):
            if token.string:
                continue
            word = token.value.casefold()
            if word == "(":
                scopes.append(from_clause)
                from_clause = False
            elif word == ")":
                from_clause = scopes.pop() if scopes else False
            if word in (
                "где",
                "сгруппировать",
                "упорядочить",
                "объединить",
                "по",
                ";",
                "where",
                "group",
                "order",
                "union",
                "on",
            ):
                from_clause = False
            if word in ("из", "from"):
                from_clause = True
            if word not in ("из", "соединение", "from", "join") and not (
                word == "," and from_clause
            ):
                continue
            candidate = lexical[pos + 1]
            if candidate.string:
                continue
            producers = names.get(candidate.value.casefold(), [])
            prior = [table for table in producers if table[1] < index]
            table = prior[-1] if prior else None
            if table is not None:
                dependencies.append(
                    {"name": table[0], "query_index": table[1] if complete else "undefined"}
                )
        row["dependencies"] = list({d["name"].casefold(): d for d in dependencies}.values())
    return rows
