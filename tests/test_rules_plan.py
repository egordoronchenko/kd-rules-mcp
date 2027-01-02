"""План обмена правил: таблица 2.6 протокола `release-1-24-followups` построчно.

Ожидания записаны руками и от кода не зависят.
"""

import json
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from kd_rules_mcp.errors import Kd2Error
from kd_rules_mcp.service import Kd2Service, Settings
from kd_rules_mcp.structures.db import SCHEMA
from kd_rules_mcp.validation.report import Level
from kd_rules_mcp.validation.rules_plan import (
    PlanClues,
    plan_clues,
    plan_name_from_path,
    require_asked_plan,
    resolve_plans,
)
from tests.test_handler_modules import (
    BEFORE,
    BODY,
    NEW,
    build,  # noqa: F401 — фикстура
    check,
    procedure,
    rules_xml,
)

pytestmark = pytest.mark.usefixtures("connected_inputs")

Make = Callable[..., sqlite3.Connection]


@pytest.fixture
def plans() -> Iterator[Make]:
    """Структура, в которой есть только планы обмена с этими именами."""
    opened: list[sqlite3.Connection] = []

    def make(*names: str) -> sqlite3.Connection:
        connection = sqlite3.connect(":memory:")
        connection.executescript(SCHEMA)
        for index, name in enumerate(names, start=1):
            connection.execute(
                "INSERT INTO objects (id, kind, name, type_name) VALUES (?, 'ПланОбмена', ?, ?)",
                (index, name, f"ПланОбменаСсылка.{name}"),
            )
        opened.append(connection)
        return connection

    yield make
    for connection in opened:
        connection.close()


_DUMP_B = "cfg/ExchangePlans/ПланБ/Templates/Ext/Template.txt"
_LIVE_A = "проект/ПравилаОбмена/ПланА/ExchangeRules.xml"
_LIVE_B = "проект/ПравилаОбмена/ПланБ/ExchangeRules.xml"
_TWO = "проект/ПланА/ПланБ/ExchangeRules.xml"
_OTHER = "workspace/правила/ExchangeRules.xml"


@pytest.mark.parametrize(
    ("asked", "registration", "path", "structure", "name", "origin"),
    [
        ("ПланА", None, _OTHER, "АБ", "ПланА", "parameter"),
        ("ПланА", None, _DUMP_B, "АБ", "ПланА", "parameter"),
        ("ПланА", None, _LIVE_B, "А", "ПланА", "parameter"),
        ("ПланА", "ПланА", _DUMP_B, "АБ", "ПланА", "parameter"),
        ("планобмена.плана", "ПЛАНА", _OTHER, "АБ", "ПланА", "parameter"),
        (None, "ПланА", _OTHER, "АБ", "ПланА", "registration_rules"),
        (None, "ПланА", _LIVE_A, "АБ", "ПланА", "registration_rules"),
        (None, "ПланА", _LIVE_B, "АБ", "ПланА", "registration_rules"),
        (None, None, _DUMP_B, "АБ", "ПланБ", "folder"),
        (None, None, _LIVE_A, "АБ", "ПланА", "folder"),
        (None, None, "п/плана/ExchangeRules.xml", "АБ", "ПланА", "folder"),
        (None, None, _TWO, "АБ", None, None),
        (None, None, _LIVE_B, "А", "ПланА", "single_plan"),
        (None, None, _OTHER, "А", "ПланА", "single_plan"),
        (None, None, _OTHER, "АБ", None, None),
        (None, None, None, "АБ", None, None),
        (None, None, _OTHER, "", None, None),
        (None, "ПланА", _OTHER, "Б", None, None),
        (None, None, _DUMP_B, "А", None, None),
    ],
)
def test_order_of_clues(
    plans: Make,
    asked: str | None,
    registration: str | None,
    path: str | None,
    structure: str,
    name: str | None,
    origin: str | None,
) -> None:
    side = plans(*(f"План{letter}" for letter in structure))
    (found,) = resolve_plans(plan_clues(asked, registration, path), (side,))
    assert (found.name, found.origin) == (name, origin)
    assert bool(found.reason) is (name is None)
    if name is None and structure:
        assert "exchange_plan" in found.reason


@pytest.mark.parametrize(
    ("asked", "path"), [("ПланБ", _OTHER), ("ПланБ", _DUMP_B), (None, _DUMP_B)]
)
def test_contradiction_is_refused(asked: str | None, path: str) -> None:
    with pytest.raises(Kd2Error, match=r"ПланБ.*правила регистрации.*ПланА"):
        plan_clues(asked, "ПланА", path)


def test_sides_are_looked_up_separately(plans: Make) -> None:
    both = resolve_plans(PlanClues("ПланА"), (plans("ПланА", "ПланБ"), plans("плана")))
    assert [item.name for item in both] == ["ПланА", "плана"]
    # Назван планом одной стороны — у другой он не подменяется её единственным планом.
    left, right = resolve_plans(PlanClues("ПланА"), (plans("ПланА", "ПланБ"), plans("ПланВ")))
    assert left.name == "ПланА" and right.name is None and "«ПланА»" in right.reason
    folder = resolve_plans(
        plan_clues(rules_path=_LIVE_A), (plans("ПланА", "ПланБ"), plans("ПланВ"))
    )
    assert [item.name for item in folder] == ["ПланА", None]
    # Не назван ничем: у каждой стороны её единственный план.
    single = resolve_plans(plan_clues(rules_path=_OTHER), (plans("ПланА"), plans("ПланВ")))
    assert [item.name for item in single] == ["ПланА", "ПланВ"]
    # Две папки пути — планы разных сторон: имя не выбрать, остаются единственные.
    split = resolve_plans(plan_clues(rules_path=_TWO), (plans("ПланА"), plans("ПланБ")))
    assert [item.origin for item in split] == ["single_plan", "single_plan"]
    missing, present = resolve_plans(PlanClues("ПланА"), (None, plans("ПланА")))
    assert missing.name is None and present.name == "ПланА"


def test_asked_plan_must_exist_somewhere(plans: Make) -> None:
    sides = (plans("ОбменСклад", "ОбменЗарплата"), plans("Другой"))
    require_asked_plan(PlanClues("другой"), sides)
    require_asked_plan(PlanClues("НетТакого"), (None, None))
    require_asked_plan(PlanClues(registration="НетТакого"), sides)
    with pytest.raises(Kd2Error, match=r"ОбменСклат.*похожие: ОбменСклад"):
        require_asked_plan(PlanClues("ОбменСклат"), sides)


def test_plan_name_from_the_dump_folder() -> None:
    assert plan_name_from_path(_DUMP_B) == "ПланБ"
    assert plan_name_from_path(_OTHER) is None
    # Сам файл папкой плана не бывает.
    assert plan_name_from_path("cfg/ExchangePlans/ПланБ.xml") is None
    assert plan_name_from_path(None) is None


RULES = """<ПравилаОбмена><ВерсияФормата>2.01</ВерсияФормата>
<Источник>А</Источник><Приемник>Б</Приемник><ПравилаКонвертацииОбъектов/>
<ПравилаВыгрузкиДанных><Правило><Код>В</Код><Наименование>В</Наименование>
<СпособОтбораДанных>СтандартнаяВыборка</СпособОтбораДанных>
<ОбъектВыборки>ДокументСсылка.Приход</ОбъектВыборки>
<ПередОбработкойПравила>Отказ = Истина;</ПередОбработкойПравила></Правило></ПравилаВыгрузкиДанных>
</ПравилаОбмена>"""


def load_plans(service: Kd2Service, *names: str) -> None:
    """Структура `s`, в которой есть только планы обмена с этими именами."""
    service.structure_load_md83exp("s", str(Path(__file__).parent / "data/md83exp_small.xml"))
    with sqlite3.connect(service.store.path("s")) as connection:
        connection.execute("UPDATE objects SET kind = 'Прочее' WHERE kind = 'ПланОбмена'")
        for index, name in enumerate(names, start=900_000):
            connection.execute(
                "INSERT INTO objects (id, kind, name, type_name) VALUES (?, 'ПланОбмена', ?, ?)",
                (index, name, f"ПланОбменаСсылка.{name}"),
            )
    connection.close()


def _stand(tmp_path: Path, plans: Make, *names: str) -> tuple[Kd2Service, str]:
    service = Kd2Service(Settings(cache_dir=tmp_path / "cache", workspace=tmp_path / "workspace"))
    load_plans(service, *names)
    path = service.workspace.root / "правила" / "ExchangeRules.xml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(RULES, encoding="utf-8")
    return service, service.rules_open(str(path))["project_id"]


def plan_reason(view: dict) -> str | None:
    found = [item["reason"] for item in view["skipped"] if item["check"] == "handlers.pvd_refusal"]
    return found[0] if found else None


def test_validate_save_and_restart_use_the_same_plan(tmp_path: Path, plans: Make) -> None:
    service, project = _stand(tmp_path, plans, "ПланА", "ПланБ")
    view = service.rules_validate(project, "s", None, None, None, 0, 50)
    assert view["exchange_plan"] == {"source": None, "target": None}
    assert "exchange_plan" in str(plan_reason(view))

    view = service.rules_validate(project, "s", None, None, None, 0, 50, None, "плана")
    assert view["exchange_plan"]["source"] == {"name": "ПланА", "from": "parameter"}
    assert plan_reason(view) is None
    for current in (service, Kd2Service(service.settings)):
        saved = current.rules_save(project, "out.xml", True, acknowledge_errors=True)
        assert saved["validation"]["exchange_plan"]["source"]["name"] == "ПланА"

    with pytest.raises(Kd2Error, match="НетПлана"):
        service.rules_validate(project, "s", None, None, None, 0, 50, None, "НетПлана")
    with pytest.raises(Kd2Error, match="НетПлана"):
        service.rules_save(project, "out.xml", True, True, "s", exchange_plan="НетПлана")
    # Отказ прежние входы не затирает.
    assert service.workspace.get(project).validation_inputs == ("s", None, None, "плана")


def test_old_snapshot_without_the_plan_is_read(tmp_path: Path, plans: Make) -> None:
    service, project = _stand(tmp_path, plans, "ПланА", "ПланБ")
    service.rules_validate(project, "s", None, None, None, 0, 50)
    meta = service.workspace.root / ".projects" / project / "meta.json"
    text = meta.read_text("utf-8")
    assert '"exchange_plan"' in text

    payload = json.loads(text)
    del payload["validation_inputs"]["exchange_plan"]
    meta.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    restored = Kd2Service(service.settings).workspace.get(project)
    assert restored.validation_inputs == ("s", None, None, None)


@pytest.mark.parametrize(
    ("processors", "name"),
    [
        ({}, "handlers.module_missing"),
        ({"Обмен_Выгрузка": ""}, "handlers.module_procedure"),
        ({"Обмен_Выгрузка": procedure(BEFORE, "Отказ = Ложь;")}, "handlers.module_text"),
    ],
)
def test_handlers_outside_the_structure_stay_a_warning(
    build: Callable[..., sqlite3.Connection],  # noqa: F811 — фикстура
    processors: dict[str, str],
    name: str,
) -> None:
    """Код может стоять в расширении, которого в структуре нет: предупреждение, а не ошибка."""
    report = check(rules_xml(BODY), build(NEW, processors), None)
    (issue,) = [item for item in report.issues if item.check.startswith("handlers.module")]
    assert (issue.check, issue.level) == (name, Level.WARNING)
    assert "асширений нет" in issue.message and "extension_paths" in issue.message
