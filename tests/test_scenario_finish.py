"""Завершение прогона: чужие записи, пометки, итоговое чтение, временный файл, код выхода."""

import itertools
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from kd_rules_mcp.errors import LiveTransportError, WorkspacePathError
from kd_rules_mcp.live.scenario import render, with_approval
from kd_rules_mcp.scenario import exit_code
from tests.scenario_base import Base, Stand, _number, row
from tests.scenario_data import REF, new, reuse
from tests.test_live_tools import setup  # noqa: F401 — фикстура

FOREIGN = "a9e10001-0000-4000-8000-0000000000aa"
FINISHES = ("restore", "keep", "mark_deleted")


@pytest.fixture
def stand(setup) -> Stand:  # noqa: F811 — фикстура приходит параметром
    return Stand(setup[0])


def intercept(base: Base, action: Callable[[str, str], str | None]) -> None:
    """Вызов базы проходит через `action(вид, код)`; `None` — исполнить как обычно."""
    plain = base.execute

    def execute(code: str) -> str:
        answer = action(base.kind(code), code)
        return plain(code) if answer is None else answer

    base.execute = execute  # type: ignore[method-assign]


# --- Составной ключ ------------------------------------------------------------------------------


def _composite(finish: str) -> dict[str, Any]:
    """Прогон пишет ключи (запись, A) и (запись, правка; B)."""
    document = reuse(finish=finish)
    document["record"]["values"]["Код"] = "A"
    document["target_record"]["find"]["Код"] = "Код"
    document["steps"][2]["write"]["Код"] = "B"
    return document


@pytest.mark.parametrize("finish", FINISHES)
@pytest.mark.parametrize("code", ["A", "B", "C"])
@pytest.mark.parametrize("name", ["ТЕСТ запись", "ТЕСТ запись, правка", "ТЕСТ иная"])
def test_composite_key_is_matched_as_a_whole(
    stand: Stand, name: str, code: str, finish: str
) -> None:
    """Запись с именем одного шага и кодом другого — чужая; с целым записанным ключом — дубль."""
    written = (name, code) in (("ТЕСТ запись", "A"), ("ТЕСТ запись, правка", "B"))
    stand.target.rows[FOREIGN] = row(name, Код=code)
    before = dict(stand.target.rows[FOREIGN])

    def deliver(ref: str, values: dict[str, Any] | None) -> None:
        own = row("") | (values or {}) | {"Код": stand.source.rows[ref]["Код"]}
        stand.target.rows[ref] = own

    stand.target.deliver = deliver
    report = stand.run(_composite(finish))
    assert report["verdict"] == ("expectation_failed" if written else "passed"), report["steps"]
    if not written:
        assert stand.target.rows[FOREIGN] == before
        assert report["finish"]["state"] == "ok" and FOREIGN not in json.dumps(report)


# --- Пометка удаления ----------------------------------------------------------------------------

ANSWERS: dict[str, Callable[[Base, str], str]] = {
    "empty": lambda base, code: "OK {}",
    "other_ref": lambda base, code: 'OK {"ref": "' + FOREIGN + '"}',
    "garbage": lambda base, code: "не ответ",
    "refused": lambda base, code: "ОШИБКА нет прав",
}


def _lost(base: Base, code: str) -> str:
    raise LiveTransportError("соединение оборвано")


@pytest.mark.parametrize("executed", [True, False], ids=["executed", "not_executed"])
@pytest.mark.parametrize("answer", [*ANSWERS, "lost"])
@pytest.mark.parametrize("side", ["source", "target"])
@pytest.mark.parametrize("build", [new, lambda: reuse(finish="mark_deleted")], ids=["new", "reuse"])
def test_mark_is_judged_by_final_read(
    stand: Stand, build: Callable[[], dict], side: str, answer: str, executed: bool
) -> None:
    """Каким бы ни был ответ, `ok` — только если в базе пометка есть."""
    base: Base = getattr(stand, side)
    plain = base.execute

    def mark(kind: str, code: str) -> str | None:
        if kind != "mark":
            return None
        if executed:
            plain(code)
        return ANSWERS.get(answer, _lost)(base, code)

    intercept(base, mark)
    report = stand.run(build())
    finish = report["finish"]
    place = "источнике" if side == "source" else "приёмнике"
    said = any(f"в {place} помечена на удаление" in text for text in finish["actions"])
    assert report["verdict"] == "passed"
    assert all(own["Пометка"] is executed for own in base.rows.values())
    assert said is executed
    assert (finish["state"], exit_code(report)) == (("ok", 0) if executed else ("failed", 2))
    assert executed or f"в {place} запись" in finish["reason"]


@pytest.mark.parametrize("side", ["source", "target"])
def test_mark_undone_by_handler_is_not_reported_as_done(stand: Stand, side: str) -> None:
    """Код пометки ответил успехом, но в базе её нет: подписка или другой сеанс её снял."""
    base: Base = getattr(stand, side)
    plain = base.execute

    def mark(kind: str, code: str) -> str | None:
        if kind != "mark":
            return None
        answer = plain(code)
        for own in base.rows.values():
            own["Пометка"] = False
        return answer

    intercept(base, mark)
    report = stand.run(new())
    assert report["finish"]["state"] == "failed" and exit_code(report) == 2
    assert "не помечена на удаление" in report["finish"]["reason"]


# --- Итоговое чтение -----------------------------------------------------------------------------


@pytest.mark.parametrize("finish", FINISHES)
@pytest.mark.parametrize("side", ["source", "target"])
def test_final_read_failure_is_not_ok(stand: Stand, side: str, finish: str) -> None:
    """Сбой самого последнего чтения: что в базе, неизвестно, и завершение это говорит."""
    base: Base = getattr(stand, side)
    stand.save(reuse(finish=finish))
    stand.apply(stand.preview())
    shown = stand.preview()
    base.kinds.clear()
    stand.apply(shown)
    last = base.kinds.count("select")
    shown = stand.preview()
    seen = itertools.count(1)

    def read(kind: str, code: str) -> str | None:
        if kind == "select" and next(seen) == last:
            raise LiveTransportError("соединение оборвано")
        return None

    intercept(base, read)
    report = stand.apply(shown)
    assert report["verdict"] == "passed"
    assert report["finish"]["state"] == "unchecked" and exit_code(report) == 2
    assert "соединение оборвано" in report["finish"]["reason"]
    assert f"{side}_error" in report["finish"]["left"]


def _vanish(base: Base) -> None:
    del base.rows[REF]


def _rename(base: Base) -> None:
    base.rows[REF]["Наименование"] = "ТЕСТ изменено"


def _flip(base: Base) -> None:
    base.rows[REF]["Пометка"] = not base.rows[REF]["Пометка"]


def _add(base: Base) -> None:
    """Вторая запись с тем же ключом."""
    base.rows[FOREIGN] = dict(base.rows[REF]) | {"Пометка": False}


def _replace(base: Base) -> None:
    base.rows[FOREIGN] = base.rows.pop(REF)


# Что случилось с базой перед последним чтением → где завершение обязано это назвать. Записано
# отдельно от кода: у источника дубль не виден (он читается по UUID), имя помеченной не обещано.
DAMAGE: list[tuple[Callable[[Base], None], str, tuple[str, ...]]] = [
    (_vanish, "source", FINISHES),
    (_vanish, "target", FINISHES),
    (_replace, "source", FINISHES),
    (_replace, "target", FINISHES),
    (_flip, "source", FINISHES),
    (_flip, "target", FINISHES),
    (_rename, "source", ("restore", "keep")),
    (_rename, "target", ("restore", "keep")),
    (_add, "source", ()),
    (_add, "target", FINISHES),
]


@pytest.mark.parametrize("finish", FINISHES)
@pytest.mark.parametrize(
    ("damage", "side", "named"), DAMAGE, ids=[f"{d.__name__[1:]}-{s}" for d, s, _ in DAMAGE]
)
def test_final_state_is_compared_with_promise(
    stand: Stand, damage: Callable[[Base], None], side: str, named: tuple[str, ...], finish: str
) -> None:
    """Последнее чтение удалось, но в базе не то, что обещано: `failed`, код 2."""
    base: Base = getattr(stand, side)
    stand.save(reuse(finish=finish))
    stand.apply(stand.preview())
    shown = stand.preview()
    base.kinds.clear()
    stand.apply(shown)
    last = base.kinds.count("select")
    shown = stand.preview()
    seen = itertools.count(1)

    def read(kind: str, code: str) -> None:
        if kind == "select" and next(seen) == last:
            damage(base)

    intercept(base, read)
    report = stand.apply(shown)
    assert next(seen) == last + 1
    assert report["verdict"] == "passed"
    expected = ("failed", 2) if finish in named else ("ok", 0)
    assert (report["finish"]["state"], exit_code(report)) == expected, report["finish"]


@pytest.mark.parametrize("finish", FINISHES)
def test_source_lost_during_last_exchange_is_named(stand: Stand, finish: str) -> None:
    """Запись источника исчезла во время последнего обмена, до чтений завершения."""
    plain = stand.target.deliver
    last = 3 if finish == "restore" else 2

    def deliver(ref: str, values: dict[str, Any] | None) -> None:
        plain(ref, values)
        if stand.target.kinds.count("import") == last:
            del stand.source.rows[ref]

    stand.target.deliver = deliver
    report = stand.run(reuse(finish=finish))
    assert report["verdict"] == "passed" and exit_code(report) == 2
    assert "в источнике нет тестовой записи" in report["finish"]["reason"]


# --- Запись не удалась ---------------------------------------------------------------------------


@pytest.mark.parametrize("finish", FINISHES)
@pytest.mark.parametrize("fault", ["refused", "lost_before", "lost_after", "garbage"])
@pytest.mark.parametrize("kind", ["create", "initial", "step"])
def test_finish_after_failed_write_tells_the_truth(
    stand: Stand, kind: str, fault: str, finish: str
) -> None:
    """Посланное значение — ещё не записанное: завершение судит по тому, что могло случиться."""
    document = reuse(finish=finish)
    if kind != "create":
        stand.run(reuse(finish="keep"))
    if kind == "step":
        stand.run(reuse())
    before = stand.source.snapshot()
    plain, seen = stand.source.execute, itertools.count()

    def write(call: str, code: str) -> str | None:
        if call != ("create" if kind == "create" else "write") or next(seen):
            return None
        if fault == "lost_after":
            plain(code)
        if fault.startswith("lost"):
            raise LiveTransportError("соединение оборвано")
        return "ОШИБКА отказ записи" if fault == "refused" else "не ответ"

    intercept(stand.source, write)
    report = stand.run(document)
    finished = report["finish"]
    assert report["verdict"] == "stand_failed" and exit_code(report) == 2
    # Связь вернулась сразу, вмешательств в базу не было: завершению ничто не мешает.
    assert finished["state"] in ("ok", "unchecked"), finished
    rows = stand.source.rows
    if finish == "keep" and fault != "lost_after":
        assert rows == before
    if finish == "restore" and rows:
        # Возврат — в обеих базах, а не только там, где сорвалась запись.
        assert rows[REF]["Наименование"] == "ТЕСТ запись"
        assert stand.target.rows[REF]["Наименование"] == "ТЕСТ запись"
    if finish == "mark_deleted" and rows:
        assert rows[REF]["Пометка"]
    if finish != "mark_deleted" or kind != "create" or fault == "lost_after":
        assert bool(rows) is (kind != "create" or fault == "lost_after")
    again = stand.run(document)
    assert (again["verdict"], again["finish"]["state"]) == ("passed", "ok"), again


@pytest.mark.parametrize("leak", [False, True], ids=["filtered", "leaked"])
@pytest.mark.parametrize("fault", [None, "export", "initial"])
def test_restore_of_object_that_must_not_go(stand: Stand, fault: str | None, leak: bool) -> None:
    """Сценарий ждёт, что объект не уйдёт: возвращать нечего, пока он и правда не ушёл."""
    stand.source.rows[REF] = row("ТЕСТ запись, правка" if fault == "initial" else "ТЕСТ запись")
    stand.source.transform = lambda own: None if leak else ""
    steps = [
        {"write": {"Наименование": "ТЕСТ запись, правка"}},
        {"exchange": {"message": "absent"}},
        {"expect": {"rows": 0}},
    ]
    once = itertools.count()
    if fault is not None:
        kind = "export" if fault == "export" else "write"
        stand.source.on[kind] = lambda: None if next(once) else "ОШИБКА отказ"
    report = stand.run(reuse(steps=steps))
    finish = report["finish"]
    assert stand.source.rows[REF]["Наименование"] == "ТЕСТ запись"
    if fault is None:
        assert report["verdict"] == ("expectation_failed" if leak else "passed")
    if not leak:
        assert finish["state"] == "ok" and not stand.target.rows, finish
    elif REF in stand.target.rows:
        assert stand.target.rows[REF]["Наименование"] == "ТЕСТ запись"
        assert finish["state"] != "ok"


@pytest.mark.parametrize("sample", [False, True], ids=["write_first", "exchange_first"])
@pytest.mark.parametrize("touched", [False, True], ids=["kept", "changed"])
def test_restore_keeps_target_record_that_gets_nothing(
    stand: Stand, touched: bool, sample: bool
) -> None:
    """Объект не уходит, а в приёмнике уже есть запись с другим именем: обещано её не менять."""
    stand.source.rows[REF] = row("ТЕСТ запись")
    stand.target.rows[REF] = row("ТЕСТ старое")
    stand.source.transform = lambda own: ""
    steps: list[dict[str, Any]] = [
        {"write": {"Наименование": "ТЕСТ запись, правка"}},
        {"exchange": {"message": "absent"}},
        {"expect": {"rows": 1, "values": {"Наименование": "ТЕСТ старое"}}},
    ]
    if sample:
        steps.insert(0, {"exchange": {"message": "absent"}})
    for _ in range(2):
        report = stand.run(reuse(steps=steps))
        assert (report["verdict"], exit_code(report)) == ("passed", 0), report["finish"]
    if touched:
        # Кто-то изменил приёмник, пока запись источника возвращалась.
        plain = stand.source.execute

        def rename(kind: str, code: str) -> str | None:
            if kind == "write" and stand.source.rows[REF]["Наименование"] != "ТЕСТ запись":
                stand.target.rows[REF]["Наименование"] = "ТЕСТ иное"
            return plain(code)

        intercept(stand.source, rename)
        report = stand.run(reuse(steps=steps))
        assert report["finish"]["state"] == "failed"
        assert exit_code(report) == 2


@pytest.mark.parametrize(
    ("fault", "known", "sent"),
    [
        ("ОШИБКА отказ", "ТЕСТ запись", None),
        ("не ответ", "ТЕСТ запись", "ТЕСТ запись, правка"),
    ],
)
def test_last_known_separates_read_from_sent(
    stand: Stand, fault: str, known: str, sent: str | None
) -> None:
    """База пропала после неудачной записи: прочитанное и посланное названы порознь."""
    down: list[bool] = []

    def fail(kind: str, code: str) -> str | None:
        if down:
            raise LiveTransportError("соединение оборвано")
        if kind == "write":
            down.append(True)
            return fault
        return None

    intercept(stand.source, fail)
    left = stand.run(reuse(finish="keep"))["finish"]["left"]
    assert left["source_last_known"]["values"] == {"Наименование": known}
    assert [item["values"]["Наименование"] for item in left.get("source_unconfirmed", ())] == (
        [] if sent is None else [sent]
    )


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("12345678901234567890123456789012345678", "12345678901234567890123456789012345678"),
        ("-1.50", "-1.5"),
        ("0.00", "0"),
        ("-0", "0"),
        ("100", "100"),
        ("0.0000000000000000000000000000001", "0.0000000000000000000000000000001"),
    ],
)
def test_emulator_keeps_number_exactly(text: str, kept: str) -> None:
    assert _number(text) == kept


# --- Типы значений и регистр имён ----------------------------------------------------------------


@pytest.mark.parametrize("finish", FINISHES)
@pytest.mark.parametrize(
    ("name", "first", "second"),
    [
        ("Сумма", {"type": "Число", "value": "1.50"}, {"type": "Число", "value": "0"}),
        ("Сумма", {"type": "Число", "value": "0"}, {"type": "Число", "value": "-2"}),
        ("Активен", True, False),
        ("Активен", False, True),
        (
            "Срок",
            {"type": "Дата", "value": "2027-01-01T00:00:00"},
            {"type": "Дата", "value": "0001-01-01T00:00:00"},
        ),
        ("Код", "A", ""),
        ("Код", "", "б"),
    ],
)
def test_value_types_pass_through_the_run(
    stand: Stand, name: str, first: Any, second: Any, finish: str
) -> None:
    """Число, булево, дата и пустое значение: запись, передача, ожидание, возврат; регистр любой."""
    document = reuse(finish=finish)
    document["record"]["values"][name] = first
    document["steps"][1]["expect"]["values"][name.upper()] = first
    document["steps"][2]["write"] = {name.lower(): second}
    document["steps"][4]["expect"]["values"] = {name: second}

    def deliver(ref: str, values: dict[str, Any] | None) -> None:
        stand.target.rows[ref] = dict(stand.source.rows[ref])

    stand.target.deliver = deliver
    for _ in range(2):
        report = stand.run(document)
        assert (report["verdict"], report["finish"]["state"]) == ("passed", "ok"), report
    # Правила, которые реквизит не передают, при тех же значениях не проходят.
    stand.target.deliver = lambda ref, values: stand.target.rows[ref].update(values or {})
    stand.target.rows[REF][name] = stand.source.rows[REF][name]
    report = stand.run(document)
    assert report["verdict"] == "expectation_failed", report


# --- Временный файл ------------------------------------------------------------------------------


@pytest.mark.parametrize("broken", [False, True], ids=["passed", "exchange_failed"])
@pytest.mark.parametrize("finish", FINISHES)
def test_temporary_file_left_is_named(stand: Stand, finish: str, broken: bool) -> None:
    stand.target.fail = "cleanup"
    stand.target.import_error = "правило не загружено" if broken else ""
    report = stand.run(reuse(finish=finish))
    assert report["verdict"] == ("exchange_failed" if broken else "passed")
    assert report["finish"]["state"] == "failed" and exit_code(report) == 2
    assert "временный файл на сервере приёмника остался" in report["finish"]["reason"]


# --- Путь сценария -------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["outside.scenario.json", "missing.scenario.json"])
def test_scenario_outside_connected_folders_is_refused(
    stand: Stand, tmp_path: Path, name: str
) -> None:
    """Чужая папка: отказ до чтения файла и до баз, есть там файл или нет."""
    outside = tmp_path / "outside.scenario.json"
    outside.write_bytes(render(with_approval(reuse(), "2027-01-01")))
    assert not stand.service._inside_connected(outside)
    with pytest.raises(Exception, match=r"не входит|вне рабочей папки") as caught:
        stand.service.live_scenario_run(str(outside.with_name(name)))
    assert name.startswith("missing") or isinstance(caught.value, WorkspacePathError)
    with pytest.raises(WorkspacePathError):
        stand.service.live_scenario_run("../../outside.scenario.json")
    assert not stand.calls


def test_restored_record_is_kept(stand: Stand) -> None:
    """Обычный прогон: завершение `ok`, причин нет, записи прежние."""
    report = stand.run(reuse())
    assert report["finish"]["state"] == "ok" and "reason" not in report["finish"]
    assert exit_code(report) == 0 and stand.target.rows[REF]["Наименование"] == "ТЕСТ запись"
