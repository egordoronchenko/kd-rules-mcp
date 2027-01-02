"""Выборка базы в файле (`sample.json`) и обратно без потери вида значения.

Формат помечен (`format`): по метке читатель знает, что строка — это строка, а не «тип не
объявлен», а у числа, даты и идентификатора вид записан рядом. Полнота (`complete`) — то, что
знал читавший базу: были ли в запросе `ПЕРВЫЕ`. Отпечаток (`sha256`) — от всего остального текста:
файл отвечает за базу, пока в нём ничего не поправили. От намеренной подделки он не защищает.
"""

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from kd_rules_mcp.live.compare import Cell, Side
from kd_rules_mcp.live.readings import READERS

FORMAT = "kd-sample-1"
_TAGGED = ("number", "date", "uuid")
_FIELDS = frozenset(
    {
        "format",
        "sha256",
        "base",
        "query",
        "params",
        "read_at",
        "complete",
        "columns",
        "count",
        "rows",
    }
)
_CHANGED = "файл live_data_read изменён; прочитайте выборку заново"


def dump(side: Side, *, base: str, query: str, params: Mapping[str, Any], complete: bool) -> bytes:
    """Текст файла: по записи в строке, чтобы его можно было читать и сравнивать."""
    head = {
        "format": FORMAT,
        "sha256": "",
        "base": base,
        "query": query,
        "params": dict(params),
        "read_at": side.read_at,
        "complete": complete,
        "columns": list(side.columns),
        "count": side.count,
    }
    rows = ",\n".join(
        json.dumps([_written(cell) for cell in row], ensure_ascii=False, separators=(",", ":"))
        for row in side.rows
    )
    text = json.dumps(head, ensure_ascii=False, indent=1)
    text = f'{text[:-2]},\n "rows": [\n{rows}\n]}}\n'
    return text.replace(_digest_field(""), _digest_field(_digest(text)), 1).encode()


def _digest_field(digest: str) -> str:
    return f'"sha256": "{digest}"'


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _written(cell: Cell) -> Any:
    if cell.kind == "string":
        # Сверка пробелы в конце не различает, но предупреждает о них: признак сохраняется.
        return cell.value + " " if cell.padded else cell.value
    if cell.kind == "undefined":
        return {"undefined": True}
    if cell.kind in _TAGGED:
        return {cell.kind: cell.view()}
    return cell.view()


def load(value: Mapping[str, Any], text: str) -> Side | str:
    """Выборка из разобранного файла и его текста или причина, по которой он испорчен."""
    given = value.get("sha256")
    text = text.replace("\r\n", "\n")
    if (
        not isinstance(given, str)
        or not given
        or _digest(text.replace(_digest_field(given), _digest_field(""), 1)) != given
    ):
        return _CHANGED
    columns, rows = value.get("columns"), value.get("rows")
    if (
        set(value) != _FIELDS
        or not isinstance(value["read_at"], str)
        or type(value["complete"]) is not bool
        or not isinstance(columns, list)
        or not columns
        or any(not isinstance(name, str) or not name.strip() for name in columns)
        or len({name.casefold() for name in columns}) != len(columns)
        or not isinstance(rows, list)
    ):
        return _CHANGED
    if type(value["count"]) is not int or len(rows) != value["count"]:
        return f"{_CHANGED} (число записей не то, что прочитано)"
    parsed = []
    for number, row in enumerate(rows, 1):
        cells = [_read(item) for item in row] if isinstance(row, list) else []
        if len(cells) != len(columns) or any(cell is None for cell in cells):
            return f"{_CHANGED} (запись {number})"
        parsed.append(tuple(cell for cell in cells if cell is not None))
    return Side(tuple(columns), len(parsed), tuple(parsed), value["read_at"])


def _read(item: object) -> Cell | None:
    if item is None:
        return Cell("null", "")
    if isinstance(item, bool):
        return Cell("boolean", "true" if item else "false")
    if isinstance(item, str):
        return Cell("string", item.rstrip(" "), padded=item.endswith(" "))
    if not isinstance(item, Mapping):
        return None
    if item == {"undefined": True}:
        return Cell("undefined", "")
    fields = frozenset(item)
    if len(fields) == 1 and next(iter(fields)) in _TAGGED:
        ((kind, text),) = item.items()
        if not isinstance(text, str):
            return None
        found = READERS[kind](text)
        return None if found is None else Cell(kind, found)
    texts = {name: text for name, text in item.items() if isinstance(text, str)}
    if fields == {"ref", "type", "name"} and {"ref", "type"} <= texts.keys():
        named = item["name"]
        if named is None or isinstance(named, str):
            return Cell("ref", texts["ref"], texts["type"], named)
    if fields == {"enum", "type"} == texts.keys():
        return Cell("enum", texts["enum"], texts["type"])
    if fields == {"type"} == texts.keys():
        return Cell("other", texts["type"])
    return None
