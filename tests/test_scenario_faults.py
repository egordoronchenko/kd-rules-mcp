"""Сбой на каждом вызове прогона: исход и завершение честные, чужое цело, следующий проходит."""

import itertools
import json
from collections.abc import Callable
from typing import Any

import pytest

from kd_rules_mcp.errors import LiveTransportError
from tests.scenario_base import Stand, checks, row
from tests.scenario_data import REF, new, reuse
from tests.test_live_tools import setup  # noqa: F401 — фикстура

TARGET_REF = "a9e10001-0000-4000-8000-0000000000ff"
OTHER = "a9e10001-0000-4000-8000-0000000000aa"
FIRST, EDITED = "ТЕСТ запись", "ТЕСТ запись, правка"


@pytest.fixture
def stand(setup) -> Stand:  # noqa: F811 — фикстура приходит параметром
    return Stand(setup[0])


class Faulty:
    """Обрывает один вызов: до исполнения, после него или ответом об ошибке."""

    def __init__(self, stand: Stand) -> None:
        self.stand, self.number, self.at, self.mode = stand, 0, -1, ""
        self.kind, self.hit = "", False
        for base in (stand.source, stand.target):
            base.execute = self._wrap(base)  # type: ignore[method-assign]

    def _wrap(self, base: Any) -> Callable[[str], str]:
        plain = type(base).execute

        def execute(code: str) -> str:
            number, self.number = self.number, self.number + 1
            if number != self.at:
                return plain(base, code)
            self.hit, self.kind = True, base.kind(code)
            if self.mode == "code":
                return "ОШИБКА отказ платформы"
            if self.mode == "garbage":
                return "не ответ"
            if self.mode == "after":
                plain(base, code)
            raise LiveTransportError("соединение оборвано")

        return execute


def _assert_finished(
    stand: Stand, is_new: bool, foreign: dict[str, dict], empty: bool, place: Any
) -> None:
    """Базы в том виде, который обещает `finish.state = ok`."""
    assert "error" not in json.dumps(place[3]["left"], ensure_ascii=False), place
    for base in (stand.source, stand.target):
        for key, own in base.rows.items():
            if key in foreign:
                continue
            if is_new:
                assert own["Пометка"], place
            else:
                assert own["Наименование"] == FIRST and not own["Пометка"], place
    if not is_new and not empty:
        assert REF in stand.source.rows and REF in stand.target.rows, place
    assert not stand.target.file, place


@pytest.mark.parametrize("mode", ["before", "after", "code", "garbage"])
@pytest.mark.parametrize(
    ("build", "start"),
    [
        (new, (None, None)),
        (reuse, (None, None)),
        # Следы прежних прогонов: оборван после правки; оборван между возвратом и обменом.
        (reuse, (EDITED, EDITED)),
        (reuse, (FIRST, EDITED)),
    ],
    ids=["new", "reuse", "reuse-edited", "reuse-target-edited"],
)
def test_finish_after_failure_at_every_call(
    stand: Stand, build: Callable[..., dict], start: tuple[str | None, str | None], mode: str
) -> None:
    """`ok` у завершения — только если обе базы в обещанном виде; это смотрим в самих базах."""
    foreign = {OTHER: row("ТЕСТ чужая"), TARGET_REF: row("Рабочая")}
    fault = Faulty(stand)
    stand.save(build())
    passed = at = 0
    for at in itertools.count():
        for base, name in zip((stand.source, stand.target), start, strict=True):
            base.rows = {key: dict(value) for key, value in foreign.items()}
            if name is not None:
                base.rows[REF] = row(name)
        untouched = stand.source.snapshot(), stand.target.snapshot()
        shown = stand.preview()
        fault.number, fault.at, fault.mode, fault.hit = 0, at, mode, False
        report = stand.apply(shown)
        fault.at = -1
        if not fault.hit:
            assert report["verdict"] == "passed" and report["finish"]["state"] == "ok"
            break
        place = (at, fault.kind, report["verdict"], report["finish"])
        for base in (stand.source, stand.target):
            assert {key: base.rows[key] for key in foreign} == foreign, place
        if report["verdict"] == "passed":
            # Все ожидания уже проверены: сбой был в завершении и назван там.
            passed += 1
            if report["finish"]["state"] == "ok":
                # Сбой не помешал завершению: это видно по самим базам, а не по ответу.
                _assert_finished(stand, build is new, foreign, start[0] is None, place)
        else:
            owner = report["failure"]["kind"]
            bsp = mode == "code" and fault.kind in ("export", "import")
            assert owner == ("exchange" if bsp else "stand"), place
            assert report["verdict"] == ("exchange_failed" if bsp else "stand_failed"), place
            assert "failed" not in checks(report).values(), place
        own = [
            (side, key)
            for side, base in (("source", stand.source), ("target", stand.target))
            for key in base.rows
            if key not in foreign
        ]
        left = report["finish"].get("left", {})
        if report["finish"]["state"] == "skipped":
            # До первой записи: базы ровно те же, называть в ответе нечего.
            assert (stand.source.rows, stand.target.rows) == untouched, place
            own = []
        for side, key in own:
            named = json.dumps([left, report["created"]], ensure_ascii=False)
            assert key in named, (side, place)
        if report["finish"]["state"] == "ok":
            _assert_finished(stand, build is new, foreign, start[0] is None, place)
        if build is reuse:
            again = stand.apply(stand.preview())
            assert (again["verdict"], again["finish"]["state"]) == ("passed", "ok"), (place, again)
    assert at > 40 and passed, at
