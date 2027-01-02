"""`data_compare`: сверка двух готовых выборок тем же кодом, что у баз, но без доступа к ним."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from kd_rules_mcp.live.compare import _TITLES, Comparison, Side, compare_sides
from kd_rules_mcp.live.compare_rows import compare_rows
from kd_rules_mcp.live.runs import LiveRun
from kd_rules_mcp.live.samples import (
    MAX_BYTES,
    TYPES,
    Records,
    check_keys,
    from_call,
    from_csv,
    from_json,
    ordered,
    places_of,
    refuse,
    renamed,
    typed,
    untyped,
    writable,
)
from kd_rules_mcp.service.base import NOT_CONNECTED, ServiceBase
from kd_rules_mcp.service.compare_view import (
    check_limit,
    column_names,
    compared_columns,
    comparison_answer,
)

_NAMED = 20
"""Столько колонок без типа названо в причине и в совете; остальные — числом."""


def _mapping(value: object, title: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, Mapping) or any(
        not isinstance(part, str) or not part.strip() for pair in value.items() for part in pair
    ):
        raise ValueError(f"{title}: нужен объект «имя колонки: строка»")
    if not all(writable(part) for pair in value.items() for part in pair):
        raise ValueError(f"{title}: в имени недопустимый символ Юникода")
    found = {name.strip(): str(part).strip() for name, part in value.items()}
    if len({name.casefold() for name in found}) != len(value):
        raise ValueError(f"{title}: имена повторяются")
    return found


def _known(names: list[str], sides: tuple[Records, Records], title: str) -> None:
    """Колонка есть на обеих сторонах; имя — то, под которым она в источнике."""
    for side in sides:
        columns = {column.casefold() for column in side.columns}
        for name in names:
            if name.casefold() not in columns:
                raise refuse(side.title, f"колонки из {title} нет", column=name)


def _with_columns(sides: tuple[Records, Records]) -> tuple[Records, Records]:
    """Пустой JSON имён колонок не несёт: берёт их у другой стороны."""
    left, right = sides
    if not left.columns:
        left = Records(left.title, right.columns, ())
    if not right.columns:
        right = Records(right.title, left.columns, ())
    return left, right


def _untyped_reason(result: Comparison, source: Side, target: Side) -> str | None:
    """Колонки, которым до доказательства не хватило типа, и готовый `types` для них."""
    places = places_of(source, target)
    doubted = {
        name
        for row in result.rows
        for name, item in row["fields"].items()
        if item["reason"] == "type_not_declared"
    }
    if any(
        item.get("status") == "uncertain"
        for section in (result.ambiguous, result.only_source, result.only_target)
        for item in section
    ):
        doubted |= {name for name in result.fields if untyped(source, target, places, name)}
    if not doubted:
        return None
    names = [name for name in result.fields if name in doubted]
    more = f" и ещё {len(names) - _NAMED}" if len(names) > _NAMED else ""
    names = names[:_NAMED]
    found = {name: untyped(source, target, places, name) for name in names}
    advice = {name: item[3] for name, item in found.items() if item is not None and item[3]}
    text = f"тип не объявлен: {', '.join(names)}{more}"
    if advice:
        return f"{text}; объявите types, например {json.dumps(advice, ensure_ascii=False)}"
    return f"{text}; передайте значения в одном виде на обеих сторонах"


class DataCompareMixin(ServiceBase):
    """Только переданное: ни базы, ни настройки проектов не нужны."""

    def data_compare(
        self,
        source: Any,
        target: Any,
        key: list[str],
        fields: list[str] | None = None,
        row_key: list[str] | None = None,
        types: dict[str, str] | None = None,
        columns: dict[str, str] | None = None,
        source_complete: bool = False,
        target_complete: bool = False,
        limit: int = 20,
    ) -> dict[str, Any]:
        check_limit(limit)
        whole = source_complete, target_complete
        if any(type(flag) is not bool for flag in whole):
            raise ValueError("source_complete и target_complete: true или false")
        chosen_key, chosen_rows = column_names(key, "key"), column_names(row_key, "row_key")
        if not chosen_key:
            raise ValueError("нужен key: одна или несколько колонок")
        chosen_fields = column_names(fields, "fields")
        for title, names in (
            ("key", chosen_key),
            ("fields", chosen_fields),
            ("row_key", chosen_rows),
        ):
            if not all(writable(name) for name in names or []):
                raise ValueError(f"{title}: в имени недопустимый символ Юникода")
        chosen = compared_columns(chosen_key, chosen_fields, chosen_rows)
        declared, mapping = _mapping(types, "types"), _mapping(columns, "columns")
        if len({other.casefold() for other in mapping.values()}) != len(mapping):
            raise ValueError("columns: с одной колонкой приёмника сопоставлены две")
        for name, kind in declared.items():
            if kind not in TYPES:
                raise ValueError(f"types.{name}: нужен один из типов {', '.join(TYPES)}")
        taken = [
            self._sample(value, title)
            for value, title in zip((source, target), _TITLES, strict=True)
        ]
        for (side, _), declared_whole in zip(taken, whole, strict=True):
            if declared_whole and side.saved is not None and not side.saved["complete"]:
                raise refuse(
                    side.title,
                    "в файле только первые записи (в запросе ПЕРВЫЕ): полной её объявить нельзя",
                )
        records = self._matched_columns(taken[0][0], taken[1][0], mapping)
        if records[0].columns:
            _known([*chosen_key, *(chosen_rows or [])], records, "key и row_key")
            _known(chosen or [], records, "fields")
            self._declared_known(declared, records)
            if chosen is None:
                self._same_columns(records)
        kinds = {name.casefold(): kind for name, kind in declared.items()}
        keys = [*chosen_key, *(chosen_rows or [])]
        sides = [typed(side, kinds) for side in records]
        if sides[0].columns:
            check_keys(sides[0], sides[1], keys)
            sides = [ordered(side, keys) for side in sides]
            result = self._compared(sides, chosen_key, chosen, chosen_rows, whole)
        else:
            result = Comparison(
                "empty", ["обе выборки пусты: сверять нечего"], chosen_key, chosen or []
            )
            result.row_key = chosen_rows
        used = {name.casefold() for name in [*keys, *result.fields]}
        shown = {name: other for name, other in mapping.items() if name.casefold() in used}
        run = LiveRun(self.workspace.root, "data_compare", self._host)
        answer = comparison_answer(
            result,
            (
                {**taken[0][1], "rows": sides[0].count, "complete": whole[0]},
                {**taken[1][1], "rows": sides[1].count, "complete": whole[1]},
            ),
            {"columns": shown} if shown else {},
            None,
            run.path,
            self._host,
            limit,
        )
        run.result()
        return answer

    @staticmethod
    def _compared(
        sides: list[Side],
        key: list[str],
        fields: list[str] | None,
        row_key: list[str] | None,
        whole: tuple[bool, bool],
    ) -> Comparison:
        if row_key is None:
            result = compare_sides(sides[0], sides[1], key, fields, whole=whole)
        else:
            result = compare_rows(sides[0], sides[1], key, row_key, fields, whole=whole)
        reason = _untyped_reason(result, sides[0], sides[1])
        if reason is not None:
            result.reasons.append(reason)
        return result

    @staticmethod
    def _matched_columns(
        source: Records, target: Records, mapping: dict[str, str]
    ) -> tuple[Records, Records]:
        if source.columns:
            known = {column.casefold() for column in source.columns}
            for name in mapping:
                if name.casefold() not in known:
                    raise refuse(source.title, "колонки из columns нет", column=name)
        return _with_columns((source, renamed(target, mapping)))

    @staticmethod
    def _declared_known(declared: dict[str, str], records: tuple[Records, Records]) -> None:
        known = {column.casefold() for side in records for column in side.columns}
        for name in declared:
            if name.casefold() not in known:
                raise ValueError(f"types: колонки «{name}» нет ни на одной стороне")

    @staticmethod
    def _same_columns(records: tuple[Records, Records]) -> None:
        names = [{c.casefold(): c for c in side.columns} for side in records]
        single = [
            f"«{names[own][folded]}» — только {title}"
            for own, title in enumerate(("в источнике", "в приёмнике"))
            for folded in sorted(names[own].keys() - names[1 - own].keys())
        ]
        if single:
            raise ValueError(
                f"колонки только на одной стороне: {'; '.join(single)}. Сопоставьте имена в "
                "columns или перечислите fields"
            )

    def _sample(self, value: object, title: str) -> tuple[Records, dict[str, Any]]:
        if not isinstance(value, str):
            return from_call(value, title), {}
        try:
            path = self._connected_path(value)
            if path is None:
                # Вместо пути бывают сами данные: отказ переданную строку не повторяет.
                raise refuse(title, f"нужен список записей или путь к файлу; путь {NOT_CONNECTED}")
            reader = {".json": from_json, ".csv": from_csv}.get(path.suffix.casefold())
            if reader is None:
                raise refuse(title, "нужен файл .json или .csv")
            if not path.is_file():
                raise refuse(title, "файла нет")
            with path.open("rb") as stream:
                data = stream.read(MAX_BYTES + 1)
        except (OSError, ValueError):  # ValueError — путь, которого на этой ОС быть не может.
            raise refuse(title, "файл не прочитан") from None
        records = reader(data, title)
        known = {name: records.saved[name] for name in ("base", "read_at")} if records.saved else {}
        return records, {"path": self._host(path), **known}
