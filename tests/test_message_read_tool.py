"""Инструмент `message_read`: путь, страницы, перевод имени реквизита, ошибки, советы."""

import json
from pathlib import Path
from typing import Any

import pytest
from mcp.client import Client

from kd_rules_mcp.errors import Kd2Error, MessageFormatError
from kd_rules_mcp.server import create_server
from kd_rules_mcp.service import Kd2Service, Settings
from tests.exchange_message import (
    CONTRACT,
    CONTRACTOR,
    INVOICE,
    PARTNER,
    RULES_ID,
    invoice,
    message,
    owner,
    partner,
    prop,
    table,
    uid,
    value,
)
from tests.test_rules_trace_property import _pko, _pks, _wrap

pytestmark = pytest.mark.usefixtures("connected_inputs")

A, B, C = uid(1), uid(2), uid(3)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def service(tmp_path: Path) -> Kd2Service:
    return Kd2Service(Settings(cache_dir=tmp_path / "cache", workspace=tmp_path / "work"))


def save(tmp_path: Path, data: bytes, name: str = "message.xml") -> str:
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def open_rules(
    service: Kd2Service, tmp_path: Path, properties: str, rules_id: str = RULES_ID
) -> str:
    """Проект правил: ПКО «Партнер» с этими ПКС. Идентификатор в файлах правил дополнен пробелом."""
    text = _wrap(
        _pko("Партнер", PARTNER, "СправочникСсылка.Контрагенты", properties),
        f"<Ид>{rules_id} </Ид>",
    )
    path = tmp_path / "ExchangeRules.xml"
    path.write_text(text, encoding="utf-8")
    return service.rules_open(str(path))["project_id"]


def kind_group(kind: str, source: str, target: str, inner: str) -> str:
    return (
        f'<Группа><Источник Имя="{source}" Вид="{kind}"/><Приемник Имя="{target}" Вид="{kind}"/>'
        f"{inner}</Группа>"
    )


def test_summary(service: Kd2Service, tmp_path: Path) -> None:
    path = save(tmp_path, message(partner(A, value("ИНН", "7700")), invoice(B)))
    result = service.message_read(path)
    assert result["complete"] is True
    assert (result["source"], result["target"]) == ("Склад", "Учет")
    assert (result["from_node"], result["to_node"]) == ("СК", "УЧ")
    assert (result["message_number"], result["received_number"]) == ("7", "3")
    assert (result["rules_id"], result["rules_in_message"]) == (RULES_ID, 3)
    assert result["objects"]["total"] == 2
    assert "не результат загрузки" in result["note"]
    assert "7700" not in json.dumps(result, ensure_ascii=False)
    page = service.message_read(path, offset=1, limit=1)["objects"]
    assert [row["rule"] for row in page["items"]] == ["Счет"]


def test_object_and_absent_advice(service: Kd2Service, tmp_path: Path) -> None:
    path = save(tmp_path, message(invoice(B, owner(A))))
    result = service.message_read(path, "Документ.Счет", B)
    assert result["form"] == "whole" and "next" not in result
    names = result["places"][0]["properties"]["items"]
    assert [row["name"] for row in names] == ["{УникальныйИдентификатор}", "Владелец"]
    page = service.message_read(path, "Документ.Счет", B, offset=1, limit=1)
    assert [row["name"] for row in page["places"][0]["properties"]["items"]] == ["Владелец"]
    absent = service.message_read(path, "Документ.Счет", uid(9))
    assert absent["form"] == "absent"
    assert "rules_trace" in absent["next"] and "live_registration_check" in absent["next"]
    assert service.message_read(path, "Справочник.Партнеры", A)["form"] == "reference_only"


def test_listing_of_unknown_type_says_so(service: Kd2Service, tmp_path: Path) -> None:
    path = save(tmp_path, message(partner(A)))
    result = service.message_read(path, "Справочник.Партнёры")
    assert result["type_found"] is False and "проверьте имя" in result["next"]
    assert "next" not in service.message_read(path, "Справочник.Партнеры")


@pytest.mark.parametrize(
    "args,hint",
    [
        ({"ref": A}, "требует object"),
        ({"object": "Партнер", "property": "ИНН"}, "требует object и ref"),
        ({"object": "Партнер", "ref": A, "project_id": "x"}, "вместе с property"),
        ({"object": "Партнер", "ref": "12"}, "UUID"),
        ({"object": "Партнер", "ref": A, "property": " "}, "пустое"),
        ({"offset": -1}, "отрицательным"),
        ({"limit": 0}, "положительным"),
    ],
)
def test_wrong_arguments(
    service: Kd2Service, tmp_path: Path, args: dict[str, Any], hint: str
) -> None:
    path = save(tmp_path, message(partner(A)))
    with pytest.raises((ValueError, Kd2Error), match=hint):
        service.message_read(path, **args)


def test_missing_file_folder_and_other_kind(service: Kd2Service, tmp_path: Path) -> None:
    with pytest.raises((Kd2Error, OSError)):
        service.message_read(str(tmp_path / "нет.xml"))
    with pytest.raises(Kd2Error):
        service.message_read(str(tmp_path))
    with pytest.raises(MessageFormatError, match="rules_open"):
        service.message_read(save(tmp_path, "<ПравилаОбмена/>".encode()))


# --- Имя источника -------------------------------------------------------------------------------


def test_rules_translate_the_source_name(service: Kd2Service, tmp_path: Path) -> None:
    pid = open_rules(service, tmp_path, _pks("1", "ИНН", "НалоговыйНомер"))
    path = save(tmp_path, message(partner(A, value("НалоговыйНомер", "77"))))
    result = service.message_read(path, "Партнер", A, "инн", pid)
    found = result["places"][0]["property"]
    assert found["names"] == ["НалоговыйНомер"] and found["found"][0]["value"] == "77"
    translation = result["translation"]
    assert translation["applied"] is True
    assert translation["message_rules_created"] == "2026-01-02T03:04:05"
    assert translation["rules"] == [
        {
            "rule": "Партнер",
            "names": [
                {
                    "name": "НалоговыйНомер",
                    "parameter": False,
                    "address": "ПКО «Партнер» / ПКС НалоговыйНомер",
                }
            ],
        }
    ]
    assert "warnings" not in result and "next" not in result


def test_rules_absent_name_is_explained(service: Kd2Service, tmp_path: Path) -> None:
    path = save(tmp_path, message(partner(A, value("НалоговыйНомер", "77"))))
    result = service.message_read(path, "Партнер", A, "ИНН")
    assert result["places"][0]["property"]["state"] == "missing"
    assert "имена приёмника" in result["next"] and "project_id" in result["next"]
    assert "rules_trace с property=«ИНН»" in result["next"]


def test_rules_advice_ignores_references_to_a_sent_object(
    service: Kd2Service, tmp_path: Path
) -> None:
    path = save(tmp_path, message(partner(A, value("ИНН", "77")), invoice(B, owner(A))))
    result = service.message_read(path, "Партнер", A, "ИНН")
    assert result["references"]["items"][0]["property"]["state"] == "missing"
    assert result["places"][0]["property"]["state"] == "value" and "next" not in result


@pytest.mark.parametrize(
    "body,limit,advised",
    [
        ([invoice(B, owner(A))], 50, True),
        # Поле есть в первой ссылке, а повтор номером его не несёт.
        (
            [
                invoice(B, owner(A, value("ИНН", "77"), ' Нпп="5"')),
                invoice(C, prop("Владелец", CONTRACTOR, "<Нпп>5</Нпп>")),
            ],
            50,
            False,
        ),
        # Показана не вся страница или объект мог уйти без идентификатора.
        ([invoice(B, owner(A)), invoice(C, owner(A))], 1, False),
        ([invoice(B, owner(A)), partner(None)], 50, False),
        ([partner(A)], 50, True),
        ([partner(A, "<Своё/>")], 50, False),
    ],
)
def test_missing_advice_only_when_proven(
    service: Kd2Service, tmp_path: Path, body: list[str], limit: int, advised: bool
) -> None:
    path = save(tmp_path, message(*body))
    result = service.message_read(path, "Партнер", A, "ИНН", limit=limit)
    assert ("Реквизита" in result.get("next", "")) == advised


def test_rules_of_another_exchange_are_not_applied(service: Kd2Service, tmp_path: Path) -> None:
    pid = open_rules(service, tmp_path, _pks("1", "ИНН", "НалоговыйНомер"), uid(77))
    path = save(tmp_path, message(partner(A, value("НалоговыйНомер", "77"))))
    result = service.message_read(path, "Партнер", A, "ИНН", pid)
    assert result["places"][0]["property"]["state"] == "missing"
    assert result["translation"]["applied"] is False
    assert "не совпал" in result["warnings"][0]


def test_rules_without_the_object_rule(service: Kd2Service, tmp_path: Path) -> None:
    pid = open_rules(service, tmp_path, "")
    path = save(tmp_path, message(invoice(B, value("Номер", "5"))))
    result = service.message_read(path, "Счет", B, "Номер", pid)
    assert result["places"][0]["property"]["state"] == "value"
    assert result["warnings"] == [
        "В открытых правилах нет ПКО: Счет — для них ищется имя приёмника"
    ]


def test_rules_target_name_stays_usable(service: Kd2Service, tmp_path: Path) -> None:
    pid = open_rules(service, tmp_path, _pks("1", "ИНН", "НалоговыйНомер"))
    path = save(tmp_path, message(partner(A, value("НалоговыйНомер", "77"))))
    result = service.message_read(path, "Партнер", A, "НалоговыйНомер", pid)
    assert result["places"][0]["property"]["state"] == "value"
    assert result["translation"]["rules"][0]["note"] == "ПКС с таким именем источника нет"


def test_rules_several_targets_parameter_and_disabled(service: Kd2Service, tmp_path: Path) -> None:
    properties = (
        _pks("1", "ИНН", "Первый")
        + _pks("2", "ИНН", "Второй", disabled=True)
        + _pks("3", "ИНН", "", parameter="ИННПараметр")
        + _pks("4", "", "ИНН")
    )
    pid = open_rules(service, tmp_path, properties)
    body = value("Первый", "1") + (
        '<ЗначениеПараметра Имя="ИННПараметр"><Значение>3</Значение></ЗначениеПараметра>'
    )
    path = save(tmp_path, message(partner(A, body)))
    result = service.message_read(path, "Партнер", A, "ИНН", pid)
    names = result["translation"]["rules"][0]["names"]
    # Пустой источник исполнитель берёт у приёмника (БСП:11271): четвёртая ПКС — тоже «ИНН».
    assert [(n["name"], n["parameter"], n.get("disabled")) for n in names] == [
        ("Первый", False, None),
        ("Второй", False, True),
        ("ИННПараметр", True, None),
        ("ИНН", False, None),
    ]
    rows = result["places"][0]["property"]["found"]
    assert [(row["name"], row.get("parameter")) for row in rows] == [
        ("Первый", None),
        ("ИННПараметр", True),
    ]


def test_rules_table_and_plain_group(service: Kd2Service, tmp_path: Path) -> None:
    properties = kind_group(
        "ТабличнаяЧасть", "Товары", "Строки", _pks("1", "Кол", "Количество")
    ) + kind_group("Группа", "", "", _pks("2", "ИНН", "Номер"))
    pid = open_rules(service, tmp_path, properties)
    rows = table("Строки", value("Количество", "1"), value("Количество", None))
    path = save(tmp_path, message(partner(A, rows + value("Номер", "77"))))
    found = service.message_read(path, "Партнер", A, "Товары.Кол", pid)["places"][0]["property"]
    assert found["names"] == ["Строки.Количество"]
    assert found["found"][0]["states"] == {"value": 1, "empty": 1}
    plain = service.message_read(path, "Партнер", A, "ИНН", pid)["places"][0]["property"]
    assert plain["names"] == ["Номер"] and plain["state"] == "value"


def test_rules_translate_in_a_reference(service: Kd2Service, tmp_path: Path) -> None:
    """ПКО ссылки файл не называет: оно единственное на этот тип приёмника."""
    pid = open_rules(service, tmp_path, _pks("1", "ИНН", "НалоговыйНомер"))
    path = save(tmp_path, message(invoice(B, owner(A, value("НалоговыйНомер", "77")))))
    result = service.message_read(path, "Справочник.Партнеры", A, "ИНН", pid)
    assert result["references"]["items"][0]["property"]["state"] == "value"


# --- Сервер --------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_server_call_and_error_code(service: Kd2Service, tmp_path: Path) -> None:
    path = save(tmp_path, message(partner(A)))
    async with Client(create_server(service)) as client:
        args = {"path": path, "object": "Справочник.Партнеры", "ref": A}
        result = await client.call_tool("message_read", args)
        assert not result.is_error
        assert result.structured_content["form"] == "whole"
        broken = save(tmp_path, b"PK\x03\x04", "rules.zip")
        result = await client.call_tool("message_read", {"path": broken})
        assert result.is_error
        text = "".join(getattr(part, "text", "") for part in result.content)
        assert '"code": "message_format"' in text


def test_types_of_both_sides(service: Kd2Service, tmp_path: Path) -> None:
    path = save(tmp_path, message(invoice(B)))
    place = service.message_read(path, "Справочник.Договоры", B)["places"][0]
    assert (place["source_type"], place["target_type"]) == (INVOICE, CONTRACT)
