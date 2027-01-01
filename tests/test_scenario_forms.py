"""Полный перебор небольших значений: что обещает завершение и правду ли оно говорит.

Ожидания здесь считает отдельный простой код по самим базам (`kept_promise`), а не по ответу и не по
функциям сервера. Проверяются обе стороны: «выполнено» — только если это так, и на исправном прогоне
выполненное не названо недоказанным.
"""

import copy
import itertools
import re
from typing import Any

import pytest

from kd_rules_mcp.errors import LiveTransportError
from kd_rules_mcp.scenario import exit_code
from tests.scenario_base import Base, Row, Stand, reference_only, row
from tests.scenario_data import REF, new, reuse
from tests.test_live_tools import setup  # noqa: F401 — фикстура

FIRST, EDITED, OLD = "ТЕСТ запись", "ТЕСТ запись, правка", "ТЕСТ старое"
FOREIGN = "a9e10001-0000-4000-8000-0000000000aa"
STARTS: dict[str, Row | None] = {
    "none": None,
    "first": row(FIRST),
    "old": row(OLD),
    "edited": row(EDITED),
    "marked": row(FIRST, Пометка=True),
}
MESSAGES = ("whole", "reference_only", "absent")
# Правила → какая форма объекта на самом деле в сообщении.
RULES = {
    "good": "whole",
    "keeps_name": "whole",
    "by_name": "whole",
    "refers": "reference_only",
    "filters": "absent",
}
FINISHES = ("restore", "mark_deleted", "keep")
Rows = dict[str, Row]


@pytest.fixture
def stand(setup) -> Stand:  # noqa: F811 — фикстура приходит параметром
    return Stand(setup[0])


def install(stand: Stand, rule: str) -> None:
    source, target = stand.source, stand.target
    if rule == "refers":
        source.transform = lambda own: reference_only(str(source.registered), own)
    if rule == "filters":
        source.transform = lambda own: ""
    if rule == "by_name":
        target.deliver = lambda ref, values: add_by_name(target, (values or {})["Наименование"])
    if rule == "keeps_name":
        target.deliver = lambda ref, values: target.rows.setdefault(ref, row("") | (values or {}))  # type: ignore[assignment,return-value]


def add_by_name(target: Base, name: str) -> None:
    """Правила ищут только по имени: после правки имени в приёмнике появляется вторая запись."""
    if all(own["Наименование"] != name for own in target.rows.values()):
        target.rows[f"a9e10001-0000-4000-8000-0000000001{len(target.rows):02d}"] = row(name)


def start(stand: Stand, source: str, target: str) -> tuple[Rows, Rows]:
    for base, name in ((stand.source, source), (stand.target, target)):
        own = STARTS[name]
        base.rows = {FOREIGN: row("Чужая")} | ({} if own is None else {REF: dict(own)})
    return stand.source.snapshot(), stand.target.snapshot()


def own_rows(rows: Rows) -> Rows:
    return {ref: item for ref, item in rows.items() if ref != FOREIGN}


def document(
    rule: str, message: str, finish: str, first: bool, target: Rows, fresh: bool
) -> tuple[dict[str, Any], bool, int]:
    """Сценарий с верными для этих правил ожиданиями; менялся ли приёмник; сколько записей ждёт."""
    names = ("ТЕСТ {run}", "ТЕСТ {run} правка") if fresh else (FIRST, EDITED)
    there = [] if fresh else [item["Наименование"] for item in own_rows(target).values()]
    steps: list[dict[str, Any]] = []
    moved, most = False, 0
    for number, name in enumerate(names):
        if number == 0 and not first:
            continue
        if number:
            steps.append({"write": {"Наименование": name}})
        was = list(there)
        if rule == "by_name":
            there += [] if name in there else [name]
        elif rule == "good" or (not there and rule != "filters"):
            there = [name]
        moved, most = moved or there != was, max(most, len(there))
        expect: dict[str, Any] = {"rows": len(there)}
        if len(there) == 1:
            expect["values"] = {"Наименование": there[0]}
        steps += [{"exchange": {"message": message}}, {"expect": expect}]
    return (new if fresh else reuse)(steps=steps, finish=finish), moved, most


def kept_promise(
    finish: str,
    message: str,
    rule: str,
    most: int,
    before: tuple[Rows, Rows],
    after: tuple[Rows, Rows],
) -> bool:
    """Сдержано ли обещание завершения — только по содержимому баз, по всем записям приёмника."""
    source, old, target = after[0].get(REF), own_rows(before[1]), own_rows(after[1])
    if finish == "mark_deleted":
        return all(item["Пометка"] for item in [source, *target.values()] if item is not None)
    if finish == "keep":
        # Что именно осталось, сверяет сам тест: здесь только то, что запись не помечена.
        return source is None or not source["Пометка"] or source == before[0].get(REF)
    if source is not None and (source["Наименование"], source["Пометка"]) != (FIRST, False):
        return False
    if old.keys() - target.keys() or len(target) > max(most, len(old)):
        return False
    for ref, there in target.items():
        if ref not in old:
            # Новая — только с исходным именем и только там, где запись в приёмнике ждали.
            if there != row(FIRST) or message == "absent":
                return False
            if message == "reference_only" and rule != "refers":
                return False
        elif there == old[ref]:
            # Если сценарий ждёт передачу значений, а правила имя замещают или объект не передали,
            # прежнее чужое имя — не исходное.
            stuck = there["Наименование"] != FIRST and rule not in ("keeps_name", "by_name")
            if stuck and message == "whole":
                return False
        elif message != "whole" or there != old[ref] | {"Наименование": FIRST}:
            return False
    return True


def said_exchanges(shown: dict[str, Any]) -> int:
    found = [re.search(r"провести обменов: (\d+)", item["action"]) for item in shown["effects"]]
    return next(int(match[1]) for match in found if match is not None)


def check(
    stand: Stand, rule: str, message: str, finish: str, first: bool, before: tuple[Rows, Rows]
) -> None:
    """Прогон без сбоев от этого начала: исход, завершение, базы и предпросмотр согласны."""
    place = (rule, message, finish, first, before)
    scenario, moved, most = document(rule, message, finish, first, before[1], fresh=False)
    stand.save(scenario)
    shown = stand.preview()
    assert shown["ready"], (place, shown)
    stand.target.kinds.clear()
    report = stand.apply(shown)
    after = stand.source.snapshot(), stand.target.snapshot()
    state, place = report["finish"]["state"], (*place, after, report["finish"])
    assert all(rows[FOREIGN] == row("Чужая") for rows in after), place
    kept = kept_promise(finish, message, rule, most, before, after)
    if message != RULES[rule]:
        assert report["verdict"] == "expectation_failed", place
        assert state != "ok" or kept, place
        return
    # Ожидаемое стояло в приёмнике и до обмена: передачу такой сценарий не доказывает.
    silent = message == "whole" and not moved
    assert report["verdict"] == ("unchecked" if silent else "passed"), (place, report["reasons"])
    assert (state == "ok") is kept, place
    assert (exit_code(report) == 0) is (kept and not silent), place
    assert said_exchanges(shown) == stand.target.kinds.count("import"), place
    if finish == "keep":
        assert after[0][REF]["Наименование"] == EDITED and state == "ok", place


@pytest.mark.parametrize("finish", FINISHES)
@pytest.mark.parametrize("message", MESSAGES)
@pytest.mark.parametrize("rule", RULES)
def test_finish_tells_the_truth_for_every_form(
    stand: Stand, rule: str, message: str, finish: str
) -> None:
    """Все начала обеих баз, с обменом до первого `write` и без него."""
    install(stand, rule)
    for source, target, first in itertools.product(STARTS, STARTS, (True, False)):
        check(stand, rule, message, finish, first, start(stand, source, target))


@pytest.mark.parametrize("finish", FINISHES[1:])
@pytest.mark.parametrize("message", MESSAGES)
@pytest.mark.parametrize("rule", RULES)
def test_finish_of_new_record_for_every_form(
    stand: Stand, rule: str, message: str, finish: str
) -> None:
    """Новая запись: помечена (или оставлена) своя, чужая цела."""
    install(stand, rule)
    for first in (True, False):
        before = start(stand, "none", "none")
        scenario, _, most = document(rule, message, finish, first, before[1], fresh=True)
        report = stand.run(scenario)
        place = (first, report["verdict"], report["finish"])
        healthy = message == RULES[rule]
        assert report["verdict"] == ("passed" if healthy else "expectation_failed"), place
        assert report["finish"]["state"] == "ok", place
        for base in (stand.source, stand.target):
            own = {ref: item for ref, item in base.rows.items() if ref != FOREIGN}
            assert base.rows[FOREIGN] == row("Чужая") and len(own) <= max(most, 1), place
            assert all(r["Пометка"] is (finish == "mark_deleted") for r in own.values()), place
        assert len(stand.source.rows) == 2


BREAKABLE = ("create", "write", "register", "export", "upload", "import", "mark")


@pytest.mark.parametrize("mode", ["before", "after"])
@pytest.mark.parametrize("finish", FINISHES)
@pytest.mark.parametrize("rule", RULES)
def test_finish_tells_the_truth_after_failure(
    stand: Stand, rule: str, finish: str, mode: str
) -> None:
    """Обрыв на каждом меняющем базу вызове — по представителю каждой формы сценария."""
    install(stand, rule)
    message, number, broken = RULES[rule], 0, -1

    def wrap(base: Base) -> None:
        plain = base.execute

        def execute(code: str) -> str:
            nonlocal number
            if base.kind(code) not in BREAKABLE:
                return plain(code)
            number += 1
            if number - 1 != broken:
                return plain(code)
            if mode == "after":
                plain(code)
            raise LiveTransportError("соединение оборвано")

        base.execute = execute  # type: ignore[method-assign]

    wrap(stand.source)
    wrap(stand.target)
    for source, target in (("old", "edited"), ("none", "none"), ("first", "old")):
        for at in range(30):
            before = start(stand, source, target)
            scenario, _, most = document(rule, message, finish, False, before[1], fresh=False)
            stand.save(scenario)
            shown = stand.preview()
            number, broken = 0, at
            report = stand.apply(shown)
            hit, broken = number > at, -1
            if not hit:
                break
            after = copy.deepcopy((stand.source.rows, stand.target.rows))
            place = (source, target, at, before, after, report["verdict"], report["finish"])
            assert all(rows[FOREIGN] == row("Чужая") for rows in after), place
            if report["finish"]["state"] == "ok":
                assert kept_promise(finish, message, rule, most, before, after), place
            # Следующий прогон от того, что осталось, снова честен.
            check(stand, rule, message, finish, False, after)
        else:
            pytest.fail("прогон не кончился")


@pytest.mark.parametrize("finish", FINISHES)
@pytest.mark.parametrize("other_ref", [False, True], ids=["same_uuid", "other_uuid"])
@pytest.mark.parametrize("name", [FIRST, EDITED])
def test_finish_sees_duplicate_added_by_any_exchange(
    stand: Stand, name: str, other_ref: bool, finish: str
) -> None:
    """Дубль появился при одном из обменов, в том числе при возвратном, — завершение его видит."""
    main = "a9e10001-0000-4000-8000-000000000200" if other_ref else REF
    extra = "a9e10001-0000-4000-8000-000000000201"
    at = 0

    def deliver(ref: str, values: dict[str, Any] | None) -> None:
        stand.target.rows.setdefault(main, row("")).update(values or {})
        if stand.target.kinds.count("import") == at:
            stand.target.rows[extra] = row(name)

    stand.target.deliver = deliver
    for target, first, number in itertools.product(("none", "first"), (True, False), range(1, 5)):
        at = 0
        before = start(stand, "first", "none")
        if target == "first":
            stand.target.rows[main] = row(FIRST)
            before = stand.source.snapshot(), stand.target.snapshot()
        scenario, _, most = document("good", "whole", finish, first, before[1], fresh=False)
        stand.save(scenario)
        shown = stand.preview()
        stand.target.kinds.clear()
        at = number
        report = stand.apply(shown)
        after = stand.source.snapshot(), stand.target.snapshot()
        place = (target, first, number, before, after, report["verdict"], report["finish"])
        kept = kept_promise(finish, "whole", "good", most, before, after)
        assert (report["finish"]["state"] == "ok") is kept, place
        if finish == "restore":
            assert kept is (extra not in after[1]), place
            assert exit_code(report) == (0 if kept else 2), place


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize(
    ("kind", "initial", "written", "same"),
    [
        ("Число", "1.50", "1.5", True),
        ("Число", "1", "1.000", True),
        ("Число", "0", "0.0", True),
        ("Число", "1.5", "1.51", False),
        ("Строка", "ТЕСТ запись", "ТЕСТ запись  ", True),
        ("Строка", "ТЕСТ запись", "ТЕСТ Запись", False),
    ],
)
def test_preview_counts_exchanges_by_value_not_by_text(
    stand: Stand, kind: str, initial: str, written: str, same: bool, first: bool
) -> None:
    """Одно значение в двух записях: возвращать нечего, и предпросмотр это знает."""
    name = "Сумма" if kind == "Число" else "Наименование"
    stand.target.deliver = lambda ref, values: stand.target.rows.update(
        {ref: dict(stand.source.rows[ref])}
    )

    def typed(text: str) -> Any:
        return {"type": kind, "value": text} if kind == "Число" else text

    scenario = reuse()
    scenario["record"]["values"][name] = typed(initial)
    scenario["steps"] = [
        {"write": {name: typed(written)}},
        {"exchange": {}},
        {"expect": {"rows": 1, "values": {name: typed(written)}}},
    ]
    if first:
        scenario["steps"].insert(0, {"exchange": {}})
    stand.save(scenario)
    shown = stand.preview()
    stand.target.kinds.clear()
    report = stand.apply(shown)
    done = stand.target.kinds.count("import")
    assert said_exchanges(shown) == done == 1 + first + (not same), report["finish"]
    assert report["verdict"] == "passed"
