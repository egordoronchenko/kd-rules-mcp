"""Код тестовой записи: метка в том же вызове, откат, сверка, ни удаления, ни проведения."""

import re

import pytest

from kd_rules_mcp.live.codegen import record
from kd_rules_mcp.live.response import literal

REF = "a9e10001-0000-4000-8000-000000000003"
TRICKY = 'ТЕСТ "|;\r\n//Сообщить(1)'
NAME = {"Наименование": {"type": "Строка", "value": TRICKY}}
WRITING = ("Записать(", "УстановитьПометкуУдаления", "НачатьТранзакцию")


def write(object_name: str = "Справочник.Элемент", *, create: bool = False) -> str:
    return record.write_code(object_name, REF, "Наименование", "ТЕСТ", NAME, create=create)


def mark(object_name: str = "Справочник.Элемент") -> str:
    return record.mark_code(object_name, REF, "Наименование", "ТЕСТ")


KINDS = ("Справочник", "Документ", "ПланСчетов", "ПланВидовХарактеристик", "БизнесПроцесс")


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("create", [True, False])
def test_write_is_safe_for_every_kind(kind: str, create: bool) -> None:
    code = write(f"{kind}.Имя", create=create)
    assert "\n" not in code and "\r" not in code and "//" not in code
    assert literal(TRICKY) in code
    assert "Удалить(" not in code and "Проведение" not in code and "Загрузка" not in code
    # Порядок: транзакция, метка, запись, повторное чтение, сверка, фиксация.
    places = [
        code.index(text)
        for text in (
            "НачатьТранзакцию()",
            "у записи нет метки сценария",
            "Объект.Записать(",
            "Проверка = Ссылка.ПолучитьОбъект()",
            "в базе другое значение реквизита",
            "ЗафиксироватьТранзакцию()",
            "ОтменитьТранзакцию()",
        )
    ]
    assert places == sorted(places)
    assert code.count("Объект.Записать(") == 1
    assert ("Записать(РежимЗаписиДокумента.Запись)" in code) == (kind == "Документ")
    assert ("УстановитьСсылкуНового(Ссылка)" in code) == create
    # Существующая запись проверяется дважды: что в базе и что станет после правок.
    assert code.count("у записи нет метки сценария") == (1 if create else 2)
    assert ("Объект.Проведен" in code) == (kind == "Документ" and not create)
    assert ("Объект.Дата = ТекущаяДатаСеанса()" in code) == (
        create and kind in ("Документ", "БизнесПроцесс")
    )


def test_marker_is_checked_before_changes() -> None:
    code = write()
    assert code.index("у записи нет метки сценария") < code.index("= ЗначениеПравки;")


@pytest.mark.parametrize("kind", KINDS)
def test_mark_deletes_nothing(kind: str) -> None:
    code = mark(f"{kind}.Имя")
    assert "\n" not in code and "//" not in code and "Удалить(" not in code
    assert code.index("у записи нет метки сценария") < code.index("УстановитьПометкуУдаления(")
    nested = kind in ("Справочник", "ПланСчетов", "ПланВидовХарактеристик")
    assert ("УстановитьПометкуУдаления(Истина, Ложь)" in code) == nested
    assert code.index("пометка удаления не записана") < code.index("ЗафиксироватьТранзакцию()")


def test_reading_code_writes_nothing() -> None:
    codes = [
        record.describe_code("Справочник.Элемент", ["Наименование"], list(NAME.items())),
        record.select_code("Документ.Счет", ["Номер"], "Т.Номер = &Н", {"Н": TRICKY}, 20),
        record.marked_count_code("Справочник.Элемент", "Наименование", "ТЕСТ"),
    ]
    for code in codes:
        body = code.replace("ЗаписатьJSON(", "")
        assert all(word not in body for word in WRITING)
        assert "\n" not in code and "//" not in code
    assert "Т.Проведен КАК Проведен" in codes[1] and "Т.Номер КАК К0" in codes[1]
    assert re.search(r"ПОДСТРОКА\(Т\.Наименование, 1, 4\) = &Метка", codes[2])
