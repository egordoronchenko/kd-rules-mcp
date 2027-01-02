"""Запрос и его имена в `handlers_queries`: таблица протокола и перебор коротких обработчиков.

Ожидания таблицы записаны до кода (`docs/plans/evals/2027-01-01-handler-flow-fixes.md`, раздел 4).
Перебор сверяет ответ с отдельным простым исполнителем: он проигрывает каждый путь по шагам.
"""

import itertools
import re
from pathlib import Path
from typing import Any

import pytest

from kd_rules_mcp.kd2.model import ExchangeRules, Node
from kd_rules_mcp.kd2.queries import changed_queries, parse_queries
from kd_rules_mcp.kd2.rules_io import dump_rules
from kd_rules_mcp.service import Kd2Service, Settings
from tests.test_handlers_review import review_rules

pytestmark = pytest.mark.usefixtures("connected_inputs")

TEXTS = {"Т1": '"ВЫБРАТЬ 1"', "Т2": '"ВЫБРАТЬ 2"', "Т3": '"ВЫБРАТЬ 3; ВЫБРАТЬ 4"'}
NEW = "З = Новый Запрос; З.Текст = Т1; "
NAMED = {"Имя": "ВЫБРАТЬ 9"}


def source(code: str) -> str:
    for name, text in TEXTS.items():
        code = re.sub(rf"\b{name}\b", text, code)
    return code


def seen(code: str, **options: Any) -> dict[str, list[str]]:
    """Текст → исполнения: причина или пустая строка; `-` — доказано, но не исполняется."""
    answer: dict[str, list[str]] = {}
    for batch in parse_queries(source(code), **options)["batches"]:
        name = next(
            (key for key, text in TEXTS.items() if batch["expression"] == text),
            batch.get("query_name") or batch["expression"],
        )
        runs = [run.get("reason", "") for run in batch["executions"]]
        for run in batch["executions"]:
            assert (run["query_indices"] == "undefined") == bool(
                run.get("reason") or not batch["queries"] or batch.get("reason") in WHOLE
            )
        assert batch["complete"] == (not any(runs) and "reason" not in batch)
        answer.setdefault(name, []).extend(runs or [batch.get("reason", "-")])
    return answer


WHOLE = ("goto", "unparsed_code", "too_many_paths")
B, S, E, C = "branching_text", "query_shared", "executed_code", "changed_elsewhere"

TABLE: list[tuple[str, str, dict[str, list[str]]]] = [
    ("имя", NEW + 'З["Текст"] = Т2; З.Выполнить();', {"Т1": ["-"], "Т2": [""]}),
    ("имя", NEW + 'З[ "ТЕКСТ" ] = Т2; З.Выполнить();', {"Т1": ["-"], "Т2": [""]}),
    ("имя", NEW + 'А = З; А["Текст"] = Т2; З.Выполнить();', {"Т1": ["-"], "Т2": [""]}),
    ("имя", NEW + 'З["Иное"] = Т2; З.Выполнить();', {"Т1": [""]}),
    ("имя", NEW + "З[Имя] = Т2; З.Выполнить();", {"Т1": [S]}),
    ("имя", "С.З = Новый Запрос(Т1); С[Имя].Текст = Т2; С.З.Выполнить();", {"Т1": [S]}),
    (
        "имя",
        'С.З = Новый Запрос(Т1); С["З"].Текст = Т2; С.З.Выполнить();',
        {"Т1": ["-"], "Т2": [""]},
    ),
    ("имя", NEW + 'А = З["Текст"]; З.Выполнить();', {"Т1": [""]}),
    ("имя", 'Запросы["Имя"].Выполнить();', {"Имя": [""]}),
    ("1", NEW + "З2 = З; З2.Текст = Т2; З.Выполнить();", {"Т1": ["-"], "Т2": [""]}),
    ("2", NEW + "З2 = З; З2.Выполнить();", {"Т1": [""]}),
    ("3", NEW + "З2 = З; З = Новый Запрос(Т2); З2.Выполнить();", {"Т1": [""], "Т2": ["-"]}),
    ("4", NEW + "З2 = (З); З3 = З2; З3.Текст = Т2; З.Выполнить();", {"Т1": ["-"], "Т2": [""]}),
    ("5", NEW + "З2 = Новый Запрос(З.Текст); З2.Выполнить();", {"Т1": [""]}),
    ("5", NEW + "З2 = Новый Запрос; З2.Текст = З.Текст; З2.Выполнить();", {"Т1": [""]}),
    ("5", NEW + "Ф(З); З2 = Новый Запрос(З.Текст); З2.Выполнить();", {"Т1": [S]}),
    (
        "5",
        NEW + "Ф(З); З2 = Новый Запрос(З.Текст); З2.Текст = Т2; З2.Выполнить();",
        {"Т1": ["-"], "Т2": [""]},
    ),
    (
        "6",
        NEW + "Если Ф Тогда З2 = З; Иначе З2 = Новый Запрос(Т2); КонецЕсли; З2.Выполнить();",
        {"Т1": [B], "Т2": [B]},
    ),
    (
        "7",
        "Если Ф Тогда З = Новый Запрос; Иначе З = Новый Запрос; КонецЕсли;"
        "З.Текст = Т1; З.Выполнить();",
        {"Т1": [""]},
    ),
    (
        "8",
        NEW + "Для Н = 1 По 5 Цикл З.Выполнить(); З.Текст = Т2; КонецЦикла;",
        {"Т1": [B], "Т2": [B]},
    ),
    (
        "9",
        "З = Новый Запрос; Для Н = 1 По 5 Цикл З.Текст = Т1; З.Выполнить(); КонецЦикла;",
        {"Т1": [""]},
    ),
    (
        "10",
        NEW + "Пока А Цикл Если Ф Тогда Прервать; КонецЕсли; З.Текст = Т2; КонецЦикла;"
        "З.Выполнить();",
        {"Т1": [B], "Т2": [B]},
    ),
    (
        "11",
        "З = Новый Запрос; Если Ф Тогда З.Текст = Т1; З.Выполнить();"
        "Иначе З.Текст = Т2; З.Выполнить(); КонецЕсли;",
        {"Т1": [""], "Т2": [""]},
    ),
    (
        "13",
        "З = Новый Запрос; Если Ф Тогда З.Текст = Т1; Иначе З.Текст = Т2; КонецЕсли;",
        {"Т1": [B], "Т2": [B]},
    ),
    (
        "14",
        "З = Новый Запрос; Если Ф Тогда З.Текст = Т1; КонецЕсли; З.Выполнить();",
        {"Т1": [""]},
    ),
    (
        "15",
        "З = Новый Запрос; Попытка З.Текст = Т1; Ф(); Исключение З.Текст = Т2; КонецПопытки;"
        "З.Выполнить();",
        {"Т1": [B], "Т2": [B]},
    ),
    (
        "16",
        "З = Новый Запрос; Попытка З.Текст = Т1; Ф(); З.Текст = Т2; Исключение КонецПопытки;"
        "З.Выполнить();",
        {"Т1": [B], "Т2": [B]},
    ),
    *(
        ("17", f"{NEW}{code}; З.Выполнить();", {"Т1": [S]})
        for code in (
            "Проц(З)",
            'С.Вставить("З", З)',
            "С.Поле = З",
            "М[0] = З",
            'С = Новый Структура("З", З)',
            "А = ?(Ф, З, З2)",
            "Проц((З))",
            "А = Проц(1, З)",
            "Если Проц(З) Тогда КонецЕсли",
        )
    ),
    ("17", NEW + "С.Поле = З; С.Поле.Выполнить();", {"Т1": [S]}),
    (
        "17",
        NEW + "С.Поле = З; Проц(С); З = Новый Запрос(Т2); З.Выполнить();",
        {"Т1": ["-"], "Т2": [""]},
    ),
    ("18", NEW + "З.Выполнить(); Проц(З);", {"Т1": [""]}),
    ("18", NEW + "Проц(З.Выполнить());", {"Т1": [""]}),
    ("19", NEW + "Проц(З); З.Текст = Т2; З.Выполнить();", {"Т1": ["-"], "Т2": [S]}),
    ("20", NEW + "Для Н = 1 По 5 Цикл З.Выполнить(); Проц(З); КонецЦикла;", {"Т1": [S]}),
    *(
        ("21", f"{NEW}{code}; З.Выполнить();", {"Т1": [""]})
        for code in (
            "Проц(З.Текст)",
            "Проц(З.Параметры)",
            "Если З = Неопределено Тогда КонецЕсли",
            "А = З <> Неопределено",
            "А = ТипЗнч(З)",
            "А = ЗначениеЗаполнено(З)",
        )
    ),
    ("22", NEW + "Выполнить(Код); З.Выполнить();", {"Т1": [E]}),
    ("23", NEW + "Выполнить(Код); З.Текст = Т2; З.Выполнить();", {"Т1": ["-"], "Т2": [E]}),
    ("23", NEW + "Выполнить(Код); З = Новый Запрос(Т2); З.Выполнить();", {"Т1": ["-"], "Т2": [""]}),
    (
        "23а",
        NEW + "З2 = З; Выполнить(Код); З.Текст = Т2; З2.Выполнить();",
        {"Т1": ["-"], "Т2": [E]},
    ),
    ("24", NEW + 'Выполнить("З.Текст = Я"); З.Выполнить();', {"Т1": [E]}),
    ("24", NEW + "Выполнить(Алгоритмы.Меняет); З.Выполнить();", {"Т1": [E]}),
    ("24", NEW + "Выполнить(Алгоритмы.Вложенный); З.Выполнить();", {"Т1": [E]}),
    ("24", NEW + "Выполнить(Алгоритмы.Тёмный); З.Выполнить();", {"Т1": [E]}),
    ("24", NEW + "Выполнить(Алгоритмы.Нет); З.Выполнить();", {"Т1": [E]}),
    ("25", NEW + "Выполнить(Алгоритмы.Чужой); З.Выполнить();", {"Т1": [""]}),
    ("25", NEW + "Выполнить(Алгоритмы.Сам); З.Выполнить();", {"Т1": [""]}),
    ("25", NEW + 'Выполнить("Ф = 1"); З.Выполнить();', {"Т1": [""]}),
    ("26", NEW + "Перейти ~М; З.Текст = Т2; ~М: З.Выполнить();", {"Т1": ["goto"], "Т2": [""]}),
    ("27", "З = Сделать(); З.Выполнить();", {}),
    (
        "27",
        "Если Ф Тогда З = Новый Запрос(Т1); Иначе З = Сделать(); КонецЕсли; З.Выполнить();",
        {"Т1": [B]},
    ),
    ("27", "З = Новый Запрос(Т1); З = Неопределено; З.Выполнить();", {"Т1": ["-"]}),
    (
        "31",
        "Если Ф Тогда З = Новый Запрос(Т1); Иначе З = Новый Запрос(Т1); КонецЕсли; З.Выполнить();",
        {"Т1": ["", ""]},
    ),
    (
        "32",
        "Процедура А() З = Новый Запрос(Т1); КонецПроцедуры Процедура Б() З.Выполнить();"
        " КонецПроцедуры",
        {"Т1": ["-"]},
    ),
    ("33", NEW + "Если Ф Тогда З.Выполнить(); Иначе", {"Т1": [""]}),
]
ALGORITHMS = {
    "Меняет": "З.Текст = Другой;",
    "Вложенный": "Если А Тогда Выполнить(Алгоритмы.Меняет); КонецЕсли;",
    "Тёмный": "Выполнить(Код);",
    "Чужой": "Ф = 1; Поле.З = 2;",
    "Сам": "Выполнить(Алгоритмы.Сам);",
}


@pytest.mark.parametrize(
    ("row", "code", "expected"), TABLE, ids=[f"{r}-{c[:60]}" for r, c, _ in TABLE]
)
def test_table(row: str, code: str, expected: dict[str, list[str]]) -> None:
    assert seen(code, algorithms=ALGORITHMS) == expected


def test_row_12_shared_parameter_and_result() -> None:
    batches = parse_queries(
        source(
            "З = Новый Запрос; Если Ф Тогда З.Текст = Т1; Р = З.ВыполнитьПакет();"
            'Иначе З.Текст = Т3; Р = З.ВыполнитьПакет(); КонецЕсли; З.УстановитьПараметр("П", 1);'
            "Р[0]; Р[1];"
        )
    )["batches"]
    assert [batch["complete"] for batch in batches] == [True, True]
    assert [[p["name"] for p in batch["parameters"]] for batch in batches] == [["П"], ["П"]]
    # В первом пакете один запрос: второго результата у него нет.
    assert [[r["query_index"] for r in batch["results"]] for batch in batches] == [
        [0, "undefined"],
        [0, 1],
    ]


def test_rows_2_and_30_names() -> None:
    batch = parse_queries(source(NEW + "З2 = З; З2.Выполнить();"))["batches"][0]
    assert (batch["variable"], batch["names"]) == ("З", ["З", "З2"])
    assert "names" not in parse_queries(source(NEW + "З.Выполнить();"))["batches"][0]
    batch = parse_queries("З = Запросы.Имя; З.Выполнить();", named_queries=NAMED)["batches"][0]
    assert (batch["variable"], batch["query_name"]) == ("Запросы.Имя", "Имя")
    assert batch["names"] == ["Запросы.Имя", "З"]


def test_row_23b_result_after_unread_code_belongs_to_nothing() -> None:
    code = NEW + "Р = З.ВыполнитьПакет(); Выполнить(Код); Р[0];"
    batch = parse_queries(source(code))["batches"][0]
    assert batch["executions"] and not batch["results"]


def test_row_28_parameters_belong_to_the_query() -> None:
    batches = parse_queries(
        source(
            'З = Новый Запрос; З2 = З; З2.УстановитьПараметр("А", 1); З.Текст = Т1;'
            'З.Выполнить(); З.Текст = Т2; З.УстановитьПараметр("Б", 1); З.Выполнить();'
            'З = Новый Запрос(Т3); З.УстановитьПараметр("В", 1); З.Выполнить();'
        )
    )["batches"]
    assert [[p["name"] for p in batch["parameters"]] for batch in batches] == [
        ["А"],
        ["А", "Б"],
        ["В"],
    ]


def test_row_29_result_through_the_second_name() -> None:
    code = NEW.replace("Т1", "Т3") + "З2 = З; Р = З2.ВыполнитьПакет(); Р2 = Р; Р2[1]; Р[0];"
    batch = parse_queries(source(code))["batches"][0]
    assert [r["query_index"] for r in batch["results"]] == [1, 0]


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("З = Запросы.Имя; З.Выполнить();", {"Имя": [""]}),
        ("З = Запросы.Имя; З.Текст = Т2; Запросы.Имя.Выполнить();", {"Т2": [""]}),
        ("Запросы.Имя.Выполнить(); Проц(Запросы.Имя); Запросы.Имя.Выполнить();", {"Имя": [C, S]}),
        ("Запросы[А].Текст = Т2; Запросы.Имя.Выполнить();", {"Имя": [S]}),
        ("Проц(Запросы); Запросы.Имя.Выполнить();", {"Имя": [S]}),
        ("Если Ф Тогда Запросы.Имя.Текст = Т2; КонецЕсли; Запросы.Имя.Выполнить();", None),
    ],
)
def test_row_30_named_query_is_an_ordinary_query(
    code: str, expected: dict[str, list[str]] | None
) -> None:
    expected = expected or {"Имя": [C], "Т2": [B]}
    assert seen(code, named_queries=NAMED) == expected


def test_named_query_changed_by_another_handler(tmp_path: Path) -> None:
    """Запрос правил один на выгрузку: замена в одном обработчике видна в ответе о другом."""
    rules = review_rules()
    query = Node.new("query", "Запрос")
    query.attrs["Имя"] = "Имя"
    query.values["Текст"] = NAMED["Имя"]
    rules.section("Запросы").items.append(query)
    handlers = [item.values for item in rules.pvd()[:2]]
    handlers[0]["ПередОбработкойПравила"] = "Р = Запросы.Имя.ВыполнитьПакет();"
    handlers[1]["ПередОбработкойПравила"] = ""

    def reason() -> str | None:
        path = tmp_path / "ExchangeRules.xml"
        path.write_bytes(dump_rules(rules))
        service = Kd2Service(Settings(cache_dir=tmp_path / "cache", workspace=tmp_path / "work"))
        project = service.rules_open(str(path))["project_id"]
        document = service.workspace.get(project).document
        assert isinstance(document, ExchangeRules)
        batch = service.handlers_queries(project, address="ПВД «Первая»")["items"][0]
        service.rules_close(project)
        return batch.get("reason")

    assert reason() is None
    handlers[1]["ПередОбработкойПравила"] = "З = Запросы.Имя; З.Текст = Другой;"
    assert reason() == C
    handlers[1]["ПередОбработкойПравила"] = "Запросы.Имя.УстановитьПараметр(Имя, 1);"
    assert reason() is None


@pytest.mark.parametrize(
    ("code", "changed"),
    [
        ("Запросы.Имя.Текст = А;", {"имя"}),
        ("Проц(Запросы.Имя);", {"имя"}),
        ("С.Поле = Запросы.Имя;", {"имя"}),
        ("Запросы.Имя.Выполнить();", set()),
        ("З.Текст = Запросы.Имя.Текст;", set()),
        ("З = Новый Запрос(Запросы.Имя.Текст); З.Текст = А;", set()),
    ],
)
def test_what_changes_a_named_query(code: str, changed: set[str]) -> None:
    assert changed_queries(code, NAMED) == changed


# --- перебор -------------------------------------------------------------------------------------

STEPS = (
    "З = Новый Запрос;",
    "З = Новый Запрос(Т1);",
    "З2 = З;",
    "З = З2;",
    "З.Текст = Т1;",
    "З.Текст = Т2;",
    "З2.Текст = Т2;",
    "З.Выполнить();",
    "Проц(З);",
    "Выполнить(Код);",
)
MAYBE = ("З2 = З;", "З = Новый Запрос(Т2);", "З.Текст = Т2;", "Проц(З);", "З2.Выполнить();")
LAST = ("З.Выполнить();", "З2.Выполнить();")


def played(steps: tuple[tuple[str, bool], ...]) -> dict[tuple[int, int], str]:
    """(строка текста, строка исполнения) → причина: каждый путь проигран по шагам."""
    runs: dict[int, dict[int | None, set[str]]] = {}
    written: dict[int, str] = {}
    choices = [(True, False) if maybe else (True,) for _, maybe in steps]
    for taken in itertools.product(*choices):
        # Объект — список: текст, отдан ли чужому коду, видел ли его непрочитанный код.
        names: dict[str, list[Any]] = {"З": [None, "", "внешний"], "З2": [None, "", "внешний"]}
        for line, ((step, _), done) in enumerate(zip(steps, taken, strict=True), 1):
            if not done:
                continue
            if step.startswith("З = Новый"):
                text = re.search(r"Т\d", step)
                names["З"] = [line if text else None, "", ""]
                if text:
                    written[line] = text.group()
            elif step == "З2 = З;":
                names["З2"] = names["З"]
            elif step == "З = З2;":
                names["З"] = names["З2"]
            elif ".Текст" in step:
                names[step.split(".")[0]][0] = line
                written[line] = step.split(" = ")[1].rstrip(";")
            elif step == "Проц(З);":
                names["З"][1] = names["З"][1] or S
            elif step == "Выполнить(Код);":
                for item in names.values():
                    item[1] = E
            else:
                text, reason, outer = names[step.split(".")[0]]
                if text is None and not outer:
                    continue
                runs.setdefault(line, {}).setdefault(text, set()).add(reason)
    answer: dict[tuple[int, int], str] = {}
    for line, variants in runs.items():
        several = len({written.get(text or 0, "?") for text in variants}) > 1
        for text, reasons in variants.items():
            if text is not None:
                worst = E if E in reasons else S if S in reasons else B if several else ""
                answer[text, line] = worst
    return answer


def answered(steps: tuple[tuple[str, bool], ...]) -> dict[tuple[int, int], str]:
    code = "\n".join(f"Если Ф Тогда {s} КонецЕсли;" if maybe else s for s, maybe in steps)
    return {
        (batch["line"], run["line"]): run.get("reason", "")
        for batch in parse_queries(source(code))["batches"]
        for run in batch["executions"]
    }


@pytest.mark.parametrize("first", STEPS)
def test_exhaustive_straight_queries(first: str) -> None:
    tail = tuple((step, False) for step in LAST)
    for rest in itertools.product(STEPS, repeat=3):
        steps = (*((step, False) for step in (first, *rest)), *tail)
        assert answered(steps) == played(steps), steps


def test_exhaustive_branches_queries() -> None:
    every = [*((step, False) for step in STEPS), *((step, True) for step in MAYBE)]
    tail = tuple((step, False) for step in LAST)
    for steps in itertools.product(every, repeat=3):
        assert answered((*steps, *tail)) == played((*steps, *tail)), steps
