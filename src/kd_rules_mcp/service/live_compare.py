"""`live_data_compare`: то ли пришло в приёмник — сверка двух выборок песочниц по ключу."""

from __future__ import annotations

from collections.abc import Sequence
from itertools import pairwise
from typing import TYPE_CHECKING, Any, cast

from kd_rules_mcp.kd2.queries import tokens
from kd_rules_mcp.live.codegen.compare import rows_code
from kd_rules_mcp.live.compare import Comparison, Side
from kd_rules_mcp.live.compare_rules import PkoQueries, pko_queries
from kd_rules_mcp.live.compare_tables import table_queries
from kd_rules_mcp.service.base import ServiceBase
from kd_rules_mcp.service.compare_read import Task, compare_read, read_rows
from kd_rules_mcp.service.compare_view import (
    check_limit,
    column_names,
    compared_columns,
    comparison_answer,
)

if TYPE_CHECKING:
    from kd_rules_mcp.service.live import LiveMixin

MAX_ROWS = 20_000


def _query_params(text: str) -> set[str]:
    """Имена параметров `&Имя` вне строк и комментариев запроса, без учёта регистра."""
    items = tokens(text)
    return {
        after.value.casefold()
        for before, after in pairwise(items)
        if before.value == "&" and not before.string and before.end == after.start
    }


def is_partial(text: str) -> bool:
    """`ПЕРВЫЕ` в любом месте запроса: выборка может быть частью целого.

    Подзапрос тоже урезает её (`ИЗ (ВЫБРАТЬ ПЕРВЫЕ …)`, `В (ВЫБРАТЬ ПЕРВЫЕ …)`), а отличить
    безобидный без разбора запроса нельзя — агент видит причину и решает сам.
    """
    return any(
        not item.string and item.value.casefold() in ("первые", "top") for item in tokens(text)
    )


def check_max_rows(max_rows: int) -> None:
    if type(max_rows) is not int or not 1 <= max_rows <= MAX_ROWS:
        raise ValueError(f"max_rows: 1…{MAX_ROWS}")


def query_codes(queries: Sequence[str], params: dict[str, Any], max_rows: int) -> list[str]:
    """Каждому запросу — только его параметры; лишний и недостающий — отказ до сети."""
    given = {name.casefold(): (name, value) for name, value in params.items()}
    if len(given) != len(params):
        raise ValueError("params: имена повторяются")
    used = [_query_params(query) for query in queries]
    every = set().union(*used)
    if missing := sorted(every - given.keys()):
        raise ValueError(f"нет значений параметров запроса: {', '.join(missing)}")
    if spare := sorted(name for folded, (name, _) in given.items() if folded not in every):
        raise ValueError(f"параметров нет ни в одном запросе: {', '.join(spare)}")
    return [
        rows_code(query, dict(given[name] for name in sorted(names)), max_rows)
        for query, names in zip(queries, used, strict=True)
    ]


def whole_queries(source: str, target: str) -> tuple[bool, bool]:
    """Весь ли ответ отдаёт запрос. Отбор `ГДЕ` полноту не меняет: границу назвал агент."""
    return not is_partial(source), not is_partial(target)


def compare_doubts(built: PkoQueries | None) -> list[str]:
    """Причины, по которым совпадение по этим запросам не доказано."""
    doubts = []
    if built is not None and built.lost_search:
        doubts.append(
            "ключ неполный: в него не вошли свойства поиска "
            f"{', '.join(built.lost_search)}; передайте key или source_query и target_query"
        )
    return doubts + (built.doubts if built is not None else [])


def downgrade_key_only(result: Comparison, built: PkoQueries) -> None:
    """Совпал только ключ, а свойства правило не отдало на сверку: это не `match`.

    Ключ из свойств поиска — уже сверенные свойства; одна ссылка — нет.
    """
    bare = built.skipped or [name.casefold() for name in result.key] == ["ссылка"]
    if result.verdict == "match" and not result.fields and bare:
        result.verdict = "uncertain"
        result.reasons.append("по правилу сверен только ключ, свойства не сверялись")


class LiveCompareMixin(ServiceBase):
    """Только чтение двух песочниц; записи через контекст агента не проходят."""

    def live_data_compare(
        self,
        source: str,
        target: str,
        source_query: str | None = None,
        target_query: str | None = None,
        key: list[str] | None = None,
        fields: list[str] | None = None,
        params: dict[str, Any] | None = None,
        rules_id: str | None = None,
        pko: str | None = None,
        source_where: str | None = None,
        target_where: str | None = None,
        max_rows: int = 5000,
        limit: int = 20,
        table: str | None = None,
        row_key: list[str] | None = None,
    ) -> dict[str, Any]:
        check_max_rows(max_rows)
        check_limit(limit)
        chosen_key, chosen_fields = column_names(key, "key"), column_names(fields, "fields")
        chosen_rows = column_names(row_key, "row_key")
        by_rules = rules_id is not None or pko is not None
        if table is not None and (not by_rules or not str(table).strip()):
            raise ValueError("table — имя табличной части приёмника, только с rules_id и pko")
        if by_rules and chosen_rows is not None and table is None:
            raise ValueError("row_key по правилу — только с table")
        if by_rules and (source_query or target_query):
            raise ValueError("нужны либо запросы, либо rules_id и pko")
        with self._lock:
            built: PkoQueries | None = None
            plain: tuple[str | None, str | None] = None, None
            if by_rules:
                if not rules_id or not pko:
                    raise ValueError("rules_id и pko задаются вместе")
                rules = self._exchange(rules_id)
                wheres = source_where, target_where
                if table is None:
                    built = pko_queries(rules, pko, *wheres, chosen_key)
                else:
                    name = table.strip()
                    built = table_queries(rules, pko, name, *wheres, chosen_key, chosen_rows)
                queries = (built.source, built.target)
                chosen_key, chosen_rows = built.key, built.row_key
            else:
                if source_where or target_where:
                    raise ValueError("source_where и target_where — только с rules_id и pko")
                if not (source_query or "").strip() or not (target_query or "").strip():
                    raise ValueError("нужны source_query и target_query или rules_id и pko")
                queries = (str(source_query), str(target_query))
            if not chosen_key:
                raise ValueError("нужен key: одна или несколько колонок обоих запросов")
            chosen_fields = compared_columns(chosen_key, chosen_fields, chosen_rows)
            codes = self._compare_codes(queries, params or {}, max_rows)
            if built is not None and built.plain is not None:
                plain = self._compare_codes(built.plain, params or {}, max_rows)
            doubts, whole = compare_doubts(built), whole_queries(*queries)
            task = Task(chosen_key, chosen_fields, chosen_rows, doubts, built, whole=whole)
            live = cast("LiveMixin", self)
            accesses = live._live_pair(source, target)
            run = live._live_run("live_data_compare")
            sides: list[Side] = []
            notes = built.notes if built is not None else []
            for n, label in enumerate(("ИСТОЧНИК", "ПРИЕМНИК")):

                def read(n=n) -> bool:
                    sides.append(read_rows(accesses[n], codes[n], plain[n], max_rows, notes))
                    return True

                run.stage(label, read)
            compared = run.stage("СВЕРКА", lambda: compare_read(sides, task, accesses))
            if not isinstance(compared, tuple):
                return run.result()
            result, links = compared
            extra: dict[str, Any] = {}
            if built is not None:
                if chosen_fields is None and table is None:
                    downgrade_key_only(result, built)
                extra = {"table": built.table} if table is not None else {}
                extra |= {
                    "queries": {"source": built.source, "target": built.target},
                    "skipped": built.skipped,
                    "notes": built.notes,
                }
            answer = comparison_answer(
                result,
                (
                    {"base": source, "rows": sides[0].count, "read_at": sides[0].read_at},
                    {"base": target, "rows": sides[1].count, "read_at": sides[1].read_at},
                ),
                extra,
                links,
                run.path,
                self._host,
                limit,
            )
            return run.result(**answer)

    @staticmethod
    def _compare_codes(
        queries: tuple[str, str], params: dict[str, Any], max_rows: int
    ) -> tuple[str, str]:
        source, target = query_codes(queries, params, max_rows)
        return source, target
