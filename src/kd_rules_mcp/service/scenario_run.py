"""Исполнение сценария: подготовка записи, шаги, завершение, отчёт (design Р4–Р11).

После первой записи исключения наружу не выходят: прогон возвращает отчёт с исходом, иначе агент
не узнал бы, что осталось в базах.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from kd_rules_mcp.errors import LiveError, LiveParseError, LiveStageError
from kd_rules_mcp.live.access import LiveAccess
from kd_rules_mcp.live.codegen import record
from kd_rules_mcp.live.compare import ROW_SECTIONS, SECTIONS
from kd_rules_mcp.live.response import short_error
from kd_rules_mcp.live.runs import CLEANUP_STAGE, LiveRun, execute
from kd_rules_mcp.live.scenario import (
    MAX_ROWS,
    WHOLE,
    Compare,
    Exchange,
    Expect,
    Value,
    Values,
    Write,
)
from kd_rules_mcp.live.scenario_checks import (
    ACCEPTED,
    FAILED,
    NOT_REACHED,
    OK,
    STAND,
    UNCHECKED,
    Found,
    Observed,
    check_rows,
    check_same_object,
    check_values,
    failure_kind,
    parse_observed,
    verdict,
    worst,
)
from kd_rules_mcp.service.compare_read import Task, compare_read
from kd_rules_mcp.service.live import _node_ready
from kd_rules_mcp.service.live_compare import compare_doubts, downgrade_key_only, whole_queries
from kd_rules_mcp.service.scenario_finish import (
    Facts,
    State,
    different,
    judge,
    promise,
    same_values,
)
from kd_rules_mcp.service.scenario_state import (
    Key,
    Prepared,
    carries_values,
    clip,
    merge_values,
    most_rows,
    planned_keys,
    read_compared,
    rules_view,
    select_source,
    select_target,
    target_key,
    wanted_forms,
)

if TYPE_CHECKING:
    from kd_rules_mcp.service.live import LiveMixin

_Left = tuple[list[Found] | None, Observed | None, dict[str, Any]]
"""Запись источника, записи приёмника (`None` — не прочитаны) и то же для ответа."""


class _Stop(Exception):
    """Прогон дальше не идёт: сбой уже записан."""


class ScenarioRunner:
    """Один прогон; состояние живёт здесь, базы меняются только через `_write` и `_exchange`."""

    def __init__(
        self,
        live: LiveMixin,
        prepared: Prepared,
        bases: tuple[LiveAccess, LiveAccess],
        run: LiveRun,
    ) -> None:
        self.live, self.item, self.bases, self.run = live, prepared, bases, run
        self.scenario = prepared.scenario
        self.started = _now()
        self.failure: dict[str, Any] | None = None
        self.touched = False
        """Послан хотя бы один код записи: базы могли измениться."""
        self.changed = False
        """Послан шаг `write`: в источнике, возможно, не исходные значения."""
        self.steps: list[dict[str, Any]] = []
        self.messages: list[dict[str, Any]] = []
        self.created: list[dict[str, str]] = []
        self.current: dict[str, Value] = {}
        """Последние записанные значения источника по имени из `record.values`."""
        self.keys: list[Key] = []
        """Полные ключи поиска приёмника, которые этот прогон уже записывал."""
        self.possible: list[State] = [prepared.source.single if prepared.source else None]
        """Какой запись источника может быть: последнее прочитанное, затем посланное без ответа."""
        self.last: Observed | None = None
        """Приёмник после последнего обмена; пусто, пока новый обмен не прочитан."""
        self.stale = False
        """В источник послана запись, а обмена с объектом целиком после неё ещё не было."""
        self.settled = False
        """Последним целиком принят объект с исходными значениями."""
        self.marking: dict[tuple[int, str], str] = {}
        """Посланные пометки удаления: сторона и запись → ошибка ответа или пусто."""
        self.exchanges = 0
        self.history: list[Observed] = []
        self.first: str | None = None
        self.arrived = False
        self.baseline: Observed | None = None
        """Приёмник после обмена с исходными значениями — образец для `restore`."""
        self.baseline_form: str | None = None
        self.proven = False
        self.unsaved = ""
        self.finished: dict[str, Any] = {"mode": self.scenario.finish, "state": "skipped"}

    @property
    def before(self) -> Observed:
        """Записи приёмника до первого обмена — по всем ключам, которые запишет прогон."""
        return self.item.target or Observed(0, ())

    # --- Вход ------------------------------------------------------------------------------------

    def refuse(self, label: str, error: Exception) -> dict[str, Any]:
        """Отказ до первой записи: исход — сбой стенда, базы не менялись."""

        def stop() -> None:
            raise error

        self._attempt(label, "prepare", stop)
        for index, step in enumerate(self.scenario.steps):
            self.steps.append(_skipped(index, step))
        self.finished["reason"] = "до первой записи дело не дошло"
        return self.report()

    def execute(self) -> dict[str, Any]:
        try:
            self._main()
        except _Stop:
            pass
        except (Exception, KeyboardInterrupt) as error:
            # Ошибка самого сервера или Ctrl+C: ничего не доказано, а завершение всё равно нужно.
            self._fail("prepare", "ПРОГОН", error)
        for index in range(sum("step" in s for s in self.steps), len(self.scenario.steps)):
            self.steps.append(_skipped(index, self.scenario.steps[index]))
        self._save({"verdict": None, "stage": "finish"})
        try:
            self._finish()
        except Exception as error:
            self.finished |= {"state": FAILED, "reason": short_error(str(error))}
        return self.report()

    def _main(self) -> None:
        self._prepare()
        for index, step in enumerate(self.scenario.steps):
            if not isinstance(step, Expect) and any(s["state"] == FAILED for s in self.steps):
                return
            if isinstance(step, Write):
                self._step(index, "write", lambda s=step: self._write_step(s))
            elif isinstance(step, Exchange):
                self._step(index, "exchange", lambda s=step: self._exchange_step(s))
            else:
                self._step(index, "expect", lambda s=step: self._expect_step(s))
            self._save({"verdict": None, "stage": f"steps[{index}]"})

    def _step(self, index: int, kind: str, action: Callable[[], dict[str, Any]]) -> None:
        """Шаг попадает в отчёт и тогда, когда оборвался: его ожидания — `unchecked`."""
        try:
            self.steps.append({"step": index, "kind": kind} | action())
        except _Stop:
            reason = f"прогон остановлен: {self.failure['message']}" if self.failure else ""
            self.steps.append(_skipped(index, self.scenario.steps[index], reason))
            raise

    # --- Стадии ----------------------------------------------------------------------------------

    def _attempt(self, label: str, phase: str, action: Callable[[], Any]) -> Any:
        """Стадия протокола; ошибка становится сбоем прогона."""
        result = self.run.stage(label, action)
        if self.run.failed and self.failure is None:
            self._fail(phase, label, self.run.error)
        return result

    def _fail(self, phase: str, label: str, error: BaseException | None) -> None:
        if self.failure is not None:
            return
        self.failure = {
            "kind": failure_kind(phase, error),
            "stage": label,
            "message": short_error(str(error)) or type(error).__name__,
        } | ({"code": error.code} if isinstance(error, LiveError) else {})

    def _must(self, label: str, phase: str, action: Callable[[], Any]) -> Any:
        result = self._attempt(label, phase, action)
        if self.failure is not None:
            raise _Stop
        return result

    # --- Чтение и запись -------------------------------------------------------------------------

    def _read_source(self) -> Found | None:
        names = self.item.source_names
        code = select_source(self.scenario, self.item.ref, names)
        observed = parse_observed(execute(self.bases[0], code), names, MAX_ROWS)
        if observed.count > 1:
            raise LiveParseError("у одного UUID источника несколько записей")
        return observed.single

    def _read_target(self) -> Observed:
        names = self.item.target_names
        code = select_target(self.scenario, self.item.ref, names, self.keys)
        return parse_observed(execute(self.bases[1], code), names, MAX_ROWS)

    def _write(self, label: str, values: Values, *, create: bool = False) -> None:
        """Записать и прочитать отдельным вызовом: сверяется то, что осталось в базе."""
        own = self.scenario.record
        code = record.write_code(
            own.object,
            self.item.ref,
            own.marker,
            own.prefix,
            {name: value.spec() for name, value in values.items()},
            create=create,
        )
        # До отправки: после обрыва ответа искать надо и по новым значениям.
        previous = dict(self.current), list(self.keys)
        self._remember(values)
        self.possible.append(dict(self.current))
        self.touched, sent = True, (self.stale, self.settled)
        self.stale, self.settled = True, False
        try:
            self._must(label, "write", lambda: execute(self.bases[0], code))
        except _Stop:
            if self._refused(label):
                self.current, self.keys = previous
                self.stale, self.settled = sent
                self.possible.pop()
            raise

        def verify() -> None:
            found = self._read_source()
            if found is None or found.deleted:
                raise LiveStageError("после записи тестовая запись не найдена или помечена")
            wrong = different(self.current, found)
            if wrong:
                raise LiveStageError(f"в источнике другие значения: {', '.join(wrong)}")
            self.possible = [dict(self.current)]

        self._must(f"{label}: ПРОВЕРКА", "write", verify)

    def _refused(self, label: str) -> bool:
        """Платформа отвергла код и откатила запись; обрыв и непонятный ответ — не отказ."""
        failure = self.failure or {}
        return (failure.get("code"), failure.get("stage")) == ("live_code", label)

    def _remember(self, values: Values) -> None:
        if not self.current:
            # Первой всегда идёт запись всех исходных значений.
            self.current = dict(self.scenario.record.values)
        merge_values(self.current, values)
        key = target_key(self.item, self.current)
        if key not in self.keys:
            self.keys.append(key)

    def _prepare(self) -> None:
        values = self.scenario.record.values
        found = self.item.source.single if self.item.source is not None else None
        ref = self.item.ref
        if found is None:
            own = {"base": self.scenario.source, "object": self.scenario.record.object, "ref": ref}
            # До записи: при обрыве ответа видно, что искать в базе.
            (self.run.path / "created.json").write_text(
                json.dumps([own], ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            self.created.append(own)
            label = "СОЗДАНИЕ ЗАПИСИ"
            try:
                self._write(label, values, create=True)
            except _Stop:
                # После обрыва ответа запись могла появиться.
                if self._refused(label):
                    self.created.remove(own)
                else:
                    own["confirmed"] = "нет: смотрите finish.left"
                raise
            action = "created"
        elif found.deleted or different(values, found):
            self._write("ИСХОДНЫЕ ЗНАЧЕНИЯ", values)
            action = "updated"
        else:
            self._remember(values)
            action = "unchanged"
        self.steps.append(
            {
                "kind": "prepare",
                "state": OK,
                "action": action,
                "ref": ref,
                "values": {name: value.view() for name, value in values.items()},
            }
        )

    # --- Шаги ------------------------------------------------------------------------------------

    def _write_step(self, step: Write) -> dict[str, Any]:
        self.changed = True
        self._write(f"ЗАПИСЬ {len(self.steps)}", step.values)
        return {
            "state": OK,
            "values": {name: value.view() for name, value in step.values.items()},
        }

    def _exchange_step(self, step: Exchange) -> dict[str, Any]:
        sent = self._exchange(step.message)
        self._observe(sent["actual"]["message"])
        return sent

    def _exchange(self, expected: str) -> dict[str, Any]:
        """Один обмен и доказательство, что приёмник принял именно это сообщение."""
        self.exchanges += 1
        self.last = None
        number = self.exchanges
        plan, codes = self.scenario.plan, self.item.codes()
        before = self._must(f"УЗЛЫ {number}", "nodes", self._nodes)
        removed = before[0]["registrations"]
        self.touched = True
        outcome = self.live._live_exchange(
            self.run,
            self.bases,
            plan,
            codes,
            self.scenario.record.object,
            self.item.ref,
            file=f"message-{number}.xml",
            label=f" {number}",
            outcome=True,
        )
        view = outcome.message_view.get("message_object", {})
        row: dict[str, Any] = {
            "exchange": number,
            "path": outcome.message_path,
            "form": view.get("form"),
            "registrations_removed": removed,
        }
        self.messages.append(row)
        if self.run.failed:
            self._fail(outcome.phase, f"ОБМЕН {number}", self.run.error)
            raise _Stop
        after = self._must(f"УЗЛЫ ПОСЛЕ {number}", "nodes", self._nodes)
        report = outcome.report or {}
        row["result"] = report.get("result")
        if report.get("messages"):
            row["load_messages"] = report["messages"]
        row["number"] = after[1]["received"]
        self._must(
            f"ПРИНЯТО {number}",
            "import",
            lambda: _accepted(report, before[1]["received"], after[1]["received"]),
        )
        form = view.get("form", "uncertain")
        if form == WHOLE:
            self.stale = False
            self.settled = same_values(self.scenario.record.values, self.current)
        state = OK if form == expected else UNCHECKED if form == "uncertain" else FAILED
        result: dict[str, Any] = {
            "state": state,
            "exchange": number,
            "expected": {"message": expected},
            "actual": {"message": form},
            "registrations_removed": removed,
            "message_path": outcome.message_path,
        }
        if view.get("reasons"):
            result["reason"] = view["reasons"]
        elif outcome.message_view.get("warnings") and state != OK:
            result["reason"] = outcome.message_view["warnings"]
        return result

    def _nodes(self) -> list[dict[str, Any]]:
        """Узел приёмника в источнике и узел источника в приёмнике, как они есть сейчас."""
        states = [self.live._live_nodes(access, self.scenario.plan) for access in self.bases]
        codes = self.item.codes()
        found = []
        for index, peer in enumerate((codes[1], codes[0])):
            own = next(n["code"] for n in states[index]["nodes"] if n["this"])
            if own != codes[index] or not _node_ready(states, index):
                raise LiveStageError("узлы изменились во время прогона")
            found.append(
                next(n for n in states[index]["nodes"] if n["code"] == peer and not n["this"])
            )
        return found

    def _observe(self, form: str) -> Observed:
        """Приёмник сразу после обмена: первый приход, доказательство передачи, образец."""
        number = self.exchanges
        found = self._must(f"ПРИЕМНИК {number}", "read", self._read_target)
        self.history.append(found)
        self.last = found
        if not self.arrived and found.count:
            self.arrived = True
            self.first = found.single.ref if found.single is not None else None
        self.proven = self.proven or self._note_created(found)
        # После шага `write` образец уже не годится: в приёмнике могло застрять изменённое.
        if self.baseline is None and not self.changed:
            self.baseline, self.baseline_form = found, form
        return found

    def _note_created(self, found: Observed) -> bool:
        """Записи приёмника, которых не было до прогона, — в `created`; есть ли такие."""
        fresh = found.refs - self.before.refs if self.before.complete else set()
        known = {item["ref"] for item in self.created if item["base"] == self.scenario.target}
        self.created += [
            {
                "base": self.scenario.target,
                "object": self.scenario.target_record.object,
                "ref": ref,
            }
            for ref in sorted(fresh - known)
        ]
        return bool(fresh)

    def _expect_step(self, step: Expect) -> dict[str, Any]:
        label = f"ПРОВЕРКА {len(self.steps)}"
        found: Observed = self._must(label, "read", self._read_target)
        checks: list[dict[str, Any]] = []
        if step.rows is not None:
            checks.append(check_rows(step.rows, found))
        if step.same_object:
            checks.append(check_same_object(self.first, found))
        if step.values:
            values, changed = check_values(step.values, found, self.before, self.history)
            checks += values
            # До первого обмена совпадение ничего не говорит о передаче.
            self.proven = self.proven or (changed and self.exchanges > 0)
        if step.compare is not None:
            checks.append(self._compare(step.compare, found))
        return {"state": worst(check["state"] for check in checks), "checks": checks}

    def _compare(self, wanted: Compare, found: Observed) -> dict[str, Any]:
        """Сверка по правилу — тем же сравнением, что у `live_data_compare`."""
        queries = self.item.queries[wanted]
        row: dict[str, Any] = {"check": "compare", "expected": "match"} | wanted.view()
        if not found.complete:
            return row | {
                "state": UNCHECKED,
                "actual": None,
                "reason": f"записей в приёмнике: {found.count}",
            }
        label = f"СВЕРКА {len(self.steps)}"
        sides, notes = self._must(
            label,
            "read",
            lambda: read_compared(self.item, queries, self.bases, sorted(found.refs)),
        )

        def compare() -> Any:
            doubts, plan = compare_doubts(queries), self.scenario.plan
            whole = whole_queries(queries.source, queries.target)
            task = Task(queries.key, None, queries.row_key, doubts, queries, plan, whole)
            result, links = compare_read(sides, task, self.bases)
            if not wanted.table:
                downgrade_key_only(result, queries)
            return result, links.proofs if links is not None else []

        result, proved = self._must(f"{label}: ИТОГ", "read", compare)
        state = {"match": OK, "differences": FAILED}.get(result.verdict, UNCHECKED)
        row |= {"state": state, "actual": result.verdict}
        if result.reasons:
            row["reason"] = result.reasons
        if proved:
            row["proved"] = proved
        if state != OK:
            if notes:
                row["notes"] = notes
            row["counts"] = result.counts
            row["differences"] = {
                name: getattr(result, name)
                for name in (*SECTIONS, *ROW_SECTIONS)
                if getattr(result, name)
            }
        return row

    # --- Завершение ------------------------------------------------------------------------------

    def _finish(self) -> None:
        """Действие завершения; его сбой не меняет исход, но назван в `finish`."""
        if not self.touched:
            self.finished["reason"] = "до первой записи дело не дошло"
            return
        problems: list[str] = []
        actions: list[str] = []
        unchecked: list[str] = []
        if self.scenario.finish == "restore":
            self._restore(actions, problems)
        elif self.scenario.finish == "mark_deleted":
            self._mark(actions, problems)
        else:
            actions.append("записи оставлены как есть")
        # Сначала чтение, потом состояние: обещанное сверяется с тем, что осталось в базах.
        source, target, left = self._left(unchecked)
        failed, doubts = judge(self._facts(), source, target)
        problems += failed
        unchecked += doubts
        if self.scenario.finish == "mark_deleted":
            self._confirm_marks(source, target, actions, problems, unchecked)
        problems += self._cleanup()
        self.finished |= {
            "state": FAILED if problems else UNCHECKED if unchecked else OK,
            "actions": actions,
            "left": left,
        }
        if problems or unchecked:
            self.finished["reason"] = "; ".join(problems + unchecked)

    def _quiet(self, label: str, action: Callable[[], Any], problems: list[str]) -> Any:
        """Стадия завершения: не зависит от прежних сбоев и не меняет исход прогона."""
        kept, self.failure = self.failure, None
        self.run.failed, self.run.error = False, None
        try:
            result = self.run.stage(label, action) if label else action()
            error = self.failure["message"] if self.failure else self.run.error
            if error is not None:
                problems.append(f"{label or 'завершение'}: {short_error(str(error))}")
                return None
            return result
        except _Stop:
            reason = self.failure["message"] if self.failure else "сбой"
            problems.append(f"{label or 'завершение'}: {reason}")
            return None
        except Exception as error:
            problems.append(f"{label or 'завершение'}: {short_error(str(error))}")
            return None
        finally:
            self.failure = kept
            self.run.failed, self.run.error = False, None

    def _restore(self, actions: list[str], problems: list[str]) -> None:
        values = self.scenario.record.values
        # Пустой список — «записи нет»: `None` у `_quiet` значит сбой чтения.
        found = self._quiet("ЗАВЕРШЕНИЕ: ИСТОЧНИК", lambda: [self._read_source()], problems)
        if found is None:
            return
        if found[0] is None:
            actions.append("тестовой записи в источнике нет: возвращать нечего")
            return
        if found[0].deleted or different(values, found[0]):
            done = self._quiet(
                "", lambda: (self._write("ВОЗВРАТ ЗНАЧЕНИЙ", values), True), problems
            )
            if done is None:
                return
            actions.append("исходные значения записаны в источник")
        else:
            self._remember(values)
        if not promise(self._facts()).back:
            return
        # Форму не требуем: вернулся ли приёмник, решает итоговое чтение.
        sent = self._quiet("", lambda: self._exchange(WHOLE), problems)
        if sent is not None:
            form = sent["actual"]["message"]
            note = "" if form == WHOLE else f", но объект в сообщении не целиком: {form}"
            actions.append(f"проведён возвратный обмен{note}")

    def _facts(self) -> Facts:
        """Сделанное и прочитанное к этому моменту — вход единственного решения о завершении."""
        values = self.scenario.record.values
        forms = {row["form"] for row in self.messages}
        if self.exchanges > len(self.messages):
            # Обмен оборвался до разбора сообщения.
            forms.add(None)
        return Facts(
            finish=self.scenario.finish,
            ref=self.item.ref,
            initial=values,
            key=target_key(self.item, values),
            names=tuple(self.item.target_names),
            wants=wanted_forms(self.scenario),
            rows=most_rows(self.scenario),
            possible=tuple(self.possible),
            forms=frozenset(forms),
            stale=self.stale,
            settled=self.settled,
            all_keys=all(key in self.keys for key in planned_keys(self.item)),
            before=self.before,
            baseline=self.baseline,
            baseline_form=self.baseline_form,
            history=tuple(self.history),
            last=self.last,
        )

    def _mark(self, actions: list[str], problems: list[str]) -> None:
        scenario, own = self.scenario, self.scenario.record
        found = self._quiet("ЗАВЕРШЕНИЕ: ИСТОЧНИК", lambda: [self._read_source()], problems)
        if found is not None and found[0] is not None:
            self._mark_one(0, own.object, own.marker, found[0], actions, problems)
        elif found is not None:
            actions.append("в источнике записи нет: помечать нечего")
        target = self._quiet("ЗАВЕРШЕНИЕ: ПРИЕМНИК", self._read_target, problems)
        if target is None:
            return
        if not target.complete:
            problems.append(f"в приёмнике записей {target.count}: больше {MAX_ROWS}, не помечены")
            return
        for item in self._own_target(target):
            self._mark_one(
                1,
                scenario.target_record.object,
                scenario.target_record.marker,
                item,
                actions,
                problems,
            )
        if not target.records:
            actions.append("в приёмнике записей нет: помечать нечего")

    def _mark_one(
        self,
        side: int,
        object_name: str,
        marker: str,
        found: Found,
        actions: list[str],
        problems: list[str],
    ) -> None:
        place = ("источнике", "приёмнике")[side]
        prefix = self.scenario.record.prefix
        if not found.marked(marker, prefix):
            problems.append(
                f"в {place} запись «{found.name}» ({found.ref}) без метки «{prefix}»: не помечена"
            )
            return
        if found.deleted:
            actions.append(f"в {place} запись {found.ref} уже помечена на удаление")
            return
        code = record.mark_code(object_name, found.ref, marker, prefix)
        label = f"ПОМЕТКА УДАЛЕНИЯ {('ИСТОЧНИК', 'ПРИЕМНИК')[side]} {found.ref}"
        errors: list[str] = []

        def mark() -> None:
            answer = execute(self.bases[side], code)
            if str(answer.get("ref")).casefold() != found.ref.casefold():
                raise LiveParseError("ответ пометки не про эту запись")

        self._quiet(label, mark, errors)
        # Удалась ли пометка, решает итоговое чтение: ответ мог потеряться после записи.
        self.marking[side, found.ref] = errors[-1] if errors else ""

    def _own_target(self, found: Observed) -> list[Found]:
        """Записи приёмника, которые помечает завершение: у `new` чужое — всё, что было раньше."""
        if not self.scenario.record.new:
            return list(found.records)
        return [item for item in found.records if item.ref not in self.before.refs]

    def _confirm_marks(
        self,
        source: list[Found] | None,
        target: Observed | None,
        actions: list[str],
        problems: list[str],
        unchecked: list[str],
    ) -> None:
        """Пометки удаления: удалась ли, решает чтение, а ответ команды — только причина."""
        final = {(0, item.ref): item for item in source or ()}
        if target is not None:
            final |= {(1, item.ref): item for item in self._own_target(target)}
        unread = (source is None, target is None or not target.complete)
        prefix = self.scenario.record.prefix
        markers = (self.scenario.record.marker, self.scenario.target_record.marker)
        for side, ref in [*self.marking, *(key for key in final if key not in self.marking)]:
            place, error = ("источнике", "приёмнике")[side], self.marking.get((side, ref))
            item = final.get((side, ref))
            reason = f": {error}" if error else ""
            if item is None and unread[side]:
                unchecked.append(f"пометка записи {ref} в {place} не подтверждена чтением{reason}")
            elif item is None:
                problems.append(f"в {place} нет записи {ref}, которую помечало завершение{reason}")
            elif item.deleted:
                if error is not None:
                    actions.append(f"в {place} помечена на удаление запись {ref}")
            elif error is not None or item.marked(markers[side], prefix):
                problems.append(f"в {place} запись {ref} не помечена на удаление{reason}")

    def _cleanup(self) -> list[str]:
        """Неудалённые временные файлы: общая стадия обмена пишет их только в протокол."""
        return [
            f"временный файл на сервере приёмника остался: {row['message']}"
            for row in self.run.stages
            if row["stage"] == CLEANUP_STAGE and row["status"] == "ОШИБКА"
        ]

    def _left(self, errors: list[str]) -> _Left:
        """Что лежит в базах после прогона; недоступная база — ошибка и последнее известное."""
        left: dict[str, Any] = {}
        read = self._quiet("ИТОГ: ИСТОЧНИК", lambda: [self._read_source()], errors)
        found = None if read is None else [item for item in read if item is not None]
        if found is not None:
            left["source"] = [item.view(self.item.source_names) for item in found]
        else:
            left["source_error"] = errors[-1]
            known, *sent = self.possible
            left["source_last_known"] = self._state(known)
            if sent:
                left["source_unconfirmed"] = [self._state(state) for state in sent]
        target = self._quiet("ИТОГ: ПРИЕМНИК", self._read_target, errors)
        if target is not None:
            left["target"] = self._records(target.records)
            # Оборванная загрузка могла записать объект: до чтения после обмена дело не дошло.
            self._note_created(target)
            if not target.complete:
                left["target_total"] = target.count
                errors.append(f"записей приёмника {target.count}: больше {MAX_ROWS}, не сверены")
        else:
            left["target_error"] = errors[-1]
            last = self.history[-1] if self.history else self.before
            left["target_last_known"] = self._records(last.records)
        return found, target, left

    def _state(self, state: State) -> dict[str, Any]:
        if isinstance(state, Found):
            return state.view(self.item.source_names)
        row: dict[str, Any] = {"ref": self.item.ref}
        if state is None:
            return row | {"exists": False}
        return row | {"values": {name: value.view() for name, value in state.items()}}

    def _records(self, records: Iterable[Found]) -> list[dict[str, Any]]:
        return [item.view(self.item.target_names) for item in records]

    # --- Отчёт -----------------------------------------------------------------------------------

    def report(self) -> dict[str, Any]:
        # Если объект и не должен уйти целиком, передачу значений прогон не доказывает.
        proven = self.proven or not carries_values(self.scenario)
        states = [step["state"] for step in self.steps]
        kind = self.failure["kind"] if self.failure else None
        result = verdict(kind, states, approved=self.scenario.approved, proven=proven)
        reasons = []
        if self.failure:
            owner = "стенд" if kind == STAND else "обмен"
            reasons.append(f"{owner}, {self.failure['stage']}: {self.failure['message']}")
        if not self.scenario.approved:
            reasons.append(
                "сценарий изменён после утверждения"
                if self.scenario.approval_stale
                else "сценарий не утверждён"
            )
        if not proven and kind is None and FAILED not in states:
            reasons.append(
                "все ожидаемые значения стояли в приёмнике до первого обмена и за прогон не "
                "менялись: передача не доказана"
            )
        full: dict[str, Any] = {
            "mode": "apply",
            "verdict": result,
            "reasons": reasons,
            "title": self.scenario.title,
            "approved": self.scenario.approved,
            "steps": self.steps,
            "finish": self.finished,
            "created": self.created,
            "messages": self.messages,
            "rules": rules_view(self.item),
            "scenario_sha256": self.scenario.content_sha256,
        }
        if self.failure:
            full["failure"] = self.failure
        if self.item.run_id is not None:
            full["run"] = self.item.run_id
        self.unsaved = ""
        path = self._save(full)
        try:
            with (self.run.path / "protocol.txt").open("a", encoding="utf-8", newline="\n") as out:
                out.write(f"ИТОГ {result}; завершение {self.finished['state']}\n")
        except OSError as error:
            self.unsaved = self.unsaved or short_error(str(error))
        if self.unsaved:
            full["report_error"] = f"отчёт не записан: {self.unsaved}"
        return clip(full) | {
            "run_path": self.live._host(self.run.path),
            "report_path": path,
        }

    def _save(self, data: dict[str, Any]) -> str:
        """Полный отчёт; пока прогон идёт — что уже сделано."""
        path = self.run.path / "scenario.json"
        known = {
            "started_at": self.started,
            "saved_at": _now(),
            "base_source": self.scenario.source,
            "base_target": self.scenario.target,
            "plan": self.scenario.plan,
            "ref": self.item.ref,
            "steps": self.steps,
            "created": self.created,
            "messages": self.messages,
        }
        try:
            path.write_text(
                json.dumps(known | data, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
        except OSError as error:
            # Завершение важнее отчёта: из-за полного диска запись в базе не бросаем.
            self.unsaved = short_error(str(error))
        return self.live._host(path)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _accepted(report: dict[str, Any], before: int, after: int) -> bool:
    """БСП назвала обмен выполненным, и номер принятого сообщения вырос.

    Номер пишется только после загрузки без ошибок (БСП:2841–2865, 7449–7456).
    """
    outcome = report.get("outcome")
    if not isinstance(outcome, str):
        raise LiveParseError("неверное поле ответа: outcome")
    if outcome not in ACCEPTED:
        raise LiveStageError(f"БСП записала результат загрузки «{outcome}»", {"data": report})
    if after <= before:
        raise LiveStageError(
            f"номер принятого сообщения не вырос ({before} → {after}): загрузка не завершена",
            {"data": report},
        )
    return True


def _skipped(index: int, step: Write | Exchange | Expect, reason: str = "") -> dict[str, Any]:
    """Невыполненный шаг: его ожидания не проверены, а не провалены."""
    why = reason or NOT_REACHED
    row: dict[str, Any] = {"step": index, "state": UNCHECKED, "reason": why}
    if isinstance(step, Write):
        values = {name: value.view() for name, value in step.values.items()}
        return row | {"kind": "write", "values": values}
    if isinstance(step, Exchange):
        return row | {"kind": "exchange", "expected": {"message": step.message}, "actual": None}
    wanted: list[tuple[str, Any]] = []
    if step.rows is not None:
        wanted.append(("rows", step.rows))
    if step.same_object:
        wanted.append(("same_object", True))
    wanted += [(name, value.view()) for name, value in step.values.items()]
    checks = [
        {"check": name, "state": UNCHECKED, "expected": value, "actual": None, "reason": why}
        for name, value in wanted
    ]
    if step.compare is not None:
        unread = {"state": UNCHECKED, "expected": "match", "actual": None, "reason": why}
        checks.append({"check": "compare"} | unread | step.compare.view())
    return row | {"kind": "expect", "checks": checks}
