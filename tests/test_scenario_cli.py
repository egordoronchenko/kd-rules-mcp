"""`python -m kd_rules_mcp.scenario`: предпросмотр без `--apply`, коды выхода, вывод."""

import dataclasses
import itertools
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from kd_rules_mcp.errors import LiveTransportError
from kd_rules_mcp.scenario import exit_code, main
from tests.scenario_base import Stand
from tests.scenario_data import new, reuse
from tests.test_live_tools import setup  # noqa: F401 — фикстура

WRITES = {"create", "write", "mark", "register", "export", "import"}


@pytest.fixture
def stand(setup) -> Stand:  # noqa: F811 — фикстура приходит параметром
    return Stand(setup[0])


def no_writes(stand: Stand) -> bool:
    return not WRITES & set(stand.calls)


def test_exit_code_table() -> None:
    """Коды design Р10: 0 — пройден и завершён, 1 — обмен и ожидание при целых базах, иначе 2."""
    verdicts = ("passed", "expectation_failed", "exchange_failed", "stand_failed", "unchecked")
    for verdict, state in itertools.product(verdicts, ("ok", "failed", "unchecked", "skipped")):
        expected = 2
        if verdict in ("expectation_failed", "exchange_failed") and state in ("ok", "skipped"):
            expected = 1
        if (verdict, state) == ("passed", "ok"):
            expected = 0
        assert exit_code({"verdict": verdict, "finish": {"state": state}}) == expected


def test_without_apply_only_preview(stand: Stand, capsys: pytest.CaptureFixture[str]) -> None:
    stand.save(reuse())
    assert main([stand.path], stand.service) == 0
    text = capsys.readouterr().out
    assert "Будет сделано" in text and "провести обменов: 3" in text and no_writes(stand)
    stand.source.included = False
    assert main([stand.path], stand.service) == 2
    assert "Запускать нельзя" in capsys.readouterr().out


def test_apply_passed_and_defect_returned(stand: Stand, capsys: pytest.CaptureFixture[str]) -> None:
    stand.save(reuse())
    assert main([stand.path, "--apply"], stand.service) == 0
    assert "Исход: passed" in capsys.readouterr().out
    stand.target.deliver = lambda ref, values: None
    assert main([stand.path, "--apply"], stand.service) == 1
    text = capsys.readouterr().out
    assert "steps[4] expect: failed" in text
    assert "ждали ТЕСТ запись, правка, получено ТЕСТ запись" in text


def test_apply_json(stand: Stand, capsys: pytest.CaptureFixture[str]) -> None:
    stand.save(new())
    assert main([stand.path, "--apply", "--json"], stand.service) == 0
    assert json.loads(capsys.readouterr().out)["verdict"] == "passed"
    assert main([str(stand.folder / "нет.scenario.json"), "--json"], stand.service) == 3
    assert json.loads(capsys.readouterr().out)["message"]


def test_apply_refuses_unapproved(stand: Stand, capsys: pytest.CaptureFixture[str]) -> None:
    stand.save(reuse(), approve=False)
    assert main([stand.path, "--apply"], stand.service) == 3
    assert "не утверждён" in capsys.readouterr().err and no_writes(stand)


def test_unfinished_cleanup_is_not_zero(stand: Stand, capsys: pytest.CaptureFixture[str]) -> None:
    stand.save(new())
    stand.target.on["mark"] = lambda: "ОШИБКА нет прав"
    assert main([stand.path, "--apply"], stand.service) == 2
    text = capsys.readouterr().out
    assert "Исход: passed" in text and "Осталось в базах" in text and "нет прав" in text


def test_stand_lost(stand: Stand) -> None:
    stand.save(reuse())

    def lost() -> str:
        raise LiveTransportError("соединение оборвано")

    stand.target.on["nodes"] = lost
    assert main([stand.path], stand.service) == 2
    assert main([stand.path, "--apply"], stand.service) == 2


@pytest.mark.parametrize("arguments", [[], ["--unknown"], ["a.scenario.json", "b.scenario.json"]])
def test_wrong_arguments(stand: Stand, arguments: list[str]) -> None:
    assert main(arguments, stand.service) == 3


def test_wrong_file(stand: Stand) -> None:
    Path(stand.path).write_text("{", encoding="utf-8")
    assert main([stand.path], stand.service) == 3
    assert main([str(stand.folder / "rules.xml")], stand.service) == 3
    assert not stand.calls


def test_disabled_tool_refuses(stand: Stand) -> None:
    stand.save(reuse())
    settings = stand.service.settings
    for change in ({"read_only": True}, {"disabled_tools": ("live_*",)}):
        stand.service.settings = dataclasses.replace(settings, **change)
        assert main([stand.path, "--apply"], stand.service) == 3
    assert not stand.calls


def test_relative_path_from_current_folder(stand: Stand, monkeypatch: pytest.MonkeyPatch) -> None:
    stand.save(reuse())
    monkeypatch.chdir(stand.folder)
    assert main(["check.scenario.json"], stand.service) == 0


def test_host_path_is_translated(stand: Stand) -> None:
    """В контейнере передают путь машины: его переводит карта путей."""
    stand.save(reuse())
    mapping = type(stand.service.settings.path_map)
    pairs = [("Q:/проект/scenarios", str(stand.folder))]
    path_map = mapping.parse(";".join(f"{a}={b}" for a, b in pairs))
    stand.service.settings = dataclasses.replace(stand.service.settings, path_map=path_map)
    assert main([r"Q:\проект\scenarios\check.scenario.json"], stand.service) == 0


def test_module_runs_without_service(tmp_path: Path) -> None:
    """Настоящий процесс: настройки из окружения, код выхода доходит до оболочки."""
    environment = os.environ | {
        "KD2_WORKSPACE": str(tmp_path / "workspace"),
        "KD2_CACHE_DIR": str(tmp_path / "cache"),
        "KD2_PROJECTS_FILE": str(tmp_path / "projects.yaml"),
    }
    done = subprocess.run(
        [sys.executable, "-m", "kd_rules_mcp.scenario", "нет.scenario.json"],
        capture_output=True,
        env=environment,
        cwd=tmp_path,
        timeout=60,
        check=False,
    )
    assert done.returncode == 3 and "нет.scenario.json" in done.stderr.decode("utf-8")
