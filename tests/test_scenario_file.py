"""Файл сценария: строгий разбор, путь в ошибке, утверждение."""

import json
from pathlib import Path
from typing import Any

import pytest

from kd_rules_mcp.errors import ScenarioFormatError
from kd_rules_mcp.live import scenario as model
from tests.scenario_data import new, reuse

ROOT = Path(__file__).parents[1]
EXAMPLE = ROOT / "docs/examples/exchange.scenario.json"


def load(document: Any) -> model.Scenario:
    return model.load_scenario(json.dumps(document, ensure_ascii=False).encode())[1]


def put(document: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    """Заменяет или удаляет (`...`) поле по пути `a.b.0.c`."""
    *parents, last = path.split(".")
    place: Any = document
    for name in parents:
        place = place[int(name) if name.isdigit() else name]
    key: Any = int(last) if last.isdigit() else last
    if value is ...:
        del place[key]
    else:
        place[key] = value
    return document


def refused(document: dict[str, Any]) -> tuple[str, str]:
    with pytest.raises(ScenarioFormatError) as caught:
        load(document)
    return caught.value.details["path"], caught.value.details["reason"]


def test_parse_reuse_and_new() -> None:
    found = load(reuse())
    assert (found.record.mode, found.finish, found.exchanges) == ("reuse", "restore", 2)
    assert found.record.values == {"Наименование": model.Value("Строка", "ТЕСТ запись")}
    assert [type(step).__name__ for step in found.steps] == [
        "Exchange",
        "Expect",
        "Write",
        "Exchange",
        "Expect",
    ]
    assert found.steps[0] == model.Exchange("whole")
    created = load(new())
    assert (created.record.ref, created.finish) == (None, "mark_deleted")
    filled = model.substitute(created, "ab12cd")
    assert filled.record.values["Наименование"].text == "ТЕСТ ab12cd"
    assert [value.text for value in model.planned_values(filled, "наименование")] == [
        "ТЕСТ ab12cd",
        "ТЕСТ ab12cd правка",
    ]
    assert model.RUN not in repr(filled)


@pytest.mark.parametrize(
    "path,value,where",
    [
        ("password", "x", "password"),
        ("version", 2, "version"),
        ("version", True, "version"),
        ("version", 1.0, "version"),
        ("title", "  ", "title"),
        ("plan", "План; Удалить", "plan"),
        ("plan", ["План"], "plan"),
        ("source", "http://host/base", "source"),
        ("source", "sandbox", "source"),
        ("target", "source.sandbox", "target"),
        ("record.object", "РегистрСведений.Имя", "record.object"),
        ("record.object", "Справочник.Имя.Часть", "record.object"),
        ("record.mode", "any", "record.mode"),
        ("record.ref", "не UUID", "record.ref"),
        ("record.ref", "00000000-0000-0000-0000-000000000000", "record.ref"),
        ("record.ref", ..., "record.ref"),
        ("record.code", "Сообщить(1)", "record.code"),
        ("record.values", {}, "record.values"),
        ("record.values.Товары.Цена", 1, None),
        ("record.values.Проведен", True, "record.values.Проведен"),
        ("record.values.ссылка", "x", "record.values.ссылка"),
        ("record.values.НАИМЕНОВАНИЕ", "ТЕСТ", "record.values.НАИМЕНОВАНИЕ"),
        ("record.values.Наименование", "Рабочая", "record.values.Наименование"),
        ("record.values.Наименование", 5, "record.values.Наименование"),
        ("record.values.Код", None, "record.values.Код"),
        ("record.values.Код", [1], "record.values.Код"),
        ("record.values.Код", "x {run}", "record.values.Код"),
        ("record.values.Код", 1e30, "record.values.Код"),
        ("record.values.Код", {"type": "Число"}, "record.values.Код.value"),
        ("record.values.Код", {"type": "Число", "value": "1e5"}, "record.values.Код.value"),
        ("record.values.Код", {"type": "Число", "value": 1}, "record.values.Код.value"),
        ("record.values.Код", {"type": "Файл", "value": "1"}, "record.values.Код.type"),
        ("record.values.Код", {"type": "ТабЛица.Имя", "value": ""}, "record.values.Код.type"),
        ("record.values.Код", {"type": "Дата", "value": "2026-02-30T00:00:00"}, None),
        ("record.values.Код", {"type": "Булево", "value": "1"}, "record.values.Код.value"),
        ("record.values.Код", {"type": "СправочникСсылка.Валюты", "value": "643"}, None),
        ("record.marker.prefix", "ТЕ", "record.marker.prefix"),
        ("record.marker.prefix", "  ТЕСТ", "record.marker.prefix"),
        ("record.marker.attribute", "Код", "record.marker.attribute"),
        ("target_record.find", {}, "target_record.find"),
        ("target_record.find", {"Код": "Код"}, "target_record.find.Код"),
        ("target_record.find", {"Ссылка": "Наименование"}, "target_record.find.Ссылка"),
        ("target_record.marker_attribute", "Имя.Имя", "target_record.marker_attribute"),
        ("rules", {"path": "C:/x/rules.xml", "pko": "П"}, "rules.path"),
        ("rules", {"path": "/x/rules.xml", "pko": "П"}, "rules.path"),
        ("rules", {"path": "\\\\host\\rules.xml", "pko": "П"}, "rules.path"),
        ("rules", {"path": "rules.xml"}, "rules.pko"),
        ("steps", [], "steps"),
        ("steps", [{"exchange": {}}], "steps"),
        ("steps", [{"expect": {"rows": 1}}], "steps"),
        ("steps.0", {"execute": "код"}, "steps[0].execute"),
        ("steps.0", {"exchange": {}, "expect": {"rows": 1}}, "steps[0]"),
        ("steps.0", {"exchange": {"message": "uncertain"}}, "steps[0].exchange.message"),
        ("steps.0", {"expect": {"same_object": True}}, "steps[0].expect.same_object"),
        ("steps.1", {"expect": {}}, "steps[1].expect"),
        ("steps.1", {"expect": {"rows": -1}}, "steps[1].expect.rows"),
        ("steps.1", {"expect": {"rows": True}}, "steps[1].expect.rows"),
        ("steps.1", {"expect": {"same_object": False}}, "steps[1].expect.same_object"),
        ("steps.1", {"expect": {"rows": 0, "values": {"Код": "1"}}}, "steps[1].expect.rows"),
        ("steps.1", {"expect": {"compare": {}}}, "steps[1].expect.compare"),
        ("steps.1", {"expect": {"compare": True}}, "steps[1].expect.compare"),
        ("steps.1", {"expect": {"compare": {"fields": []}}}, "steps[1].expect.compare.fields"),
        ("steps.1", {"expect": {"compare": {"table": " "}}}, "steps[1].expect.compare.table"),
        ("steps.1", {"expect": {"compare": {"row_key": ["А"]}}}, "steps[1].expect.compare.table"),
        (
            "steps.1",
            {"expect": {"compare": {"table": "Т", "row_key": "А"}}},
            "steps[1].expect.compare.row_key",
        ),
        (
            "steps.1",
            {"expect": {"compare": {"table": "Т", "row_key": ["А", "а "]}}},
            "steps[1].expect.compare.row_key",
        ),
        ("steps.1", {"expect": {"values": {"Код": None}}}, "steps[1].expect.values.Код"),
        ("steps.2", {"write": {"Код": "1"}}, "steps[2].write.Код"),
        ("steps.2", {"write": {"наименование": "Договор"}}, "steps[2].write.наименование"),
        ("finish", "delete", "finish"),
        ("finish", ..., "finish"),
        ("approval", {"date": "2027-1-1", "content_sha256": "0" * 64}, "approval.date"),
        ("approval", {"date": "2027-01-01", "content_sha256": "abc"}, "approval.content_sha256"),
        ("approval", {"date": "2027-01-01", "name": "x"}, "approval.name"),
    ],
)
def test_refuse_names_the_place(path: str, value: Any, where: str | None) -> None:
    document = reuse()
    if path == "record.values.Товары.Цена":
        document["record"]["values"]["Товары.Цена"] = 1
        where = "record.values.Товары.Цена"
    else:
        put(document, path, value)
    found, reason = refused(document)
    assert reason
    assert found == where if where is not None else found.startswith(path)


@pytest.mark.parametrize(
    "path,value,where",
    [
        ("record.ref", "a9e10001-0000-4000-8000-000000000003", "record.ref"),
        ("record.values.Наименование", "ТЕСТ", "target_record.find"),
        ("steps.2", {"write": {"Наименование": "ТЕСТ правка"}}, "target_record.find"),
        ("record.marker.prefix", "ТЕСТ {run}", "record.marker.prefix"),
        ("finish", "restore", "finish"),
    ],
)
def test_refuse_new_record(path: str, value: Any, where: str) -> None:
    assert refused(put(new(), path, value))[0] == where


def test_refuse_limits() -> None:
    steps = reuse()["steps"]
    assert refused(reuse(steps=[*steps, *[{"expect": {"rows": 1}}] * 26]))[0] == "steps"
    assert refused(reuse(steps=[*[{"exchange": {}}] * 6, steps[1]]))[0] == "steps[5]"
    assert load(reuse(steps=[*[{"exchange": {}}] * 5, *[steps[1]] * 25])).exchanges == 5


@pytest.mark.parametrize(
    "text,where",
    [
        (b'{"version": 1, "version": 1}', "version"),
        (b'{"record": {"ref": "a", "ref": "b"}}', "record.ref"),
        (b'{"steps": [{"expect": {"rows": NaN}}]}', "steps[0].expect.rows"),
        (b'{"record": {"values": {"A": 0.10}}}', "record.values.A"),
        (b'{"record": {"values": {"A": 12345678901234567890.1}}}', "record.values.A"),
        (b'{"title": "\\ud800"}', "title"),
        (b"[1]", ""),
        (b"{", ""),
        (b"\xff\xfe", ""),
        (b"[" * 100_000, ""),
        (b'{"a":' * 50 + b"1" + b"}" * 50, ".".join("a" * 13)),
        (b'{"version": ' + b"1" * 5000 + b"}", ""),
        (b" " * (model.MAX_BYTES + 1), ""),
    ],
    ids=lambda value: str(value[:20]) if isinstance(value, bytes) else "",
)
def test_refuse_json_that_loses_data(text: bytes, where: str) -> None:
    with pytest.raises(ScenarioFormatError) as caught:
        model.load_scenario(text)
    assert caught.value.details["path"] == where


def test_parse_values_become_cells() -> None:
    document = reuse()
    document["record"]["values"] |= {
        "Число": 12.5,
        "Булево": False,
        "Дата": {"type": "дата", "value": "2026-01-02T03:04:05"},
        "Валюта": {
            "type": "справочникссылка.Валюты",
            "value": "A9E10001-0000-4000-8000-00000000000A",
        },
        "Вид": {"type": "ПеречислениеСсылка.Виды", "value": "Первый"},
    }
    values = load(document).record.values
    assert {name: (value.cell().kind, value.cell().type) for name, value in values.items()} == {
        "Наименование": ("string", ""),
        "Число": ("number", ""),
        "Булево": ("boolean", ""),
        "Дата": ("date", ""),
        "Валюта": ("ref", "Справочник.Валюты"),
        "Вид": ("enum", "Перечисление.Виды"),
    }
    assert values["Валюта"].spec() == {
        "type": "СправочникСсылка.Валюты",
        "value": "a9e10001-0000-4000-8000-00000000000a",
    }


def test_approval_belongs_to_the_content() -> None:
    document = model.with_approval(reuse(), "2027-01-01")
    assert load(document).approved
    shuffled = dict(reversed(document.items()))
    assert load(shuffled).approved
    put(document, "steps.1.expect.values.Наименование", "ТЕСТ другое")
    found = load(document)
    assert not found.approved and found.approval_stale
    assert not load(reuse()).approved and not load(reuse()).approval_stale
    assert "approval" not in model.with_approval(document, None)


def test_example_is_valid_and_approved() -> None:
    document, found = model.load_scenario(EXAMPLE.read_bytes())
    assert found.approved and model.render(document) == EXAMPLE.read_bytes()


def test_example_in_tools_reference_is_valid() -> None:
    """Образец, по которому агент пишет файл, разбирается."""
    text = (ROOT / "docs/tools.md").read_text("utf-8")
    section = text[text.index("### `live_scenario_save`, `live_scenario_run`") :]
    body = section[section.index("```json") + 7 :]
    scenario = load(json.loads(body[: body.index("```")]))
    assert scenario.exchanges == 2 and not scenario.approved
    for form in model.FORMS:
        assert f"`{form}`" in section
