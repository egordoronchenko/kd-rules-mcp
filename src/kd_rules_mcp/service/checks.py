"""Проверка правил и выгрузка обработчиков."""

import sqlite3
from typing import Any

from kd_rules_mcp.authoring.workspace import ValidationInputs
from kd_rules_mcp.errors import Kd2Error
from kd_rules_mcp.kd2.model import ExchangeRules, RegistrationRules, RulesDocument
from kd_rules_mcp.service.base import ServiceBase
from kd_rules_mcp.service.views import page_limit, parse_level, report_view
from kd_rules_mcp.validation.algorithms import check_algorithm_refs
from kd_rules_mcp.validation.call_graph import build_call_graph
from kd_rules_mcp.validation.exchange_plan import check_exchange_plan
from kd_rules_mcp.validation.format import check_format
from kd_rules_mcp.validation.handlers import export_handlers, locate
from kd_rules_mcp.validation.registration import check_registration
from kd_rules_mcp.validation.report import ValidationReport
from kd_rules_mcp.validation.rules_plan import PlanClues, require_asked_plan, resolve_plans
from kd_rules_mcp.validation.search import check_search_objects, check_search_params
from kd_rules_mcp.validation.structure import check_structures


def validation_report(
    document: RulesDocument,
    source: sqlite3.Connection | None,
    target: sqlite3.Connection | None,
    clues: PlanClues,
    paired: ExchangeRules | RegistrationRules | None,
) -> ValidationReport:
    """Полная проверка правил — общий прогон `rules_validate` и `rules_save`.

    `paired` — вторая половина комплекта: правилам регистрации — правила обмена (покрытие
    ПВД), правилам обмена — правила регистрации (режим выгрузки в `structure.pko_ref_only`).
    """
    report = check_format(document)
    if isinstance(document, ExchangeRules):
        graph = build_call_graph(document)
        registration = paired if isinstance(paired, RegistrationRules) else None
        report.extend(check_structures(document, source, target, graph, registration))
        report.extend(check_algorithm_refs(document, registration))
        report.extend(check_search_params(document))
        report.extend(check_search_objects(document, target))
        report.extend(
            check_exchange_plan(
                document,
                source,
                target,
                clues,
                graph,
                registration,
            )
        )
    elif isinstance(document, RegistrationRules):
        exchange = paired if isinstance(paired, ExchangeRules) else None
        report.extend(check_registration(document, source, exchange_rules=exchange))
    return report


def plans_view(
    document: RulesDocument,
    clues: PlanClues,
    source: sqlite3.Connection | None,
    target: sqlite3.Connection | None,
) -> dict[str, Any]:
    """По какому плану проверены правила обмена; у стороны без структуры или плана — `null`."""
    if not isinstance(document, ExchangeRules) or (source is None and target is None):
        return {}
    found = resolve_plans(clues, (source, target))
    return {
        "exchange_plan": {
            side: {"name": plan.name, "from": plan.origin} if plan.name else None
            for side, plan in zip(("source", "target"), found, strict=True)
        }
    }


class ChecksMixin(ServiceBase):
    """rules_validate, handlers_export и handlers_locate."""

    def rules_validate(
        self,
        project_id: str,
        source_structure: str | None,
        target_structure: str | None,
        level: str | None,
        check_prefix: str | None,
        offset: int,
        limit: int,
        exchange_project_id: str | None = None,
        exchange_plan: str | None = None,
    ) -> dict[str, Any]:
        # Уровень проверяется до обхода правил: отказ не должен ждать полную проверку
        # и не затирает запомненные входы.
        selected = parse_level(level)
        with self._lock, self._sides(source_structure, target_structure) as (source, target):
            document = self._document(project_id)
            project = self.workspace.get(project_id)
            paired = self._paired(document, exchange_project_id, project.rules_path)
            clues = self._plan_clues(document, paired, project.rules_path, exchange_plan)
            if isinstance(document, ExchangeRules):
                require_asked_plan(clues, (source, target))
            report = validation_report(document, source, target, clues, paired)
            view = report_view(report, selected, check_prefix, offset, limit)
            view |= plans_view(document, clues, source, target)
            # Входы как переданы (в том числе пустые); в снимке — только идентификаторы.
            self.workspace.remember_validation(
                project_id,
                ValidationInputs(
                    source_structure, target_structure, exchange_project_id, exchange_plan
                ),
            )
        return view

    def handlers_export(self, project_id: str, folder: str, limit: int) -> dict[str, Any]:
        with self._lock:
            rules = self._document(project_id)
            if not isinstance(rules, ExchangeRules | RegistrationRules):
                raise Kd2Error("Нужны правила обмена или регистрации")
            out_dir = self._writable(folder)
            export = export_handlers(rules, out_dir)
            self.workspace.remember_handlers(project_id, export)
        limit = page_limit(limit)
        files = [
            {"file": item.name, "address": item.address, "event": item.event}
            for item in export.files
        ]
        return {
            "folder": self._host(out_dir),
            "count": len(files),
            "removed": len(export.removed),
            "files": files[:limit],
            "has_more": len(files) > limit,
        }

    def handlers_locate(self, project_id: str, file_name: str, line: int) -> dict[str, Any]:
        with self._lock:
            export = self.workspace.get(project_id).handlers
        if export is None:
            raise Kd2Error(
                f"Обработчики проекта «{project_id}» ещё не выгружались: сначала handlers_export"
            )
        found = locate(export, file_name, line)
        if found is None:
            return {"found": False, "file": file_name, "line": line}
        return {
            "found": True,
            "address": found.address,
            "event": found.event,
            "handler_line": found.line,
        }
