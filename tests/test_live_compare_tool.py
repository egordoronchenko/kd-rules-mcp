"""`live_data_compare` целиком: подставные базы, отказы до сети, отчёт и границы ответа."""

import json
from pathlib import Path

import pytest

from kd_rules_mcp.errors import LiveBaseRefusedError, LiveStageError
from kd_rules_mcp.live.response import literal
from tests.compare_rules_xml import SYNC, group, pko, pks, search, tag, write_rules

pytestmark = pytest.mark.usefixtures("connected_inputs")

RULES = Path(__file__).parent / "data" / "exchange_rules.xml"
QUERY = "ВЫБРАТЬ Т.Код КАК К, Т.Имя КАК И ИЗ Справочник.А КАК Т"


class Database:
    """Отвечает заготовленными строками и помнит код, который ей послали."""

    def __init__(self, *rows, columns=("К", "И"), types=None):
        self.rows, self.columns, self.codes = rows, columns, []
        self.types = types or []

    def execute(self, code: str) -> str:
        assert not any(mark in code for mark in ("\r", "\n", "//"))
        self.codes.append(code)
        return "OK " + json.dumps(
            {
                "columns": list(self.columns),
                "count": len(self.rows),
                "rows": [list(row) for row in self.rows],
                "types": list(self.types),
                "refs": {},
                "read_at": "2026-12-22T10:00:00",
            },
            ensure_ascii=False,
        )


@pytest.fixture
def service(live_service):
    return live_service


def connect(service, source: Database, target: Database) -> None:
    service.live_access_factory = lambda access: source if "/bp" in access.url else target


def test_differences_report_and_limits(service):
    long = "s" + "я" * 500
    source = Database(["s1", long], ["s2", "sа"], ["s3", "sа"])
    target = Database(["s1", "sа"])
    connect(service, source, target)
    result = service.live_data_compare("bp.dev", "do.dev", QUERY, QUERY, ["К"], limit=1)
    assert result["status"] == "OK" and result["verdict"] == "differences"
    assert result["only_source"] == {"items": [{"К": "2"}], "total": 2, "has_more": True}
    assert len(result["rows"]["items"][0]["fields"]["И"]["source"]) == 201
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    assert report["only_source"] == [{"К": "2"}, {"К": "3"}]
    assert len(report["rows"][0]["fields"]["И"]["source"]) == 500
    assert [stage["stage"] for stage in result["stages"]] == ["ИСТОЧНИК", "ПРИЕМНИК", "СВЕРКА"]


def test_parameters_go_only_to_their_query(service):
    source, target = Database(["s1", "sа"]), Database(["s1", "sа"])
    connect(service, source, target)
    result = service.live_data_compare(
        "bp.dev", "do.dev", QUERY + " ГДЕ Т.Д > &Начало", QUERY, ["К"], params={"начало": 5}
    )
    assert result["verdict"] == "match"
    assert "З.УстановитьПараметр" in source.codes[0]
    assert "З.УстановитьПараметр" not in target.codes[0]


@pytest.mark.parametrize(
    ("query", "verdict"),
    [
        ("ВЫБРАТЬ ПЕРВЫЕ 5 Т.Код КАК К, Т.Имя КАК И ИЗ Справочник.А КАК Т", "uncertain"),
        (QUERY + " ГДЕ Т.Код В (ВЫБРАТЬ ПЕРВЫЕ 1 Т.Код ИЗ Справочник.А КАК Т)", "uncertain"),
        (
            "ВЫБРАТЬ Т.К КАК К, Т.И КАК И ИЗ (ВЫБРАТЬ ПЕРВЫЕ 9 А.Код КАК К, А.Имя КАК И "
            "ИЗ Справочник.А КАК А) КАК Т",
            "uncertain",
        ),
        (QUERY + ' ГДЕ Т.Имя <> "ПЕРВЫЕ"', "match"),
    ],
)
def test_partial_selection_is_not_proof(service, query, verdict):
    connect(service, Database(["s1", "sа"]), Database(["s1", "sа"]))
    assert service.live_data_compare("bp.dev", "do.dev", query, QUERY, ["К"])["verdict"] == verdict


@pytest.mark.parametrize(
    ("parts", "verdict"),
    [
        ((False, False), "differences"),
        ((True, False), "uncertain"),
        ((False, True), "differences"),
        ((True, True), "uncertain"),
    ],
)
def test_record_outside_the_first_ones_is_not_a_difference(service, parts, verdict):
    """Жалоба: источник — «первые 5», в приёмнике запись больше — это не «лишняя в приёмнике»."""
    connect(service, Database(["s1", "sа"]), Database(["s1", "sа"], ["s2", "sб"]))
    first = QUERY.replace("ВЫБРАТЬ", "ВЫБРАТЬ ПЕРВЫЕ 5", 1)
    queries = [first if part else QUERY for part in parts]
    answer = service.live_data_compare("bp.dev", "do.dev", *queries, ["К"])
    assert answer["verdict"] == verdict, answer["reasons"]
    assert answer["only_target"]["total"] == 1
    assert any("ПЕРВЫЕ" in reason for reason in answer["reasons"]) == any(parts)


@pytest.mark.parametrize(
    ("arguments", "text"),
    [
        ({"source_query": QUERY}, "target_query"),
        ({"source_query": QUERY, "target_query": QUERY}, "нужен key"),
        ({"source_query": QUERY, "target_query": QUERY + " ГДЕ &А", "key": ["К"]}, "параметров"),
        (
            {"source_query": QUERY, "target_query": QUERY, "key": ["К"], "params": {"А": 1}},
            "ни в одном запросе",
        ),
        ({"source_query": QUERY, "target_query": QUERY, "key": ["К", "к"]}, "повторяются"),
        ({"rules_id": "x"}, "вместе"),
        ({"rules_id": "x", "pko": "y", "source_query": QUERY}, "либо"),
        (
            {"source_query": QUERY, "target_query": QUERY, "key": ["К"], "source_where": "1"},
            "только с rules_id",
        ),
        ({"max_rows": 20_001}, "max_rows"),
        ({"limit": 0}, "limit"),
    ],
)
def test_bad_arguments_are_refused_before_network(service, arguments, text):
    source, target = Database(), Database()
    connect(service, source, target)
    with pytest.raises(ValueError, match=text):
        service.live_data_compare("bp.dev", "do.dev", **arguments)
    assert not source.codes and not target.codes


@pytest.mark.parametrize(("left", "right"), [("bp.prod", "do.dev"), ("bp.dev", "bp.dev")])
def test_production_and_same_base_are_refused(service, left, right):
    source = Database()
    connect(service, source, source)
    with pytest.raises(LiveBaseRefusedError):
        service.live_data_compare(left, right, QUERY, QUERY, ["К"])
    assert not source.codes


def test_failed_side_is_an_error_not_a_verdict(service):
    class Broken(Database):
        def execute(self, code: str) -> str:
            return "ОШИБКА Поле не найдено"

    connect(service, Database(["s1", "sа"]), Broken())
    with pytest.raises(LiveStageError) as caught:
        service.live_data_compare("bp.dev", "do.dev", QUERY, QUERY, ["К"])
    assert "verdict" not in caught.value.details


def test_rule_without_comparable_properties_is_not_match(service, tmp_path):
    """Сверена только ссылка: «совпало» умолчало бы о единственном свойстве с обработчиком."""
    path = tmp_path / "workspace" / "only_handler.xml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        """<ПравилаОбмена><ВерсияФормата>2.01</ВерсияФормата><Источник>А</Источник>
<Приемник>Б</Приемник><ПравилаКонвертацииОбъектов><Правило><Код>П</Код>
<СинхронизироватьПоИдентификатору>true</СинхронизироватьПоИдентификатору>
<Источник>СправочникСсылка.А</Источник><Приемник>СправочникСсылка.Б</Приемник>
<Свойства><Свойство><Источник Имя="Имя" Вид="Реквизит"/><Приемник Имя="Имя" Вид="Реквизит"/>
<ПриВыгрузке>Значение = 1;</ПриВыгрузке></Свойство></Свойства></Правило>
</ПравилаКонвертацииОбъектов></ПравилаОбмена>""",
        encoding="utf-8",
    )
    project = service.rules_open(str(path))["project_id"]
    ref = "aaaaaaaa-0000-0000-0000-000000000000"
    side = Database([f"i{ref}"], columns=("Ссылка",))
    connect(service, side, side)
    result = service.live_data_compare("bp.dev", "do.dev", rules_id=project, pko="П")
    assert result["verdict"] == "uncertain" and result["fields"] == []
    assert result["skipped"] == [{"property": "Имя", "reason": "handler"}]


def test_foreign_object_with_same_code_is_not_match(service):
    """Ключ — ИНН вместо ссылки: свой объект приёмника с тем же ИНН не сходит за пришедший."""
    project = service.rules_open(str(RULES))["project_id"]
    one, two = (f"i{digit * 8}-0000-0000-0000-000000000000" for digit in "ab")
    source = Database([one, "s77"], columns=("Ссылка", "ИНН"))
    connect(service, source, Database([two, "s77"], columns=("Ссылка", "ИНН")))
    result = service.live_data_compare(
        "bp.dev", "do.dev", key=["ИНН"], rules_id=project, pko="Организации"
    )
    assert result["fields"] == ["Ссылка"] and result["verdict"] == "differences"


def test_by_rules_returns_queries(service):
    project = service.rules_open(str(RULES))["project_id"]
    ref = "aaaaaaaa-0000-0000-0000-000000000000"
    source = Database([f"i{ref}", "s77"], columns=("Ссылка", "ИНН"))
    target = Database([f"i{ref}", "s"], columns=("Ссылка", "ИНН"))
    connect(service, source, target)
    result = service.live_data_compare("bp.dev", "do.dev", rules_id=project, pko="Организации")
    assert result["key"] == ["Ссылка"] and result["fields"] == ["ИНН"]
    assert result["by_field"] == {"ИНН": {"different": 1, "uncertain": 0}}
    assert literal(result["queries"]["source"]) in source.codes[0]
    assert result["skipped"] == [] and result["verdict"] == "differences"


def _rules_file(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / "workspace" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        "<ПравилаОбмена><ВерсияФормата>2.01</ВерсияФормата>"
        "<Источник>А</Источник><Приемник>Б</Приемник>"
        f"<ПравилаКонвертацииОбъектов>{body}</ПравилаКонвертацииОбъектов>"
        "</ПравилаОбмена>",
        encoding="utf-8",
    )
    return path


_CATALOG = "<Источник>СправочникСсылка.А</Источник><Приемник>СправочникСсылка.Б</Приемник>"
_SEARCH = (
    '<Свойство Поиск="true"><Источник Имя="Код" Вид="Реквизит"/>'
    '<Приемник Имя="Код" Вид="Реквизит"/></Свойство>'
)
_KIND = (
    '<Свойство><Источник Имя="Вид" Вид="Реквизит"/>'
    '<Приемник Имя="Вид" Вид="Реквизит"/>'
    "<КодПравилаКонвертации>Виды</КодПравилаКонвертации></Свойство>"
)


def _enum_rule(code: str, *pairs: tuple[str, str]) -> str:
    values = "".join(
        f"<Значение><Источник>{left}</Источник><Приемник>{right}</Приемник></Значение>"
        for left, right in pairs
    )
    return (
        f"<Правило><Код>{code}</Код>"
        "<Источник>ПеречислениеСсылка.Виды</Источник>"
        "<Приемник>ПеречислениеСсылка.Виды</Приемник>"
        f"<Значения>{values}</Значения></Правило>"
    )


def _owner_rule(*properties: str, extra: str = "") -> str:
    return (
        f"<Правило><Код>П</Код>{_CATALOG}{extra}"
        f"<Свойства>{''.join(properties)}</Свойства></Правило>"
    )


def test_enum_translation_of_other_rule_is_ignored_via_service(service, tmp_path):
    path = _rules_file(
        tmp_path,
        "p9.xml",
        _owner_rule(_SEARCH, _KIND)
        + _enum_rule("Виды", ("А", "Б"))
        + _enum_rule("Другие", ("В", "Г")),
    )
    project = service.rules_open(str(path))["project_id"]
    source = Database(["s1", [0, "В"]], columns=("Код", "Вид"), types=["Перечисление.Виды"])
    target = Database(["s1", [0, "Г"]], columns=("Код", "Вид"), types=["Перечисление.Виды"])
    connect(service, source, target)
    result = service.live_data_compare("bp.dev", "do.dev", rules_id=project, pko="П")
    assert result["verdict"] != "match"
    assert result["rows"]["items"][0]["fields"]["Вид"]["reason"] == "no_translation"


def test_enum_no_translation_same_name_is_uncertain_via_service(service, tmp_path):
    path = _rules_file(
        tmp_path,
        "p1.xml",
        _owner_rule(_SEARCH, _KIND) + _enum_rule("Виды", ("А", "Б")),
    )
    project = service.rules_open(str(path))["project_id"]
    side = Database(["s1", [0, "В"]], columns=("Код", "Вид"), types=["Перечисление.Виды"])
    connect(service, side, side)
    result = service.live_data_compare("bp.dev", "do.dev", rules_id=project, pko="П")
    assert result["verdict"] == "uncertain"
    assert result["rows"]["items"][0]["fields"]["Вид"]["reason"] == "no_translation"


def test_enum_translation_not_changed_by_foreign_rule_via_service(service, tmp_path):
    own = _rules_file(
        tmp_path, "p10a.xml", _owner_rule(_SEARCH, _KIND) + _enum_rule("Виды", ("А", "Б"))
    )
    both = _rules_file(
        tmp_path,
        "p10b.xml",
        _owner_rule(_SEARCH, _KIND)
        + _enum_rule("Виды", ("А", "Б"))
        + _enum_rule("Другие", ("В", "Г")),
    )
    side = Database(["s1", [0, "В"]], columns=("Код", "Вид"), types=["Перечисление.Виды"])
    connect(service, side, side)
    first = service.live_data_compare(
        "bp.dev", "do.dev", rules_id=service.rules_open(str(own))["project_id"], pko="П"
    )
    second = service.live_data_compare(
        "bp.dev", "do.dev", rules_id=service.rules_open(str(both))["project_id"], pko="П"
    )
    assert first["verdict"] == second["verdict"] == "uncertain"
    assert first["rows"]["items"][0]["fields"]["Вид"]["reason"] == "no_translation"
    assert second["rows"]["items"][0]["fields"]["Вид"]["reason"] == "no_translation"


def _lost_key_rules(tmp_path: Path, name: str) -> Path:
    number = (
        '<Свойство Поиск="true"><Источник Имя="Номер" Вид="Реквизит"/>'
        '<Приемник Имя="Номер" Вид="Реквизит"/>'
        "<ПриВыгрузке>Значение = 1;</ПриВыгрузке></Свойство>"
    )
    date = (
        '<Свойство Поиск="true"><Источник Имя="Дата" Вид="Реквизит"/>'
        '<Приемник Имя="Дата" Вид="Реквизит"/></Свойство>'
    )
    field = (
        '<Свойство><Источник Имя="Имя" Вид="Реквизит"/>'
        '<Приемник Имя="Имя" Вид="Реквизит"/></Свойство>'
    )
    return _rules_file(tmp_path, name, _owner_rule(number, date, field))


def test_group_inside_group_is_refused_with_own_queries(service, tmp_path):
    """Отказ — до сети, с адресом вложенной группы и выходом: передать свои запросы."""
    nested = f"<Группа><Код>1</Код><Группа><Код>2</Код>{_KIND}</Группа></Группа>"
    path = _rules_file(tmp_path, "nested.xml", _owner_rule(_SEARCH, nested))
    project = service.rules_open(str(path))["project_id"]
    side = Database()
    connect(service, side, side)
    with pytest.raises(ValueError, match="группа внутри группы") as caught:
        service.live_data_compare("bp.dev", "do.dev", rules_id=project, pko="П")
    assert str(caught.value).startswith("ПКО «П» / ПКС ")
    assert "source_query" in str(caught.value) and "target_query" in str(caught.value)
    assert not side.codes


def test_lost_key_is_uncertain(service, tmp_path):
    path = _lost_key_rules(tmp_path, "lost.xml")
    project = service.rules_open(str(path))["project_id"]
    side = Database(["d2026-12-01T10:00:00", "sраз"], columns=("Дата", "Имя"))
    connect(service, side, side)
    result = service.live_data_compare("bp.dev", "do.dev", rules_id=project, pko="П")
    assert result["verdict"] == "uncertain"
    assert result["key"] == ["Дата"]
    assert any("Номер" in reason and "ключ неполный" in reason for reason in result["reasons"])
    assert any("Номер" in note and "ключ неполный" in note for note in result["notes"])


def test_explicit_key_is_match(service, tmp_path):
    path = _lost_key_rules(tmp_path, "explicit.xml")
    project = service.rules_open(str(path))["project_id"]
    side = Database(["d2026-12-01T10:00:00", "sраз"], columns=("Дата", "Имя"))
    connect(service, side, side)
    result = service.live_data_compare("bp.dev", "do.dev", rules_id=project, pko="П", key=["Дата"])
    assert result["verdict"] == "match"
    assert not any("ключ неполный" in reason for reason in result["reasons"])


def test_lost_key_keeps_differences(service, tmp_path):
    path = _lost_key_rules(tmp_path, "diff.xml")
    project = service.rules_open(str(path))["project_id"]
    source = Database(["d2026-12-01T10:00:00", "sраз"], columns=("Дата", "Имя"))
    target = Database(["d2026-12-01T10:00:00", "sиное"], columns=("Дата", "Имя"))
    connect(service, source, target)
    result = service.live_data_compare("bp.dev", "do.dev", rules_id=project, pko="П")
    assert result["verdict"] == "differences"
    assert any("Номер" in reason and "ключ неполный" in reason for reason in result["reasons"])


# --- Строки табличной части и связанные объекты -----------------------------------------------

ONE, TWO = (f"{digit * 8}-0000-0000-0000-000000000000" for digit in "ab")
MONEY = "СправочникСсылка.Валюты", "СправочникСсылка.Деньги"


class Linked(Database):
    """Ссылки с именами; на чтение узлов и соответствий отвечает `mapping`."""

    def __init__(self, *rows, mapping=None, **kwargs):
        super().__init__(*rows, **kwargs)
        self.mapping = mapping

    def execute(self, code: str) -> str:
        if '"own"' in code:
            self.codes.append(code)
            return 'OK {"own": [["Обмен", "01"]]}'
        if "СоответствияОбъектовИнформационныхБаз" in code:
            self.codes.append(code)
            return "OK " + json.dumps(self.mapping)
        answer = json.loads(super().execute(code)[3:])
        answer["refs"] = {str(n): {ONE: "RUB", TWO: "руб."} for n in range(len(self.types))}
        return "OK " + json.dumps(answer, ensure_ascii=False)


def _order(service, tmp_path, *more, money=(), extra="", table_extra=""):
    lines = group(
        "Товары",
        "Запасы",
        pks("Товар", type="Строка"),
        pks("Кол", type="Число"),
        *more,
        extra=table_extra,
    )
    path = write_rules(
        tmp_path / "workspace" / "order.xml",
        pko("Заказ", "ДокументСсылка.Заказ", "ДокументСсылка.Заявка", lines, extra=SYNC),
        pko("Валюты", *MONEY, *money, extra=extra),
    )
    return {"rules_id": service.rules_open(str(path))["project_id"], "pko": "Заказ"}


def _line(name, count, *more, owner=ONE):
    return [[0, owner], f"s{name}", f"n{count}", *more]


def _lines(*rows, more=(), **kwargs):
    return Linked(
        *rows, columns=("Ссылка", "Товар", "Кол", *more), types=["Документ.Заказ"], **kwargs
    )


def test_table_rows_answer_and_report(service, tmp_path):
    """Потерянная строка названа в ответе и в отчёте; служебного в полях нет."""
    given = _order(service, tmp_path)
    source, target = _lines(_line("а", 1), _line("б", 2)), _lines(_line("а", 1))
    connect(service, source, target)
    result = service.live_data_compare("bp.dev", "do.dev", **given, table="запасы")
    assert result["verdict"] == "differences" and result["table"] == "Запасы"
    assert (result["key"], result["row_key"]) == (["Ссылка"], [])
    assert result["fields"] == ["Товар", "Кол"]
    (lost,) = result["only_source"]["items"]
    assert lost["row"] == {"Товар": "б", "Кол": "2"}
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    assert report["only_source"] == [lost] and report["ambiguous"] == report["no_rows"] == []
    assert "ИЗ Документ.Заказ.Товары КАК Т" in source.codes[0]


def test_table_reordered_rows_match_and_key_is_shown(service, tmp_path):
    given = _order(service, tmp_path)
    rows = _line("а", 1), _line("б", 2), _line("б", 2)
    connect(service, _lines(*rows), _lines(*rows[::-1]))
    for row_key in (None, ["Товар"]):
        result = service.live_data_compare(
            "bp.dev", "do.dev", **given, table="Запасы", row_key=row_key
        )
        assert result["verdict"] == "match" and result["row_key"] == (row_key or [])


def test_table_handler_of_group_is_never_match(service, tmp_path):
    given = _order(service, tmp_path, table_extra=tag("ПередВыгрузкой", "А = 1;"))
    side = _lines(_line("а", 1))
    connect(service, side, side)
    result = service.live_data_compare("bp.dev", "do.dev", **given, table="Запасы")
    assert result["verdict"] == "uncertain" and "ПередВыгрузкой" in result["reasons"][0]
    assert result["counts"]["cancelled"] == 1


def test_table_candidates_are_limited_in_answer_only(service, tmp_path):
    given = _order(service, tmp_path)
    connect(
        service,
        _lines(*(_line("а", n) for n in range(30))),
        _lines(*(_line("а", n) for n in range(100, 130))),
    )
    result = service.live_data_compare("bp.dev", "do.dev", **given, table="Запасы")
    (item,) = result["ambiguous"]["items"]
    assert item["source"]["total"] == 30 and len(item["source"]["items"]) == 10
    report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
    assert len(report["ambiguous"][0]["source"]) == 30


def test_row_key_with_own_queries(service):
    """Строки можно сверить и без правил: вторая колонка ключа называет строку."""
    source = Database(["s1", "sа"], ["s1", "sб"])
    connect(service, source, Database(["s1", "sб"], ["s1", "sа"]))
    result = service.live_data_compare("bp.dev", "do.dev", QUERY, QUERY, ["К"], row_key=[])
    assert result["verdict"] == "match" and "table" not in result
    plain = service.live_data_compare("bp.dev", "do.dev", QUERY, QUERY, ["К"])
    assert plain["verdict"] == "differences" and plain["duplicates"]["total"] == 1
    assert not {"row_key", "ambiguous", "no_rows", "proved"} & set(plain)


@pytest.mark.parametrize(
    ("arguments", "text"),
    [
        ({"table": "Запасы"}, "table"),
        ({"table": "Запасы", "source_query": QUERY, "target_query": QUERY}, "table"),
        ({"source_query": QUERY, "target_query": QUERY, "key": ["К"], "row_key": ["к"]}, "уже"),
        ({"source_query": QUERY, "target_query": QUERY, "key": ["К"], "row_key": [""]}, "row_key"),
    ],
)
def test_table_bad_arguments_before_network(service, arguments, text):
    side = Database()
    connect(service, side, side)
    with pytest.raises(ValueError, match=text):
        service.live_data_compare("bp.dev", "do.dev", **arguments)
    assert not side.codes


def test_table_refusals_before_network(service, tmp_path):
    given = _order(service, tmp_path)
    side = Database()
    connect(service, side, side)
    for more, text in (
        ({"table": "Нет"}, "нет группы"),
        ({"table": " "}, "table"),
        ({"row_key": ["Товар"]}, "только с table"),
        ({"table": "Запасы", "row_key": ["Цена"]}, "нет в группе"),
        ({"table": "Запасы", "source_query": QUERY}, "либо"),
    ):
        with pytest.raises(ValueError, match=text):
            service.live_data_compare("bp.dev", "do.dev", **given, **more)
    assert not side.codes


_CURRENCY = pks("Валюта", "Деньга", type=MONEY[0], code="Валюты")


def _money(service, tmp_path, left, right, mapping=None, **rule):
    given = _order(service, tmp_path, _CURRENCY, **rule)
    service_columns = tuple(f"КД_Поиск_{n}" for n in range(1, len(left) + 1))
    sides = [
        _lines(
            _line("а", 1, [1, ref], *codes),
            more=("Деньга", *service_columns),
            mapping=mapping,
        )
        for ref, codes in ((ONE, left), (TWO, right))
    ]
    for side, name in zip(sides, ("Справочник.Валюты", "Справочник.Деньги"), strict=True):
        side.types.append(name)
    connect(service, *sides)
    answer = service.live_data_compare(
        "bp.dev", "do.dev", **given, table="Запасы", row_key=["Товар"]
    )
    return answer, sides


def test_linked_object_equal_by_code(service, tmp_path):
    """«RUB» и «руб.» с кодом 643 — одна валюта: правило ищет по коду."""
    result, sides = _money(service, tmp_path, ["s643"], ["s643"], money=[search("Код")])
    assert result["verdict"] == "match"
    assert "КД_Поиск" not in json.dumps({**result, "queries": ""}, ensure_ascii=False)
    (proof,) = result["proved"]["items"]
    assert proof["by"] == "search" and result["counts"]["proved_by_search"] == 1
    assert len(sides[1].codes) == 1


def test_linked_object_with_other_code_is_different(service, tmp_path):
    result, _ = _money(service, tmp_path, ["s643"], ["s810"], money=[search("Код")])
    found = result["rows"]["items"][0]["fields"]["Деньга"]
    assert result["verdict"] == "differences" and found["reason"] == "other_object"
    assert found["search"] == {"source": {"Код": "643"}, "target": {"Код": "810"}}


def test_linked_object_by_manual_mapping(service, tmp_path):
    pairs = [[ONE, TWO, "Обмен/01", *MONEY]]
    answer = {"register": True, "nodes": ["Обмен/01"], "pairs": pairs, "found": []}
    result, sides = _money(service, tmp_path, [], [], answer, extra=SYNC)
    assert result["verdict"] == "match" and result["proved"]["items"][0]["by"] == "mapping"
    assert len(sides[0].codes) == 2 and len(sides[1].codes) == 2
    assert '("Обмен"), ("01")' in sides[1].codes[1]
