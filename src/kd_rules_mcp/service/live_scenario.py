"""`live_scenario_save` и `live_scenario_run`: сохранённая живая проверка обмена КД 2."""

from __future__ import annotations

import hashlib
import secrets
import string
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from kd_rules_mcp.authoring.workspace import _atomic_write, parse_sha256
from kd_rules_mcp.errors import (
    FileChangedError,
    Kd2Error,
    LiveBaseRefusedError,
    LiveError,
    LiveParseError,
    PreviewMismatchError,
    ScenarioFormatError,
    WorkspacePathError,
)
from kd_rules_mcp.kd2.model import ExchangeRules
from kd_rules_mcp.kd2.rules_io import load_rules
from kd_rules_mcp.live.access import LiveAccess
from kd_rules_mcp.live.codegen import exchange, record
from kd_rules_mcp.live.compare_rules import PkoQueries, pko_queries, pko_tables
from kd_rules_mcp.live.compare_tables import table_queries
from kd_rules_mcp.live.runs import execute, preview_hash
from kd_rules_mcp.live.scenario import (
    MAX_BYTES,
    MAX_ROWS,
    REMINDER,
    SUFFIX,
    Compare,
    Expect,
    Scenario,
    Value,
    load_scenario,
    parse_scenario,
    planned_values,
    render,
    substitute,
    with_approval,
)
from kd_rules_mcp.live.scenario_checks import parse_observed
from kd_rules_mcp.service.base import ServiceBase
from kd_rules_mcp.service.live import _node_ready, _required
from kd_rules_mcp.service.paths import _is_absolute
from kd_rules_mcp.service.scenario_run import ScenarioRunner
from kd_rules_mcp.service.scenario_state import (
    Prepared,
    approval_note,
    effects,
    planned_keys,
    preview_view,
    read_compared,
    select_source,
    select_target,
)

if TYPE_CHECKING:
    from kd_rules_mcp.service.live import LiveMixin

TOOL = "live_scenario_run"
_RUN_LETTERS = string.digits + string.ascii_lowercase


class LiveScenarioMixin(ServiceBase):
    """Файл сценария, предпросмотр и прогон в двух песочницах."""

    # --- Файл ------------------------------------------------------------------------------------

    def live_scenario_save(
        self,
        path: str,
        scenario: dict[str, Any] | None = None,
        approve: bool = False,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Проверить и записать сценарий; `scenario=None` — взять содержимое с диска."""
        expected = parse_sha256(expected_sha256)
        _scenario_name(path)
        destination = self._writable(path)
        with self._lock:
            current = _read(destination)
            if scenario is None:
                if current is None:
                    raise Kd2Error(f"Файл не найден: «{path}»")
                document, _ = load_scenario(current)
            else:
                document = dict(scenario)
                parse_scenario(document)
            known = _approved_date(current, document)
            date = known or (datetime.now().astimezone().date().isoformat() if approve else None)
            document = with_approval(document, date)
            data = render(document)
            if len(data) > MAX_BYTES:
                raise ScenarioFormatError("", f"файл больше {MAX_BYTES} байт")
            parsed = parse_scenario(document)
            if current is None and expected is not None:
                raise _file_changed(path, None, None)
            if current is not None and data != current and _sha256(current) != expected:
                raise _file_changed(path, _sha256(current), destination)
            if data != current:
                _atomic_write(destination, data)
            view: dict[str, Any] = {
                "path": self._host(destination),
                "sha256": _sha256(data),
                "content_sha256": parsed.content_sha256,
                "approved": parsed.approved,
                "written": data != current,
                "title": parsed.title,
                "steps": len(parsed.steps),
                "exchanges": parsed.exchanges,
                "finish": parsed.finish,
                "reminder": REMINDER,
            }
            if parsed.approved:
                view["approved_at"] = parsed.approved_at
            if parsed.rules is not None:
                try:
                    self._scenario_rules(destination, parsed)
                except (Kd2Error, ValueError) as error:
                    view["warnings"] = [f"раздел rules не работает: {error}"]
            return view

    def _scenario_rules(
        self, file: Path, scenario: Scenario
    ) -> tuple[dict[Compare, PkoQueries], str] | None:
        """Запросы всех сверок сценария по ПКО файла правил и хеш этого файла."""
        if scenario.rules is None:
            return None
        path = file.parent / scenario.rules.path
        if not self._inside_connected(path):
            raise ScenarioFormatError(
                "rules.path", "файл вне рабочей папки, папок проектов и папок правил"
            )
        data = _read(path, None)
        if data is None:
            raise ScenarioFormatError("rules.path", f"файла нет: «{self._host(path)}»")
        rules = load_rules(data)
        if not isinstance(rules, ExchangeRules):
            raise ScenarioFormatError("rules.path", "нужны правила обмена, а не регистрации")
        code = scenario.rules.pko
        wheres = "Т.Ссылка = &Запись", "Т.Ссылка В (&Записи)"
        try:
            tables = pko_tables(rules, code)
            queries = {Compare(): pko_queries(rules, code, *wheres)}
        except (Kd2Error, ValueError) as error:
            raise ScenarioFormatError("rules.pko", str(error)) from None
        for table, name, field in (
            (tables[0], scenario.record.object, "record.object"),
            (tables[1], scenario.target_record.object, "target_record.object"),
        ):
            if table.casefold() != name.casefold():
                raise ScenarioFormatError(
                    "rules.pko", f"ПКО «{code}» — про «{table}», а {field} — «{name}»"
                )
        for number, step in enumerate(scenario.steps):
            wanted = step.compare if isinstance(step, Expect) else None
            if wanted is None or wanted in queries:
                continue
            try:
                queries[wanted] = table_queries(
                    rules, code, wanted.table, *wheres, None, list(wanted.row_key)
                )
            except (Kd2Error, ValueError) as error:
                raise ScenarioFormatError(f"steps[{number}].expect.compare", str(error)) from None
        return queries, _sha256(data)

    # --- Предпросмотр и прогон -------------------------------------------------------------------

    def live_scenario_run(
        self, path: str, mode: str = "preview", expected_preview_hash: str | None = None
    ) -> dict[str, Any]:
        if mode not in ("preview", "apply"):
            raise ValueError("mode: preview или apply")
        _scenario_name(path)
        live = cast("LiveMixin", self)
        with self._lock:
            # Относительный путь — от рабочей папки, как у `live_scenario_save`.
            relative = not _is_absolute(path)
            file = (
                self.workspace.resolve(self._write_path(path))
                if relative
                else self._read_path(path)
            )
            if not self._inside_connected(file):
                raise WorkspacePathError(
                    f"Сценарий «{path}» не прочитан: файл вне рабочей папки, папок проектов "
                    "и папок правил"
                )
            data = _read(file)
            if data is None:
                raise Kd2Error(f"Файл не найден: «{path}»")
            _, scenario = load_scenario(data)
            rules = self._scenario_rules(file, scenario)
            bases = live._live_pair(scenario.source, scenario.target)
            inputs = {
                "file": str(file.resolve()),
                "content": scenario.content_sha256,
                "approved": scenario.approved_at,
                "rules": rules[1] if rules else None,
            }
            run_id, ref = self._scenario_identity(scenario, inputs, mode, expected_preview_hash)
            prepared = Prepared(
                substitute(scenario, run_id or ""), ref, run_id, rules[0] if rules else {}
            )
            if mode == "apply":
                return self._scenario_apply(prepared, bases, inputs, expected_preview_hash)
            self._scenario_read(prepared, bases)
            self._scenario_compare_probe(prepared, bases)
            changes = effects(prepared)
            answer = live._live_preview(
                TOOL,
                inputs,
                self._scenario_state(prepared),
                changes,
                mode,
                expected_preview_hash,
            )
            assert answer is not None
            return {
                "mode": mode,
                "preview_hash": answer["preview_hash"],
                "title": scenario.title,
                "approved": scenario.approved,
                **approval_note(scenario),
                "file_sha256": _sha256(data),
                "scenario_sha256": scenario.content_sha256,
                "ready": not prepared.blockers,
                "blockers": prepared.blockers,
                "effects": changes,
                **preview_view(prepared),
            }

    def _scenario_identity(
        self, scenario: Scenario, inputs: dict, mode: str, expected: str | None
    ) -> tuple[str | None, str]:
        """Номер и UUID новой записи даёт предпросмотр; `apply` берёт те же.

        Без предпросмотра этого же файла `apply` отказывает здесь, до сети.
        """
        key = preview_hash(TOOL, inputs, {})
        if not hasattr(self, "_scenario_runs"):
            self._scenario_runs: dict[str, tuple[str | None, str]] = {}
        if mode == "preview":
            if scenario.record.new:
                run_id = "".join(secrets.choice(_RUN_LETTERS) for _ in range(6))
                found: tuple[str | None, str] = (run_id, str(uuid4()))
            else:
                found = (None, str(scenario.record.ref))
            self._scenario_runs[key] = found
            return found
        known = getattr(self, "_live_previews", {}).get((TOOL, key), {}).get("hash")
        if not expected or known != expected or key not in self._scenario_runs:
            raise PreviewMismatchError(
                "нет предпросмотра этого сценария с таким хешем: файл изменился или preview был в "
                "другом процессе; повторите preview"
            )
        return self._scenario_runs[key]

    @staticmethod
    def _scenario_state(prepared: Prepared) -> dict[str, Any]:
        return prepared.fingerprint() | {"ref": prepared.ref, "run": prepared.run_id}

    def _scenario_apply(
        self,
        prepared: Prepared,
        bases: tuple[LiveAccess, LiveAccess],
        inputs: dict,
        expected: str | None,
    ) -> dict[str, Any]:
        live = cast("LiveMixin", self)

        def runner() -> ScenarioRunner:
            return ScenarioRunner(live, prepared, bases, live._live_run(TOOL))

        try:
            self._scenario_read(prepared, bases)
        except LiveBaseRefusedError:
            raise
        except LiveError as error:
            return runner().refuse("ПОДГОТОВКА", error)
        live._live_preview(TOOL, inputs, self._scenario_state(prepared), [], "apply", expected)
        if prepared.blockers:
            return runner().refuse("ПОДГОТОВКА", LiveError("; ".join(prepared.blockers)))
        return runner().execute()

    def _scenario_read(self, item: Prepared, bases: tuple[LiveAccess, LiveAccess]) -> None:
        """Только чтение: узлы, состав, правила, реквизиты, запись источника и записи приёмника."""
        live, scenario = cast("LiveMixin", self), item.scenario
        source, target = bases
        item.states = [live._live_nodes(access, scenario.plan) for access in bases]
        for index, title in enumerate(("источнике", "приёмнике")):
            if not _node_ready(item.states, index):
                item.blockers.append(
                    f"в {title} нет согласованных узлов: выполните live_nodes_setup"
                )
        included = execute(
            source, exchange.plan_content_check(scenario.plan, scenario.record.object)
        )
        item.included = _required(included, "included", bool)
        if not item.included:
            item.blockers.append(f"«{scenario.record.object}» не входит в состав плана")
        item.rules = [live._live_rules_state(access, scenario.plan) for access in bases]
        fields = self._scenario_source_fields(item, source) + self._scenario_target_fields(
            item, target
        )
        if fields:
            item.blockers += fields
            return
        item.source = parse_observed(
            execute(source, select_source(scenario, item.ref, item.source_names)),
            item.source_names,
            MAX_ROWS,
        )
        keys = planned_keys(item)
        item.target = parse_observed(
            execute(target, select_target(scenario, item.ref, item.target_names, keys)),
            item.target_names,
            MAX_ROWS,
        )
        item.blockers += _foreign(item)
        if scenario.record.new:
            counts = [
                _count(execute(access, record.marked_count_code(name, marker, prefix)))
                for access, name, marker, prefix in (
                    (
                        source,
                        scenario.record.object,
                        scenario.record.marker,
                        scenario.record.prefix,
                    ),
                    (
                        target,
                        scenario.target_record.object,
                        scenario.target_record.marker,
                        scenario.record.prefix,
                    ),
                )
            ]
            item.marked = (counts[0], counts[1])

    def _scenario_source_fields(self, item: Prepared, access: LiveAccess) -> list[str]:
        """Реквизиты источника: есть ли, подходит ли тип, помещается ли значение."""
        scenario = item.scenario
        samples = [
            (name, value)
            for name in scenario.record.values
            for value in planned_values(scenario, name)
        ]
        missing, strings, adapted = _described(
            access, scenario.record.object, item.source_names, samples
        )
        found = [f"в источнике нет реквизита шапки «{name}»" for name in missing]
        found += _marker_string(missing, strings, scenario.record.marker, "источнике")
        for (name, value), (accepted, exact, _) in zip(samples, adapted, strict=True):
            if name in missing:
                continue
            if not accepted:
                found.append(f"реквизит источника «{name}» не принимает тип «{value.type}»")
            elif not exact:
                found.append(f"значение не помещается в реквизит источника «{name}»")
        return found

    def _scenario_target_fields(self, item: Prepared, access: LiveAccess) -> list[str]:
        """Реквизиты приёмника и значения поиска такими, какими их хранит приёмник."""
        scenario = item.scenario
        samples = [
            (name, value)
            for name, own in scenario.target_record.find.items()
            for value in planned_values(scenario, own)
        ]
        missing, strings, adapted = _described(
            access, scenario.target_record.object, item.target_names, samples
        )
        found = [f"в приёмнике нет реквизита шапки «{name}»" for name in missing]
        found += _marker_string(missing, strings, scenario.target_record.marker, "приёмнике")
        for (name, value), (accepted, _, text) in zip(samples, adapted, strict=True):
            if name in missing:
                continue
            kept = Value(value.type, text)
            if not accepted or kept.cell().empty:
                found.append(
                    f"по реквизиту приёмника «{name}» значение типа «{value.type}» не ищется"
                )
                continue
            item.search.setdefault(name, []).append((value, kept))
        return found

    def _scenario_compare_probe(self, item: Prepared, bases: tuple[LiveAccess, LiveAccess]) -> None:
        """Запросы сверки исполняются до записи: ошибка в них не должна сорвать прогон."""
        if item.source is None:
            return
        for built in item.queries.values():
            read_compared(item, built, bases, [])


def _described(
    access: LiveAccess, name: str, names: list[str], samples: list[tuple[str, Value]]
) -> tuple[set[str], set[str], list[tuple[bool, bool, str]]]:
    answer = execute(
        access, record.describe_code(name, names, [(n, value.spec()) for n, value in samples])
    )
    missing, strings = (set(_required(answer, field, list)) for field in ("missing", "strings"))
    values = _required(answer, "values", list)
    if len(values) != len(samples) or any(not isinstance(value, dict) for value in values):
        raise LiveParseError("неверное поле ответа: values")
    adapted = [
        (
            _required(value, "accepted", bool),
            _required(value, "exact", bool),
            _required(value, "text", str),
        )
        for value in values
    ]
    return missing, strings, adapted


def _marker_string(missing: set[str], strings: set[str], marker: str, place: str) -> list[str]:
    if marker in missing or marker in strings:
        return []
    return [f"реквизит-метка «{marker}» в {place} не строковый"]


def _foreign(item: Prepared) -> list[str]:
    """Записи, которые прогон изменил бы, но менять их нельзя."""
    scenario, source, target = item.scenario, item.source, item.target
    assert source is not None and target is not None
    prefix = scenario.record.prefix
    found = []
    for own in source.records:
        if scenario.record.new:
            found.append(f"в источнике уже есть запись {own.ref}: повторите preview")
        elif not own.marked(scenario.record.marker, prefix):
            found.append(f"в источнике запись «{own.name}» ({own.ref}) без метки «{prefix}»")
        elif own.posted:
            found.append(f"в источнике документ «{own.name}» ({own.ref}) проведён")
    if not target.complete:
        found.append(f"в приёмнике подходящих записей {target.count}: больше {MAX_ROWS}")
    for own in target.records:
        if not own.marked(scenario.target_record.marker, prefix):
            found.append(f"в приёмнике запись «{own.name}» ({own.ref}) без метки «{prefix}»")
        elif scenario.record.new:
            found.append(f"в приёмнике уже есть запись «{own.name}» ({own.ref}) с этим ключом")
    limits = [s.rows for s in scenario.steps if isinstance(s, Expect) and s.rows is not None]
    if target.complete and limits and target.count > max(limits) and not scenario.record.new:
        names = ", ".join(f"«{own.name}» ({own.ref})" for own in target.records)
        found.append(
            f"в приёмнике до прогона записей {target.count}, а сценарий ждёт не больше "
            f"{max(limits)}: {names}; переименуйте или удалите лишние"
        )
    return found


def _count(payload: dict[str, Any]) -> int:
    rows = payload.get("rows")
    try:
        assert isinstance(rows, list)
        text = rows[0][0]
        assert isinstance(text, str) and text.startswith("n")
        return int(text[1:])
    except (AssertionError, IndexError, TypeError, ValueError):
        raise LiveParseError("неверное поле ответа: rows") from None


# --- Файл ----------------------------------------------------------------------------------------


def _scenario_name(path: str) -> None:
    if not path.casefold().endswith(SUFFIX):
        raise ScenarioFormatError("", f"имя файла сценария должно кончаться на «{SUFFIX}»")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read(path: Path, limit: int | None = MAX_BYTES) -> bytes | None:
    """Файл целиком; `None` — файла нет. Больше предела не читается."""
    try:
        if limit is not None and path.stat().st_size > limit:
            raise ScenarioFormatError("", f"файл больше {limit} байт")
        return path.read_bytes()
    except (FileNotFoundError, IsADirectoryError, PermissionError):
        if path.is_file():
            raise
        return None


def _approved_date(current: bytes | None, document: dict[str, Any]) -> str | None:
    """Дата утверждения с диска, если оно относится к этому же содержимому."""
    if current is None:
        return None
    try:
        _, known = load_scenario(current)
    except ScenarioFormatError:
        return None
    return known.approved_at if known.content_sha256 == _content(document) else None


def _content(document: dict[str, Any]) -> str:
    return parse_scenario(document).content_sha256


def _file_changed(path: str, sha256: str | None, file: Path | None) -> FileChangedError:
    modified = (
        datetime.fromtimestamp(file.stat().st_mtime, UTC).isoformat(timespec="seconds")
        if file is not None
        else None
    )
    details = {"path": path, "sha256": sha256, "modified_at": modified}
    if sha256 is None:
        return FileChangedError(
            f"Файла «{path}» уже нет. Сценарий не записан; чтобы создать файл заново, повторите "
            "без expected_sha256",
            details,
        )
    return FileChangedError(
        f"Файл «{path}» уже есть, и это не версия из expected_sha256. Он не заменён. Прочитайте "
        "файл, перенесите чужие правки и повторите с expected_sha256 из этого ответа",
        details,
    )
