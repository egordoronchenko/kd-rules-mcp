"""`live_data_read`: выборка песочницы файлом — и тот же итог автономной сверки, что у живой."""

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from kd_rules_mcp.errors import LiveBaseRefusedError, LiveStageError, SampleFormatError
from kd_rules_mcp.live import saved_sample
from kd_rules_mcp.live.compare import Side, parse_side
from tests.test_live_compare_tool import Database, connect

pytestmark = pytest.mark.usefixtures("connected_inputs")

QUERY = "ВЫБРАТЬ Т.Код КАК К, Т.Имя КАК И ИЗ Справочник.А КАК Т"
FIRST = QUERY.replace("ВЫБРАТЬ", "ВЫБРАТЬ ПЕРВЫЕ 2", 1)
ONE, TWO = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
TYPES = ["Справочник.Б", "Перечисление.В"]
VALUES = {
    "строка": "sтекст",
    "строка с пробелами": "sтекст  ",
    "строка-число": "s001",
    "строка-дата": "s2026-01-02",
    "строка-объект": 's{"date": "2026-01-02T00:00:00"}',
    "пустая строка": "s",
    "число": "n1.50",
    "длинное число": "n12345678901234567890.123456789012345678",
    "ноль": "n0",
    "да": "btrue",
    "нет": "bfalse",
    "дата": "d2026-01-02T00:00:00",
    "пустая дата": "d0001-01-01T00:00:00",
    "идентификатор": "i" + ONE,
    "null": "z",
    "неопределено": "u",
    "прочее": "xХранилищеЗначения",
    "ссылка": [0, ONE],
    "битая ссылка": [0, TWO],
    "перечисление": [1, "Первое"],
    "пустое перечисление": [1, ""],
}


class Base(Database):
    """У одной ссылки есть представление, другой объекта в базе нет."""

    def execute(self, code: str) -> str:
        answer = json.loads(super().execute(code).removeprefix("OK "))
        return "OK " + json.dumps(answer | {"refs": {"0": {ONE: "Имя"}}}, ensure_ascii=False)


@pytest.fixture
def service(live_service):
    return live_service


def read(service, base: str, query: str = QUERY, **arguments) -> dict:
    return service.live_data_read(base, query, **arguments)


def outcome(answer: dict) -> dict:
    """Всё, что сверка сказала о данных: без путей, стадий и описания самих сторон.

    Порядок записей свой у каждой: живая держит порядок запроса, автономная — порядок ключа.
    """
    same = ("verdict", "key", "fields", "counts", "by_field", "other_types")
    return {name: answer[name] for name in same} | {
        name: answer[name] | {"items": sorted(answer[name]["items"], key=str)}
        for name in ("only_source", "only_target", "duplicates", "rows")
    }


def both(service, queries=(QUERY, QUERY), whole=(True, True)) -> tuple[dict, dict]:
    live = service.live_data_compare("bp.dev", "do.dev", *queries, ["К"], limit=200)
    files = [
        read(service, base, query)["sample_path"]
        for base, query in zip(("bp.dev", "do.dev"), queries, strict=True)
    ]
    offline = service.data_compare(
        *files, ["К"], source_complete=whole[0], target_complete=whole[1], limit=200
    )
    return live, offline


def test_answer_shows_the_first_rows_and_saves_all(service):
    source = Base(*[[f"s{n:03}", "sИмя"] for n in range(120)])
    connect(service, source, Base())
    answer = read(service, "bp.dev", limit=20)
    assert len(answer["rows"]["items"]) == 20 and answer["rows"]["items"][0]["К"] == "000"
    assert (answer["rows"]["total"], answer["rows"]["has_more"]) == (120, True)
    assert answer["complete"] is True and answer["reasons"] == []
    assert (answer["base"], answer["read_at"]) == ("bp.dev", "2026-12-22T10:00:00")
    saved = json.loads(Path(answer["sample_path"]).read_text(encoding="utf-8"))
    assert len(saved["rows"]) == saved["count"] == 120
    assert (saved["query"], saved["complete"]) == (QUERY, True)
    assert len(source.codes) == 1


def test_every_kind_survives_the_file():
    """Запись и чтение файла возвращают ту же выборку; вид не меняется и у похожих строк."""
    payload = {
        "columns": ["К", "И"],
        "count": len(VALUES),
        "rows": [["s" + name, raw] for name, raw in VALUES.items()],
        "types": TYPES,
        "refs": {"0": {ONE: "Имя"}},
        "read_at": "2026-12-22T10:00:00",
    }
    side = parse_side(payload, 100)
    data = saved_sample.dump(side, base="bp.dev", query=QUERY, params={"А": 1.5}, complete=True)
    again = saved_sample.load(json.loads(data), data.decode())
    assert again == side
    assert isinstance(again, Side)
    assert [row[1].padded for row in again.rows] == [row[1].padded for row in side.rows]


@pytest.mark.parametrize("left", VALUES)
def test_files_give_the_answer_of_the_live_compare(service, left):
    """Каждый вид против каждого: сверка двух файлов отвечает то же, что сверка двух баз."""
    names = list(VALUES)
    connect(
        service,
        Base(*[["s" + name, VALUES[left]] for name in names], types=TYPES),
        Base(*[["s" + name, VALUES[name]] for name in names], types=TYPES),
    )
    live, offline = both(service)
    assert outcome(live) == outcome(offline)


@pytest.mark.parametrize("parts", [(False, False), (True, False), (False, True), (True, True)])
def test_partial_samples_answer_like_the_live_compare(service, parts):
    connect(service, Base(["s1", "sа"]), Base(["s1", "sа"], ["s2", "sб"]))
    queries = tuple(FIRST if part else QUERY for part in parts)
    live, offline = both(service, queries, tuple(not part for part in parts))
    assert outcome(live) == outcome(offline)


@pytest.mark.parametrize("keyed", ["число", "дата", "ссылка", "перечисление", "строка-число"])
def test_key_of_any_kind(service, keyed):
    connect(
        service,
        Base([VALUES[keyed], "sа"], ["sдругой", "sа"], types=TYPES),
        Base([VALUES[keyed], "sб"], types=TYPES),
    )
    live, offline = both(service)
    assert outcome(live) == outcome(offline)
    assert live["rows"]["total"] == live["only_source"]["total"] == 1


def test_first_rows_are_not_a_whole_sample(service):
    connect(service, Base(["s1", "sа"]), Base(["s1", "sа"]))
    answer = read(service, "bp.dev", FIRST)
    assert answer["complete"] is False and "ПЕРВЫЕ" in answer["reasons"][0]
    whole = read(service, "do.dev")["sample_path"]
    with pytest.raises(SampleFormatError, match="источник: в файле только первые записи"):
        service.data_compare(answer["sample_path"], whole, ["К"], source_complete=True)
    with pytest.raises(SampleFormatError, match="приёмник: в файле только первые записи"):
        service.data_compare(whole, answer["sample_path"], ["К"], target_complete=True)


def test_over_the_limit_nothing_is_saved(service):
    class Huge(Base):
        def execute(self, code: str) -> str:
            answer = json.loads(super().execute(code).removeprefix("OK "))
            return "OK " + json.dumps(answer | {"count": 7, "rows": []}, ensure_ascii=False)

    connect(service, Huge(), Base())
    answer = read(service, "bp.dev", max_rows=5)
    assert answer["sample_path"] is None and answer["complete"] is False
    assert "записей 7" in answer["reasons"][0] and "предел max_rows — 5" in answer["reasons"][0]
    assert answer["rows"] == {"items": [], "total": 7, "has_more": False}
    assert not list(Path(answer["run_path"]).glob("sample*"))


def test_sample_the_compare_would_refuse_is_not_saved(service, monkeypatch):
    monkeypatch.setattr("kd_rules_mcp.service.live_read.MAX_BYTES", 100)
    connect(service, Base(["s1", "sа"]), Base())
    answer = read(service, "bp.dev")
    assert answer["sample_path"] is None and "не сохранена" in answer["reasons"][0]
    assert answer["rows"]["total"] == 1


def test_working_base_and_bad_arguments_are_refused_before_network(service):
    source = Base()
    connect(service, source, source)
    with pytest.raises(LiveBaseRefusedError):
        read(service, "bp.prod")
    cases: tuple[tuple[dict[str, Any], str], ...] = (
        ({"query": " "}, "нужен query"),
        ({"query": QUERY + " ГДЕ &А"}, "нет значений параметров"),
        ({"params": {"А": 1}}, "ни в одном запросе"),
        ({"max_rows": 20_001}, "max_rows"),
        ({"limit": 0}, "limit"),
    )
    for arguments, text in cases:
        with pytest.raises(ValueError, match=text):
            read(service, "bp.dev", **arguments)
    assert source.codes == []


def test_failed_query_names_the_stage(service):
    class Broken(Base):
        def execute(self, code: str) -> str:
            return "ERR поле не найдено"

    connect(service, Broken(), Base())
    with pytest.raises(LiveStageError) as error:
        read(service, "bp.dev")
    assert error.value.details["stages"][0]["stage"] == "ЧТЕНИЕ"


@pytest.mark.parametrize(
    "change",
    [
        lambda data: data["rows"].pop(),
        lambda data: data["rows"][0].pop(),
        lambda data: data["rows"][0].__setitem__(1, 5),
        lambda data: data["rows"][0].__setitem__(1, {"date": "вчера"}),
        lambda data: data["rows"][0].__setitem__(1, {"ref": ONE, "type": "Справочник.Б"}),
        lambda data: data.pop("complete"),
        lambda data: data.update(complete="да"),
        lambda data: data.update(columns=["К", "к"]),
        lambda data: data.update(лишнее=1),
        # Форма файла прежняя, содержание другое.
        lambda data: data.update(rows=data["rows"][:0], count=0),
        lambda data: data.update(complete=False),
        lambda data: data.update(base="bp.prod"),
        lambda data: data.update(read_at="2027-01-01T00:00:00"),
        lambda data: data["rows"][0].__setitem__(1, "другое"),
        lambda data: data.update(sha256=""),
        lambda data: data.update(sha256="0" * 64),
        lambda data: data.pop("sha256"),
    ],
)
def test_changed_file_is_refused(service, change):
    connect(service, Base(["s1", "sа"]), Base(["s1", "sа"]))
    path = Path(read(service, "bp.dev")["sample_path"])
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(SampleFormatError, match="прочитайте выборку заново"):
        service.data_compare(str(path), [{"К": "1", "И": "а"}], ["К"])


@pytest.mark.parametrize("change", [lambda text: text, lambda text: text.replace("\n", "\r\n")])
def test_untouched_file_is_accepted(service, change):
    """Перевод строк мог поменять git или редактор: записи от этого не меняются."""
    connect(service, Base(["s1", "sа"]), Base(["s1", "sа"]))
    path = Path(read(service, "bp.dev")["sample_path"])
    path.write_bytes(change(path.read_text(encoding="utf-8")).encode())
    other = read(service, "do.dev")["sample_path"]
    whole = {"source_complete": True, "target_complete": True}
    assert service.data_compare(str(path), other, ["К"], **whole)["verdict"] == "match"


def test_shape_is_checked_even_with_a_fresh_digest(service):
    connect(service, Base(["s1", "sа"]), Base())
    path = Path(read(service, "bp.dev")["sample_path"])
    data = json.loads(path.read_text(encoding="utf-8"))
    data["rows"][0][1] = {"date": "вчера"}
    text = json.dumps(data | {"sha256": ""}, ensure_ascii=False)
    digest = hashlib.sha256(text.encode()).hexdigest()
    path.write_text(text.replace('"sha256": ""', f'"sha256": "{digest}"'), encoding="utf-8")
    with pytest.raises(SampleFormatError, match="запись 1"):
        service.data_compare(str(path), [{"К": "1", "И": "а"}], ["К"])


def test_saved_side_against_records_and_renamed_columns(service):
    """Файл базы сверяется и с обычной выборкой: типы объявляются только для неё."""
    connect(service, Base(["s1", "n5"]), Base())
    path = read(service, "bp.dev")["sample_path"]
    answer = service.data_compare(
        path,
        [{"К": "1", "Число": "5,0"}],
        ["К"],
        types={"К": "string", "И": "number"},
        columns={"И": "Число"},
        source_complete=True,
        target_complete=True,
    )
    assert answer["verdict"] == "match", answer["reasons"]
    assert (answer["source"]["base"], answer["source"]["read_at"]) == (
        "bp.dev",
        "2026-12-22T10:00:00",
    )
