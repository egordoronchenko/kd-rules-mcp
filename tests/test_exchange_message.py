"""Читатель сохранённого сообщения КД 2: сводка, форма передачи, отсутствие, состояние реквизита."""

import io
import itertools
import re
from typing import Any

import pytest

from kd_rules_mcp.errors import MessageFormatError
from kd_rules_mcp.kd2 import message as message_reader
from kd_rules_mcp.kd2.message import (
    MessageData,
    ObjectQuery,
    PropertyName,
    normalized_ref,
    read_header,
    read_message,
)
from tests.exchange_message import (
    CONTRACT,
    CONTRACTOR,
    CURRENCY,
    DEFAULT_RULES,
    INVOICE,
    PARTNER,
    deletion,
    invoice,
    link,
    message,
    owner,
    partner,
    prop,
    record,
    rules,
    table,
    uid,
    value,
)

A, B, C = uid(1), uid(2), uid(3)


def read(data: bytes, query: ObjectQuery | None = None) -> MessageData:
    return read_message(io.BytesIO(data), query)


def ask(
    data: bytes, object: str = "Справочник.Партнеры", ref: str | None = A, **options: Any
) -> dict:
    answer = read(data, ObjectQuery(object, ref, **options)).answer
    assert answer is not None
    return answer


def ask_property(data: bytes, name: str, object: str = "Партнер", ref: str = A) -> dict:
    table, _, leaf = name.rpartition(".")
    names = [PropertyName(leaf, table or None)]
    answer = ask(data, object, ref, names=lambda _codes: names)
    return (answer["places"] or answer["references"]["items"])[0]["property"]


def reasons(answer: dict) -> list[str]:
    return [row["reason"] for row in answer.get("reasons", [])]


# --- Сводка --------------------------------------------------------------------------------------


def test_summary_counts_objects_and_deletions() -> None:
    data = read(message(partner(A), invoice(B, owner(A)), partner(C), deletion(uid(9))))
    assert data.complete and data.stopped is None
    assert data.header["ИмяКонфигурацииИсточника"] == "Склад"
    assert data.exchange["ОтКого"] == "СК" and data.exchange["НомерИсходящегоСообщения"] == "7"
    assert data.rules_created == "2026-01-02T03:04:05"
    assert data.objects == [
        {
            "rule": "Партнер",
            "source_type": PARTNER,
            "target_type": CONTRACTOR,
            "count": 2,
            "first_line": 4,
        },
        {
            "rule": "Счет",
            "source_type": INVOICE,
            "target_type": CONTRACT,
            "count": 1,
            "first_line": 6,
        },
    ]
    assert data.deletions == [
        {"source_type": PARTNER, "target_type": CONTRACTOR, "count": 1, "first_line": 10}
    ]


def test_summary_without_objects() -> None:
    data = read(message())
    assert data.complete
    assert data.objects == data.deletions == data.record_sets == data.unknown_elements == []
    assert data.service_elements == {"ПравилаОбмена": 1, "ДанныеПоОбмену": 1}


def test_summary_skips_node_object() -> None:
    node = (
        "<ОбщиеДанныеУзлов><Объект Тип='ПланОбменаСсылка.ОбменСкладУчет'>"
        "<Ссылка><Свойство Имя='Код' Тип='Строка'><Значение>УЧ</Значение></Свойство></Ссылка>"
        "</Объект></ОбщиеДанныеУзлов>"
    )
    data = read(message(node))
    assert data.objects == []
    assert data.service_elements["ОбщиеДанныеУзлов"] == 1


def test_summary_record_sets_unknown_and_anonymous() -> None:
    record_set = (
        '<НаборЗаписейРегистра Тип="РегистрСведенийНаборЗаписей.Цены" ИмяПравила="Цены"><Отбор/>'
        "<СтрокиНабораЗаписей><Объект/><Объект/></СтрокиНабораЗаписей></НаборЗаписейРегистра>"
    )
    data = read(message(record_set, "<Своё/>", "<Своё/>", partner(None), partner(A)))
    assert data.record_sets[0]["count"] == 1
    assert data.objects[0]["count"] == 2 and data.objects[0]["without_id"] == 1
    assert data.unknown_elements == [{"element": "Своё", "count": 2, "first_line": 5}]


def test_summary_accepts_namespace_prefix() -> None:
    assert read('<м:ФайлОбмена xmlns:м="urn:test"/>'.encode()).complete


def test_truncated_file_names_the_line() -> None:
    data = read(message(partner(A), invoice(B), close=False))
    assert not data.complete
    assert data.stopped is not None and data.stopped["reason"] == "truncated"
    assert data.stopped["line"] == 7
    assert [row["count"] for row in data.objects] == [1, 1]


def _lines_of(answer: Any, path: str = "") -> list[tuple[str, int]]:
    """Все номера строк ответа вместе с местом в нём."""
    if isinstance(answer, list):
        return [row for item in answer for row in _lines_of(item, path)]
    if not isinstance(answer, dict):
        return []
    own = [(path, answer[name]) for name in ("line", "first_line") if name in answer]
    return own + [row for name, item in answer.items() for row in _lines_of(item, name)]


@pytest.mark.parametrize("ending", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("noise", ["", "\r", "a\rb\r\rc", "\r\n\r", "ЊĊ\r\u0a00"], ids=ascii)
@pytest.mark.parametrize(
    "encoding", ["utf-8", "utf-8-sig", "utf-16", "utf-16-le", "utf-16-be", "windows-1251"]
)
def test_line_is_the_line_of_the_file(
    monkeypatch: pytest.MonkeyPatch, ending: str, noise: str, encoding: str
) -> None:
    """Строку заканчивает `\\n`: ни `\\r` в тексте обработчика, ни байт 0x0A в букве её не дают."""
    if encoding == "windows-1251":
        noise = noise.replace("Ċ", "").replace("\u0a00", "")
    version = "</ВерсияФормата>"
    plain = message(partner(A, value("ИНН", "77")), invoice(B, owner(A)), deletion(C)).decode()
    source = plain.replace(version, version + "<Текст>#</Текст>", 1).replace("\n", ending)
    if encoding == "windows-1251":
        source = '<?xml version="1.0" encoding="windows-1251"?>' + source
    text = source.replace("#", noise)
    # Независимый счёт: строки расшифрованного текста.
    rows = text.split("\n")
    shift = noise.count("\n")
    names = [PropertyName("ИНН")]
    for chunk in (1, 2, 3, 7, 1 << 16):
        monkeypatch.setattr(message_reader, "_CHUNK", chunk)
        data = text.encode(encoding)
        found = ask(data, ref=A, names=lambda _codes: names)
        place = found["places"][0]
        assert rows[place["line"] - 1].startswith("<Объект")
        assert '"ИНН"' in rows[place["property"]["found"][0]["line"] - 1]
        reference = found["references"]["items"][0]
        assert "<Ссылка" in rows[reference["line"] - 1]
        # Знаки в тексте правил сдвигают все номера ответа одинаково — на число `\\n` в них.
        clean = _lines_of(ask(source.replace("#", "").encode(encoding), ref=A))
        assert _lines_of(ask(data, ref=A)) == [(name, line + shift) for name, line in clean]
        summary = read(data)
        first = [row["first_line"] for row in (*summary.objects, *summary.deletions)]
        assert [rows[line - 1][:7] for line in first] == ["<Объект", "<Объект", "<Удален"]
        # Обрыв: строка, на которой файл кончился.
        cut = text[: text.rindex("</Объект>")]
        broken = read(cut.encode(encoding))
        assert broken.stopped is not None
        assert broken.stopped["line"] == cut.count("\n") + 1


def test_truncated_at_every_byte_never_claims_absence_or_completeness() -> None:
    """Обрыв в любом месте: «нет», «дочитан» и «целиком» у недописанного объекта недопустимы."""
    full = message(partner(A, value("ИНН", "77")), invoice(B, owner(A)))
    end = full.index("</Объект>".encode()) + len("</Объект>".encode())
    root_end = len(full.rstrip())
    for size in range(1, root_end):
        try:
            data = read(full[:size], ObjectQuery("Партнер", A))
        except MessageFormatError:
            assert size <= full.index(b">")
            continue
        assert data.answer is not None and not data.complete, size
        expected = "whole" if size >= end else "uncertain"
        assert data.answer["form"] == expected, size
        assert ask(full[:size], "Партнер", C)["form"] == "uncertain", size
    assert ask(full, "Партнер", C)["form"] == "absent"


def test_malformed_tail_is_not_complete() -> None:
    data = read(message(partner(A), "<Объект></Чужой>"), ObjectQuery("Партнер", B))
    assert data.stopped is not None and data.stopped["reason"] == "malformed"
    assert data.answer is not None and data.answer["form"] == "uncertain"


@pytest.mark.parametrize("reader", [read_message, read_header])
def test_doctype_is_refused(reader: Any, tmp_path: Any) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("СЕКРЕТ", encoding="utf-8")
    entity = f'<!ENTITY x SYSTEM "{secret.as_uri()}">'
    text = f"<!DOCTYPE ФайлОбмена [{entity}]><ФайлОбмена>&x;</ФайлОбмена>"
    with pytest.raises(MessageFormatError, match="DOCTYPE") as caught:
        reader(io.BytesIO(text.encode()))
    assert "СЕКРЕТ" not in str(caught.value)


@pytest.mark.parametrize(
    "data,hint",
    [
        ("<ПравилаОбмена/>".encode(), "rules_open"),
        ("<ПравилаРегистрации/>".encode(), "rules_open"),
        (b'<Message xmlns:msg="http://www.1c.ru/SSL/Exchange/Message"/>', "ed_open"),
        (
            b'<v8msg:Message xmlns:v8msg="http://v8.1c.ru/messages"/>',
            "плана обмена платформы",
        ),
        ("<Чужое/>".encode(), "ФайлОбмена"),
        (b"PK\x03\x04rest", "архив ZIP"),
        (b"", "пустой"),
        ("не XML".encode(), "не читается как XML"),
        (b"<a" * 3, "не читается как XML"),
    ],
)
def test_summary_refuses_other_files(data: bytes, hint: str) -> None:
    with pytest.raises(MessageFormatError, match=hint):
        read(data)


def test_summary_refuses_deep_nesting() -> None:
    with pytest.raises(MessageFormatError, match="Вложенность"):
        read(message("<Объект>" + "<а>" * 300 + "</а>" * 300 + "</Объект>"))


# --- Форма передачи ------------------------------------------------------------------------------


def test_form_whole_lists_references_separately() -> None:
    answer = ask(message(partner(A), invoice(B, owner(A))))
    assert answer["form"] == "whole" and "reasons" not in answer
    assert answer["places_total"] == 1
    place = answer["places"][0]
    assert (place["line"], place["address"], place["rule"]) == (
        4,
        "/ФайлОбмена/Объект[1]",
        "Партнер",
    )
    assert (place["source_type"], place["target_type"]) == (PARTNER, CONTRACTOR)
    reference = answer["references"]["items"][0]
    assert answer["references"]["total"] == 1
    assert reference["address"] == "/ФайлОбмена/Объект[2]/Свойство[@Имя='Владелец']/Ссылка"


def test_form_reference_only_names_carrier_and_fields() -> None:
    fields = value("ИНН", "7700000000") + value("Наименование", "Ромашка")
    answer = ask(message(invoice(B, table("Строки", owner(C), owner(A, fields)))))
    assert answer["form"] == "reference_only" and answer["places"] == []
    row = answer["references"]["items"][0]
    assert row["carrier"] == {"rule": "Счет", "type": CONTRACT, "ref": B, "line": 4}
    assert row["carrier_property"] == "Строки.Владелец"
    assert row["fields"] == ["{УникальныйИдентификатор}", "ИНН", "Наименование"]
    assert row["rule"] == "Партнер"
    assert row["address"] == (
        "/ФайлОбмена/Объект[1]/ТабличнаяЧасть[@Имя='Строки']/Запись[2]"
        "/Свойство[@Имя='Владелец']/Ссылка"
    )
    assert "7700000000" not in str(answer) and "Ромашка" not in str(answer)


def test_form_deleted() -> None:
    answer = ask(message(deletion(A), deletion(B)))
    assert answer["form"] == "deleted" and "reasons" not in answer
    assert [row["ref"] for row in answer["places"]] == [A]


@pytest.mark.parametrize(
    "name",
    [
        "Документ.Счет",
        "ДокументСсылка.Счет",
        "Справочник.Договоры",
        "СправочникСсылка.Договоры",
        "Счет",
        "счет",
    ],
)
def test_form_type_of_either_side_or_rule_code(name: str) -> None:
    answer = ask(message(invoice(A)), name)
    assert answer["form"] == "whole"
    assert answer["places"][0]["source_type"] == INVOICE
    assert answer["places"][0]["target_type"] == CONTRACT


def test_form_two_rules_for_one_object() -> None:
    head = rules(*DEFAULT_RULES, ("ПартнерЛицо", PARTNER, "СправочникСсылка.Лица"))
    second = record("ПартнерЛицо", PARTNER, "СправочникСсылка.Лица", A)
    answer = ask(message(partner(A), second, head=head))
    assert [(row["rule"], row["target_type"]) for row in answer["places"]] == [
        ("Партнер", CONTRACTOR),
        ("ПартнерЛицо", "СправочникСсылка.Лица"),
    ]


def test_form_listing_without_ref() -> None:
    data = message(partner(A), invoice(B, owner(C) + owner(A)), deletion(uid(5)), partner(None))
    answer = ask(data, ref=None)
    assert [(row["form"], row["ref"]) for row in answer["objects"]["items"]] == [
        ("whole", A),
        ("deleted", uid(5)),
        ("whole", None),
    ]
    assert [(row["form"], row["ref"]) for row in answer["references_only"]["items"]] == [
        ("reference_only", C)
    ]
    # У каждой строки списка — место в файле и правило; у удаления правила в файле нет.
    lines = data.decode().split("\n")
    rows = [*answer["objects"]["items"], *answer["references_only"]["items"]]
    starts = ["<Объект", "<УдалениеОбъекта", "<Объект"]
    for row, start in zip(rows, starts, strict=False):
        assert lines[row["line"] - 1].startswith(start)
    assert rows[0]["line"] < rows[1]["line"] < rows[2]["line"]
    assert "<Ссылка" in lines[rows[3]["line"] - 1]
    assert [row["rule"] for row in rows] == ["Партнер", None, "Партнер", "Партнер"]
    page = ask(data, ref=None, offset=1, limit=1)["objects"]
    assert [row["ref"] for row in page["items"]] == [uid(5)]
    assert page["total"] == 3 and page["has_more"]


def test_form_listing_by_rule_code_takes_only_its_objects() -> None:
    head = rules(*DEFAULT_RULES, ("ПартнерЛицо", PARTNER, "СправочникСсылка.Лица"))
    second = record("ПартнерЛицо", PARTNER, "СправочникСсылка.Лица", B)
    answer = ask(message(partner(A), second, head=head), "ПартнерЛицо", None)
    assert [row["ref"] for row in answer["objects"]["items"]] == [B]


def test_form_object_of_other_type_with_same_id_is_not_ours() -> None:
    answer = ask(message(invoice(A)))
    assert answer["form"] == "absent"
    assert answer["same_id_other_type"]["items"][0]["rule"] == "Счет"


def test_form_live_type_is_a_source_type() -> None:
    """В прогоне тип — источника: одноимённый тип приёмника чужого объекта его не подменяет."""
    data = message(invoice(A))
    assert ask(data, "Справочник.Договоры")["form"] == "whole"
    live = ask(data, "Справочник.Договоры", source_type=True)
    assert live["form"] == "absent" and live["same_id_other_type"]["total"] == 1
    assert ask(data, "Документ.Счет", source_type=True)["form"] == "whole"


def test_form_reference_by_number_before_and_after_object() -> None:
    """Номер объекта известен позже ссылки: второй проход собирает такие места."""
    data = message(
        invoice(B, prop("Владелец", CONTRACTOR, "<Нпп>5</Нпп>")),
        partner(A, number=5),
        invoice(C, prop("Владелец", CONTRACTOR, "<Нпп>5</Нпп>")),
        invoice(uid(8), prop("Владелец", CONTRACTOR, '<Ссылка Нпп="5"/>')),
    )
    answer = ask(data)
    assert answer["form"] == "whole"
    assert [row["carrier"]["ref"] for row in answer["references"]["items"]] == [B, C, uid(8)]
    assert answer["references"]["items"][0]["by"] == "Нпп"
    # Тот же номер называет другой объект: для чужого идентификатора это не сомнение.
    assert ask(data, ref=uid(4))["form"] == "absent"


def test_form_rules_after_data() -> None:
    data = message(invoice(A), rules(*DEFAULT_RULES), head="")
    assert ask(data, "Счет")["form"] == "whole"
    assert ask(data, "Партнер")["form"] == "absent"


def test_form_without_rules_uses_types_of_the_reference() -> None:
    data = message(partner(A), head="")
    assert ask(data)["form"] == "whole"
    assert ask(data, ref=B)["form"] == "absent"
    assert ask(data, "Документ.Счет", B)["form"] == "uncertain"


def test_form_node_data_reference() -> None:
    node = (
        '<ОбщиеДанныеУзлов><Объект Тип="ПланОбменаСсылка.ОбменСкладУчет"><Ссылка/>'
        + owner(A)
        + "</Объект></ОбщиеДанныеУзлов>"
    )
    answer = ask(message(node))
    assert answer["form"] == "reference_only"
    assert answer["references"]["items"][0]["carrier"]["element"] == "ОбщиеДанныеУзлов"


# --- Доказанное отсутствие -----------------------------------------------------------------------


def test_absent_in_complete_file() -> None:
    answer = ask(message(partner(B), invoice(C, owner(B))))
    assert answer["form"] == "absent" and "reasons" not in answer


def test_absent_is_not_claimed_for_objects_without_id() -> None:
    answer = ask(message(partner(None), partner(None), partner(B)))
    assert answer["form"] == "uncertain"
    assert answer["reasons"] == [
        {
            "reason": "objects_without_id",
            "count": 2,
            "rules": [{"rule": "Партнер", "count": 2, "first_line": 4}],
        }
    ]


def test_reference_only_counts_objects_without_id() -> None:
    """Объект мог уйти и целиком, но без идентификатора: сомнение названо вместе с числом."""
    answer = ask(message(invoice(B, owner(A)), partner(None), partner(None), invoice(None)))
    assert answer["form"] == "reference_only"
    (reason,) = answer["reasons"]
    assert (reason["reason"], reason["count"]) == ("objects_without_id", 2)
    assert [(row["rule"], row["count"]) for row in reason["rules"]] == [("Партнер", 2)]


def test_absent_other_type_without_id_is_no_doubt() -> None:
    assert ask(message(invoice(None), partner(B)))["form"] == "absent"


def test_absent_unknown_name_is_uncertain() -> None:
    answer = ask(message(partner(B)), "Справочник.Партнёры")
    assert answer["form"] == "uncertain" and reasons(answer) == ["type_not_in_message"]
    live = ask(message(partner(B)), "Справочник.Партнёры", source_type=True)
    assert live["form"] == "absent"


def test_absent_started_object() -> None:
    answer = ask(message(partner(B), partner(A, value("ИНН", "77"), close=False), close=False))
    assert answer["form"] == "uncertain"
    assert reasons(answer) == ["not_read_to_end", "object_not_read_to_end"]
    assert answer["places"][0]["complete"] is False


def test_absent_same_id_with_unknown_type() -> None:
    odd = f'<Объект Тип="" ИмяПравила="Нет">{link(A, "", "")}</Объект>'
    answer = ask(message(odd, partner(B)))
    assert answer["form"] == "uncertain" and reasons(answer) == ["same_id_unknown_type"]
    (place,) = answer["reasons"][0]["places"]
    assert (place["ref"], place["line"], place["rule"]) == (A, 4, "Нет")
    assert place["address"] == "/ФайлОбмена/Объект[1]" and place["source_type"] is None


# Перебор: что есть в файле → форма и причины. Ожидание записано правилом спецификации, а не кодом
# читателя: старшая из найденных форм; сомнение остаётся у всех форм, кроме `whole`.
PRESENT = {
    "whole": partner(A),
    "reference": invoice(B, owner(A)),
    "deleted": deletion(A),
}
DOUBTS = {
    "objects_without_id": partner(None),
    "references_without_id": invoice(uid(20), owner(None, value("ИНН", "1"))),
    "references_by_number": invoice(uid(21), prop("Владелец", CONTRACTOR, "<Нпп>99</Нпп>")),
    "references_by_value": invoice(uid(22), value("Владелец", "Имя", CONTRACTOR)),
    "references_by_expression": invoice(
        uid(23), prop("Владелец", CONTRACTOR, "<Выражение>Х</Выражение>")
    ),
    "deletions_without_id": deletion(None),
    "not_read_to_end": "",
}
# При каких формах сомнение существенно: оно могло бы поднять форму выше.
MATTERS = {
    "reference_only": {"objects_without_id", "not_read_to_end"},
    "deleted": set(DOUBTS) - {"deletions_without_id"},
    "absent": set(DOUBTS),
}


@pytest.mark.parametrize("found", [c for n in range(4) for c in itertools.combinations(PRESENT, n)])
def test_form_and_absent_all_combinations(found: tuple[str, ...]) -> None:
    best = (
        "whole"
        if "whole" in found
        else "reference_only"
        if "reference" in found
        else "deleted"
        if "deleted" in found
        else "absent"
    )
    for count in range(len(DOUBTS) + 1):
        for doubts in itertools.combinations(DOUBTS, count):
            body = [PRESENT[name] for name in found]
            body += [DOUBTS[name] for name in doubts if DOUBTS[name]]
            body.append(partner(uid(30)))
            data = message(*body, close="not_read_to_end" not in doubts)
            answer = ask(data)
            expected = set(doubts) & MATTERS.get(best, set())
            form = "uncertain" if best == "absent" and expected else best
            assert answer["form"] == form, (found, doubts)
            assert set(reasons(answer)) == expected, (found, doubts)


# --- Реквизит ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "inner,state,kind",
    [
        ("<Значение>77</Значение>", "value", "plain"),
        ("<Значение>false</Значение>", "value", "plain"),
        ("", "empty", None),
        ("<Пусто/>", "empty", None),
        ("<Значение/>", "empty", None),
        ("<Значение>   </Значение>", "value", "plain"),
        ("<Значение>&#160;</Значение>", "value", "plain"),
        ("<Значение>\t</Значение>", "value", "plain"),
        ("<Значение>1</Значение><Пусто/>", "empty", None),
        ("<Значение>1</Значение><Нпп>0</Нпп>", "value", "plain"),
        ("<Нпп>0</Нпп>", "empty", None),
        ("<Нпп>12</Нпп>", "value", "number"),
        ("<ГНпп>12</ГНпп>", "value", "number"),
        ("<Выражение>Перечисления.А.Б</Выражение>", "value", "expression"),
        (link(B, CURRENCY, CURRENCY), "value", "reference"),
        ("<Значение>1</Значение><Своё/>", "uncertain", None),
    ],
)
def test_property_states(inner: str, state: str, kind: str | None) -> None:
    found = ask_property(message(partner(A, prop("Поле", "", inner))), "поле")
    assert found["state"] == state
    assert found["found"][0].get("kind") == kind


def test_property_missing_only_in_a_read_object() -> None:
    body = value("ИНН", "77")
    assert ask_property(message(partner(A, body)), "КПП")["state"] == "missing"
    broken = message(partner(A, body, close=False), close=False)
    assert ask_property(broken, "КПП") == {
        "names": ["КПП"],
        "state": "uncertain",
        "reason": "not_read_to_end",
    }
    started = ask_property(broken, "ИНН")
    assert started["state"] == "uncertain" and started["reason"] == "not_read_to_end"
    assert started["found"][0]["value"] == "77"


# Перебор: где лежит незнакомый элемент или обрыв × что запрошено. Реквизита X в файле нет нигде,
# поэтому `missing` верно только там, где место прочитано и понято целиком.
ODD_PLACES = {
    "object": ("{odd}", {"X", "Т.X", "Т"}),
    "own_reference": (None, {"X", "Т.X", "Т"}),
    "table": ('<ТабличнаяЧасть Имя="Т"><Запись/>{odd}</ТабличнаяЧасть>', {"Т.X", "Т"}),
    "row": ('<ТабличнаяЧасть Имя="Т"><Запись>{odd}</Запись></ТабличнаяЧасть>', {"Т.X"}),
    "property": ('<Свойство Имя="Y" Тип="Строка">{odd}</Свойство>', {"Y"}),
    "text": (
        '<Свойство Имя="Y" Тип="Строка"><Значение>1{odd}</Значение></Свойство>',
        {"Y"},
    ),
    "reference": (
        f'<Свойство Имя="Y" Тип="{CURRENCY}"><Ссылка>{{odd}}</Ссылка></Свойство>',
        {"Y"},
    ),
}
WHOLE_FILE = {"X": "missing", "Y": "missing", "Т.X": "missing", "Т": "missing"}
KNOWN_FILE = {
    "table": {"Т": "value"},
    "row": {"Т": "value"},
    "property": {"Y": "empty"},
    "text": {"Y": "value"},
    "reference": {"Y": "value"},
}


@pytest.mark.parametrize("name", ["X", "Y", "Т", "Т.X"])
@pytest.mark.parametrize("place", ODD_PLACES)
def test_property_unread_place_never_proves_a_state(place: str, name: str) -> None:
    body, doubtful = ODD_PLACES[place]

    def state(odd: str) -> str:
        if body is None:
            return ask_property(message(partner(A, search=odd)), name)["state"]
        return ask_property(message(partner(A, body.format(odd=odd))), name)["state"]

    assert state("") == KNOWN_FILE.get(place, {}).get(name, WHOLE_FILE[name])
    odd = state("<Своё/>")
    if name in doubtful:
        assert odd == "uncertain"
    elif place in ("object", "own_reference"):
        assert name == "Y" and odd == "uncertain"
    else:
        assert odd == state("")


@pytest.mark.parametrize("name", ["X", "Т.X", "Т", "Y"])
def test_property_truncated_at_every_byte(name: str) -> None:
    """Обрыв в любом месте объекта: ни «нет», ни «пусто» не доказаны."""
    body = table("Т", value("Z", "1"), "") + value("Y", None)
    full = message(partner(A, body))
    known = ask_property(full, name)["state"]
    end = full.index("</Объект>".encode()) + len("</Объект>".encode())
    for size in range(full.index(A.encode()) + 60, len(full)):
        answer = ask(
            full[:size],
            names=lambda _codes: [PropertyName(name[-1], "Т" if "." in name else None)],
        )
        if not answer["places"] or "property" not in answer["places"][0]:
            continue
        found = answer["places"][0]["property"]
        assert found["state"] == (known if size >= end else "uncertain"), (size, found)


@pytest.mark.parametrize("odd", ["<Своё/>", "<Запись/>", "<Значение>1</Значение>"])
@pytest.mark.parametrize("before", [True, False])
@pytest.mark.parametrize("place", ["object", "own_reference", "reference", "row"])
def test_found_property_next_to_an_unknown_element(place: str, before: bool, odd: str) -> None:
    """Реквизит есть, но место БСП дочитать не сможет: итог — `uncertain`, найденное показано."""
    pair = value("X", "1")
    inner = odd + pair if before else pair + odd
    body, name = {
        "object": (partner(A, inner), "X"),
        "own_reference": (partner(A, search=inner), "X"),
        "reference": (invoice(B, owner(A, inner)), "X"),
        "row": (partner(A, table("Т", inner, pair)), "Т.X"),
    }[place]
    found = ask_property(message(body), name)
    if place == "row":
        row = found["found"][0]
        assert row["rows"] == 2 and row["states"] == {"uncertain": 1, "value": 1}
        assert found["state"] == "mixed" and row["reason"].startswith("unknown_element: ")
        return
    assert found["state"] == "uncertain" and found["reason"].startswith("unknown_element: ")
    assert found["found"][0]["value"] == "1"
    if place != "reference":
        assert ask(message(body))["places"][0]["unknown_elements"] == [
            odd[1:].split("/")[0].split(">")[0]
        ]


def test_table_counts_stay_with_a_doubt() -> None:
    data = message(partner(A, table("Т", value("X", "1"), "<Своё/>")))
    row = ask_property(data, "Т.X")["found"][0]
    assert row["states"] == {"value": 1, "uncertain": 1} and row["state"] == "mixed"


def test_property_in_search_fields_and_body() -> None:
    found = ask_property(message(partner(A, value("ИНН", None), search=value("ИНН", "77"))), "ИНН")
    assert found["state"] == "mixed"
    assert [(row["part"], row["state"]) for row in found["found"]] == [
        ("search", "value"),
        ("body", "empty"),
    ]


def test_property_of_a_reference() -> None:
    data = message(invoice(B, owner(A, value("ИНН", "77"))))
    assert ask_property(data, "ИНН")["found"][0]["value"] == "77"
    missing = ask_property(data, "КПП")
    assert missing["state"] == "missing"
    assert missing["reason"] == "reference_has_search_fields_only"


def test_property_of_a_table() -> None:
    rows = [value("Количество", text) for text in ("1", "2", None, "4")]
    data = message(partner(A, table("Товары", *rows)))
    found = ask_property(data, "товары.количество")["found"][0]
    assert found["rows"] == 4 and found["states"] == {"value": 3, "empty": 1}
    assert found["state"] == "mixed"
    assert ask_property(data, "Товары")["found"][0]["rows"] == 4
    assert ask_property(data, "Товары.Цена")["found"][0]["states"] == {"missing": 4}
    assert ask_property(data, "Услуги.Цена")["state"] == "missing"
    assert ask_property(data, "Количество")["state"] == "missing"


def test_property_reference_value() -> None:
    inner = link(C, CURRENCY, CURRENCY, value("Код", "643"))
    found = ask_property(message(partner(A, prop("Валюта", CURRENCY, inner))), "Валюта")
    assert found["found"][0]["reference"] == {
        "rule": "Валюта",
        "source_type": CURRENCY,
        "target_type": CURRENCY,
        "ref": C,
        "fields": ["{УникальныйИдентификатор}", "Код"],
    }
    assert "643" not in str(found)


def test_property_number_is_resolved_only_by_the_file() -> None:
    body = prop("Счет", CONTRACT, "<Нпп>4</Нпп>")
    alone = ask_property(message(partner(A, body)), "Счет")["found"][0]
    assert alone["state"] == "value" and alone["number"] == "4" and alone["resolved"] is None
    pair = ask_property(message(partner(A, body), invoice(B, number=4)), "Счет")["found"][0]
    assert pair["resolved"] == {"line": 6, "rule": "Счет", "ref": B}
    twice = message(partner(A, body), invoice(B, number=4), invoice(C, number=4))
    assert ask_property(twice, "Счет")["found"][0]["resolved"] is None


def test_property_parameter_is_marked() -> None:
    body = '<ЗначениеПараметра Имя="Курс" Тип="Число"><Значение>2</Значение></ЗначениеПараметра>'
    row = ask_property(message(partner(A, body)), "Курс")["found"][0]
    assert row["parameter"] is True and row["value"] == "2"


def test_property_long_value_is_cut() -> None:
    row = ask_property(message(partner(A, value("Текст", "я" * 5000))), "Текст")["found"][0]
    assert row["value"] == "я" * 200
    assert row["truncated"] is True and row["length"] == 5000
    exact = ask_property(message(partner(A, value("Текст", "я" * 200))), "Текст")["found"][0]
    assert "truncated" not in exact


def test_property_values_stay_out_of_the_object_answer() -> None:
    body = value("ИНН", "СЕКРЕТ1") + table("Товары", value("Код", "СЕКРЕТ2"))
    answer = ask(message(partner(A, body, search=value("Код", "СЕКРЕТ3"))))
    assert "СЕКРЕТ" not in str(answer)
    assert [(row["name"], row["part"]) for row in answer["places"][0]["properties"]["items"]] == [
        ("{УникальныйИдентификатор}", "search"),
        ("Код", "search"),
        ("ИНН", "body"),
        ("Товары", "table"),
    ]


def test_search_fields_are_apart_from_the_page() -> None:
    """Поля ссылки видны при любой странице реквизитов; имя в обоих местах — в обоих списках."""
    body = value("ИНН", "77") + "".join(value(f"П{n}", "1") for n in range(80))
    search = value("ИНН", "СЕКРЕТ") + value("КПП", None) + prop("Счет", CONTRACT, "<Нпп>4</Нпп>")
    data = message(partner(A, body, search=search))
    for offset, first in ((0, "{УникальныйИдентификатор}"), (50, "П45")):
        (place,) = ask(data, offset=offset)["places"]
        fields = place["search_fields"]
        assert [(row["name"], row["state"]) for row in fields["items"]] == [
            ("{УникальныйИдентификатор}", "value"),
            ("ИНН", "value"),
            ("КПП", "empty"),
            ("Счет", "value"),
        ]
        assert "решает ПКО" in fields["note"]
        assert fields["total"] == 4 and "СЕКРЕТ" not in str(place)
        assert place["properties"]["total"] == 85
        assert place["properties"]["items"][0]["name"] == first
    parts = [
        row["part"]
        for row in ask(data, limit=200)["places"][0]["properties"]["items"]
        if row["name"] == "ИНН"
    ]
    assert parts == ["search", "body"]


def test_search_fields_limit_and_absence() -> None:
    many = "".join(value(f"П{n}", "1") for n in range(60))
    (place,) = ask(message(partner(A, search=many)))["places"]
    assert len(place["search_fields"]["items"]) == 50 and place["search_fields"]["total"] == 61
    data = message(partner(A, value("ИНН", "1")))
    (asked,) = ask(data, names=lambda _codes: [PropertyName("ИНН", None)])["places"]
    assert "search_fields" not in asked


@pytest.mark.parametrize("text", ["", "не uuid", "123", A + "0", f"{A} {B}"])
def test_ref_must_be_uuid(text: str) -> None:
    with pytest.raises(ValueError, match="UUID"):
        normalized_ref(text)
    assert normalized_ref(f" {{{A.upper()}}} ") == A


# Ссылка без идентификатора называет только тип приёмника. Когда в него грузят два источника,
# для типа источника это «может быть», а для имени приёмника — «да».
@pytest.mark.parametrize(
    "name,live,known",
    [
        ("Справочник.Партнеры", False, False),
        ("Справочник.Партнеры", True, False),
        ("Справочник.Контрагенты", False, True),
        ("Справочник.Контрагенты", True, False),
    ],
)
def test_form_ambiguous_source_of_a_reference(name: str, live: bool, known: bool) -> None:
    head = rules(*DEFAULT_RULES, ("Контрагент", "СправочникСсылка.Контрагенты", CONTRACTOR))
    data = message(invoice(B, owner(None, value("ИНН", "1"))), head=head)
    answer = ask(data, name, source_type=live)
    assert answer["form"] == "uncertain" and reasons(answer) == ["references_without_id"]
    row = answer["reasons"][0]["rules"][0]
    assert ("type_known" not in row) is known


# --- Переборы по видам ошибок --------------------------------------------------------------------


def uuid_property(inner: str) -> str:
    return (
        f'<Свойство Имя="{{УникальныйИдентификатор}}" Тип="Строка" ТипИсточника="{PARTNER}"'
        f' ТипПриемника="{CONTRACTOR}">{inner}</Свойство>'
    )


# Содержимое ссылки → идентификатор, который прочтёт БСП: последнее свойство, последнее значение.
IDENTITIES = {
    uuid_property(f"<Значение>{A}</Значение>"): A,
    uuid_property(f"<Значение> {A} </Значение>"): A,
    uuid_property(f"<Значение>{A}</Значение><Значение>{B}</Значение>"): B,
    uuid_property(f"<Пусто/><Значение>{A}</Значение>"): A,
    uuid_property(f"<Значение>{A}</Значение><Пусто/>"): None,
    uuid_property(f"<Значение>{A}</Значение><Значение/>"): None,
    uuid_property(f"<Значение>{A}</Значение><Своё/>"): None,
    uuid_property(f"<Значение>{A}<Своё/></Значение>"): None,
    uuid_property(f"<Значение>{A}</Значение><Нпп>0</Нпп>"): A,
    uuid_property(f"<Значение>{A}</Значение><Нпп>4</Нпп>"): None,
    uuid_property(f"<Выражение>{A}</Выражение>"): None,
    uuid_property(f"<Значение>{A}{' ' * 163}</Значение>"): A,
    uuid_property(f"<Значение>{A}{' ' * 164}INVALID</Значение>"): None,
    uuid_property(f"<Значение>{A}</Значение>") + uuid_property(f"<Значение>{B}</Значение>"): B,
    uuid_property(f"<Значение>{A}</Значение>") + uuid_property(""): None,
    uuid_property(""): None,
    "": None,
}


@pytest.mark.parametrize("wrap", ["object", "reference"])
@pytest.mark.parametrize("inner,effective", IDENTITIES.items())
def test_identity_is_read_like_any_property(inner: str, effective: str | None, wrap: str) -> None:
    own = f"<Ссылка>{inner}</Ссылка>"
    if wrap == "object":
        body = f'<Объект Тип="{CONTRACTOR}" ИмяПравила="Партнер">{own}</Объект>'
    else:
        body = invoice(C, prop("Владелец", CONTRACTOR, own))
    data = message(body)
    for ref in (A, B):
        expected = "uncertain" if effective is None else "absent"
        if effective == ref:
            expected = "whole" if wrap == "object" else "reference_only"
        assert ask(data, ref=ref)["form"] == expected, ref
    if wrap == "object":
        assert read(data).objects[0].get("without_id", 0) == (effective is None)
        assert ask(data, ref=None)["objects"]["items"][0]["ref"] == effective


# «Общий» — и тип источника одного правила, и тип приёмника другого.
SHARED = "СправочникСсылка.Общий"
SHARED_RULES = (("Свой", SHARED, CONTRACT), ("Чужой", PARTNER, SHARED))
SHARED_PLACES = {
    "object": lambda rule, source, target: record(rule, source, target, A),
    "reference": lambda rule, source, target: record(
        "", INVOICE, INVOICE, B, prop("Поле", target, link(A, source, target))
    ),
    "deleted": lambda rule, source, target: deletion(A, source, target),
}
FOUND_FORMS = {"object": "whole", "reference": "reference_only", "deleted": "deleted"}


@pytest.mark.parametrize("place", SHARED_PLACES)
@pytest.mark.parametrize("rule,source,target", SHARED_RULES)
@pytest.mark.parametrize("query", ["Свой", "Справочник.Общий", "live"])
def test_side_of_the_type(query: str, rule: str, source: str, target: str, place: str) -> None:
    """Код ПКО и прогон называют тип источника, имя типа — любую сторону."""
    data = message(SHARED_PLACES[place](rule, source, target), head=rules(*SHARED_RULES))
    name = "Справочник.Общий" if query == "live" else query
    answer = ask(data, name, source_type=query == "live")
    if rule == "Свой" or query == "Справочник.Общий":
        assert answer["form"] == FOUND_FORMS[place] and "same_id_other_type" not in answer
    else:
        assert answer["form"] == "absent" and answer["same_id_other_type"]["total"] == 1


def test_code_without_a_source_type_proves_nothing_about_other_rules() -> None:
    head = rules(("Партнер", "", CONTRACTOR), ("Другой", PARTNER, CONTRACT))
    assert ask(message(partner(A), head=head), "Партнер")["form"] == "whole"
    other = record("Другой", PARTNER, CONTRACT, A)
    answer = ask(message(other, partner(B), head=head), "Партнер")
    assert answer["form"] == "uncertain" and reasons(answer) == ["same_id_unknown_type"]


def test_contradictory_source_types_are_not_a_proof() -> None:
    odd = record("Партнер", INVOICE, "", A)
    answer = ask(message(odd), source_type=True)
    assert answer["form"] == "uncertain" and reasons(answer) == ["same_id_unknown_type"]


@pytest.mark.parametrize("tag", ["Нпп", "ГНпп"])
@pytest.mark.parametrize("carried", ["object", "reference"])
@pytest.mark.parametrize("found", ["one", "none", "repeated", "other_tag"])
@pytest.mark.parametrize("kind", [CONTRACTOR, CURRENCY, ""])
@pytest.mark.parametrize("before", [False, True])
def test_number_names_a_record_of_its_type(
    tag: str, carried: str, found: str, kind: str, before: bool
) -> None:
    """Номер × кто его несёт × сколько таких × тип ссылки × порядок."""

    def numbered(ref: str, name: str) -> str:
        if carried == "object":
            own = link(ref, PARTNER, CONTRACTOR)
            return f'<Объект {name}="5" Тип="{CONTRACTOR}" ИмяПравила="Партнер">{own}</Объект>'
        return invoice(uid(40), owner(ref, attrs=f' {name}="5"'))

    records = {
        "one": [numbered(A, tag)],
        "none": [],
        "repeated": [numbered(A, tag), numbered(C, tag)],
        "other_tag": [numbered(A, "ГНпп" if tag == "Нпп" else "Нпп")],
    }[found]
    pointer = invoice(B, prop("Поле", kind, f"<{tag}>5</{tag}>"))
    body = [pointer, *records] if before else [*records, pointer]
    data = message(*body)
    row = ask_property(data, "Поле", "Счет", B)["found"][0]
    resolves = found == "one" and kind != CURRENCY
    assert (row["resolved"] is not None) == resolves
    if resolves:
        assert row["resolved"]["ref"] == A
    else:
        assert (
            row["reason"]
            == {
                "one": "number_of_other_type",
                "none": "number_not_in_file",
                "other_tag": "number_not_in_file",
                "repeated": "number_repeated",
            }[found]
        )
    by_number = [r for r in ask(data)["references"]["items"] if r.get("by") == tag]
    assert len(by_number) == resolves
    # Отсутствие другого объекта: неразрешённый номер возможного типа — сомнение.
    for name, own in (("Партнер", CONTRACTOR), ("Валюта", CURRENCY)):
        possible = kind in ("", own)
        expected = "absent" if resolves or not possible else "uncertain"
        assert ask(data, name, uid(77))["form"] == expected, name


def test_number_of_an_object_and_of_its_earlier_reference_is_one_record() -> None:
    """Повторная выгрузка: ссылка ушла раньше, объект целиком — с тем же номером."""
    data = message(
        invoice(B, owner(A, attrs=' Нпп="5"')),
        invoice(C, prop("Владелец", CONTRACTOR, "<Нпп>5</Нпп>")),
        partner(A, number=5),
    )
    assert ask(data)["references"]["total"] == 2
    row = ask_property(data, "Владелец", "Счет", C)["found"][0]
    assert row["resolved"] == {"line": 8, "rule": "Партнер", "ref": A}


def test_zero_number_is_no_number() -> None:
    """`Нпп="0"` стоит у всех объектов, когда выгруженные не запоминаются."""
    data = message(partner(A, number=0), partner(B, number=0))
    assert ask(data)["form"] == "whole" and ask(data, ref=C)["form"] == "absent"


def forms(node: Any) -> list[str]:
    if isinstance(node, dict):
        own = [node["form"]] if "form" in node else []
        return own + [form for child in node.values() for form in forms(child)]
    return [form for child in node for form in forms(child)] if isinstance(node, list) else []


@pytest.mark.parametrize("ref", [A, None, C])
def test_truncated_object_is_never_called_whole(ref: str | None) -> None:
    full = message(partner(A, value("ИНН", "77")))
    end = full.index("</Объект>".encode()) + len("</Объект>".encode())
    for size in range(full.index("<Объект".encode()) + 80, end):
        assert "whole" not in forms(ask(full[:size], ref=ref)), size
    assert ("whole" in forms(ask(full[:end], ref=ref))) == (ref != C)


def test_truncated_object_in_the_listing_is_uncertain() -> None:
    broken = partner(A, value("ИНН", "77"), close=False)
    rows = ask(message(partner(B), broken, close=False), ref=None)["objects"]["items"]
    assert [(row["ref"], row["form"]) for row in rows] == [(B, "whole"), (A, "uncertain")]
    assert rows[1]["complete"] is False


@pytest.mark.parametrize("found", list(itertools.permutations(PRESENT, 2)))
def test_main_place_has_the_answered_form(found: tuple[str, str]) -> None:
    data = read(message(*(PRESENT[name] for name in found)), ObjectQuery("Партнер", A))
    assert data.answer is not None and data.main is not None
    best = next(name for name in ("whole", "reference", "deleted") if name in found)
    address = {"whole": r"Объект\[\d\]", "reference": r".*/Ссылка", "deleted": r"Удаление.*"}
    assert re.fullmatch("/ФайлОбмена/" + address[best], data.main["address"])


def test_main_place_after_many_deletions() -> None:
    data = read(message(*[deletion(A)] * 25, partner(A)), ObjectQuery("Партнер", A))
    assert data.answer is not None and data.main is not None
    assert len(data.answer["places"]) == 20 and data.main["form"] == "whole"


# --- Объём работы и памяти -----------------------------------------------------------------------


@pytest.mark.parametrize("count", [30, 3000])
def test_repeated_property_builds_only_shown_rows(
    count: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []
    address = message_reader._address
    monkeypatch.setattr(message_reader, "_address", lambda *a: calls.append(1) or address(*a))
    found = ask_property(message(partner(A, value("X", "1") * count)), "X")
    assert found["found_total"] == count and len(found["found"]) == 20
    assert len(calls) == 21


def test_memory_of_ids_and_numbers_is_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(message_reader, "_IDS_LIMIT", 3)
    monkeypatch.setattr(message_reader, "_NUMBERS_LIMIT", 3)
    many = message(*(invoice(uid(100 + n), owner(uid(n))) for n in range(5)))
    page = ask(many, ref=None)["references_only"]
    assert page["total"] == 3 and page["exact"] is False
    few = message(*(invoice(uid(100 + n), owner(uid(n))) for n in range(3)))
    assert "exact" not in ask(few, ref=None)["references_only"]
    pointers = [
        invoice(uid(100 + n), prop("Поле", CONTRACTOR, f"<Нпп>{n}</Нпп>")) for n in range(1, 7)
    ]
    records = [partner(uid(n), number=n) for n in range(1, 7)]
    data = message(*pointers, *records)
    # Свой номер найден всегда, а чужие сверх предела остаются сомнением, а не отсутствием.
    assert ask(data, ref=uid(6))["references"]["total"] == 1
    assert reasons(ask(data, ref=uid(50))) == ["references_by_number"]
    assert ask(data, ref=uid(50))["reasons"][0]["exact"] is False


@pytest.mark.parametrize("tag", ["Нпп", "ГНпп"])
@pytest.mark.parametrize("first", ["records", "pointers"])
@pytest.mark.parametrize("count", [2, 3, 4, 7])
def test_reference_count_is_exact_or_marked(
    count: int, first: str, tag: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Много номеров у одного объекта: счёт ссылок либо полный, либо помечен неполным."""
    monkeypatch.setattr(message_reader, "_NUMBERS_LIMIT", 3)
    records = [partner(A, number=n).replace("Нпп=", f"{tag}=") for n in range(1, count + 1)]
    pointers = [
        invoice(B, prop("Поле", CONTRACTOR, f"<{tag}>{n}</{tag}>")) for n in range(1, count + 1)
    ]
    body = [*records, *pointers] if first == "records" else [*pointers, *records]
    data = read(message(*body), ObjectQuery("Партнер", A, limit=1))
    assert data.answer is not None and data.answer["form"] == "whole"
    references = data.answer["references"]
    assert references["total"] == min(count, 3)
    assert references.get("exact", True) == (count <= 3)


def test_number_limit_before_late_rules_is_forgotten(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без правил сомнительны номера всех типов, с правилами — только своего."""
    monkeypatch.setattr(message_reader, "_NUMBERS_LIMIT", 3)
    foreign = [invoice(B, prop("Поле", CURRENCY, f"<Нпп>{n}</Нпп>")) for n in range(1, 9)]
    own = invoice(C, prop("Поле", CONTRACTOR, "<Нпп>50</Нпп>"))
    data = message(*foreign, own, rules(*DEFAULT_RULES), head="")
    reason = ask(data)["reasons"][0]
    assert reason["reason"] == "references_by_number" and reason["count"] == 1
    assert "exact" not in reason


def test_every_shortened_list_names_its_length() -> None:
    fields = "".join(value(f"П{n}", "1") for n in range(60))
    codes = [(f"К{n}", PARTNER, CONTRACTOR) for n in range(30)]
    odd = "".join(f"<Н{n}/>" for n in range(30))
    head = rules(*DEFAULT_RULES, *codes)
    row = ask(message(invoice(B, owner(A, fields)), head=head))["references"]["items"][0]
    assert (len(row["fields"]), row["fields_total"]) == (50, 61)
    assert (len(row["rules"]), row["rules_total"]) == (20, 31)
    place = ask(message(partner(A, odd)))["places"][0]
    assert (len(place["unknown_elements"]), place["unknown_elements_total"]) == (20, 30)
    anonymous = [record(code, PARTNER, CONTRACTOR, None) for code, _, _ in codes]
    reason = ask(message(*anonymous, head=head))["reasons"][0]
    assert reason["count"] == 30 and (len(reason["rules"]), reason["rules_total"]) == (20, 30)
    data = message(partner(A, prop("Поле", CONTRACTOR, link(C, PARTNER, CONTRACTOR, fields))))
    reference = ask_property(data, "Поле")["found"][0]["reference"]
    assert (len(reference["fields"]), reference["fields_total"]) == (50, 61)


@pytest.mark.parametrize("numbers", [2, 3, 4])
@pytest.mark.parametrize("pointers", [0, 1, 4])
def test_exact_mark_only_when_a_reference_was_missed(
    numbers: int, pointers: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Номеров у объекта больше предела, но счёт неполон, только если номер ссылки не найден."""
    monkeypatch.setattr(message_reader, "_NUMBERS_LIMIT", 3)
    records = [partner(A, number=n) for n in range(1, numbers + 1)]
    links = [
        invoice(B, prop("Поле", CONTRACTOR, f"<Нпп>{n}</Нпп>"))
        for n in range(1, min(numbers, pointers) + 1)
    ]
    references = ask(message(*records, *links))["references"]
    real = len(links)
    assert references["total"] == real or references.get("exact") is False
    assert ("exact" in references) == (references["total"] != real)


@pytest.mark.parametrize("objects", [[1], [1, 2], [1, 2, 1], [1, 2, 3], [1, 2, 3, 1]])
@pytest.mark.parametrize("links", [[], [7], [7, 8], [7, 8, 7], [7, 8, 9], [1], [3]])
def test_exact_mark_of_the_listing(
    objects: list[int], links: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(message_reader, "_IDS_LIMIT", 2)
    body = [partner(uid(n)) for n in objects] + [invoice(uid(50), owner(uid(n))) for n in links]
    page = ask(message(*body), ref=None)["references_only"]
    if "exact" not in page:
        assert page["total"] == len(set(links) - set(objects))
    # Помнятся первые два разных объекта и две разные ссылки: неполон счёт, если ссылка не
    # поместилась или её объекта могло не оказаться среди запомненных.
    kept = set(list(dict.fromkeys(objects))[:2])
    unproven = len(set(objects)) > 2 and bool(set(links) - kept)
    assert ("exact" in page) == (len(set(links)) > 2 or unproven)
