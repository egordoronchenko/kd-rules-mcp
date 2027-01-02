"""Прогноз направления ПКО после загрузки модуля менеджера в КД 3."""

from __future__ import annotations

from itertools import product
from pathlib import Path
from shutil import copytree

import pytest

from kd_rules_mcp.ed import kd3_loader
from kd_rules_mcp.ed.address import build_addresses
from kd_rules_mcp.ed.kd3_loader import loader_directions
from kd_rules_mcp.ed.reader import read_manager_text
from kd_rules_mcp.service import Kd2Service, Settings
from kd_rules_mcp.validation.ed_kd3 import CHECK, validate_kd3_loader

pytestmark = pytest.mark.usefixtures("connected_inputs")

LAYERS = Path(__file__).parent / "data" / "ed" / "layers"
LAYER_MODULE = "CommonModules/МенеджерДемо/Ext/Module.bsl"


def _pko(code: str, extra: str = "") -> str:
    return (
        f"Процедура ДобавитьПКО_{code}(ПравилаКонвертации)\n"
        "\tПравилоКонвертации = ОбменДаннымиXDTOСервер."
        "ИнициализироватьПравилоКонвертацииОбъекта(ПравилаКонвертации);\n"
        f'\tПравилоКонвертации.ИмяПКО = "{code}";\n'
        "\tПравилоКонвертации.ОбъектДанных = Метаданные.Справочники.Образец;\n"
        '\tПравилоКонвертации.ОбъектФормата = "Catalog.Sample";\n'
        f"{extra}"
        "КонецПроцедуры\n"
    )


def _module(fill: str, body: str) -> str:
    return (
        "Функция ВерсияФорматаМенеджераОбмена() Экспорт\n"
        '\tВозврат "2";\n'
        "КонецФункции\n"
        "Процедура ЗаполнитьПравилаКонвертацииОбъектов("
        "НаправлениеОбмена, ПравилаКонвертации) Экспорт\n"
        f"{fill}"
        "КонецПроцедуры\n"
        f"{body}"
    )


def _item(text: str, name: str):
    document = read_manager_text(text)
    return next(item for item in loader_directions(document) if item.pko.name == name)


def _report(text: str):
    document = read_manager_text(text)
    return validate_kd3_loader(document, build_addresses(document))


LONGER_FIRST = _module(
    '\tЕсли НаправлениеОбмена = "Отправка" Тогда\n'
    "\t\tДобавитьПКО_Документ_А_Отправка(ПравилаКонвертации);\n"
    "\tКонецЕсли;\n"
    '\tЕсли НаправлениеОбмена = "Получение" Тогда\n'
    "\t\tДобавитьПКО_Документ_А(ПравилаКонвертации);\n"
    "\tКонецЕсли;\n",
    _pko("Документ_А_Отправка") + _pko("Документ_А"),
)


def test_longer_send_name_first() -> None:
    item = _item(LONGER_FIRST, "Документ_А")
    assert item.loader == frozenset({"send"})
    assert item.model == frozenset({"receive"})
    assert item.lost == frozenset({"receive"})
    assert item.decided_line == 6
    assert item.call_line == 9
    assert "ДобавитьПКО_Документ_А_Отправка" in (item.decided_text or "")
    report = _report(LONGER_FIRST)
    issue = next(row for row in report.issues if row.address == "ПКО/Документ_А")
    assert issue.level.value == "info"
    assert issue.message.startswith("Если загружать модуль в КД 3:")
    assert "отправка" in issue.message and "получение" in issue.message
    assert "строке 6" in issue.message and "строке 9" in issue.message
    assert len(issue.message) <= 400


def test_exact_call_first() -> None:
    text = _module(
        '\tЕсли НаправлениеОбмена = "Получение" Тогда\n'
        "\t\tДобавитьПКО_Документ_А(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n"
        '\tЕсли НаправлениеОбмена = "Отправка" Тогда\n'
        "\t\tДобавитьПКО_Документ_А_Отправка(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n",
        _pko("Документ_А") + _pko("Документ_А_Отправка"),
    )
    item = _item(text, "Документ_А")
    assert item.loader == frozenset({"receive"})
    assert item.model == frozenset({"receive"})
    assert item.lost == frozenset()
    assert _report(text).issues == []


def test_same_branch_is_silent() -> None:
    text = _module(
        '\tЕсли НаправлениеОбмена = "Отправка" Тогда\n'
        "\t\tДобавитьПКО_Документ_А_Отправка(ПравилаКонвертации);\n"
        "\t\tДобавитьПКО_Документ_А(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n",
        _pko("Документ_А_Отправка") + _pko("Документ_А"),
    )
    item = _item(text, "Документ_А")
    assert item.loader == item.model == frozenset({"send"})
    assert item.lost == frozenset()
    assert _report(text).issues == []


def test_both_directions_lose_send() -> None:
    text = _module(
        '\tЕсли НаправлениеОбмена = "Получение" Тогда\n'
        "\t\tДобавитьПКО_Документ_А_Получение(ПравилаКонвертации);\n"
        "\t\tДобавитьПКО_Документ_А(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n"
        '\tЕсли НаправлениеОбмена = "Отправка" Тогда\n'
        "\t\tДобавитьПКО_Документ_А(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n",
        _pko("Документ_А_Получение") + _pko("Документ_А"),
    )
    item = _item(text, "Документ_А")
    assert item.model == frozenset({"send", "receive"})
    assert item.loader == frozenset({"receive"})
    assert item.lost == frozenset({"send"})
    issue = next(row for row in _report(text).issues if row.address == "ПКО/Документ_А")
    assert "потеряно «отправка»" in issue.message


def test_region_sets_direction() -> None:
    text = _module(
        '\tЕсли НаправлениеОбмена = "Получение" Тогда\n'
        "\t\tДобавитьПКО_Документ_А_Отправка(ПравилаКонвертации);\n"
        "\t\tДобавитьПКО_Документ_А(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n",
        "#Область Отправка\n"
        + _pko("Документ_А")
        + "#КонецОбласти\n"
        + _pko("Документ_А_Отправка"),
    )
    item = _item(text, "Документ_А")
    assert item.loader == frozenset({"send"})
    assert item.decided_region == "Отправка"
    assert item.decided_line is None
    assert item.lost == frozenset({"receive"})
    issue = next(row for row in _report(text).issues if row.address == "ПКО/Документ_А")
    assert "области «Отправка»" in issue.message


def test_unknown_guard_is_skipped() -> None:
    text = _module(
        "\tЕсли СвояПроверка() Тогда\n"
        "\t\tДобавитьПКО_Документ_А(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n",
        _pko("Документ_А"),
    )
    item = _item(text, "Документ_А")
    assert item.model is None
    assert item.model_reason == "направление в модуле неизвестно"
    report = _report(text)
    assert report.issues == []
    assert report.skipped[0].check == CHECK
    assert "Документ_А" in report.skipped[0].reason
    assert "неизвестно" in report.skipped[0].reason


def test_region_spaces_are_send_only() -> None:
    spaced = "#Область Отправка и получение\n" + _pko("А") + "#КонецОбласти\n"
    joined = "#Область ОтправкаИПолучение\n" + _pko("Б") + "#КонецОбласти\n"
    fill = "\tДобавитьПКО_А(ПравилаКонвертации);\n\tДобавитьПКО_Б(ПравилаКонвертации);\n"
    text = _module(fill, spaced + joined)
    assert _item(text, "А").loader == frozenset({"send"})
    assert _item(text, "Б").loader == frozenset({"send", "receive"})


def test_nested_regions_accumulate() -> None:
    text = _module(
        "\tДобавитьПКО_А(ПравилаКонвертации);\n",
        "#Область Отправка\n#Область ПКО_ЕстьПолучение\n"
        + _pko("А")
        + "#КонецОбласти\n#КонецОбласти\n",
    )
    item = _item(text, "А")
    assert item.loader == frozenset({"send", "receive"})
    assert item.lost == frozenset()


def test_service_region_sets_send() -> None:
    text = _module(
        "\tДобавитьПКО_А(ПравилаКонвертации);\n",
        "#Область ПКО_ТолькоОтправка\n" + _pko("А") + "#КонецОбласти\n",
    )
    item = _item(text, "А")
    assert item.loader == frozenset({"send"})
    assert item.decided_region == "ПКО_ТолькоОтправка"


def test_region_name_inside_procedure_continues() -> None:
    text = _module(
        '\tЕсли НаправлениеОбмена = "Получение" Тогда\n'
        "\t\tДобавитьПКО_Документ_А(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n",
        "#Область Получение\n#Область Документ_А\n"
        + _pko("Документ_А")
        + "#КонецОбласти\n#КонецОбласти\n",
    )
    item = _item(text, "Документ_А")
    assert item.loader == frozenset({"receive"})
    assert item.decided_region == "Получение"


def test_double_tab_comment_participates() -> None:
    text = _module(
        '\tЕсли НаправлениеОбмена = "Отправка" Тогда\n'
        "\t\t// ДобавитьПКО_Документ_А(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n"
        '\tЕсли НаправлениеОбмена = "Получение" Тогда\n'
        "\t\tДобавитьПКО_Документ_А(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n",
        _pko("Документ_А"),
    )
    item = _item(text, "Документ_А")
    assert item.loader == frozenset({"send"})
    assert item.lost == frozenset({"receive"})
    assert item.decided_line == 6


def test_single_tab_comment_is_ignored() -> None:
    text = _module(
        '\tЕсли НаправлениеОбмена = "Отправка" Тогда\n'
        "\t// ДобавитьПКО_Документ_А(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n"
        '\tЕсли НаправлениеОбмена = "Получение" Тогда\n'
        "\t\tДобавитьПКО_Документ_А(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n",
        _pko("Документ_А"),
    )
    item = _item(text, "Документ_А")
    assert item.loader == frozenset({"receive"})
    assert item.lost == frozenset()


def test_direction_assignment_without_branch_is_both() -> None:
    text = _module(
        "\tНаправлениеОбмена = КомпонентыОбмена.НаправлениеОбмена;\n"
        "\tДобавитьПКО_А(ПравилаКонвертации);\n",
        _pko("А"),
    )
    item = _item(text, "А")
    assert item.loader == frozenset({"send", "receive"})
    assert item.lost == frozenset()


def test_call_after_endif_is_both() -> None:
    text = _module(
        '\tЕсли НаправлениеОбмена = "Отправка" Тогда\n'
        "\tКонецЕсли;\n"
        "\tДобавитьПКО_А(ПравилаКонвертации);\n",
        _pko("А"),
    )
    assert _item(text, "А").loader == frozenset({"send", "receive"})


def test_call_in_other_case_is_not_exported() -> None:
    text = _module(
        '\tЕсли НаправлениеОбмена = "Отправка" Тогда\n'
        "\t\tДобавитьПКО_а(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n",
        _pko("А"),
    )
    item = _item(text, "А")
    assert item.loader == frozenset()
    assert item.not_exported
    assert item.lost == frozenset({"send"})
    assert "правило не будет выгружено" in _report(text).issues[0].message


def test_two_exact_calls_keep_first_branch() -> None:
    text = _module(
        '\tЕсли НаправлениеОбмена = "Отправка" Тогда\n'
        "\t\tДобавитьПКО_А(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n"
        '\tЕсли НаправлениеОбмена = "Получение" Тогда\n'
        "\t\tДобавитьПКО_А(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n",
        _pko("А"),
    )
    item = _item(text, "А")
    assert item.model == frozenset({"send", "receive"})
    assert item.loader == frozenset({"send"})
    assert item.lost == frozenset({"receive"})
    assert (item.decided_line, item.call_line) == (6, 9)
    message = _report(text).issues[0].message
    assert "по строке 6" in message and "точный вызов на строке 9" in message


def test_missing_fill_procedure_is_unknown() -> None:
    text = (
        "Процедура ЗаполнитьПравилаОбработкиДанных("
        "НаправлениеОбмена, ПравилаОбработкиДанных) Экспорт\n"
        "КонецПроцедуры\n" + _pko("А")
    )
    item = _item(text, "А")
    assert item.loader is None
    assert item.loader_reason == "нет процедуры ЗаполнитьПравилаКонвертацииОбъектов"
    assert _report(text).issues == []
    assert _report(text).skipped == []


def test_fill_below_pko_is_the_first_one() -> None:
    """Загрузчик заранее запоминает первую подходящую процедуру модуля (:514-521)."""
    text = _pko("А") + (
        "Процедура ЗаполнитьПравилаКонвертацииОбъектов("
        "НаправлениеОбмена, ПравилаКонвертации) Экспорт\n"
        '\tЕсли НаправлениеОбмена = "Отправка" Тогда\n'
        "\t\tДобавитьПКО_А_Отправка(ПравилаКонвертации);\n"
        '\tИначеЕсли НаправлениеОбмена = "Получение" Тогда\n'
        "\t\tДобавитьПКО_А(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n"
        "КонецПроцедуры\n" + _pko("А_Отправка")
    )
    item = _item(text, "А")
    assert item.loader == frozenset({"send"})
    assert item.lost == frozenset({"receive"})


LONG = "Документ_НачислениеОценочныхОбязательствПоОтпускам_Отправка"
SEND_LONG = (
    '\tЕсли НаправлениеОбмена = "Отправка" Тогда\n'
    f"\t\tДобавитьПКО_{LONG}(ПравилаКонвертации);\n"
    "\tКонецЕсли;\n"
)
SEND_HANDLER = f"Процедура ПКО_{LONG}_ПриОтправкеДанных()\nКонецПроцедуры\n"


def test_long_code_is_cut_and_rule_is_not_exported() -> None:
    """Подтверждено кругом через КД 3 3.1.6.18: код обрезан до 50 знаков, правило потеряно."""
    text = _module(SEND_LONG, _pko(LONG) + SEND_HANDLER)
    item = _item(text, LONG)
    assert item.loader == frozenset() and item.not_exported
    assert item.cut_code == LONG[:50]
    assert item.lost_routines == (f"ДобавитьПКО_{LONG}", f"ПКО_{LONG}_ПриОтправкеДанных")
    message = _report(text).issues[0].message
    assert "не будет выгружено" in message and f"«{LONG[:50]}»" in message
    assert len(message) <= 400
    exact = _module(SEND_LONG.replace(LONG, LONG[:50]), _pko(LONG[:50]))
    assert _report(exact).issues == []


def test_long_code_in_region_keeps_direction_but_loses_name() -> None:
    region = "#Область Отправка\n" + _pko(LONG) + SEND_HANDLER + "#КонецОбласти\n"
    text = _module(SEND_LONG, region)
    item = _item(text, LONG)
    assert item.loader == frozenset({"send"}) and item.lost == frozenset()
    assert item.lost_routines == (f"ДобавитьПКО_{LONG}", f"ПКО_{LONG}_ПриОтправкеДанных")
    message = _report(text).issues[0].message
    assert "направление прежнее" in message and "не будет выгружено" not in message
    assert f"запомнит «{LONG[:50]}»" in message and "не найдёт" in message
    assert "обработчики" in message


def test_equal_cut_codes_are_unknown() -> None:
    text = _module(SEND_LONG, _pko(LONG) + _pko(LONG[:50] + "_Б"))
    assert _item(text, LONG).loader is None
    assert f"под кодом «{LONG[:50]}»" in _report(text).skipped[0].reason
    short = _received("", "", "ДобавитьПКО_А") + _pko("А")
    assert "под кодом «А»" in _report(short).skipped[0].reason


def test_wider_direction_is_reported() -> None:
    """Вложенное КонецЕсли сбрасывает направление (:2364-2365)."""
    text = _module(
        '\tЕсли НаправлениеОбмена = "Отправка" Тогда\n'
        "\t\tЕсли Истина Тогда\n"
        "\t\tКонецЕсли;\n"
        "\t\tДобавитьПКО_А(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n",
        _pko("А"),
    )
    item = _item(text, "А")
    assert item.model == frozenset({"send"})
    assert item.loader == frozenset({"send", "receive"})
    assert item.gained == frozenset({"receive"})
    assert "лишнее «получение»" in _report(text).issues[0].message


def test_own_handler_binding_is_named_as_lost() -> None:
    text = LONGER_FIRST.replace(
        _pko("Документ_А"),
        _pko("Документ_А", '\tПравилоКонвертации.ПриКонвертацииДанныхXDTO = "Свой";\n'),
    )
    message = _report(text).issues[0].message
    assert "привязка ПриКонвертацииДанныхXDTO к Свой" in message
    assert "у правила нет" not in message


def test_algorithm_borders_are_substrings() -> None:
    """Начало — подстрока с учётом регистра, конец — один раз (:2160-2207, 2331-2333)."""
    fill = "\tДобавитьПКО_А(ПравилаКонвертации);\n"
    for opening in ("// АЛГОРИТМЫ\n", "#Область Алгоритмы_общие\n"):
        closing = "#КонецОбласти\n" if opening.startswith("#") else ""
        assert _item(_module(fill, opening + _pko("А") + closing), "А").loader is None
    lower = _module(fill, "#Область алгоритмы\n" + _pko("А") + "#КонецОбласти\n")
    assert _item(lower, "А").loader == frozenset({"send", "receive"})
    own = "Процедура Своя()\nКонецПроцедуры\n"
    block = "#Область Алгоритмы\n{}#КонецОбласти\n"
    second = _module(fill, block.format(own) + block.format(_pko("А")))
    assert _item(second, "А").loader == frozenset({"send", "receive"})


def test_builtin_after_load_is_lost_but_algorithm_ref_remains() -> None:
    fill = (
        '\tЕсли НаправлениеОбмена = "Отправка" Тогда\n'
        "\t\tДобавитьПКО_А_Отправка(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n"
        '\tЕсли НаправлениеОбмена = "Получение" Тогда\n'
        "\t\tДобавитьПКО_А(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n"
    )
    handlers = (
        "Процедура ПКО_А_ПриКонвертацииДанныхXDTO()\nКонецПроцедуры\n"
        "Процедура ПКО_А_ПередЗаписьюПолученныхДанных()\nКонецПроцедуры\n"
        "Процедура ПКО_А_ПослеЗагрузкиВсехДанных()\nКонецПроцедуры\n"
    )
    builtin = _module(
        fill,
        _pko("А_Отправка")
        + _pko(
            "А",
            '\tПравилоКонвертации.ПослеЗагрузкиВсехДанных = "ПКО_А_ПослеЗагрузкиВсехДанных";\n',
        )
        + handlers,
    )
    item = _item(builtin, "А")
    assert "ПКО_А_ПриКонвертацииДанныхXDTO" in item.lost_routines
    assert "ПКО_А_ПередЗаписьюПолученныхДанных" in item.lost_routines
    assert "ПКО_А_ПослеЗагрузкиВсехДанных" in item.lost_routines
    assert item.lost_after_load_ref is None

    algorithm = _module(
        fill,
        _pko("А_Отправка")
        + _pko("А", '\tПравилоКонвертации.ПослеЗагрузкиВсехДанных = "СвойАлгоритм";\n')
        + "Процедура ПКО_А_ПриКонвертацииДанныхXDTO()\nКонецПроцедуры\n"
        + "#Область Алгоритмы\nПроцедура СвойАлгоритм()\nКонецПроцедуры\n#КонецОбласти\n",
    )
    other = _item(algorithm, "А")
    assert "СвойАлгоритм" not in other.lost_routines
    assert other.lost_after_load_ref == "СвойАлгоритм"
    message = next(row.message for row in _report(algorithm).issues if row.address == "ПКО/А")
    assert "ПослеЗагрузкиВсехДанных" in message


def test_codes_x_and_x_send_do_not_share_handlers() -> None:
    text = _module(
        '\tЕсли НаправлениеОбмена = "Отправка" Тогда\n'
        "\t\tДобавитьПКО_X_Отправка(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n"
        '\tЕсли НаправлениеОбмена = "Получение" Тогда\n'
        "\t\tДобавитьПКО_X(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n",
        _pko("X_Отправка")
        + _pko("X")
        + "Процедура ПКО_X_Отправка_ПриОтправкеДанных()\nКонецПроцедуры\n"
        + "Процедура ПКО_X_ПриКонвертацииДанныхXDTO()\nКонецПроцедуры\n",
    )
    item = _item(text, "X")
    assert item.lost_routines == ("ПКО_X_ПриКонвертацииДанныхXDTO",)
    send = _item(text, "X_Отправка")
    assert send.lost == frozenset()
    assert send.lost_routines == ()


def test_crlf_module_keeps_same_decision() -> None:
    item = _item(LONGER_FIRST.replace("\n", "\r\n"), "Документ_А")
    assert item.loader == frozenset({"send"})
    assert item.lost == frozenset({"receive"})
    assert item.decided_line == 6
    assert item.call_line == 9


def test_pko_inside_algorithms_is_unknown() -> None:
    text = _module(
        "\tДобавитьПКО_А(ПравилаКонвертации);\n",
        "#Область Алгоритмы\n" + _pko("А") + "#КонецОбласти\n",
    )
    item = _item(text, "А")
    assert item.loader is None
    assert item.loader_reason == "загрузчик примет ПКО за алгоритм"


def test_validate_service_plain_layered_and_skip(tmp_path: Path) -> None:
    service = Kd2Service(Settings(cache_dir=tmp_path / "cache", workspace=tmp_path / "workspace"))
    path = tmp_path / "module.bsl"
    path.write_text(LONGER_FIRST, encoding="utf-8")
    opened = service.ed_open(path=str(path))
    checked = service.ed_validate(opened["project_id"], check_prefix=CHECK)
    assert checked["issues"]["total"] == 1
    issue = checked["issues"]["items"][0]
    assert issue["level"] == "info" and issue["check"] == CHECK
    full = service.ed_validate(opened["project_id"])
    assert any(item["check"] == CHECK for item in full["issues"]["items"])
    assert all(
        item["level"] != "ошибка" or item["check"] != CHECK for item in full["issues"]["items"]
    )

    unknown = tmp_path / "unknown.bsl"
    unknown.write_text(
        _module(
            "\tЕсли СвояПроверка() Тогда\n"
            "\t\tДобавитьПКО_Документ_А(ПравилаКонвертации);\n"
            "\tКонецЕсли;\n",
            _pko("Документ_А"),
        ),
        encoding="utf-8",
    )
    skipped = service.ed_validate(
        service.ed_open(path=str(unknown))["project_id"], section="skipped", check_prefix=CHECK
    )
    assert skipped["skipped"]["total"] >= 1
    assert any(CHECK in row["check"] for row in skipped["skipped"]["items"])

    root = tmp_path / "kits"
    copytree(LAYERS, root)
    base = (root / "base" / LAYER_MODULE).read_text(encoding="utf-8")
    patched = base.replace(
        "Процедура ЗаполнитьПравилаКонвертацииОбъектов("
        "НаправлениеОбмена, ПравилаКонвертации) Экспорт\n"
        "    ДобавитьПКО_Товар(ПравилаКонвертации);\n"
        "КонецПроцедуры\n",
        "Процедура ЗаполнитьПравилаКонвертацииОбъектов("
        "НаправлениеОбмена, ПравилаКонвертации) Экспорт\n"
        '    Если НаправлениеОбмена = "Отправка" Тогда\n'
        "        ДобавитьПКО_ТоварЛишний(ПравилаКонвертации);\n"
        "    КонецЕсли;\n"
        '    Если НаправлениеОбмена = "Получение" Тогда\n'
        "        ДобавитьПКО_Товар(ПравилаКонвертации);\n"
        "    КонецЕсли;\n"
        "КонецПроцедуры\n"
        "Процедура ДобавитьПКО_ТоварЛишний(ПравилаКонвертации)\n"
        "    ПравилоКонвертации = ОбменДаннымиXDTOСервер."
        "ИнициализироватьПравилоКонвертацииОбъекта(ПравилаКонвертации);\n"
        '    ПравилоКонвертации.ИмяПКО = "ТоварЛишний";\n'
        "    ПравилоКонвертации.ОбъектДанных = Метаданные.Справочники.Товары;\n"
        '    ПравилоКонвертации.ОбъектФормата = "Catalog.Product";\n'
        "КонецПроцедуры\n",
    )
    assert patched != base
    (root / "base" / LAYER_MODULE).write_text(patched, encoding="utf-8")
    layered = service.ed_open(
        path=str(root / "base" / LAYER_MODULE),
        configuration_path=str(root / "base"),
        extensions=[str(root / "b")],
    )
    layered_report = service.ed_validate(layered["project_id"], check_prefix=CHECK)
    assert layered_report["issues"]["total"] >= 1
    assert layered_report["issues"]["items"][0]["level"] == "info"
    assert "Товар" in layered_report["issues"]["items"][0]["address"]


def test_uncalled_rule_is_silent_but_its_procedures_are_lost() -> None:
    """Невызванное ПКО генератор не выводит; похожий вызов даёт ему чужое направление."""
    handlers = "".join(
        f"Процедура ПКО_{code}_{event}()\nКонецПроцедуры\n"
        for code in ("А", "Б")
        for event in ("ПриОтправкеДанных", "ПриКонвертацииДанныхXDTO")
    )
    text = _module(
        '\tЕсли НаправлениеОбмена = "Отправка" Тогда\n'
        "\t\tДобавитьПКО_Б_Отправка(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n",
        _pko("А") + _pko("Б") + _pko("Б_Отправка") + handlers,
    )
    assert _item(text, "А").lost_routines == (
        "ДобавитьПКО_А",
        "ПКО_А_ПриОтправкеДанных",
        "ПКО_А_ПриКонвертацииДанныхXDTO",
    )
    assert _item(text, "Б").lost_routines == ("ПКО_Б_ПриКонвертацииДанныхXDTO",)
    report = _report(text)
    assert report.issues == [] and report.skipped == []


def _received(open_line: str, close_line: str, code: str = "А") -> str:
    handler = f"ПКО_{code}_ПриКонвертацииДанныхXDTO"
    return _module(
        '\tЕсли НаправлениеОбмена = "Получение" Тогда\n'
        f"\t\tДобавитьПКО_{code}(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n",
        f"{open_line}\n"
        + _pko(code, f'\tПравилоКонвертации.ПриКонвертацииДанныхXDTO = "{handler}";\n')
        + f"{close_line}\nПроцедура {handler}(ДанныеXDTO, ПолученныеДанные, КомпонентыОбмена)\n"
        "\tА = 1;\nКонецПроцедуры\n",
    )


def test_commented_region_decides_direction() -> None:
    """Загрузчик ищет «#Область» подстрокой, и комментарий её открывает (…:2191-2200)."""
    text = _received("// #Область Отправка", "// #КонецОбласти")
    item = _item(text, "А")
    assert item.loader == frozenset({"send"})
    assert item.lost == frozenset({"receive"})
    assert item.lost_routines == ("ПКО_А_ПриКонвертацииДанныхXDTO",)
    assert "по области" in _report(text).issues[0].message


def test_region_in_other_case_is_not_seen() -> None:
    text = _received("#область Отправка", "#конецобласти")
    item = _item(text, "А")
    assert item.loader == frozenset({"receive"})
    assert item.lost_routines == ()
    assert _report(text).issues == []


def test_region_end_without_start_breaks_loading() -> None:
    text = _received("#область Отправка", "#КонецОбласти")
    assert _item(text, "А").loader is None
    report = _report(text)
    assert report.issues == []
    assert "загрузка прервётся" in report.skipped[0].reason
    # Без вызовов и без ПКО модуль прерывается так же.
    for module in (
        _module("", "// #КонецОбласти\n" + _pko("А")),
        _module("", "// #КонецОбласти\n"),
    ):
        assert "загрузка прервётся" in _report(module).skipped[0].reason


def test_repeated_prefix_in_code_loses_rule() -> None:
    """Из имени процедуры удаляются все «ДобавитьПКО_» (…:940-941), а ищется точное имя."""
    text = _received("", "", "ДобавитьПКО_А")
    item = _item(text, "ДобавитьПКО_А")
    assert item.cut_code == "А"
    assert item.not_exported
    assert set(item.lost_routines) == {
        "ДобавитьПКО_ДобавитьПКО_А",
        "ПКО_ДобавитьПКО_А_ПриКонвертацииДанныхXDTO",
    }
    message = _report(text).issues[0].message
    assert "содержит «ДобавитьПКО_»" in message
    assert "не будет выгружено" in message and "запомнит «А»" in message
    assert "не найдёт" in message and "обработчики" in message


@pytest.mark.parametrize(
    ("code", "stored", "why"),
    [
        ("А_ПриОтправкеДанных", "витьПКО_А", "«_ПриОтправкеДанных»"),
        ("ПриОтправкеДанныхА", "витьПКОА", "«_ПриОтправкеДанных»"),
        ("А_ПередЗаписьюПолученныхДанных", "витьПКО_А", "«_ПередЗаписьюПолученныхДанных»"),
        ("А_ВыборкаДанных", "витьПКО_А_ВыборкаДанных", "«_ВыборкаДанных»"),
        ("ДобавитьПОД_А", None, "не появится"),
    ],
)
def test_service_part_in_code_loses_rule(code: str, stored: str | None, why: str) -> None:
    """Имя процедуры разбирается подстроками: ПКО уходит в чужую ветку (…:898-943)."""
    text = _received("", "", code)
    item = _item(text, code)
    assert item.cut_code == stored
    assert item.not_exported
    assert set(item.lost_routines) == {
        f"ДобавитьПКО_{code}",
        f"ПКО_{code}_ПриКонвертацииДанныхXDTO",
    }
    message = _report(text).issues[0].message
    assert why in message and "не будет выгружено" in message
    assert stored is None or f"запомнит «{stored}»" in message


def test_event_word_without_underscore_is_ordinary_code() -> None:
    text = _received("", "", "ДокументПриОтправкеДанных")
    assert _item(text, "ДокументПриОтправкеДанных").code_problem is None
    assert _report(text).issues == []


_PKO_EVENTS = (
    "_ПриОтправкеДанных",
    "_ПриПолученииЗапросаВыгрузкиОбъекта",
    "_ПриУдаленииОбъектаИБ",
    "_ПослеКонвертацииОбъекта",
    "_ПриКонвертацииДанныхXDTO",
    "_ПослеЗагрузкиВсехДанных",
    "_ПередЗаписьюПолученныхДанных",
)


def _parsed(name: str) -> tuple[str, str]:
    """Вид и имя, как в `ОпределитьИмяОбъектаМетаданных` (3.1.6.18, ManagerModule.bsl:890-943)."""
    tail = name[4:]
    if name.startswith("ПОД_") or "ДобавитьПОД_" in name:
        for part in ("_ПриОбработке", "_ВыборкаДанных"):
            if part in name:
                return "ПОД", tail.replace(part, "")
        return "ПОД", name.replace("ДобавитьПОД_", "") if "ДобавитьПОД_" in name else tail
    if name.startswith("ПКО_") or "ДобавитьПКО_" in name:
        for part in _PKO_EVENTS:
            if part in name:
                return "ПКО", tail.replace(part, "")
        if "_ВыборкаДанных" in name:
            return "ПКО", tail
        return "ПКО", name.replace("ДобавитьПКО_", "") if "ДобавитьПКО_" in name else tail
    return "", ""


def test_every_name_is_read_as_loader_does() -> None:
    """Правило возвращается под своим именем, только если так его прочтёт сам загрузчик."""
    bits = ("", "А", "ПКО_", "ПОД_", "ДобавитьПКО_", "ДобавитьПОД_", "добавитьпко_")
    bits += ("_ПриОбработке", "_ВыборкаДанных", "_приотправкеданных", "Я" * 50, "Я" * 140)
    for parts in product((*bits, *_PKO_EVENTS), repeat=3):
        name = "".join(parts)
        if not name:
            continue
        for prefix in ("ДобавитьПКО_", "добавитьпко_"):
            kind, code = _parsed(prefix + name)
            stored = code[:50] if kind == "ПКО" and prefix == "ДобавитьПКО_" else None
            got, problem = kd3_loader._stored_code(prefix + name)
            assert got == stored and (problem is None) == (stored == name), prefix + name
            if problem is None:
                events = (_parsed(f"ПКО_{name}{event}") for event in _PKO_EVENTS)
                assert set(events) == {("ПКО", name)}, name
        for prefix in ("ДобавитьПОД_", "добавитьпод_"):
            kind, title = _parsed(prefix + name)
            kept = kind == "ПОД" and title == name and len(title) <= 150
            kept = kept and prefix == "ДобавитьПОД_"
            assert (kd3_loader.lost_pod_reason(prefix + name) is None) == kept, prefix + name


_LONG = "Я" * 50


@pytest.mark.parametrize(
    ("rules", "algorithms", "repeated"),
    [
        (("А", "Б"), (), ()),
        ((_LONG + "1", _LONG + "2"), (), (0, 1)),
        ((_LONG + "1", _LONG + "2", "А"), (), (0, 1)),
        ((_LONG + "1", _LONG + "2", _LONG), (), (0, 1, 2)),
        ((_LONG + "1", _LONG.lower() + "2"), (), (0, 1)),
        (("Х", "ДобавитьПКО_х"), (), (0, 1)),
        (("Х",), ("ДобавитьПКО_х",), ()),
        ((_LONG + "1",), (_LONG + "2",), ()),
        ((_LONG + "1", _LONG + "2"), (_LONG + "3",), (0, 1)),
    ],
)
def test_repeated_code_counts_only_real_rules(
    rules: tuple[str, ...], algorithms: tuple[str, ...], repeated: tuple[int, ...]
) -> None:
    """Алгоритм вторым ПКО не станет: его узнают раньше имени (ManagerModule.bsl:894-898)."""
    calls = "".join(f"\tДобавитьПКО_{name}(ПравилаКонвертации);\n" for name in rules)
    body = "".join(map(_pko, rules))
    body += f"#Область Алгоритмы\n{''.join(map(_pko, algorithms))}#КонецОбласти\n"
    items = loader_directions(read_manager_text(_module(calls, body)))
    reasons = [item.loader_reason or "" for item in items]
    found = tuple(i for i, reason in enumerate(reasons) if "больше одного ПКО" in reason)
    assert found == repeated
    marked = ["загрузчик примет ПКО за алгоритм"] * len(algorithms)
    assert reasons[len(rules) :] == marked
