"""`data_compare`: итог по переданному, полнота, доступ к файлам и совпадение со сверкой баз."""

import inspect
import itertools
import json
import random
import sys
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from mcp.types import TextContent

from kd_rules_mcp.errors import LiveStageError, SampleFormatError
from kd_rules_mcp.live import samples
from kd_rules_mcp.live.compare import Cell, Comparison, Side, compare_sides
from kd_rules_mcp.live.compare_rows import _Columns, _matched, compare_rows
from kd_rules_mcp.server import create_server
from kd_rules_mcp.service import Kd2Service, Settings
from tests import test_compare_rows, test_live_compare
from tests.test_live_compare_tool import QUERY, Database, connect
from tests.test_live_compare_tool import service as sandboxes  # noqa: F401 — фикстура pytest

SECRET = "СЕКРЕТ"
WHOLE = {"source_complete": True, "target_complete": True}
COMPLETENESS = list(itertools.product((True, False), repeat=2))
SECTIONS = ("only_source", "only_target", "duplicates", "rows", "ambiguous", "no_rows")


@pytest.fixture
def service(tmp_path: Path) -> Kd2Service:
    """Сервер без `projects.yaml`: сверка готовых выборок его не требует."""
    return Kd2Service(
        Settings(
            projects_file=tmp_path / "нет.yaml",
            cache_dir=tmp_path / "cache",
            workspace=tmp_path / "workspace",
        )
    )


def put(service: Kd2Service, name: str, text: str) -> str:
    path = service.workspace.root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return name


def records(*values: tuple[Any, Any]) -> list[dict[str, Any]]:
    return [{"К": key, "П": value} for key, value in values]


def reasons(answer: dict[str, Any]) -> str:
    return " | ".join(answer["reasons"])


# --- Итог и полнота --------------------------------------------------------------------------


def test_passed_records_are_not_the_whole_base(service):
    answer = service.data_compare(records(("1", 5)), records(("1", 5)), ["К"])
    assert answer["verdict"] == "passed_match"
    assert "источник и приёмник — не объявлено, что переданы все" in reasons(answer)
    assert answer["source"] == {"rows": 1, "complete": False}
    answer = service.data_compare(records(("1", 5)), records(("1", 5)), ["К"], **WHOLE)
    assert (answer["verdict"], answer["reasons"]) == ("match", [])


@pytest.mark.parametrize(
    ("source_complete", "target_complete", "left", "right"),
    [
        (True, True, "differences", "differences"),
        (False, True, "differences", "uncertain"),
        (True, False, "uncertain", "differences"),
        (False, False, "uncertain", "uncertain"),
    ],
)
def test_missing_record_needs_the_whole_other_side(
    service, source_complete, target_complete, left, right
):
    flags = {"source_complete": source_complete, "target_complete": target_complete}
    one, two = records(("1", 5)), records(("1", 5), ("2", 5), ("3", 5))
    for source, target, verdict in ((two, one, left), (one, two, right)):
        answer = service.data_compare(source, target, ["К"], **flags)
        assert answer["verdict"] == verdict
        assert ("без пары среди переданных записей: 2" in reasons(answer)) == (
            verdict == "uncertain"
        )


@pytest.mark.parametrize(("source_complete", "target_complete"), COMPLETENESS)
def test_duplicate_and_difference_are_proven_by_a_part(service, source_complete, target_complete):
    flags = {"source_complete": source_complete, "target_complete": target_complete}
    for source in (records(("1", 5), ("1", 5)), records(("1", 6))):
        answer = service.data_compare(source, records(("1", 5)), ["К"], **flags)
        assert answer["verdict"] == "differences"


def test_empty_side(service):
    filled = records(("1", 5))
    for nothing in ([], {"rows": []}):
        answer = service.data_compare(filled, nothing, ["К"], source_complete=True)
        assert answer["verdict"] == "empty" and answer["only_source"]["total"] == 0
        assert "приёмник: записей не передано" in reasons(answer)
        answer = service.data_compare(filled, nothing, ["К"], target_complete=True)
        assert answer["verdict"] == "differences" and answer["only_source"]["total"] == 1
        assert service.data_compare(nothing, [], ["К"], **WHOLE)["verdict"] == "empty"
    answer = service.data_compare(records((None, 5)), [], ["К"], **WHOLE)
    assert answer["verdict"] == "uncertain"


def test_rows_of_an_object(service):
    source = [{"Д": "1", "Т": "а", "К": 1}, {"Д": "1", "Т": "б", "К": 2}]
    answer = service.data_compare(source, source[:1], ["Д"], row_key=["Т"], target_complete=True)
    assert answer["verdict"] == "differences"
    assert answer["only_source"]["items"][0]["status"] == "different"
    answer = service.data_compare(source, source[:1], ["Д"], row_key=["Т"], source_complete=True)
    assert answer["verdict"] == "uncertain"
    assert answer["only_source"]["items"][0]["status"] == "uncertain"
    assert answer["row_key"] == ["Т"]
    other = [{"Д": "2", "Т": "а", "К": 1}]
    answer = service.data_compare(source + other, source, ["Д"], row_key=["Т"])
    assert answer["verdict"] == "uncertain" and answer["no_rows"]["total"] == 1
    # «Только в одной базе» по части записей утверждать нельзя.
    assert "переданы только с одной стороны" in reasons(answer)
    assert "только в одной базе" not in reasons(answer)


def test_rows_without_a_column_are_not_equal(service):
    """Две строки без одной и той же колонки: о ней ничего не сказано, вычитать их нельзя."""
    source = [{"Д": "1", "Т": "а"}, {"Д": "1", "Т": "б", "К": 1}]
    answer = service.data_compare(source, source, ["Д"], row_key=[], **WHOLE)
    assert answer["verdict"] == "uncertain" and answer["ambiguous"]["total"] == 1


def test_only_the_side_without_a_pair_is_lost(service):
    """Двум строкам источника подходит одна строка приёмника: потеря — в источнике, а строка
    приёмника могла остаться прежней."""

    def line(digit):
        uuid = f"{digit * 8}-0000-0000-0000-000000000000"
        return {"Д": "1", "Т": {"ref": uuid, "type": "Т", "name": "Гайка"}}

    source, target = [line("1"), line("2")], [line("3")]
    for swap in (False, True):
        sides = (target, source) if swap else (source, target)
        flags = {"source_complete": swap, "target_complete": not swap}
        answer = service.data_compare(*sides, ["Д"], row_key=["Т"], **flags)
        names = ("only_target", "only_source") if swap else ("only_source", "only_target")
        statuses = [[item["status"] for item in answer[name]["items"]] for name in names]
        assert statuses == [["different", "different"], ["uncertain"]]
        assert answer["verdict"] == "differences"


@pytest.mark.parametrize(
    ("more", "source_complete", "target_complete", "verdict", "unchecked"),
    [
        ("source", True, True, "differences", False),
        ("source", False, True, "differences", False),
        ("source", True, False, "uncertain", True),
        ("target", True, False, "differences", False),
        ("target", False, True, "uncertain", True),
        ("", False, False, "uncertain", True),
    ],
)
def test_too_large_rest(
    service, monkeypatch, more, source_complete, target_complete, verdict, unchecked
):
    monkeypatch.setattr("kd_rules_mcp.live.compare_rows._MAX_COMPARED", 3)
    sides = [
        [{"Д": "1", "П": text} for text in texts]
        for texts in (("1 000", "2 000", "3 000"), ("1000", "2000", "3000"))
    ]
    if more:
        sides[more == "source"].pop()
    flags = {"source_complete": source_complete, "target_complete": target_complete}
    answer = service.data_compare(*sides, ["Д"], row_key=[], **flags)
    assert answer["verdict"] == verdict
    assert ("остаток строк слишком велик" in reasons(answer)) == unchecked


# --- Значения --------------------------------------------------------------------------------


def test_number_as_text_is_not_a_difference(service):
    source, target = records(("1", 1000)), records(("1", "1 000,00"))
    answer = service.data_compare(source, target, ["К"], **WHOLE)
    assert answer["verdict"] == "uncertain"
    assert answer["rows"]["items"][0]["fields"]["П"]["reason"] == "type_not_declared"
    assert 'объявите types, например {"П": "number"}' in reasons(answer)
    answer = service.data_compare(source, target, ["К"], types={"п": "number"}, **WHOLE)
    assert answer["verdict"] == "match"


def test_two_csv_with_one_number(service):
    source = put(service, "a.csv", "К;П\n1;1000\n")
    target = put(service, "b.csv", "К;П\n1;1 000,00\n")
    answer = service.data_compare(source, target, ["К"], **WHOLE)
    assert answer["verdict"] == "uncertain" and '{"П": "number"}' in reasons(answer)
    assert answer["source"]["path"].endswith("a.csv")
    with pytest.raises(SampleFormatError) as error:
        service.data_compare(source, target, ["П"], ["К"])
    assert error.value.details == {
        "side": "приёмник",
        "record": 1,
        "column": "П",
        "types": {"П": "number"},
    }
    answer = service.data_compare(
        source, target, ["П"], ["К"], types=error.value.details["types"], **WHOLE
    )
    assert answer["verdict"] == "match"


def test_codes_that_look_like_numbers_make_a_key(service):
    """ИНН в CSV похож на число у каждой записи: сама похожесть ключу не мешает."""
    text = "ИНН;П\n0770123456;а\n7801234567;б\n"
    answer = service.data_compare(put(service, "a.csv", text), put(service, "b.csv", text), ["ИНН"])
    assert answer["verdict"] == "passed_match"


@pytest.mark.parametrize(
    ("left", "right", "advice"),
    [
        ("0770123456", "770123456", {"К": "number"}),
        ("01.02.2026", "2026-02-01", {"К": "date"}),
        ("0001-01-01", "а", {"К": "date"}),
        ("1000", 1000, {"К": "number"}),
        ("а", {"ref": "a" * 8 + "-0000-0000-0000-000000000000", "type": "Т", "name": "а"}, None),
    ],
)
@pytest.mark.parametrize("place", ["key", "row_key"])
def test_key_without_type_is_refused(service, left, right, advice, place):
    arguments = {"key": ["К"]} if place == "key" else {"key": ["П"], "row_key": ["К"]}
    for source, target in ((left, right), (right, left)):
        with pytest.raises(SampleFormatError) as error:
            service.data_compare(records((source, 1)), records((target, 1)), **arguments)
        assert error.value.details.get("types") == advice
        assert error.value.details["column"] == "К"


def test_column_not_passed(service):
    source = [*records(("1", 5)), {"К": "2"}]
    answer = service.data_compare(source, records(("1", 5), ("2", None)), ["К"], **WHOLE)
    assert answer["verdict"] == "uncertain"
    assert answer["rows"]["items"] == [
        {
            "key": {"К": "2"},
            "fields": {
                "П": {
                    "status": "uncertain",
                    "reason": "not_passed",
                    "source": {"not_passed": True},
                    "target": None,
                }
            },
        }
    ]
    with pytest.raises(SampleFormatError, match="запись 2, колонка «П»: колонка ключа не передана"):
        service.data_compare(source, source, ["П"])


# --- Имена и параметры -----------------------------------------------------------------------


def test_other_names_of_columns(service):
    source, target = [{"ИНН": "77", "Имя": "а"}], [{"TaxId": "77", "Name": "б"}]
    names = {"инн": "taxid", "Имя": "Name"}
    answer = service.data_compare(source, target, ["ИНН"], columns=names, **WHOLE)
    assert answer["columns"] == names
    assert answer["only_source"]["total"] == 0
    assert answer["rows"]["items"][0]["fields"]["Имя"]["target"] == "б"
    with pytest.raises(ValueError, match="«Name» — только в приёмнике"):
        service.data_compare(source, target, ["ИНН"], columns={"ИНН": "TaxId"})
    answer = service.data_compare(source, target, ["ИНН"], [], columns={"ИНН": "TaxId"}, **WHOLE)
    assert answer["verdict"] == "match"
    assert service.data_compare(source, [], ["ИНН"], columns=names, **WHOLE)["verdict"] == (
        "differences"
    )


@pytest.mark.parametrize(
    "arguments",
    [
        {"key": []},
        {"key": ["Нет"]},
        {"key": ["К", "к"]},
        {"key": ["К"], "fields": ["Нет"]},
        {"key": ["К"], "row_key": ["К"]},
        {"key": ["К"], "row_key": ["Нет"]},
        {"key": ["К"], "types": {"Нет": "number"}},
        {"key": ["К"], "types": {"П": "число"}},
        {"key": ["К"], "types": {"П": "number", "п": "date"}},
        {"key": ["К"], "columns": {"Нет": "К"}},
        {"key": ["К"], "columns": {"К": "Нет"}},
        {"key": ["К"], "columns": {"К": "П"}},
        {"key": ["К"], "limit": 0},
        {"key": ["К"], "limit": 201},
        {"key": ["К"], "source_complete": "false"},
        {"key": ["К"], "target_complete": 1},
    ],
    ids=str,
)
def test_bad_arguments(service, arguments):
    sample = records((SECRET, SECRET))
    with pytest.raises((ValueError, SampleFormatError)) as error:
        service.data_compare(sample, sample, **arguments)
    assert SECRET not in str(error.value)
    assert not (service.workspace.root / ".live").exists()


# --- Файлы -----------------------------------------------------------------------------------


def test_paths_outside_are_refused_alike(service, tmp_path):
    outside = tmp_path / "чужое"
    outside.mkdir()
    (outside / "есть.json").write_text(f'["{SECRET}"]', encoding="utf-8")
    texts = set()
    for path in (
        str(outside / "есть.json"),
        str(outside / "нет.json"),
        "../чужое/есть.json",
        "..\\чужое\\нет.json",
        "a/../../чужое/есть.json",
        "C:\\Windows\\win.json",
        "\\\\server\\share\\a.json",
        "/etc/passwd.json",
    ):
        with pytest.raises(SampleFormatError) as error:
            service.data_compare(path, [], ["К"])
        texts.add(str(error.value))
    assert len(texts) == 1


def test_link_outside_is_refused(service, tmp_path):
    outside = tmp_path / "чужое"
    outside.mkdir()
    (outside / "есть.json").write_text("[]", encoding="utf-8")
    link = service.workspace.root / "ссылка"
    link.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":  # Для junction права администратора не нужны.
        import _winapi

        _winapi.CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
    texts = []
    for name in ("есть", "нет"):
        with pytest.raises(SampleFormatError) as error:
            service.data_compare(f"ссылка/{name}.json", [], ["К"])
        texts.append(str(error.value))
    assert texts[0] == texts[1] and "вне подключённых папок" in texts[0]


def test_outside_path_is_not_touched(service, monkeypatch, tmp_path):
    """Отказ по самой записи пути: обращение к чужому серверу само по себе — утечка."""
    service.workspace.root.mkdir(parents=True, exist_ok=True)
    touched = []
    resolve = Path.resolve

    def watched(self, strict=False):
        touched.append(str(self))
        return resolve(self, strict)

    monkeypatch.setattr(Path, "resolve", watched)
    with pytest.raises(SampleFormatError):
        service.data_compare("\\\\server\\share\\a.json", [], ["К"])
    assert not [path for path in touched if "share" in path]


@pytest.mark.parametrize("name", ["нет.json", "a.txt", "папка.json", "", "а;б\n1;2"])
def test_bad_files(service, name):
    (service.workspace.root / "папка.json").mkdir(parents=True)
    put(service, "a.txt", "К\n1\n")
    with pytest.raises(SampleFormatError) as error:
        service.data_compare(name, [], ["К"])
    assert error.value.details == {"side": "источник"}


@pytest.mark.parametrize("value", [None, 5, True, {"К": SECRET}, [SECRET], [[SECRET]]], ids=str)
def test_bad_samples_do_not_show_data(service, value):
    with pytest.raises(SampleFormatError) as error:
        service.data_compare(value, [], ["К"])
    assert SECRET not in str(error.value)


BROKEN = "я\ud800"


@pytest.mark.parametrize(
    "value",
    [BROKEN, {"ref": BROKEN, "type": "Т", "name": "И"}, {"enum": BROKEN, "type": "Т"}],
    ids=["строка", "ссылка", "перечисление"],
)
def test_half_of_surrogate_pair_is_refused(service, value):
    """JSON с такой строкой читается, а отчёт с ней не записать: отказ с местом, а не сбой."""
    rows = [{"К": "1"}, {"К": "2", "П": value}]
    path = put(service, "a.json", json.dumps(rows))
    for source in (rows, str(path)):
        with pytest.raises(SampleFormatError) as error:
            service.data_compare(source, [], ["К"])
        assert error.value.details == {"side": "источник", "record": 2, "column": "П"}


def test_half_of_surrogate_pair_in_names_is_refused(service):
    rows = records(("1", "а"))
    with pytest.raises(SampleFormatError, match="запись 1: имя колонки"):
        service.data_compare([{"К": 1, BROKEN: 1}], [], ["К"])
    for bad in (
        {"key": [BROKEN]},
        {"key": ["К"], "fields": [BROKEN]},
        {"key": ["К"], "row_key": [BROKEN]},
        {"key": ["К"], "types": {BROKEN: "string"}},
        {"key": ["К"], "columns": {"К": BROKEN}},
    ):
        with pytest.raises(ValueError, match="недопустимый символ"):
            service.data_compare(rows, rows, **bad)


def test_long_csv_cell_is_read(service):
    """Предел модуля csv — 131 072 символа — не наш предел."""
    text = "я" * 200_000
    path = put(service, "a.csv", f"К;П\n1;{text}\n")
    answer = service.data_compare(str(path), records(("1", text)), ["К"], **WHOLE)
    assert answer["verdict"] == "match"


@pytest.mark.parametrize("rows", [[], [{"К": 1, "П": 2}]])
def test_two_columns_with_one_target_are_refused_without_rows(service, rows):
    with pytest.raises(ValueError, match="сопоставлены две"):
        service.data_compare(rows, [], ["К"], columns={"К": "Х", "П": "х"})


def test_wide_record_is_not_quadratic(service, monkeypatch):
    """Ширина записи ограничена, а работа растёт вместе с ней, а не с её квадратом."""
    names = [f"П{n}" for n in range(samples.MAX_COLUMNS - 1)]
    source = [{"К": 1} | dict.fromkeys(names, "1")]
    target = [{"К": 1} | dict.fromkeys(names, 1)]
    answer = service.data_compare(source, target, ["К"])
    reason = next(text for text in answer["reasons"] if "тип не объявлен" in text)
    assert f"и ещё {len(names) - 20}" in reason and len(reason) < 1000
    with pytest.raises(SampleFormatError, match="колонок больше"):
        service.data_compare([source[0] | {"Ещё": 1}], target, ["К"])
    monkeypatch.setattr(samples, "MAX_COLUMNS", 10**6)
    folded = Counter()

    class Name(str):
        def casefold(self):
            folded[len(wide.columns)] += 1
            return super().casefold()

    for width in (500, 1000):
        side = samples.typed(samples.from_call([dict.fromkeys(names[:width], "1")], "источник"), {})
        wide = replace(side, columns=tuple(map(Name, side.columns)))
        samples.check_keys(wide, wide, list(side.columns))
    assert folded[999] <= 2 * folded[500]


def test_header_alone_is_within_the_limit_of_columns(service, monkeypatch):
    monkeypatch.setattr(samples, "MAX_COLUMNS", 2)
    path = put(service, "a.csv", "К;П;Р\n")
    with pytest.raises(SampleFormatError, match="колонок больше"):
        service.data_compare(str(path), [], ["К"])


def test_rest_of_rows_costs_pairs_of_values(monkeypatch):
    """Цена остатка — пары разных значений, а не пары строк на число колонок."""
    calls = Counter()
    possible = _Columns.possible

    def counted(self, column, source, target):
        calls["раз"] += 1
        return possible(self, column, source, target)

    monkeypatch.setattr(_Columns, "possible", counted)
    names = tuple(f"П{n}" for n in range(20))

    def side(value):
        rows = tuple((Cell("string", "1"), *[Cell("text", value)] * 20) for _ in range(100))
        return Side(("К", *names), 100, rows, "")

    result = compare_rows(side("1"), side("01"), ["К"], [])
    assert result.verdict == "uncertain" and calls["раз"] == 20
    monkeypatch.setattr("kd_rules_mcp.live.compare_rows._MAX_CELL_PAIRS", 19)
    result = compare_rows(side("1"), side("01"), ["К"], [])
    assert result.verdict == "uncertain" and calls["раз"] == 20
    assert any("слишком велик, чтобы перебрать пары (100)" in text for text in result.reasons)


def test_matching_is_the_largest():
    """Перебор всех графов 3×3: ответ — наибольшее число пар, как его ни искать."""
    places = list(itertools.product(range(3), repeat=2))
    for bits in range(1, 2 ** len(places)):
        pairs = {place for n, place in enumerate(places) if bits >> n & 1}
        edges = {n: [m for m in range(3) if (n, m) in pairs] for n in range(3)}
        largest = max(
            sum((n, m) in pairs for n, m in enumerate(order))
            for order in itertools.permutations(range(3))
        )
        assert _matched([0, 1, 2], [0, 1, 2], edges) == largest


def test_report_is_whole_and_answer_is_short(service):
    source = records(*((str(n), "я" * 500) for n in range(30)))
    target = records(*((str(n), "б") for n in range(30)))
    answer = service.data_compare(source, target, ["К"], limit=2)
    assert answer["rows"]["total"] == 30 and answer["rows"]["has_more"]
    assert len(answer["rows"]["items"]) == 2
    assert len(answer["rows"]["items"][0]["fields"]["П"]["source"]) == 201
    report = json.loads(Path(answer["report_path"]).read_text(encoding="utf-8"))
    assert len(report["rows"]) == 30
    assert len(report["rows"][0]["fields"]["П"]["source"]) == 500


# --- Перебор ---------------------------------------------------------------------------------
# Ожидание считает отдельный простой код: он знает только числа и строки и о видах, связках и
# причинах ничего не знает.


NUMBERS = {"1": 1, "2": 2, "5": 5, "1000": 1000, "1 000,00": 1000, "": ""}
"""Прочтения записаны вручную: общий с кодом читатель скрыл бы собственную ошибку."""


def worlds(values):
    """Чем может быть каждый текст колонки: строкой или числом."""
    yield {value: value for value in values}
    yield {value: NUMBERS[value] for value in values}


def expected_sides(source, target, whole) -> str:
    """Записи (ключ, текст) — по определениям таблицы 2.4; повтор ключа доказан и у части."""
    for side in (source, target):
        if any(count > 1 for key, count in Counter(key for key, _ in side).items() if key):
            return "differences"
    if any(
        not rows and (not full or not other)
        for rows, other, full in ((source, target, whole[0]), (target, source, whole[1]))
    ):
        return "empty"
    values = {value for _, value in source + target}
    found = set()
    for side in (source, target):
        counts = Counter(key for key, _ in side)
        if counts.pop("", 0):
            found.add("uncertain")
    left, right = ({key: value for key, value in side if key} for side in (source, target))
    for own, other, full in ((left, right, whole[1]), (right, left, whole[0])):
        if own.keys() - other.keys():
            found.add("differences" if full else "uncertain")
    for key in left.keys() & right.keys():
        equal = {world[left[key]] == world[right[key]] for world in worlds(values)}
        if equal == {False}:
            found.add("differences")
        elif equal != {True}:
            found.add("uncertain")
    for verdict in ("differences", "uncertain"):
        if verdict in found:
            return verdict
    return "match" if all(whole) else "passed_match"


def expected_rows(source, target, whole) -> str:
    """Строки одного объекта: можно ли дополнить неполные стороны до равенства."""
    if not source and not target:
        return "empty"
    if any(not rows and not full for rows, full in ((source, whole[0]), (target, whole[1]))):
        return "empty"
    possible, equal = [], []
    for world in worlds({*source, *target}):
        left, right = (Counter(world[value] for value in side) for side in (source, target))
        equal.append(left == right)
        possible.append(not ((left - right and whole[1]) or (right - left and whole[0])))
    if not any(possible):
        return "differences"
    if all(equal):
        return "match" if all(whole) else "passed_match"
    return "uncertain"


def multisets(items, size):
    return [
        list(rows)
        for count in range(size + 1)
        for rows in itertools.combinations_with_replacement(items, count)
    ]


def essence(answer: dict[str, Any]) -> str:
    """Ответ без путей к отчёту."""
    return json.dumps(
        {name: value for name, value in answer.items() if name != "report_path"}, sort_keys=True
    )


class Quiet:
    """Вместо папки прогона: перебору отчёты не нужны."""

    def __init__(self, *_):
        self.path = self

    def __truediv__(self, _):
        return self

    def write_text(self, *_, **__):
        pass

    def resolve(self):
        return Path("отчёт")

    def result(self):
        pass


@pytest.fixture
def quiet(service, monkeypatch):
    monkeypatch.setattr("kd_rules_mcp.service.data_compare.LiveRun", Quiet)
    return service


@pytest.mark.parametrize(
    ("keys", "values", "size"),
    [
        (("1", "2", ""), ("1000", "1 000,00"), 3),
        (("1", ""), ("1000", "1 000,00", "5", ""), 2),
    ],
)
def test_exhaustive_records(quiet, keys, values, size):
    samples = multisets(list(itertools.product(keys, values)), size)
    wrong = []
    for source, target in itertools.product(samples, repeat=2):
        for whole in COMPLETENESS:
            answer = quiet.data_compare(
                records(*source),
                records(*target),
                ["К"],
                source_complete=whole[0],
                target_complete=whole[1],
            )
            if answer["verdict"] != expected_sides(source, target, whole):
                wrong.append((source, target, whole, answer["verdict"]))
    assert not wrong, wrong[:5]


@pytest.mark.parametrize("row_key", [[], ["П"]])
def test_exhaustive_rows(quiet, row_key):
    """`row_key` с текстом двух прочтений — отказ, поэтому значения там без общего прочтения."""
    values = ("1000", "5", "") if row_key else ("1000", "1 000,00", "5", "")
    wrong = []
    for source, target in itertools.product(multisets(values, 3), repeat=2):
        for whole in COMPLETENESS:
            answer = quiet.data_compare(
                records(*(("1", value) for value in source)),
                records(*(("1", value) for value in target)),
                ["К"],
                row_key=row_key,
                source_complete=whole[0],
                target_complete=whole[1],
            )
            statuses = {
                item["status"]
                for name in ("only_source", "only_target", "ambiguous")
                for item in answer[name]["items"]
            }
            good = answer["verdict"] == expected_rows(source, target, whole) and (
                "different" not in statuses or answer["verdict"] == "differences"
            )
            if not good:
                wrong.append((source, target, whole, answer["verdict"], statuses))
    assert not wrong, wrong[:5]


@pytest.mark.parametrize("row_key", [None, [], ["С"]])
def test_exhaustive_order_of_records_does_not_matter(quiet, row_key):
    dice = random.Random(1)
    values = ["1000", "1 000,00", "5", "", None, 7, {"type": "Х"}]
    for _ in range(400):
        sides = []
        for _ in range(2):
            rows = [
                {"К": dice.choice("12"), "С": dice.choice("аб"), "П": dice.choice(values)}
                for _ in range(dice.randint(1, 5))
            ]
            for row in rows:
                if dice.random() < 0.2:
                    del row["П"]
            sides.append(rows)
        sides[0][0].setdefault("П", "5")
        sides[1][0].setdefault("П", "5")
        whole = {name: dice.random() < 0.5 for name in WHOLE}
        first = quiet.data_compare(*sides, ["К"], row_key=row_key, **whole)
        for rows in sides:
            dice.shuffle(rows)
        again = quiet.data_compare(*sides, ["К"], row_key=row_key, **whole)
        assert essence(first) == essence(again)


# --- Те же данные, что у сверки баз -----------------------------------------------------------


def as_records(sides: tuple[Side, Side]) -> tuple[list, list, dict[str, str]] | None:
    """Выборки баз готовыми записями; `None` — у колонки строки и другой вид сразу: один тип
    такой колонке не объявить."""
    types: dict[str, str] = {}
    for side in sides:
        for row in side.rows:
            for column, cell in zip(side.columns, row, strict=True):
                if cell.kind not in ("string", "date", "uuid") or cell.value == "":
                    continue
                if types.setdefault(column.casefold(), cell.kind) != cell.kind:
                    return None
    found = []
    for side in sides:
        rows = []
        for row in side.rows:
            shown = {}
            for column, cell in zip(side.columns, row, strict=True):
                if cell.kind in ("null", "undefined"):
                    value = None
                elif cell.kind == "boolean":
                    value = cell.value == "true"
                elif cell.kind == "ref":
                    value = {"ref": cell.value, "type": cell.type, "name": cell.name}
                elif cell.kind == "string":
                    value = cell.value + " " * cell.padded
                elif cell.kind in ("enum", "other"):
                    value = cell.view()
                else:
                    value = cell.value
                declared = types.get(column.casefold())
                if declared and cell.kind not in (declared, "null", "undefined", "string"):
                    return None
                shown[column] = value
            rows.append(shown)
        found.append(rows)
    return found[0], found[1], types


def canonical(value: Any) -> Any:
    """Порядок записей в разделах у двух сверок свой."""
    if isinstance(value, dict):
        return {name: canonical(item) for name, item in value.items()}
    if isinstance(value, list):
        return sorted(
            (canonical(item) for item in value), key=lambda item: json.dumps(item, sort_keys=True)
        )
    return value


class Twin:
    """Повторяет каждый вызов сверки баз готовыми выборками и сравнивает ответы."""

    def __init__(self, service: Kd2Service) -> None:
        self.service = service
        self.same = self.refused = self.skipped = 0

    def check(self, sides, key, fields, row_key, result: Comparison | LiveStageError) -> None:
        if any(len(side.rows) != side.count for side in sides):
            self.skipped += 1  # Ответ базы прочитан не весь: у переданных выборок этого не бывает.
            return
        taken = as_records(sides)
        # У записей без единой строки колонки взять неоткуда.
        if taken is None or not all(side.rows for side in sides):
            self.skipped += 1
            return
        source, target, types = taken
        arguments = {"fields": fields, "row_key": row_key, "types": types, "limit": 200, **WHOLE}
        if isinstance(result, LiveStageError):
            with pytest.raises((SampleFormatError, LiveStageError, ValueError)):
                self.service.data_compare(source, target, key, **arguments)
            self.refused += 1
            return
        answer = self.service.data_compare(source, target, key, **arguments)
        for name in ("verdict", "reasons", "counts", "by_field", "other_types"):
            assert answer[name] == getattr(result, name), name
        report = {name: getattr(result, name) for name in SECTIONS if name in answer}
        for name, items in report.items():
            assert answer[name]["total"] == len(items), name
            shown = answer[name]["items"]
            if name == "ambiguous":
                # В ответе — первые десять кандидатов и полное число.
                if any(len(item[side]) > 10 for item in items for side in ("source", "target")):
                    continue
                shown = [
                    item | {side: item[side]["items"] for side in ("source", "target")}
                    for item in shown
                ]
            if len(items) <= 200:
                assert canonical(shown) == canonical(items), name
        self.same += 1

    def sides(self, source, target, key, fields=None, *args, **kwargs):
        plain = not args and not kwargs
        return self._run(compare_sides, plain, (source, target), key, fields, None, args, kwargs)

    def rows(self, source, target, key, row_key, fields=None, *args, **kwargs):
        plain = not args and not any(kwargs.values())
        return self._run(compare_rows, plain, (source, target), key, fields, row_key, args, kwargs)

    def _run(self, compare, plain, sides, key, fields, row_key, args, kwargs):
        names = (key,) if row_key is None else (key, row_key)
        try:
            result = compare(*sides, *names, fields, *args, **kwargs)
        except LiveStageError as error:
            if plain:
                self.check(sides, key, fields, row_key, error)
            raise
        if plain:
            self.check(sides, key, fields, row_key, result)
        else:
            self.skipped += 1
        return result


def examples(module):
    """Тесты модуля без фикстур со всеми наборами их параметров."""
    for name, function in inspect.getmembers(module, inspect.isfunction):
        if not name.startswith("test_") or function.__module__ != module.__name__:
            continue
        marks = [mark for mark in getattr(function, "pytestmark", []) if mark.name == "parametrize"]
        sets: list[dict[str, Any]] = [{}]
        for mark in marks:
            names, values = mark.args[:2]
            names = [n.strip() for n in names.split(",")] if isinstance(names, str) else names
            sets = [
                done | dict(zip(names, value if len(names) > 1 else (value,), strict=True))
                for done in sets
                for value in (getattr(v, "values", v) for v in values)
            ]
        if sets and set(inspect.signature(function).parameters) == set(sets[0]):
            for arguments in sets:
                yield function, arguments


@pytest.mark.parametrize(
    ("module", "exhaustive", "least"),
    [
        pytest.param(test_live_compare, False, 30, id="записи"),
        pytest.param(test_compare_rows, False, 30, id="строки"),
        pytest.param(test_compare_rows, True, 10_000, id="строки-перебор", marks=pytest.mark.slow),
    ],
)
def test_same_as_live(quiet, monkeypatch, module, exhaustive, least):
    monkeypatch.setattr("kd_rules_mcp.live.samples.MAX_CALL_RECORDS", 20_000)
    twin = Twin(quiet)
    monkeypatch.setattr(module, "compare_sides", twin.sides, raising=False)
    monkeypatch.setattr(module, "compare_rows", twin.rows, raising=False)
    for function, arguments in examples(module):
        if ("exhaustive" in function.__name__) == exhaustive:
            function(**arguments)
    print(vars(twin))
    assert twin.same >= least, vars(twin)


@pytest.mark.parametrize("row_key", [None, [], ["И"]])
def test_answer_is_the_same_as_of_live_tool(sandboxes, row_key):  # noqa: F811 — фикстура
    """Ответ и отчёт целиком: те же поля и разделы; свои — только стороны и стадии прогона."""
    connect(sandboxes, Database(["s1", "sа"], ["s2", "sа"]), Database(["s1", "sб"], ["s3", "sа"]))
    live = sandboxes.live_data_compare("bp.dev", "do.dev", QUERY, QUERY, ["К"], row_key=row_key)
    passed = sandboxes.data_compare(
        [{"К": "1", "И": "а"}, {"К": "2", "И": "а"}],
        [{"К": "1", "И": "б"}, {"К": "3", "И": "а"}],
        ["К"],
        row_key=row_key,
        types={"К": "string", "И": "string"},
        **WHOLE,
    )
    own = {"source", "target", "report_path"}
    run = {"status", "run_path", "protocol_path", "stages"}
    assert live.keys() - run == passed.keys()
    assert all(live[name] == passed[name] for name in passed.keys() - own)
    reports = [
        json.loads(Path(answer["report_path"]).read_text(encoding="utf-8"))
        for answer in (live, passed)
    ]
    assert list(reports[0]) == list(reports[1])
    assert all(reports[0][name] == reports[1][name] for name in reports[0].keys() - own)


# --- Вызов через MCP --------------------------------------------------------------------------


@pytest.mark.anyio
async def test_tool_call_and_refusal_without_data(service):
    async with Client(create_server(service)) as client:
        arguments: dict[str, Any] = {"key": ["К"], "source": records(("1", 5))}
        result = await client.call_tool("data_compare", arguments | {"target": {"rows": []}})
        assert not result.is_error
        for target in (SECRET, 5, {"К": SECRET}, [{"К": {"ref": SECRET}, "П": 1}], [SECRET], None):
            result = await client.call_tool("data_compare", arguments | {"target": target})
            content = result.content[0]
            assert isinstance(content, TextContent)
            text = content.text
            assert result.is_error and SECRET not in text
            payload = json.loads(text[text.index("{") :])
            assert payload["code"] == "sample_format" and payload["side"] == "приёмник"


@pytest.mark.anyio
async def test_refusal_of_the_schema_does_not_repeat_the_data(service):
    """Отказ даёт SDK до нашего кода; по умолчанию он повторяет все аргументы вызова."""
    whole = {"source": records((SECRET, 1)), "target": records((SECRET, 1)), "key": ["К"]}
    broken = [{name: whole[name] for name in whole if name != lost} for lost in whole]
    broken += [whole | {"key": SECRET}, whole | {"types": [SECRET]}, whole | {"limit": SECRET}]
    broken += [whole | {name: SECRET} for name in ("fields", "row_key", "columns")]
    async with Client(create_server(service)) as client:
        for arguments in broken:
            result = await client.call_tool("data_compare", arguments)
            content = result.content[0]
            assert isinstance(content, TextContent)
            assert result.is_error and SECRET not in content.text


@pytest.mark.anyio
@pytest.mark.parametrize("value", [1, 1.0, "true", "1", "yes", 0, "false", None])
async def test_completeness_is_declared_only_with_a_boolean(service, value):
    """Полнота — утверждение человека: похожее на «да» значение им не становится."""
    rows = {"source": records(("1", 1)), "target": records(("1", 1)), "key": ["К"]}
    async with Client(create_server(service)) as client:
        for name in WHOLE:
            result = await client.call_tool("data_compare", rows | WHOLE | {name: value})
            assert result.is_error
        result = await client.call_tool("data_compare", rows | WHOLE)
        content = result.content[0]
        assert isinstance(content, TextContent)
        assert json.loads(content.text)["verdict"] == "match"
