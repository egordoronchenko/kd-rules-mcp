"""`live_exchange_log`: разбор записей, статусы источников, код только читает."""

import json
import re

import pytest

from kd_rules_mcp.errors import LiveParseError, LiveStageError
from kd_rules_mcp.live.exchange_log import (
    parse_log,
    register_has_handlers,
)
from kd_rules_mcp.live.log_text import parse_record
from tests.test_log_text import HANDLER

PLAN = "ОбменТест"
RECEIVE = f"Обмен данными.{PLAN}.Получение данных"
WRITES = re.compile(
    r"\.Записать\(|\.УстановитьПометкуУдаления\(|НачатьТранзакцию|ЗаписьЖурналаРегистрации\("
    r"|ОчиститьЖурнал|УдалитьФайлы|СоздатьЭлемент|СоздатьДокумент|СоздатьНабор|УдалитьРегистрацию"
    r"|ЗарегистрироватьИзменения|Новый ЗаписьXML|УНИЧТОЖИТЬ"
)


@pytest.fixture
def service(live_service):
    return live_service


def problem(**changes):
    return {
        "kind": "НезаполненныеРеквизиты",
        "node": "ТДО",
        "date": "2026-12-28T09:00:00",
        "skipped": False,
        "marked": False,
        "object": "Справочник.Контрагенты",
        "ref": "a9e10001-2612-4000-8000-000000000001",
        "presentation": "ООО Ромашка",
        "length": 60,
        "text": 'Ошибка проверки заполнения реквизитов\nПоле "ИНН" не заполнено',
    } | changes


def event(**changes):
    return {
        "date": "2026-12-28T09:00:00",
        "level": "error",
        "event": RECEIVE,
        "node": "",
        "foreign": False,
        "subject": "",
        "mentions": False,
        "length": len(HANDLER),
        "text": HANDLER,
    } | changes


def state(action="ЗагрузкаДанных", **changes):
    return {
        "node": "ТДО",
        "action": action,
        "result": "Выполнено",
        "started": "2026-12-28T10:00:00",
        "ended": "2026-12-28T10:00:05",
        "succeeded": "2026-12-28T10:00:05",
    } | changes


def payload(problems=(), events=(), states=(), **changes):
    return {
        "shift": 0,
        "read_at": "2027-01-02T10:00:00",
        "nodes": ["ТДО"],
        "object_found": False,
        "bsp": "3.1.12.381",
        "state": list(states),
        "problems": {
            "records": list(problems),
            "chosen": len(problems),
            "total": len(problems),
        },
        "journal": {
            "since": "2026-12-26T10:00:00",
            "events": list(events),
            "more": False,
            "info_more": False,
            "ordered": True,
            "other_plans": [],
        },
    } | changes


class Refused:
    def __init__(self, text):
        self.text = text

    def execute(self, code):
        return "ОШИБКА " + self.text


class Base:
    def __init__(self, data):
        self.data, self.codes = data, []

    def execute(self, code: str) -> str:
        assert not any(mark in code for mark in ("\r", "\n", "//"))
        self.codes.append(code)
        return "OK " + json.dumps(self.data, ensure_ascii=False)


def ask(service, data, **kwargs):
    base = Base(data)
    service.live_access_factory = lambda access: base
    return service.live_exchange_log("bp.dev", PLAN, **kwargs), base


@pytest.mark.parametrize("node", [None, "ТДО"])
@pytest.mark.parametrize(
    "text",
    [
        HANDLER,
        HANDLER + "\nпо причине:\n{Модуль(1)}: " + HANDLER,
        "Сбой\nА = МАРКЕР",
        "{Модуль(1)}:А(МАРКЕР);",
        "\n".join("абвгдеж"),
    ],
)
def test_every_section_shows_the_whole_record(service, text, node):
    """Разбор один, и ни один раздел не выбирает из него своё: потеря была бы молчаливой."""
    whole = parse_record(text, 30_000)
    row = {"text": text, "length": 30_000, "node": "ТДО"}
    events = [event(level=level, **row) for level in ("error", "warning", "info")]
    answer = ask(service, payload([problem(**row)], events), node=node)[0]
    journal = answer["journal"]
    items = [
        *answer["problems"]["matched"]["items"],
        *journal["matched"]["items"],
        *journal["info"]["items"],
    ]
    assert len(items) == 4
    assert all(whole.items() <= item.items() for item in items)


def test_long_text_keeps_the_error_code_and_says_it_was_cut(service):
    """Начало и конец текста собирает код базы; код ошибки стоит последним."""
    cut = HANDLER.replace("Пароль = 123;", "А" * 100 + "\n<вырезано>\nБ")
    answer, base = ask(service, payload(events=[event(text=cut, length=50_000)]))
    (found,) = answer["journal"]["matched"]["items"]
    assert (found["code"], found["length"], found["text_cut"]) == ("22", 50_000, True)
    assert "text_cut" not in parse_record(HANDLER)
    for source in ("С.Комментарий", "В.Причина"):
        assert f"Лев({source}, 15000)" in base.codes[0] and f"Прав({source}, 5000)" in base.codes[0]


def test_record_without_node_is_kept_apart(service):
    lost = problem(
        kind="ОшибкаВыполненияКодаОбработчиковПриПолученииДанных",
        node="",
        object="",
        ref="",
        presentation="",
        text=HANDLER,
    )
    answer, base = ask(service, payload([lost, problem()], states=[state()]), node="ТДО")
    found = answer["problems"]
    assert [item["object"] for item in found["matched"]["items"]] == ["Справочник.Контрагенты"]
    (item,) = found["unassigned"]["items"]
    assert item["not_recorded"] == ["node"]
    assert item["before_last_start"] is None  # к последнему обмену не отнесена
    assert item["code"] == "22"
    assert not WRITES.search(base.codes[0])
    report = json.loads(
        next((service.workspace.root / ".live").glob("live_exchange_log-*/log.json")).read_text(
            encoding="utf-8"
        )
    )
    assert report["problems"]["records"][0]["text"] == HANDLER


@pytest.mark.parametrize(
    ("kind", "node", "date", "states", "expected"),
    [
        ("НезаполненныеРеквизиты", "ТДО", "2026-12-28T09:59:59", [state()], True),
        ("НезаполненныеРеквизиты", "ТДО", "2026-12-28T10:00:00", [state()], False),
        ("НезаполненныеРеквизиты", "ТДО", "2026-12-28T09:00:00", [state("ВыгрузкаДанных")], None),
        ("НезаполненныеРеквизиты", "", "2026-12-28T09:00:00", [state()], None),
        ("АдминистративнаяОшибкаПриложения", "ТДО", "2026-12-28T09:00:00", [state()], None),
        (
            "ОшибкаПроверкиСконвертированногоОбъекта",
            "ТДО",
            "2026-12-28T09:00:00",
            [state("ВыгрузкаДанных")],
            True,
        ),
    ],
)
def test_before_last_start(service, kind, node, date, states, expected):
    answer, _ = ask(service, payload([problem(kind=kind, node=node, date=date)], states=states))
    sections = answer["problems"]
    (item,) = sections["matched"]["items"] + sections["unassigned"]["items"]
    assert item["before_last_start"] is expected


def test_empty_sources_never_say_there_were_no_errors(service):
    answer, _ = ask(service, payload())
    assert [answer[name]["status"] for name in ("state", "problems", "journal")] == ["empty"] * 3
    notes = " ".join(answer["problems"]["proves_not"])
    assert "перед каждой отправкой" in notes and "не значит, что ошибок не было" in notes
    for kind in (
        "обработчиков отправки",
        "проверки сконвертированного объекта",
        "административные ошибки",
        "обработчиков получения",
    ):
        assert kind in notes, kind


@pytest.mark.parametrize(
    ("version", "writes"),
    [
        ("3.1.12.381", True),
        ("3.2.1.5", True),
        ("3.1.2.343", False),
        ("2.4.6.1", False),
        ("3.1.9.1", None),
        (None, None),
        ("x", None),
    ],
)
def test_register_depends_on_library_version(version, writes):
    assert register_has_handlers(version) is writes


HINT = "Чтение запрещено\nЕсли используется разделение данных, укажите область"


@pytest.mark.parametrize("source", ["state", "problems", "journal"])
def test_refused_source_says_that_the_reason_is_not_whole(service, source):
    data = payload()
    del data[source]
    data[f"{source}_error"] = HINT
    answer = ask(service, data)[0]
    assert answer[source]["reason"] == (
        "Чтение запрещено (показана не вся причина, строк не показано: 1; полный текст — в отчёте)"
    )
    report = next((service.workspace.root / ".live").glob("*/log.json"))
    assert json.loads(report.read_text(encoding="utf-8"))[f"{source}_error"] == HINT


def test_refused_source_does_not_hide_the_others(service):
    data = payload([problem()], states=[state()])
    del data["journal"]
    data["journal_error"] = "{(1)}: нет права на журнал регистрации"
    answer, _ = ask(service, data)
    assert answer["journal"] == {
        "status": "not_read",
        "reason": "нет права на журнал регистрации (полный текст — в отчёте)",
    }
    assert answer["problems"]["matched"]["total"] == 1
    assert answer["state"]["items"][0]["result"] == "Выполнено"


def test_done_state_and_problem_are_both_shown(service):
    answer, _ = ask(service, payload([problem()], states=[state()]), node="ТДО")
    assert answer["state"]["items"][0]["finished"] is True
    assert "ИНН" in answer["problems"]["matched"]["items"][0]["title"]


def test_exchange_without_an_end_is_not_finished(service):
    running = state(started="2026-12-28T11:00:00")
    answer, _ = ask(service, payload(states=[running, state(result="", ended="")]))
    assert [item["finished"] for item in answer["state"]["items"]] == [False, False]


def test_journal_sections(service):
    warning = event(
        level="warning", event="Обмен данными", text="Не удалось записать объект Х", mentions=True
    )
    done = event(
        level="info", node="ТДО", text="Выполнено; Объектов обработано: 2", date="2026-12-29"
    )
    foreign = event(level="info", foreign=True)
    valued = HANDLER.replace("Ошибка в обработчике события ПередЗагрузкойОбъекта", "Служебное")
    done["text"] += "\n" + valued.partition("\n")[2]  # значения реквизитов в ответ не идут
    data = payload(events=[event(), warning, done, foreign], shift=7200, object_found=True)
    plain = ask(service, data)[0]["journal"]
    assert plain["matched"]["total"] == 1
    assert plain["unassigned"]["items"][0]["not_recorded"] == ["plan"]
    answer, _ = ask(
        service,
        data,
        node="ТДО",
        object="Справочник.Контрагенты",
        ref="a9e10001-2612-4000-8000-000000000001",
    )
    found = answer["journal"]
    assert found["matched"]["total"] == 0  # ошибки узла не записывают: они не потеряны
    # Название в тексте — подсказка: такая запись первая, но чья она, не доказано.
    assert [
        (item["not_recorded"], item["mentions_object"]) for item in found["unassigned"]["items"]
    ] == [(["node", "plan", "object"], True), (["node", "object"], False)]
    assert found["info"]["total"] == 1 and found["other_nodes"] == 1
    assert found["info"]["items"][0]["title"] == "Выполнено; Объектов обработано: 2"
    assert "7200" in answer["times"] and answer["object_in_base"] is True


def test_journal_object_is_proven_by_reference_only(service):
    events = [event(subject="same"), event(subject="other", mentions=True), event(mentions=True)]
    asked = {"object": "Справочник.Контрагенты", "ref": "a9e10001-2612-4000-8000-000000000001"}
    found = ask(service, payload(events=events), **asked)[0]["journal"]
    assert found["matched"]["total"] == 1 and found["unassigned"]["total"] == 1
    assert found["other_objects"] == 1
    # Объекта в базе нет — названия взять негде: «не упомянут» сказать нельзя.
    assert found["unassigned"]["items"][0]["mentions_object"] is None
    assert any("название неизвестно" in text for text in found["proves_not"])


@pytest.mark.parametrize(("ordered", "word"), [(True, "последние"), (False, "не обязательно")])
def test_cut_journal_says_which_part_was_read(service, ordered, word):
    data = payload(events=[event()])
    data["journal"] |= {"more": True, "ordered": ordered}
    assert word in ask(service, data)[0]["journal"]["cut"]


def test_info_events_over_the_limit_are_announced(service):
    """По ним видно, сколько было обменов: молча показать пять из девяноста нельзя."""
    done = [event(level="info", text=f"Выполнено {n}", date=f"2026-12-{n}") for n in (28, 29, 30)]
    found = ask(service, payload(events=done), limit=2)[0]["journal"]["info"]
    assert [item["title"] for item in found["items"]] == ["Выполнено 30", "Выполнено 29"]
    assert found["total"] == 3 and found["has_more"] is True
    assert ask(service, payload(events=done), limit=3)[0]["journal"]["info"]["has_more"] is False


def test_sections_are_limited(service):
    answer, _ = ask(service, payload([problem()] * 3), limit=2)
    assert answer["problems"]["matched"] | {"items": 2} == {
        "items": 2,
        "total": 3,
        "has_more": True,
    }


def test_code_keeps_bounds_and_filters(service):
    ref = "a9e10001-2612-4000-8000-000000000001"
    _, base = ask(
        service,
        payload(),
        node="Т'Д\"О",
        since="2026-12-01",
        until="2026-12-02",
        object="Документ.Счет",
        ref=ref,
    )
    code = base.codes[0]
    for part in (
        "2026-12-01T00:00:00",
        "2026-12-02T23:59:59",
        'НайтиПоКоду(("Т\'Д""О"))',
        "ДокументСсылка.Счет",
        ref,
        "Р.ДатаВозникновения >= &С",
        "Р.ДатаВозникновения <= &По",
    ):
        assert part in code
    _, base = ask(service, payload())
    assert "7 * 86400" in base.codes[0] and "ДатаВозникновения >=" not in base.codes[0]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"limit": 0},
        {"node": " "},
        {"since": "вчера"},
        {"since": "2026-12-01T00:00:00+03:00"},
        {"since": "2026-12-02", "until": "2026-12-01"},
        {"ref": "a9e10001-2612-4000-8000-000000000001"},
        {"object": "Справочник.Х;", "ref": None},
        {"object": "Справочник.Х", "ref": "x"},
    ],
)
def test_bad_arguments_are_refused_before_the_base(service, kwargs):
    base = Base(payload())
    service.live_access_factory = lambda access: base
    with pytest.raises(ValueError):
        service.live_exchange_log("bp.dev", PLAN, **kwargs)
    with pytest.raises(ValueError):
        service.live_exchange_log("bp.dev", "План обмена")
    assert not base.codes


@pytest.mark.parametrize(
    "spoil",
    [
        lambda d: d.pop("problems"),
        lambda d: d.update(problems_error="x"),
        lambda d: d["problems"].update(chosen=5),
        lambda d: d["problems"].update(total=0),
        lambda d: d["problems"]["records"][0].pop("skipped"),
        lambda d: d["journal"].update(events=[{}]),
        lambda d: d["journal"].update(more=1),
        lambda d: d["state"].append({"node": "x"}),
        lambda d: d.update(shift="0"),
    ],
)
def test_damaged_answer_is_an_error(spoil):
    data = payload([problem()], [event()], [state()])
    parse_log(data)
    spoil(data)
    with pytest.raises(LiveParseError):
        parse_log(data)


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("{Модуль(1)}: МАРКЕР();", "база отказала"),
        ("{(1, 5)}: Ожидается выражение\nА = <<?>>МАРКЕР;", ""),
        ("{Модуль(1)}: Недостаточно прав", "Недостаточно прав"),
        (
            "{Модуль(1)}: Ошибка вызова\n{Модуль(2)}:МАРКЕР();\nпо причине:\nНужная причина",
            "Ошибка вызова; Нужная причина",
        ),
        (HINT, "Чтение запрещено (показана не вся причина, строк не показано: 1;"),
    ],
)
def test_platform_refusal_is_shown_without_code(service, tmp_path, text, shown):
    service._live_access = lambda name: Refused(text)
    with pytest.raises(LiveStageError) as caught:
        service.live_exchange_log("bp.dev", PLAN)
    public = json.dumps(caught.value.details, ensure_ascii=False) + str(caught.value)
    assert "МАРКЕР" not in public and shown in public and "error.txt" in public
    (kept,) = (tmp_path / "workspace").rglob("error.txt")
    assert kept.read_text(encoding="utf-8") == "ОШИБКА " + text


def test_platform_refusal_stops_the_run(service):
    class Refusing:
        def execute(self, code):
            return "ОШИБКА узла с таким кодом в плане обмена нет"

    service.live_access_factory = lambda access: Refusing()
    with pytest.raises(LiveStageError) as error:
        service.live_exchange_log("bp.dev", PLAN, node="Х")
    assert "узла с таким кодом" in str(error.value.details)


def test_production_base_is_refused(service):
    with pytest.raises(Exception, match=r"песочниц|роль|боев"):
        service.live_exchange_log("bp.prod", PLAN)
