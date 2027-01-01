"""Прогон сценария из командной строки: `python -m kd_rules_mcp.scenario <файл> [--apply]`.

Настройки и перевод путей — переменные `KD2_*`, как у сервера. Предпросмотр и запись идут в одном
процессе. Коды выхода: 0 — пройден и завершение выполнено; 1 — не прошли обмен или ожидание;
2 — стенд, неполная проверка или незавершённое завершение; 3 — неверный файл или отказ до баз.
"""

import argparse
import fnmatch
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NoReturn

from kd_rules_mcp.console import utf8_stdout
from kd_rules_mcp.errors import Kd2Error, LiveBaseRefusedError, LiveError
from kd_rules_mcp.live.scenario_checks import PASSED
from kd_rules_mcp.service import Kd2Service, Settings
from kd_rules_mcp.service.paths import _is_absolute

TOOL = "live_scenario_run"
OK, NOT_PASSED, INCOMPLETE, REFUSED = 0, 1, 2, 3
_TITLES = {
    "passed": "пройден",
    "expectation_failed": "ожидание не выполнено",
    "exchange_failed": "ошибка обмена",
    "stand_failed": "сбой стенда",
    "unchecked": "не проверено",
}


class _Parser(argparse.ArgumentParser):
    """Ошибка аргументов — отказ до баз (3), а не «неполная проверка» (2 у argparse)."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(REFUSED, f"{self.prog}: {message}\n")


def exit_code(result: Mapping[str, Any]) -> int:
    """Сначала завершение: оставленное в базах важнее того, чем кончилась проверка."""
    state = result["finish"]["state"]
    if state not in ("ok", "skipped"):
        return INCOMPLETE
    if result["verdict"] in ("expectation_failed", "exchange_failed"):
        return NOT_PASSED
    return OK if result["verdict"] == PASSED and state == "ok" else INCOMPLETE


def _refuse_disabled(settings: Settings) -> None:
    """Режим поддержки и выключенные инструменты действуют и на команду."""
    if settings.read_only or any(
        fnmatch.fnmatchcase(TOOL, pattern) for pattern in settings.disabled_tools
    ):
        raise Kd2Error(f"{TOOL} выключен настройками сервера (KD2_READ_ONLY, KD2_DISABLE_TOOLS)")


def _preview_text(view: dict[str, Any]) -> list[str]:
    lines = [f"Сценарий: {view['title']}", f"Утверждён: {view.get('approved_at', 'нет')}"]
    record = view["record"]
    lines.append(f"Запись: {record['object']} {record['ref']}, база {record['base']}")
    for item in record["values"]:
        planned = " → ".join(_text(value) for value in item["planned"])
        lines.append(f"  {item['attribute']}: сейчас {_text(item['current'])}; будет {planned}")
    lines.append("Будет сделано:")
    lines += [f"  - {item['action']}" for item in view["effects"]]
    if view["target_records"]:
        lines.append("Записи приёмника сейчас:")
        lines += [f"  {_text(item)}" for item in view["target_records"]]
    if view["blockers"]:
        lines.append("Запускать нельзя:")
        lines += [f"  - {reason}" for reason in view["blockers"]]
    return lines


def _result_text(result: dict[str, Any]) -> list[str]:
    lines = [f"Сценарий: {result['title']}"]
    for step in result["steps"]:
        name = f"steps[{step['step']}]" if "step" in step else "запись"
        lines.append(f"{name} {step['kind']}: {step['state']}{_why(step)}")
        if step["kind"] == "exchange" and step["state"] != "ok":
            lines.append(
                f"  сообщение: ждали {_text(step['expected'])}, есть {_text(step['actual'])}"
            )
        for check in step.get("checks", ()):
            lines.append(
                f"  {check['check']}: {check['state']}; ждали {_text(check['expected'])}, "
                f"получено {_text(check['actual'])}{_why(check)}"
            )
    finish = result["finish"]
    lines.append(f"Завершение {finish['mode']}: {finish['state']}{_why(finish)}")
    if finish["state"] not in ("ok", "skipped"):
        lines.append(f"Осталось в базах: {_text(finish.get('left'))}")
    lines.append(f"Исход: {result['verdict']} — {_TITLES[result['verdict']]}")
    lines += [f"  {reason}" for reason in result["reasons"]]
    lines.append(result.get("report_error") or f"Отчёт: {result['report_path']}")
    return lines


def _why(item: Mapping[str, Any]) -> str:
    reason = item.get("reason")
    return f" ({_text(reason)})" if reason else ""


def _text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _run(arguments: argparse.Namespace, service: Kd2Service) -> tuple[int, dict[str, Any]]:
    path = arguments.file
    if not _is_absolute(path):
        # Относительный путь сервер отсчитал бы от рабочей папки, а человек — от текущей.
        path = str(Path(os.getcwd()) / path)
    preview = service.live_scenario_run(path)
    if not arguments.apply:
        return (OK if preview["ready"] else INCOMPLETE), preview
    if not preview["approved"]:
        raise Kd2Error(
            f"{preview['approval_note']}. Из командной строки записывает только утверждённый "
            "сценарий: live_scenario_save с approve=true"
        )
    result = service.live_scenario_run(path, "apply", preview["preview_hash"])
    return exit_code(result), result


def main(argv: Sequence[str] | None = None, service: Kd2Service | None = None) -> int:
    utf8_stdout()
    parser = _Parser(prog="python -m kd_rules_mcp.scenario", description=__doc__)
    parser.add_argument("file", help="файл *.scenario.json")
    parser.add_argument("--apply", action="store_true", help="записать в базы и провести обмены")
    parser.add_argument("--json", action="store_true", help="ответ целиком, JSON")
    try:
        arguments = parser.parse_args(argv)
    except SystemExit as stop:
        return stop.code if isinstance(stop.code, int) else REFUSED
    try:
        if service is None:
            service = Kd2Service(Settings.from_env())
        _refuse_disabled(service.settings)
        code, result = _run(arguments, service)
    except KeyboardInterrupt:
        return _failed(
            arguments, INCOMPLETE, "interrupted", "прервано: что успел прогон — в scenario.json"
        )
    except LiveBaseRefusedError as error:
        return _failed(arguments, REFUSED, error.code, str(error))
    except LiveError as error:
        return _failed(arguments, INCOMPLETE, error.code, str(error))
    except (Kd2Error, ValueError) as error:
        return _failed(arguments, REFUSED, getattr(error, "code", "refused"), str(error))
    except Exception as error:
        return _failed(arguments, INCOMPLETE, "internal", f"{type(error).__name__}: {error}")
    if arguments.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("\n".join(_preview_text(result) if "blockers" in result else _result_text(result)))
    return code


def _failed(arguments: argparse.Namespace, code: int, kind: str, message: str) -> int:
    if arguments.json:
        print(json.dumps({"code": kind, "message": message}, ensure_ascii=False, indent=2))
    else:
        print(message, file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
