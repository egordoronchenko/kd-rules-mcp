"""`live_exchange_run` проверяет, что объект действительно лежит в выгруженном сообщении."""

import base64
from pathlib import Path

import pytest

from kd_rules_mcp.errors import LiveStageError
from kd_rules_mcp.kd2 import message as message_reader
from kd_rules_mcp.service import message as message_service
from tests.exchange_message import (
    invoice,
    link,
    message,
    owner,
    partner,
    prop,
    record,
    rules,
    uid,
)
from tests.test_live_tools import exchange_args, ok
from tests.test_live_tools import setup as setup

SOURCE, TARGET = "СправочникСсылка.Элемент", "СправочникСсылка.Позиция"
OWN = uid(1)
HEAD = rules(("Элемент", SOURCE, TARGET), ("Чужой", "СправочникСсылка.Другой", SOURCE))


def item(ref: str | None, rule: str = "Элемент", source: str = SOURCE, target: str = TARGET) -> str:
    return record(rule, source, target, ref)


def run(setup, data: bytes, **options) -> dict:
    """Прогон, в котором база-источник выгрузила именно эти байты."""
    service, source, _, _ = setup
    execute = source.execute

    def answer(code: str) -> str:
        if "ВыполнитьВыгрузкуДляУзла" in code:
            return ok({"message": base64.b64encode(data).decode()})
        return execute(code)

    source.execute = answer
    args = {**exchange_args(), "ref": OWN, **options}
    preview = service.live_exchange_run(**args)
    return service.live_exchange_run(
        **args, mode="apply", expected_preview_hash=preview["preview_hash"]
    )


def test_whole_object(setup) -> None:
    result = run(setup, message(item(OWN), head=HEAD))
    assert result["status"] == "OK" and "warnings" not in result
    assert result["message_object"] == {
        "form": "whole",
        "line": 4,
        "address": "/ФайлОбмена/Объект[1]",
        "rule": "Элемент",
        "source_type": SOURCE,
        "target_type": TARGET,
        "places_total": 1,
        "references_total": 0,
    }


def test_absent_object_keeps_the_result(setup) -> None:
    result = run(setup, message(item(uid(2)), head=HEAD))
    assert result["status"] == "OK"
    assert [row["stage"] for row in result["stages"]][-2:] == ["ВЫГРУЗКА", "ЗАГРУЗКА"]
    assert result["message_object"]["form"] == "absent"
    assert "ПВД" in result["warnings"][0] and "live_registration_check" in result["warnings"][0]


@pytest.mark.parametrize(
    "body,form",
    [
        ("", "absent"),
        (item(None), "uncertain"),
        (
            invoice(uid(3), owner(OWN).replace("Контрагенты", "Позиция")).replace(
                "СправочникСсылка.Партнеры", SOURCE
            ),
            "reference_only",
        ),
        (
            f'<УдалениеОбъекта ТипИсточника="{SOURCE}" ТипПриемника="{TARGET}"'
            f' УникальныйИдентификатор="{OWN}"/>',
            "deleted",
        ),
        # Объект другого типа источника грузится в одноимённый тип приёмника: это чужой объект.
        (item(OWN, "Чужой", "СправочникСсылка.Другой", SOURCE), "absent"),
    ],
)
def test_other_forms_warn(setup, body: str, form: str) -> None:
    result = run(setup, message(body, head=HEAD))
    assert result["status"] == "OK"
    assert result["message_object"]["form"] == form
    assert len(result["warnings"]) == 1


def test_load_failure_still_shows_the_object(setup) -> None:
    _, _, target, _ = setup
    target.fail = "load"
    with pytest.raises(LiveStageError) as caught:
        run(setup, message(item(OWN), head=HEAD))
    details = caught.value.details
    assert details["status"] == "ОШИБКА"
    assert details["message_object"]["form"] == "whole" and "warnings" not in details


def test_export_failure_has_no_message_object(setup) -> None:
    service, source, _, _ = setup
    source.fail = "registration"
    args = {**exchange_args(), "ref": OWN}
    preview = service.live_exchange_run(**args)
    with pytest.raises(LiveStageError) as caught:
        service.live_exchange_run(
            **args, mode="apply", expected_preview_hash=preview["preview_hash"]
        )
    assert "message_object" not in caught.value.details


@pytest.mark.parametrize("data", [b"", b"<message/>", b"\x00\x01", message(item(OWN))[:300]])
def test_unreadable_message_does_not_stop_the_run(setup, data: bytes) -> None:
    result = run(setup, data)
    assert result["status"] == "OK"
    assert result["message_object"]["form"] == "uncertain"
    assert result["message_object"]["reasons"]
    assert Path(result["message_path"]).read_bytes() == data


def test_reader_exception_does_not_stop_the_run(setup, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args):
        raise RuntimeError("сбой читателя")

    monkeypatch.setattr(message_service, "read_message", broken)
    result = run(setup, message(partner(OWN)))
    assert result["status"] == "OK"
    assert result["message_object"] == {
        "form": "uncertain",
        "reasons": [{"reason": "message_not_read", "message": "сбой читателя"}],
    }


def test_short_view_keeps_the_marks_of_shortened_data(
    setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Полное число списка и пометка неполного счёта доходят до ответа прогона."""
    codes = [(f"К{n}", SOURCE, TARGET) for n in range(30)]
    carrier = record("Чужой", "СправочникСсылка.Другой", SOURCE, uid(3), prop("Поле", TARGET, ""))
    inner = link(OWN, SOURCE, TARGET)
    body = carrier.replace("></Свойство></Объект>", f">{inner}</Свойство></Объект>")
    found = run(setup, message(body, head=rules(*codes)))["message_object"]
    assert found["form"] == "reference_only"
    assert (len(found["rules"]), found["rules_total"]) == (20, 30)
    assert "references_exact" not in found
    monkeypatch.setattr(message_reader, "_NUMBERS_LIMIT", 1)
    numbered = [record("Элемент", SOURCE, TARGET, OWN, number=n) for n in (1, 2)]
    pointers = [
        record("Чужой", "", "", uid(n + 3), prop("Поле", TARGET, f"<Нпп>{n}</Нпп>")) for n in (1, 2)
    ]
    found = run(setup, message(*numbered, *pointers, head=HEAD))["message_object"]
    assert found["form"] == "whole" and found["places_total"] == 2
    assert found["references_total"] == 1 and found["references_exact"] is False
