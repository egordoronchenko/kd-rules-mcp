"""`live_data_read`: одна выборка песочницы — первые записи в ответе, вся целиком в файле."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from kd_rules_mcp.live import saved_sample
from kd_rules_mcp.live.samples import MAX_BYTES, MAX_CELLS
from kd_rules_mcp.service.base import ServiceBase
from kd_rules_mcp.service.compare_read import read_rows
from kd_rules_mcp.service.compare_view import check_limit, clip
from kd_rules_mcp.service.live_compare import check_max_rows, is_partial, query_codes

if TYPE_CHECKING:
    from kd_rules_mcp.live.compare import Side
    from kd_rules_mcp.service.live import LiveMixin


class LiveReadMixin(ServiceBase):
    """Тот же код чтения, что у одной стороны `live_data_compare`."""

    def live_data_read(
        self,
        base: str,
        query: str,
        params: dict[str, Any] | None = None,
        max_rows: int = 5000,
        limit: int = 20,
    ) -> dict[str, Any]:
        check_max_rows(max_rows)
        check_limit(limit)
        if not isinstance(query, str) or not query.strip():
            raise ValueError("нужен query: текст запроса")
        code = query_codes([query], params or {}, max_rows)[0]
        with self._lock:
            live = cast("LiveMixin", self)
            access = live._live_access(base)
            run = live._live_run("live_data_read")
            side: Side | None = run.stage(
                "ЧТЕНИЕ", lambda: read_rows(access, code, None, max_rows, [])
            )
            if side is None:
                return run.result()
            # Больше предела база отдаёт только число записей.
            whole = side.complete and not is_partial(query)

            def save() -> tuple[str | None, list[str]]:
                reasons = [] if whole else ["в запросе ПЕРВЫЕ: записей в базе может быть больше"]
                if not side.complete:
                    return None, [
                        f"записей {side.count}, предел max_rows — {max_rows}: выборка не "
                        "прочитана и не сохранена; сузьте запрос или увеличьте max_rows"
                    ]
                data = saved_sample.dump(
                    side, base=base, query=query, params=params or {}, complete=whole
                )
                if len(data) > MAX_BYTES or side.count * len(side.columns) > MAX_CELLS:
                    return None, [
                        *reasons,
                        f"выборка не сохранена: data_compare принимает до {MAX_BYTES >> 20} МБ и "
                        f"{MAX_CELLS} ячеек; сузьте запрос",
                    ]
                path = run.path / "sample.json"
                path.write_bytes(data)
                return self._host(path), reasons

            saved = run.stage("ФАЙЛ", save)
            if saved is None:
                return run.result()
            return run.result(
                base=base,
                read_at=side.read_at,
                complete=whole,
                reasons=saved[1],
                sample_path=saved[0],
                columns=list(side.columns),
                rows={
                    "items": [
                        clip(
                            {
                                name: cell.view()
                                for name, cell in zip(side.columns, row, strict=True)
                            }
                        )
                        for row in side.rows[:limit]
                    ],
                    "total": side.count,
                    "has_more": side.count > limit,
                },
            )
