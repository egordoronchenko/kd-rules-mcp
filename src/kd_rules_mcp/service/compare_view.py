"""Ответ сверки и полный отчёт: одна сборка у `live_data_compare` и `data_compare`."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from kd_rules_mcp.live.compare import ROW_SECTIONS, SECTIONS, Comparison
from kd_rules_mcp.live.related import Links

_SHOWN_TEXT = 200
_CANDIDATES = 10


def column_names(value: list[str] | None, title: str) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or any(not isinstance(v, str) or not v.strip() for v in value):
        raise ValueError(f"{title}: нужен список имён колонок")
    names = [v.strip() for v in value]
    if len({name.casefold() for name in names}) != len(names):
        raise ValueError(f"{title}: имена повторяются")
    return names


def check_limit(limit: int) -> None:
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("limit: 1…200")


def compared_columns(
    key: list[str], fields: list[str] | None, row_key: list[str] | None
) -> list[str] | None:
    """`fields` без колонок ключей; `row_key` с колонкой из `key` — ошибка вызова."""
    keys = {name.casefold() for name in key}
    if any(name.casefold() in keys for name in row_key or []):
        raise ValueError("row_key: колонка уже есть в key")
    keys |= {name.casefold() for name in row_key or []}
    return None if fields is None else [name for name in fields if name.casefold() not in keys]


def clip(value: Any) -> Any:
    """Длинные строки в ответе обрезаются; целиком они в отчёте прогона."""
    if isinstance(value, str) and len(value) > _SHOWN_TEXT:
        return value[:_SHOWN_TEXT] + "…"
    if isinstance(value, dict):
        return {name: clip(item) for name, item in value.items()}
    if isinstance(value, list):
        return [clip(item) for item in value]
    return value


def _candidates(item: dict[str, Any]) -> dict[str, Any]:
    """Кандидаты в ответе — первые с каждой стороны и полные числа; все — в отчёте прогона."""
    return item | {
        side: {"items": item[side][:_CANDIDATES], "total": len(item[side])}
        for side in ("source", "target")
    }


def comparison_answer(
    result: Comparison,
    sides: tuple[dict[str, Any], dict[str, Any]],
    extra: dict[str, Any],
    links: Links | None,
    folder: Path,
    host: Callable[[Path], str],
    limit: int,
) -> dict[str, Any]:
    """Записать `compare.json` целиком и вернуть ответ с первыми `limit` записями разделов."""
    view = {
        "verdict": result.verdict,
        "reasons": result.reasons,
        "source": sides[0],
        "target": sides[1],
        "key": result.key,
        **({"row_key": result.row_key} if result.row_key is not None else {}),
        "fields": result.fields,
        "counts": result.counts,
        "by_field": result.by_field,
        "other_types": result.other_types,
        **extra,
    }
    sections = {name: getattr(result, name) for name in SECTIONS}
    if result.row_key is not None:
        sections |= {name: getattr(result, name) for name in ROW_SECTIONS}
    if links is not None:
        sections["proved"] = links.proofs
    report = folder / "compare.json"
    report.write_text(
        json.dumps({**view, **sections}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return {
        "report_path": host(report),
        **view,
        **{
            name: {
                "items": [
                    clip(_candidates(item) if name == "ambiguous" else item)
                    for item in items[:limit]
                ],
                "total": len(items),
                "has_more": len(items) > limit,
            }
            for name, items in sections.items()
        },
    }
