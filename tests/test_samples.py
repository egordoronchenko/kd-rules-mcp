"""Чтение готовых выборок: виды значений, пределы и отказы без самих данных."""

import json
from decimal import Decimal

import pytest

from kd_rules_mcp.errors import SampleFormatError
from kd_rules_mcp.live import samples
from kd_rules_mcp.live.compare import Cell, compare_cells
from kd_rules_mcp.live.readings import other_reading, read_date, read_number
from kd_rules_mcp.live.samples import from_call, from_csv, from_json, renamed, typed

UUID = "aaaaaaaa-0000-0000-0000-000000000000"
ZERO = "00000000-0000-0000-0000-000000000000"
REF = {"ref": UUID.upper(), "type": "Справочник.Контрагенты", "name": "Альфа"}
ENUM = {"enum": "Оплата", "type": "Перечисление.Виды"}
SECRET = "СЕКРЕТ"


def cell(value, kind=None):
    side = typed(from_call([{"К": value}], "источник"), {"к": kind} if kind else {})
    return side.rows[0][0]


def refused(action, *args, **kwargs) -> SampleFormatError:
    with pytest.raises(SampleFormatError) as error:
        action(*args, **kwargs)
    return error.value


# --- Виды значений (таблица 2.1 протокола) ---------------------------------------------------


@pytest.mark.parametrize(
    ("value", "kind", "expected"),
    [
        (None, None, Cell("null")),
        (None, "number", Cell("null")),
        ("", None, Cell("string", "")),
        ("   ", "date", Cell("string", "")),
        (1000, None, Cell("number", Decimal(1000))),
        (-0.0, None, Cell("number", Decimal(0))),
        (0.1, None, Cell("number", Decimal("0.1"))),
        (1000, "number", Cell("number", Decimal(1000))),
        (1000, "string", Cell("string", "1000")),
        (True, None, Cell("boolean", "true")),
        (False, "boolean", Cell("boolean", "false")),
        ("1000", None, Cell("text", "1000")),
        ("код  ", None, Cell("text", "код")),
        ("код  ", "string", Cell("string", "код", padded=True)),
        (" код", "string", Cell("string", " код")),
        ("1000", "string", Cell("string", "1000")),
        ("-1 000,50", "number", Cell("number", Decimal("-1000.50"))),
        ("01.02.2026", "date", Cell("date", "2026-02-01T00:00:00")),
        ("Истина", "boolean", Cell("boolean", "true")),
        (UUID.upper(), "uuid", Cell("uuid", UUID)),
        (REF, None, Cell("ref", UUID, "Справочник.Контрагенты", "Альфа")),
        ({**REF, "name": None}, None, Cell("ref", UUID, "Справочник.Контрагенты", None)),
        (ENUM, None, Cell("enum", "Оплата", "Перечисление.Виды")),
        ({"type": "ХранилищеЗначения"}, None, Cell("other", "ХранилищеЗначения")),
    ],
)
def test_kinds(value, kind, expected):
    assert cell(value, kind) == expected


@pytest.mark.parametrize(
    ("value", "kind"),
    [
        ("нет данных", "number"),
        ("нет данных", "date"),
        ("нет данных", "uuid"),
        ("1", "boolean"),
        (1000, "date"),
        (1000, "boolean"),
        (1.5, "string"),
        (True, "number"),
        (True, "string"),
        (REF, "string"),
        (float("nan"), None),
        (float("inf"), None),
        (0.1234567890123456, None),
        (1e15, None),
        (1e300, "number"),
        (10**60, None),
        ([1], None),
        ({"ref": UUID, "type": "Т"}, None),
        ({"ref": "x", "type": "Т", "name": ""}, None),
        ({**REF, "name": 5}, None),
        ({**REF, "лишнее": 1}, None),
        ({"ref": UUID, "name": "", "type": " "}, None),
        ({"enum": 1, "type": "Т"}, None),
        ({"К": 1}, None),
        ({}, None),
    ],
)
def test_kinds_refused_with_place(value, kind):
    error = refused(
        typed, from_call([{"К": None}, {"К": value}], "приёмник"), {"к": kind} if kind else {}
    )
    assert error.details == {"side": "приёмник", "record": 2, "column": "К"}
    assert str(error).startswith("приёмник, запись 2, колонка «К»: ")


def test_kinds_of_missing_column_is_not_empty():
    side = typed(from_call([{"К": 1, "И": None}, {"К": 2}], "источник"), {})
    assert side.columns == ("И", "К")
    assert [row[0].kind for row in side.rows] == ["null", "absent"]


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("1000", "1000"),
        ("0012", "12"),
        ("1 000", "1000"),
        ("1\u00a0000\u202f000,5", "1000000.5"),
        ("+1000.50", "1000.50"),
        ("-0", "0"),
        ("1.000,5", None),
        ("1,000.5", None),
        ("10 00", None),
        ("1 0000", None),
        ("1000 000", None),
        ("1e5", None),
        ("1,", None),
        (",5", None),
        ("٣", None),
        ("9" * 60, "9" * 60),
        ("9" * 61, None),
        ("9" * 5000, None),
        ("", None),
    ],
    ids=lambda text: str(text)[:20],
)
def test_number_grammar(text, value):
    found = read_number(text)
    assert found is None if value is None else found == Decimal(value)


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("2026-02-01", "2026-02-01T00:00:00"),
        ("2026-02-01T10:20:30", "2026-02-01T10:20:30"),
        ("2026-02-01 10:20:30", "2026-02-01T10:20:30"),
        ("01.02.2026", "2026-02-01T00:00:00"),
        ("01.02.2026 9:05:00", "2026-02-01T09:05:00"),
        ("0001-01-01", "0001-01-01T00:00:00"),
        ("30.02.2026", None),
        ("2026-02-01T10:20", None),
        ("2026-02-01T10:20:30Z", None),
        ("2026-02-01T10:20:30.5", None),
        ("01.02.26", None),
        ("02/01/2026", None),
        ("2026-02-01T24:00:00", None),
    ],
)
def test_date_grammar(text, value):
    assert read_date(text) == value


def test_readings_do_not_overlap():
    for text in ("1000", "01.02.2026", "2026-02-01", "да", UUID, "1.5", "20260201"):
        kinds = [kind for kind, read in samples.READERS.items() if read(text) is not None]
        assert len(kinds) == 1, text


# --- Пара значений (таблица 2.2) -------------------------------------------------------------

TEXT = {
    name: Cell("text", name) for name in ("1000", "1 000,00", "1000,5", "0001-01-01", ZERO, "б")
}
UNTYPED = ("uncertain", "type_not_declared")


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        (Cell("absent"), Cell("absent"), ("uncertain", "not_passed")),
        (Cell("absent"), Cell("null"), ("uncertain", "not_passed")),
        (Cell("absent"), Cell("other", "Т"), ("uncertain", "not_passed")),
        (Cell("other", "Т"), TEXT["б"], ("uncertain", "not_comparable")),
        (Cell("null"), TEXT["0001-01-01"], UNTYPED),
        (Cell("string", ""), TEXT[ZERO], UNTYPED),
        (Cell("date", "0001-01-01T00:00:00"), TEXT["0001-01-01"], UNTYPED),
        (Cell("null"), TEXT["1000"], ("different", "source_empty")),
        (TEXT["1000"], TEXT["1000"], None),
        (TEXT["0001-01-01"], TEXT["0001-01-01"], None),
        (TEXT["1000"], TEXT["1 000,00"], UNTYPED),
        (TEXT["1 000,00"], TEXT["1000,5"], ("different", "value")),
        (TEXT["1000"], TEXT["б"], ("different", "value")),
        (TEXT["0001-01-01"], TEXT[ZERO], ("different", "value")),
        (TEXT["1000"], Cell("number", Decimal(1000)), UNTYPED),
        (TEXT["б"], Cell("number", Decimal(1000)), UNTYPED),
        (TEXT["б"], Cell("ref", UUID, "Т", "б"), UNTYPED),
        (TEXT["б"], Cell("enum", "б", "Т"), UNTYPED),
    ],
)
def test_pair_of_values(left, right, expected):
    assert compare_cells(left, right) == expected
    swapped = {"source_empty": "target_empty"}
    if expected is not None:
        expected = expected[0], swapped.get(expected[1], expected[1])
    assert compare_cells(right, left) == expected


def test_shortened_text_is_named():
    left, right = Cell("text", "ООО Альфа"), Cell("text", "ООО")
    assert compare_cells(left, right) == ("different", "truncated")
    assert compare_cells(right, left) == ("different", "value")


def test_every_reading_is_the_declared_type():
    """Совет объявить тип верен: с ним два текста равны."""
    found = other_reading("1 000,00")
    assert found is not None
    kind, value = found
    assert cell("1 000,00", kind) == cell("1000", kind) == Cell("number", value)


# --- JSON ------------------------------------------------------------------------------------


def test_json_file_keeps_numbers_exactly():
    data = '\ufeff{"rows": [{"К": 1.00000000000000000001, "И": 1e2}]}'.encode()
    side = typed(from_json(data, "источник"), {})
    assert [cell.value for cell in side.rows[0]] == [
        Decimal(100),
        Decimal("1.00000000000000000001"),
    ]


@pytest.mark.parametrize(
    "text",
    [
        f'{{"{SECRET}": [1]}}',
        f'"{SECRET}"',
        f'[["{SECRET}"]]',
        "[null]",
        "[{}]",
        "null",
        '{"rows": {}}',
        f'{{"rows": [], "has_more": "{SECRET}"}}',
        '{"rows": [{"К": 1}], "rows": []}',
        f'[{{"К": "{SECRET}", "К": 1}}]',
        f'[{{"К": "{SECRET}", " к ": 1}}]',
        f'[{{"": "{SECRET}"}}]',
        f'[{{"К": "{SECRET}"}}] {SECRET}',
        f'[{{"К": "{SECRET}',
        "[" * 200_000,
    ],
    ids=lambda text: text[:20],
)
def test_json_refusals_do_not_show_data(text):
    error = refused(from_json, text.encode(), "источник")
    assert SECRET not in str(error) + json.dumps(error.details, ensure_ascii=False)
    assert error.details["side"] == "источник"


@pytest.mark.parametrize(
    "value",
    [
        "NaN",
        "-Infinity",
        "1e1000000000",
        "1e-1000000000",
        "1e99999999999999999999",
        "1" * 61,
        "0." + "1" * 61,
        "1" * 100_000,
        '{"type": "Т", "type": "Т"}',
        '[{"a": 1, "a": 2}]',
    ],
    ids=lambda text: text[:20],
)
def test_json_bad_value_names_the_place(value):
    records = from_json(f'[{{"К": 1}}, {{"К": {value}}}]'.encode(), "источник")
    error = refused(typed, records, {})
    assert error.details == {"side": "источник", "record": 2, "column": "К"}


def test_json_not_utf8():
    assert "UTF-8" in str(refused(from_json, SECRET.encode("cp1251"), "источник"))


def test_json_columns_do_not_depend_on_order_of_records():
    records = [{"инн": 1, "Б": 2}, {"ИНН": 1}, {"А": 3}]
    assert from_call(records, "источник").columns == from_call(records[::-1], "источник").columns
    assert from_call(records, "источник").columns == ("А", "Б", "ИНН")


def test_empty_json_is_an_empty_sample():
    assert from_json(b"[]", "источник").rows == from_call({"rows": []}, "источник").rows == ()


# --- CSV -------------------------------------------------------------------------------------


def rows_of(text: str):
    records = from_csv(text.encode("utf-8-sig"), "источник")
    return records.columns, records.rows


@pytest.mark.parametrize("delimiter", [";", ",", "\t"])
def test_csv_delimiters_quotes_and_line_breaks(delimiter):
    text = delimiter.join(["К", '"И;,\tмя"']) + "\r\n" + delimiter.join(["1", '"а""б\r\nв"'])
    assert rows_of(text + "\r\n\r\n") == (("К", "И;,\tмя"), (("1", 'а"б\r\nв'),))


def test_csv_one_column_and_plain_quote():
    assert rows_of('К\nab"cd\n') == (("К",), (('ab"cd',),))


def test_csv_header_only():
    assert rows_of("К;И\n") == (("К", "И"), ())


@pytest.mark.parametrize(
    ("text", "record"),
    [
        ("", None),
        ("\n\n", None),
        (f"К;И,Й\n1;{SECRET}", None),
        ("К;\n1;2", None),
        ("К;к\n1;2", None),
        (f"К;И\n1;2\n{SECRET}", 2),
        (f"К;И\n1;2\n1;2;{SECRET}", 2),
        (f"К;И\n1;2\n\n3;{SECRET}", 2),
        (f'К;И\n1;2\n3;"{SECRET}', 2),
        (f'К;И\n1;2\n3;"{SECRET}"я', 2),
        ('К;"И\n1;2', None),
    ],
)
def test_csv_refusals_do_not_show_data(text, record):
    error = refused(from_csv, text.encode(), "приёмник")
    assert SECRET not in str(error) + json.dumps(error.details, ensure_ascii=False)
    assert error.details.get("record") == record


# --- Пределы ---------------------------------------------------------------------------------


def test_limits(monkeypatch):
    monkeypatch.setattr(samples, "MAX_RECORDS", 3)
    line = b"1\n"
    assert len(from_csv("К\n".encode() + line * 3, "источник").rows) == 3
    assert "больше 3" in str(refused(from_csv, "К\n".encode() + line * 4, "источник"))
    assert len(from_json(json.dumps([{"К": 1}] * 3).encode(), "источник").rows) == 3
    refused(from_json, json.dumps([{"К": 1}] * 4).encode(), "источник")
    monkeypatch.setattr(samples, "MAX_CELLS", 5)
    refused(from_json, json.dumps([{"К": 1}, {"Л": 1}, {"М": 1}]).encode(), "источник")
    monkeypatch.setattr(samples, "MAX_BYTES", 10)
    assert "больше" in str(refused(from_csv, b"1" * 11, "источник"))


def test_limit_of_call():
    assert len(from_call([{"К": 1}] * 200, "источник").rows) == 200
    assert "файлом" in str(refused(from_call, [{"К": 1}] * 201, "источник"))


# --- Имена -----------------------------------------------------------------------------------


def test_renamed_swaps_at_once():
    target = from_call([{"А": 1, "Б": 2}], "приёмник")
    assert renamed(target, {"Б": "а", "А": "б"}).columns == ("Б", "А")


@pytest.mark.parametrize("mapping", [{"К": "нет"}, {"Б": "А"}], ids=["нет", "занято"])
def test_renamed_refuses(mapping):
    error = refused(renamed, from_call([{"А": 1, "Б": 2}], "приёмник"), mapping)
    assert error.details["side"] == "приёмник" and error.details["column"]
