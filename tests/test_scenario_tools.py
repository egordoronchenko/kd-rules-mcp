"""`live_scenario_save` и оба инструмента через MCP."""

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from mcp.client import Client

from kd_rules_mcp.errors import FileChangedError, Kd2Error, ScenarioFormatError, WorkspacePathError
from kd_rules_mcp.server import create_server, error_payload
from kd_rules_mcp.service import Kd2Service, Settings
from tests.scenario_base import Stand
from tests.scenario_data import new, reuse
from tests.test_live_tools import setup  # noqa: F401 — фикстура

pytestmark = pytest.mark.anyio


@pytest.fixture
def stand(setup) -> Stand:  # noqa: F811 — фикстура приходит параметром
    return Stand(setup[0])


def sha(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def test_save_writes_validated_file(stand: Stand) -> None:
    view = stand.service.live_scenario_save(stand.path, reuse())
    assert view["written"] and not view["approved"] and "approved_at" not in view
    assert view["sha256"] == sha(stand.path) and "вымышлен" in view["reminder"]
    assert json.loads(Path(stand.path).read_text("utf-8")) == reuse()
    assert not stand.calls


def test_save_refuses_bad_document_and_keeps_file(stand: Stand) -> None:
    stand.save(reuse())
    before = sha(stand.path)
    with pytest.raises(ScenarioFormatError) as caught:
        stand.service.live_scenario_save(stand.path, reuse(password="x"), False, before)
    payload = error_payload(caught.value, stand.service)
    assert payload["code"] == "scenario_format" and payload["path"] == "password"
    assert sha(stand.path) == before


def test_save_approval_belongs_to_content(stand: Stand) -> None:
    first = stand.save(reuse(), approve=True)
    assert first["approved"]
    # То же содержимое без approve — утверждение остаётся, файл не меняется.
    again = stand.save(reuse(), approve=False)
    assert again["approved"] and not again["written"] and again["sha256"] == first["sha256"]
    changed = stand.save(reuse(title="Другое"), approve=False)
    assert not changed["approved"] and changed["content_sha256"] != first["content_sha256"]
    # Утвердить то, что лежит на диске, можно, не передавая содержимое.
    done = stand.service.live_scenario_save(stand.path, None, True, changed["sha256"])
    assert done["approved"] and done["content_sha256"] == changed["content_sha256"]


def test_save_does_not_trust_approval_in_arguments(stand: Stand, tmp_path: Path) -> None:
    stand.save(reuse(), approve=True)
    approved = json.loads(Path(stand.path).read_text("utf-8"))
    other = str(stand.folder / "other.scenario.json")
    assert not stand.service.live_scenario_save(other, approved)["approved"]


@pytest.mark.parametrize("expected", [None, "0" * 64])
def test_save_does_not_replace_changed_file(stand: Stand, expected: str | None) -> None:
    stand.save(reuse())
    before = sha(stand.path)
    with pytest.raises(FileChangedError) as caught:
        stand.service.live_scenario_save(stand.path, new(), False, expected)
    payload = error_payload(caught.value, stand.service)
    assert payload["code"] == "file_changed" and payload["sha256"] == before == sha(stand.path)
    assert "rules_diff" not in payload["message"]


def test_save_expected_hash_of_missing_file(stand: Stand) -> None:
    with pytest.raises(FileChangedError, match="уже нет"):
        stand.service.live_scenario_save(stand.path, reuse(), False, "0" * 64)
    with pytest.raises(Kd2Error, match="не найден"):
        stand.service.live_scenario_save(stand.path)


@pytest.mark.parametrize("name", ["check.json", "check.scenario.xml", "projects.yaml"])
def test_save_and_run_need_scenario_name(stand: Stand, name: str) -> None:
    path = str(stand.folder / name)
    with pytest.raises(ScenarioFormatError, match="имя файла"):
        stand.service.live_scenario_save(path, reuse())
    with pytest.raises(ScenarioFormatError, match="имя файла"):
        stand.service.live_scenario_run(path)
    assert not Path(path).exists()


def test_save_only_in_writable_folders(stand: Stand, tmp_path: Path) -> None:
    for place in (
        tmp_path / "source" / "x.scenario.json",
        stand.service.settings.workspace / ".projects" / "x.scenario.json",
        "../x.scenario.json",
    ):
        with pytest.raises(WorkspacePathError):
            stand.service.live_scenario_save(str(place), reuse())
    assert not (tmp_path / "source" / "x.scenario.json").exists()
    stand.service.settings.rules_dirs["source"] = tmp_path / "rules"
    (tmp_path / "rules").mkdir()
    saved = stand.service.live_scenario_save(str(tmp_path / "rules" / "x.scenario.json"), reuse())
    assert Path(saved["path"]).exists()


def test_file_from_rules_folder_runs_under_another_path(stand: Stand, tmp_path: Path) -> None:
    """Та же папка правил на другой машине: файл не меняется, меняется только путь к папке."""
    here, there = tmp_path / "rules", tmp_path / "другая машина" / "Правила"
    here.mkdir()
    shutil.copy(stand.folder / "rules.xml", here)
    stand.service.settings.rules_dirs["source"] = here
    name = "check.scenario.json"
    document = reuse(rules={"path": "rules.xml", "pko": "Элемент"})
    stand.service.live_scenario_save(str(here / name), document, True)
    there.parent.mkdir()
    here.rename(there)
    stand.service.settings.rules_dirs["source"] = there
    stand.path = str(there / name)
    report = stand.apply(stand.preview())
    assert report["verdict"] == "passed", report


def test_relative_path_is_the_same_for_save_and_run(stand: Stand) -> None:
    name = r"scenarios\relative.scenario.json"
    saved = stand.service.live_scenario_save(name, reuse(), True)
    assert Path(saved["path"]) == (stand.folder / "relative.scenario.json").resolve()
    assert stand.service.live_scenario_run(name)["ready"]


def test_save_warns_about_rules_it_cannot_use(stand: Stand) -> None:
    view = stand.save(reuse(rules={"path": "rules.xml", "pko": "Нет"}))
    assert "rules.pko" in view["warnings"][0]
    assert "warnings" not in stand.save(reuse(rules={"path": "rules.xml", "pko": "Элемент"}))


async def test_tools_through_mcp(stand: Stand) -> None:
    async with Client(create_server(stand.service)) as client:

        async def call(name: str, **arguments: Any) -> Any:
            result = await client.call_tool(name, arguments)
            text = getattr(result.content[0], "text", "")
            return result.is_error, json.loads(text[text.index("{") :])

        failed, view = await call(
            "live_scenario_save", path=stand.path, scenario=reuse(), approve=True
        )
        assert not failed and view["approved"]
        failed, shown = await call("live_scenario_run", path=stand.path)
        assert not failed and shown["ready"]
        arguments = {"path": stand.path, "mode": "apply"}
        failed, error = await call("live_scenario_run", **arguments)
        assert failed and error["code"] == "preview_mismatch"
        failed, report = await call(
            "live_scenario_run", **arguments, expected_preview_hash=shown["preview_hash"]
        )
        assert not failed and report["verdict"] == "passed"
        # Неуспех после первой записи — ответ с исходом, а не ошибка инструмента.
        stand.target.import_error = "правило упало"
        _, shown = await call("live_scenario_run", path=stand.path)
        failed, report = await call(
            "live_scenario_run", **arguments, expected_preview_hash=shown["preview_hash"]
        )
        assert not failed and report["verdict"] == "exchange_failed"


async def test_read_only_mode_hides_both(tmp_path: Path) -> None:
    settings = Settings(
        cache_dir=tmp_path / "cache", workspace=tmp_path / "workspace", read_only=True
    )
    async with Client(create_server(Kd2Service(settings))) as client:
        names = {tool.name for tool in (await client.list_tools()).tools}
    assert not {"live_scenario_save", "live_scenario_run"} & names and "live_status" in names


def test_long_values_are_cut_only_in_answer(stand: Stand) -> None:
    stand.source.fields["Наименование"] = stand.target.fields["Наименование"] = ("Строка", 900)
    long = "ТЕСТ " + "д" * 800
    document = reuse(steps=[{"exchange": {}}, {"expect": {"values": {"Наименование": long}}}])
    document["record"]["values"] = {"Наименование": long}
    report = stand.run(document)
    assert report["verdict"] == "passed" and len(json.dumps(report, ensure_ascii=False)) < 6000
    assert long in Path(report["report_path"]).read_text("utf-8")
