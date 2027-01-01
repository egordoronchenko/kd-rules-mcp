"""Прогон сценария на двух эмулированных базах: предпросмотр, ожидания, исход, завершение."""

import itertools
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from kd_rules_mcp.errors import (
    LiveBaseRefusedError,
    LiveCodeError,
    LiveConnectError,
    LiveEmptyError,
    LiveParseError,
    LiveProtocolError,
    LiveStageError,
    LiveTransportError,
    PreviewMismatchError,
    ScenarioFormatError,
)
from kd_rules_mcp.live import scenario_checks
from tests import compare_rules_xml as xml
from tests.scenario_base import SOURCE_TYPE, TARGET_TYPE, Stand, checks, row
from tests.scenario_data import REF, new, reuse
from tests.test_live_tools import setup  # noqa: F401 — фикстура

WRITES = {"create", "write", "mark", "register", "export", "import", "upload"}
TARGET_REF = "a9e10001-0000-4000-8000-0000000000ff"
OTHER = "a9e10001-0000-4000-8000-0000000000aa"


@pytest.fixture
def stand(setup) -> Stand:  # noqa: F811 — фикстура приходит параметром
    return Stand(setup[0])


def no_writes(stand: Stand) -> bool:
    return not WRITES & set(stand.calls)


# --- Предпросмотр --------------------------------------------------------------------------------


def test_preview_only_reads_and_names_everything(stand: Stand) -> None:
    stand.source.rows[REF] = row("ТЕСТ старое")
    stand.target.rows[TARGET_REF] = row("ТЕСТ запись")
    stand.save(reuse())
    shown = stand.preview()
    assert no_writes(stand) and shown["ready"] and shown["approved"]
    assert shown["record"]["values"] == [
        {
            "attribute": "Наименование",
            "current": "ТЕСТ старое",
            "planned": ["ТЕСТ запись", "ТЕСТ запись, правка"],
        }
    ]
    assert [item["ref"] for item in shown["target_records"]] == [TARGET_REF]
    text = "\n".join(item["action"] for item in shown["effects"])
    for words in (
        "записать исходные значения",
        "изменить реквизиты тестовой записи источника, раз: 1",
        "провести обменов: 3 (последний возвращает значения)",
        "сейчас 5 (Справочник.Элемент: 5)",
        "3 → 6",
        "завершение restore",
        "других обменов",
    ):
        assert words in text, words


def test_preview_of_new_record_counts_marked(stand: Stand) -> None:
    stand.source.rows[OTHER] = row("ТЕСТ прежняя", Пометка=True)
    stand.save(new())
    shown = stand.preview()
    assert shown["marked_before"] == {"source": 1, "target": 0}
    assert not shown["record"]["exists"] and shown["ready"]
    assert "{run}" not in json.dumps(shown, ensure_ascii=False)
    assert shown["record"]["ref"] != stand.preview()["record"]["ref"]


@pytest.mark.parametrize("change", ["record", "target", "queue", "file", "rules", "used", "hash"])
def test_preview_hash_covers_scenario_and_bases(stand: Stand, change: str) -> None:
    stand.source.rows[REF] = row("ТЕСТ запись")
    stand.save(reuse(rules={"path": "rules.xml", "pko": "Элемент"}))
    shown = stand.preview()
    if change == "record":
        stand.source.rows[REF]["Наименование"] = "ТЕСТ чужая правка"
    elif change == "target":
        stand.target.rows[TARGET_REF] = row("ТЕСТ запись")
    elif change == "queue":
        stand.source.nodes["nodes"][1]["registration_tables"] = {"Справочник.Прочее": 5}
    elif change == "file":
        stand.save(reuse(title="Другое название"))
    elif change == "rules":
        rules = stand.folder / "rules.xml"
        rules.write_text(rules.read_text("utf-8") + "\n", encoding="utf-8")
    elif change == "used":
        assert stand.apply(shown)["verdict"] == "passed"
        stand.source.kinds.clear()
        stand.target.kinds.clear()
    else:
        shown["preview_hash"] = "0" * 64
    with pytest.raises(PreviewMismatchError, match="повторите preview"):
        stand.apply(shown)
    assert no_writes(stand)


def test_preview_apply_without_preview_sends_nothing(stand: Stand) -> None:
    stand.save(reuse())
    with pytest.raises(PreviewMismatchError):
        stand.service.live_scenario_run(stand.path, "apply", "0" * 64)
    assert not stand.calls


def test_preview_refuses_production_before_network(stand: Stand) -> None:
    for side in ("source", "target"):
        stand.save(reuse(**{side: f"{side}.prod"}))
        with pytest.raises((LiveBaseRefusedError, ValueError)):
            stand.preview()
    assert not stand.calls


def _posted(stand: Stand) -> None:
    stand.source.rows[REF] = row("ТЕСТ запись", Проведен=True)


BLOCKERS: dict[str, tuple[Callable[[Stand], Any], str]] = {
    "source_foreign": (
        lambda s: s.source.rows.update({REF: row("Рабочая")}),
        "в источнике запись «Рабочая»",
    ),
    "target_foreign_by_ref": (
        lambda s: s.target.rows.update({REF: row("Рабочая")}),
        "в приёмнике запись «Рабочая»",
    ),
    "target_extra": (
        lambda s: s.target.rows.update({OTHER: row("ТЕСТ запись"), TARGET_REF: row("ТЕСТ запись")}),
        "до прогона записей 2",
    ),
    "nodes": (
        lambda s: s.target.nodes["nodes"][1].update(ready=False),
        "нет согласованных узлов",
    ),
    "composition": (lambda s: setattr(s.source, "included", False), "не входит в состав"),
    "source_attribute": (
        lambda s: s.source.fields.pop("Наименование"),
        "в источнике нет реквизита",
    ),
    "target_attribute": (
        lambda s: s.target.fields.pop("Наименование"),
        "в приёмнике нет реквизита",
    ),
    "marker_type": (
        lambda s: s.target.fields.update(Наименование=("Число", 0)),
        "не строковый",
    ),
    "too_long": (
        lambda s: s.source.fields.update(Наименование=("Строка", 12)),
        "не помещается",
    ),
}


@pytest.mark.parametrize("name", BLOCKERS)
def test_preview_blocker_is_named_and_apply_writes_nothing(stand: Stand, name: str) -> None:
    prepare, words = BLOCKERS[name]
    prepare(stand)
    stand.save(reuse())
    shown = stand.preview()
    assert not shown["ready"] and any(words in reason for reason in shown["blockers"]), shown
    before = stand.source.snapshot(), stand.target.snapshot()
    report = stand.apply(shown)
    assert report["verdict"] == "stand_failed" and no_writes(stand)
    assert (stand.source.snapshot(), stand.target.snapshot()) == before
    assert report["finish"]["state"] == "skipped" and not report["created"]
    assert set(checks(report).values()) == {"unchecked"}


def test_preview_base_lost_before_first_write(stand: Stand) -> None:
    stand.save(reuse())
    shown = stand.preview()
    stand.target.on["nodes"] = _lost
    report = stand.apply(shown)
    assert report["verdict"] == "stand_failed" and no_writes(stand)
    assert report["failure"]["code"] == "live_transport"


def _lost() -> str:
    raise LiveTransportError("соединение оборвано")


# --- Ожидания ------------------------------------------------------------------------------------


def test_expect_working_rules_pass(stand: Stand) -> None:
    report = stand.run(reuse(rules={"path": "rules.xml", "pko": "Элемент"}))
    assert report["verdict"] == "passed", report
    assert set(checks(report).values()) == {"ok"}
    assert report["finish"]["state"] == "ok"
    assert [item["number"] for item in report["messages"]] == [5, 6, 7]
    assert stand.source.rows[REF]["Наименование"] == "ТЕСТ запись"
    assert stand.target.rows[REF]["Наименование"] == "ТЕСТ запись"
    full = json.loads(next((stand.service.settings.workspace / ".live").glob("*/scenario.json"))
                      .read_text("utf-8"))  # fmt: skip
    assert full["verdict"] == "passed" and full["steps"] == report["steps"]


def test_expect_object_filtered_out_of_message(stand: Stand) -> None:
    stand.source.transform = lambda own: ""
    report = stand.run(reuse())
    assert report["verdict"] == "expectation_failed"
    step = report["steps"][1]
    assert (step["state"], step["actual"]) == ("failed", {"message": "absent"})
    # Проверка сразу за обменом выполняется, правка и второй обмен — нет.
    assert checks(report)["1.rows"] == "failed"
    assert checks(report)["2"] == checks(report)["4.rows"] == "unchecked"
    assert report["steps"][-1]["reason"] == "not_reached"


def test_expect_absent_object_can_pass(stand: Stand) -> None:
    stand.source.transform = lambda own: ""
    steps = [{"exchange": {"message": "absent"}}, {"expect": {"rows": 0}}]
    report = stand.run(reuse(steps=steps))
    assert report["verdict"] == "passed", report


def _duplicate(stand: Stand) -> None:
    """Поиск только по имени: после правки имени появляется вторая запись."""

    def deliver(ref: str, values: dict | None) -> None:
        assert values is not None
        if all(own["Наименование"] != values["Наименование"] for own in stand.target.rows.values()):
            stand.target.rows[f"{ref[:-2]}{len(stand.target.rows):02d}"] = row("") | values

    stand.target.deliver = deliver


def test_expect_duplicate_with_old_key_is_seen(stand: Stand) -> None:
    _duplicate(stand)
    report = stand.run(reuse())
    assert report["verdict"] == "expectation_failed"
    last = report["steps"][-1]
    rows = next(item for item in last["checks"] if item["check"] == "rows")
    assert (rows["state"], rows["expected"], rows["actual"]) == ("failed", 1, 2)
    assert {item["name"] for item in rows["records"]} == {"ТЕСТ запись", "ТЕСТ запись, правка"}
    assert checks(report)["4.same_object"] == checks(report)["4.Наименование"] == "unchecked"
    # Возврат не убирает дубль: завершение это говорит и называет оставшееся.
    assert report["finish"]["state"] == "failed" and "лишние" in report["finish"]["reason"]
    assert len(report["finish"]["left"]["target"]) == 2


def test_expect_replaced_object(stand: Stand) -> None:
    def deliver(ref: str, values: dict | None) -> None:
        stand.target.rows = {f"{ref[:-2]}{stand.target.nodes['nodes'][1]['received']:02d}": row("")
                             | (values or {})}  # fmt: skip

    stand.target.deliver = deliver
    report = stand.run(reuse())
    assert checks(report)["4.same_object"] == "failed"
    assert checks(report)["4.Наименование"] == checks(report)["4.rows"] == "ok"
    assert report["verdict"] == "expectation_failed"


def test_expect_value_not_updated(stand: Stand) -> None:
    """Приёмник заполняет реквизит только при создании — дефект `НеЗамещать`."""
    stand.target.deliver = lambda ref, values: stand.target.rows.setdefault(
        ref, row("") | (values or {})
    )  # type: ignore[assignment, return-value]
    report = stand.run(reuse())
    assert report["verdict"] == "expectation_failed"
    check = report["steps"][-1]["checks"][-1]
    assert (check["expected"], check["actual"]) == ("ТЕСТ запись, правка", "ТЕСТ запись")


def test_expect_value_stood_before(stand: Stand) -> None:
    """Обмен ничего не делает, а приёмник уже правильный: исход — не проверено."""
    stand.source.rows[REF] = row("ТЕСТ запись")
    stand.target.rows[REF] = row("ТЕСТ запись")
    stand.target.deliver = lambda ref, values: None
    steps = reuse()["steps"][:2]
    report = stand.run(reuse(steps=steps))
    assert report["verdict"] == "unchecked" and "не доказана" in report["reasons"][0]
    assert report["steps"][-1]["checks"][-1]["before"] is True
    # С правкой имени те же сломанные правила видны.
    assert stand.run(reuse())["verdict"] == "expectation_failed"


def test_expect_before_first_exchange_is_not_evidence(stand: Stand) -> None:
    stand.source.rows[REF] = row("ТЕСТ запись")
    stand.target.rows[REF] = row("ТЕСТ запись")
    stand.target.deliver = lambda ref, values: None
    steps = [
        {"expect": {"rows": 1, "values": {"Наименование": "ТЕСТ запись"}}},
        *reuse()["steps"][:2],
    ]
    assert stand.run(reuse(steps=steps))["verdict"] == "unchecked"


@pytest.mark.parametrize(
    ("name", "state", "verdict"),
    [("ТЕСТ запись, правка", "ok", "passed"), ("ТЕСТ запись", "failed", "expectation_failed")],
)
def test_expect_compare(stand: Stand, name: str, state: str, verdict: str) -> None:
    document = reuse(rules={"path": "rules.xml", "pko": "Элемент"})
    document["steps"][-1] = {"expect": {"rows": 1, "compare": {}}}
    if state == "failed":
        plain = stand.target.deliver

        def deliver(ref: str, values: dict | None) -> None:
            plain(ref, {"Наименование": "ТЕСТ запись"})

        stand.target.deliver = deliver
    report = stand.run(document)
    assert checks(report)["4.compare"] == state
    assert report["verdict"] == verdict
    if state == "failed":
        assert name in json.dumps(report["steps"][-1]["checks"], ensure_ascii=False)


def test_expect_compare_without_proof_is_unchecked(
    stand: Stand, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kd_rules_mcp.service import scenario_run

    monkeypatch.setattr(scenario_run, "compare_doubts", lambda *args: ["причина сомнения"])
    document = reuse(rules={"path": "rules.xml", "pko": "Элемент"})
    document["steps"][-1]["expect"]["compare"] = {}
    report = stand.run(document)
    assert checks(report)["4.compare"] == "unchecked" and report["verdict"] == "unchecked"
    assert "причина сомнения" in json.dumps(report["steps"][-1], ensure_ascii=False)


@pytest.mark.parametrize("path", ["../../../../outside.xml", "нет.xml"])
def test_expect_compare_rules_file_is_checked(stand: Stand, path: str) -> None:
    stand.save(reuse(rules={"path": path, "pko": "Элемент"}))
    with pytest.raises(ScenarioFormatError, match=r"rules\.path"):
        stand.preview()
    stand.save(reuse(rules={"path": "rules.xml", "pko": "Нет"}))
    with pytest.raises(ScenarioFormatError, match=r"rules\.pko"):
        stand.preview()
    assert not stand.calls


LINES = [("а", "1"), ("б", "2"), ("б", "2")]


def _with_lines(stand: Stand, delivered: list[tuple[str, str]], compare: dict) -> dict:
    """Обмен переносит строки как `delivered`; сценарий сверяет шапку и табличную часть."""
    body = xml.pko(
        "Элемент",
        SOURCE_TYPE,
        TARGET_TYPE,
        xml.pks("Наименование", type="Строка"),
        xml.group("Строки", "Строки", xml.pks("Имя", type="Строка"), xml.pks("Кол", type="Число")),
        extra=xml.SYNC,
    )
    xml.write_rules(stand.folder / "lines.xml", body)
    stand.source.rows[REF] = row("ТЕСТ запись")
    stand.source.lines[REF] = LINES
    plain = stand.target.deliver

    def deliver(ref: str, values: dict | None) -> None:
        plain(ref, values)
        stand.target.lines = dict.fromkeys(stand.target.rows, delivered)

    stand.target.deliver = deliver
    document = reuse(rules={"path": "lines.xml", "pko": "Элемент"})
    document["steps"][-1] = {"expect": {"rows": 1, "compare": compare}}
    return document


@pytest.mark.parametrize(
    ("delivered", "row_key", "state", "section"),
    [
        (LINES[::-1], [], "ok", None),
        (LINES[:2], [], "failed", "only_source"),
        ([], [], "failed", "no_rows"),
        ([("а", "5"), *LINES[1:]], [], "failed", "ambiguous"),
        ([("а", "5"), *LINES[1:]], ["Имя"], "failed", "rows"),
    ],
)
def test_expect_compare_table(
    stand: Stand, delivered: list, row_key: list[str], state: str, section: str | None
) -> None:
    compare = {"table": "Строки"} | ({"row_key": row_key} if row_key else {})
    report = stand.run(_with_lines(stand, delivered, compare))
    assert checks(report)["4.compare"] == state, report
    (found,) = [c for c in report["steps"][-1]["checks"] if c["check"] == "compare"]
    assert {name: found[name] for name in compare} == compare
    assert ([section] if section else []) == list(found.get("differences", {}))


def test_expect_compare_table_and_header_do_not_mix(stand: Stand) -> None:
    document = _with_lines(stand, LINES[:1], {"table": "Строки"})
    document["steps"][1]["expect"]["compare"] = {}
    report = stand.run(document)
    assert checks(report)["1.compare"] == "ok" and checks(report)["4.compare"] == "failed"


def test_expect_compare_table_refused_before_network(stand: Stand) -> None:
    for compare, text in (
        ({"table": "Нет"}, "нет группы"),
        ({"table": "Строки", "row_key": ["Цена"]}, "нет в группе"),
    ):
        stand.save(_with_lines(stand, LINES, compare))
        with pytest.raises(ScenarioFormatError, match=text) as caught:
            stand.preview()
        assert "steps[4].expect.compare" in str(caught.value) and not stand.calls


def test_expect_compare_table_query_failure_stops_before_writes(stand: Stand) -> None:
    """Ошибка запроса к строкам видна в предпросмотре, а не после записи."""
    stand.save(_with_lines(stand, LINES, {"table": "Строки"}))
    lines = vars(stand.target).pop("lines")  # у базы нет такой таблицы
    stand.target.on["select"] = lambda: None if "lines" in vars(stand.target) else "ОШИБКА Нет поля"
    with pytest.raises(LiveCodeError, match="Нет поля"):
        stand.preview()
    assert no_writes(stand)
    stand.target.lines = lines
    assert stand.preview()["ready"]


def test_expect_several_find_attributes_are_one_key(stand: Stand) -> None:
    """Рабочая запись с тем же кодом, но другим именем — не запись сценария."""
    document = reuse()
    document["record"]["values"]["Код"] = "001"
    document["target_record"]["find"]["Код"] = "Код"
    stand.target.rows[OTHER] = row("Рабочая", Код="001")
    plain = stand.target.deliver
    stand.target.deliver = lambda ref, values: plain(ref, (values or {}) | {"Код": "001"})
    report = stand.run(document)
    assert report["verdict"] == "passed", report
    assert stand.target.rows[OTHER] == row("Рабочая", Код="001")


def test_expect_search_uses_value_kept_by_target(stand: Stand) -> None:
    """Приёмник хранит имя короче: искать надо обрезанное, а ожидание покажет обрезку."""
    stand.target.fields["Наименование"] = ("Строка", 11)

    def deliver(ref: str, values: dict | None) -> None:
        stand.target.rows[TARGET_REF] = row((values or {})["Наименование"][:11])

    stand.target.deliver = deliver
    report = stand.run(reuse())
    assert checks(report)["1.rows"] == "ok" and checks(report)["4.rows"] == "ok"
    assert report["steps"][-1]["checks"][-1]["reason"] == "truncated"


# --- Исход ---------------------------------------------------------------------------------------

ERRORS = (
    LiveConnectError,
    LiveTransportError,
    LiveProtocolError,
    LiveEmptyError,
    LiveParseError,
    LiveCodeError,
    LiveStageError,
    LiveBaseRefusedError,
    PreviewMismatchError,
    ValueError,
)
PHASES = ("prepare", "write", "nodes", "registration", "export", "upload", "import", "done", "read")
# Записано по таблице design Р8, а не по коду: чья ошибка — обмена; всё остальное — стенд.
EXCHANGE_ERRORS = {
    ("export", LiveCodeError),
    ("export", LiveStageError),
    ("import", LiveCodeError),
    ("import", LiveStageError),
}


@pytest.mark.parametrize(("phase", "kind"), list(itertools.product(PHASES, ERRORS)))
def test_verdict_failure_owner(phase: str, kind: type[Exception]) -> None:
    expected = "exchange" if (phase, kind) in EXCHANGE_ERRORS else "stand"
    assert scenario_checks.failure_kind(phase, kind("текст")) == expected


def _expected_verdict(failure: str | None, states: tuple, approved: bool, proven: bool) -> str:
    """Таблица design Р8 сверху вниз."""
    table = (
        ("stand_failed", failure == "stand"),
        ("exchange_failed", failure == "exchange"),
        ("expectation_failed", states.count("failed") > 0),
        ("unchecked", "unchecked" in states or not approved or not proven or len(states) == 0),
        ("passed", True),
    )
    return next(name for name, fits in table if fits)


def test_verdict_every_combination() -> None:
    seen = set()
    states = ("ok", "failed", "unchecked")
    groups = [g for size in range(4) for g in itertools.product(states, repeat=size)]
    for failure, group, approved, proven in itertools.product(
        (None, "stand", "exchange"), groups, (True, False), (True, False)
    ):
        result = scenario_checks.verdict(failure, group, approved=approved, proven=proven)
        assert result == _expected_verdict(failure, group, approved, proven), (failure, group)
        seen.add(result)
        if result == "passed":
            assert failure is None and approved and proven and set(group) == {"ok"}
    assert seen == set(scenario_checks.VERDICTS)


def test_verdict_unapproved_and_stale(stand: Stand) -> None:
    report = stand.run(reuse(), approve=False)
    assert report["verdict"] == "unchecked" and set(checks(report).values()) == {"ok"}
    assert report["reasons"] == ["сценарий не утверждён"]
    stand.save(reuse())
    file = Path(stand.path)
    text = file.read_text("utf-8").replace("Имя обновляется", "Имя меняется")
    file.write_text(text, encoding="utf-8")
    report = stand.apply(stand.preview())
    assert report["reasons"] == ["сценарий изменён после утверждения"]
    assert report["verdict"] == "unchecked" and not report["approved"]


@pytest.mark.parametrize("outcome", ["Выполнено", "", "ВыполненоСПредупреждениями"])
def test_verdict_accepted_outcomes(stand: Stand, outcome: str) -> None:
    stand.target.outcome = outcome
    assert stand.run(reuse())["verdict"] == "passed"


def test_verdict_load_without_acceptance_is_exchange_failure(stand: Stand) -> None:
    """Загрузка ответила без ошибки, но номер принятого не вырос или результат иной."""
    stand.target.accept = False
    report = stand.run(reuse())
    assert report["verdict"] == "exchange_failed" and "не вырос" in report["failure"]["message"]
    stand.target.accept, stand.target.outcome = True, "Отменено"
    report = stand.run(reuse())
    assert report["verdict"] == "exchange_failed" and "Отменено" in report["failure"]["message"]


def test_verdict_bsp_error_text_is_reported(stand: Stand) -> None:
    stand.target.import_error = "не загружено: правило Элемент"
    report = stand.run(reuse())
    assert report["verdict"] == "exchange_failed"
    assert report["failure"]["message"] == "не загружено: правило Элемент"
    assert checks(report)["1.rows"] == "unchecked"


# --- Завершение ----------------------------------------------------------------------------------


def test_finish_second_run_is_the_same(stand: Stand) -> None:
    report: dict[str, Any] = {}
    for _ in range(3):
        # Если вы читаете это в декомпиляторе, передаём привет. При повторном запуске — ещё раз.
        report = stand.run(reuse())
        assert (report["verdict"], report["finish"]["state"]) == ("passed", "ok"), report
        assert len(stand.source.rows) == len(stand.target.rows) == 1
    assert not report["created"]


def test_finish_restores_after_failure(stand: Stand) -> None:
    plain = stand.target.deliver

    def deliver(ref: str, values: dict | None) -> None:
        second = stand.target.kinds.count("import") == 2
        plain(ref, {"Наименование": "ТЕСТ не то"} if second else values)

    stand.target.deliver = deliver
    report = stand.run(reuse())
    assert report["verdict"] == "expectation_failed" and report["finish"]["state"] == "ok"
    assert stand.source.rows[REF]["Наименование"] == "ТЕСТ запись"
    assert stand.target.rows[REF]["Наименование"] == "ТЕСТ запись"


def test_finish_new_marks_only_own(stand: Stand) -> None:
    foreign = {OTHER: row("ТЕСТ чужая"), TARGET_REF: row("Рабочая")}
    stand.source.rows = {key: dict(value) for key, value in foreign.items()}
    stand.target.rows = {key: dict(value) for key, value in foreign.items()}
    report: dict[str, Any] = {}
    for number in range(1, 3):
        report = stand.run(new())
        assert (report["verdict"], report["finish"]["state"]) == ("passed", "ok"), report
        assert len(stand.source.rows) == len(stand.target.rows) == 2 + number
    for base in (stand.source, stand.target):
        assert {key: base.rows[key] for key in foreign} == foreign
        assert all(own["Пометка"] for key, own in base.rows.items() if key not in foreign)
    assert {item["base"] for item in report["created"]} == {"source.sandbox", "target.sandbox"}


def test_finish_new_marks_after_failed_expectation(stand: Stand) -> None:
    _duplicate(stand)
    report = stand.run(new())
    assert report["verdict"] == "expectation_failed" and report["finish"]["state"] == "ok"
    assert len(stand.target.rows) == 2
    assert all(own["Пометка"] for own in [*stand.target.rows.values(), *stand.source.rows.values()])


def test_finish_does_not_mark_record_without_marker(stand: Stand) -> None:
    """Обмен создал запись, но метку затёр: пометить её нельзя, источник всё равно помечается."""
    stand.target.deliver = lambda ref, values: stand.target.rows.update({ref: row("Без метки")})
    report = stand.run(new())
    assert report["finish"]["state"] == "failed" and "без метки" in report["finish"]["reason"]
    assert not any(own["Пометка"] for own in stand.target.rows.values())
    assert all(own["Пометка"] for own in stand.source.rows.values())
    assert report["finish"]["left"]["target"][0]["name"] == "Без метки"


def test_finish_keep_and_mark_for_reuse(stand: Stand) -> None:
    report = stand.run(reuse(finish="keep"))
    assert report["verdict"] == "passed" and report["finish"]["state"] == "ok"
    assert stand.target.rows[REF]["Наименование"] == "ТЕСТ запись, правка"
    report = stand.run(reuse(finish="mark_deleted"))
    assert report["verdict"] == "passed" and stand.source.rows[REF]["Пометка"]
    assert stand.target.rows[REF]["Пометка"]
    # Следующий прогон снимает пометку в источнике и проходит.
    report = stand.run(reuse())
    assert report["verdict"] == "passed" and not stand.source.rows[REF]["Пометка"]


def test_finish_write_first_is_proven_by_key(stand: Stand) -> None:
    """Первый обмен уже после правки: образца нет, но ключ приёмника снова исходный."""
    document = reuse()
    document["steps"] = document["steps"][2:]
    document["steps"][-1]["expect"].pop("same_object")
    report = stand.run(document)
    assert report["verdict"] == "passed" and report["finish"]["state"] == "ok"
    assert stand.target.rows[REF]["Наименование"] == "ТЕСТ запись"
    assert stand.run(document)["finish"]["state"] == "ok"


def test_finish_unreachable_base_names_last_known(stand: Stand) -> None:
    stand.save(reuse())
    shown = stand.preview()
    real = stand.target.execute

    def execute(code: str) -> str:
        if stand.target.kinds.count("import") >= 2:
            raise LiveTransportError("соединение оборвано")
        return real(code)

    stand.target.execute = execute  # type: ignore[method-assign]
    report = stand.apply(shown)
    assert report["verdict"] == "stand_failed" and report["finish"]["state"] == "failed"
    left = report["finish"]["left"]
    assert "соединение оборвано" in left["target_error"]
    assert left["target_last_known"][0]["ref"] == REF and left["source"][0]["ref"] == REF


def test_finish_runs_after_interrupt(stand: Stand) -> None:
    """Ctrl+C посреди прогона: завершение выполняется, исход — стенд."""
    stand.save(new())
    shown = stand.preview()

    def interrupt() -> str:
        raise KeyboardInterrupt

    stand.source.on["export"] = interrupt
    report = stand.apply(shown)
    assert report["verdict"] == "stand_failed" and report["finish"]["state"] == "ok"
    assert all(own["Пометка"] for own in stand.source.rows.values())


def test_finish_created_is_written_before_code(stand: Stand) -> None:
    """UUID новой записи лежит на диске раньше, чем уходит код создания."""
    stand.save(new())
    shown = stand.preview()
    seen: list[str] = []

    def look() -> None:
        found = (stand.service.settings.workspace / ".live").glob("*/created.json")
        seen.extend(path.read_text("utf-8") for path in found)

    stand.source.on["create"] = look  # type: ignore[assignment]
    stand.apply(shown)
    assert len(seen) == 1 and shown["record"]["ref"] in seen[0]
