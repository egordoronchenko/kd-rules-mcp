"""Текст ошибки обмена: что показано, что пропущено, что объявлено непоказанным.

Таблица — раздел 12 протокола `2027-01-02-complaint-data-profile`.
"""

from itertools import product

import pytest

from kd_rules_mcp.live.log_text import parse_record, read_message, refusal

MARK = "МАРКЕР"


def field(name: str, value: str = "", *, width: int = 22) -> str:
    """Строка поля, как её пишет исполнитель (БСП381:4681)."""
    return f"\t{name.ljust(width)} =  {value}"


def record(*fields: tuple[str, str], title: str = "Ошибка в обработчике") -> str:
    return "\n".join([title, *(field(*item) for item in fields)])


# Вид записей песочницы (порядок полей — БСП381:4508–4533), имена и значения заменены.
HANDLER = (
    record(
        ("ИмяПКО", "Контрагенты"),
        ("ТипОбъекта", "Контрагент"),
        ("Значение", "7701234567"),
        ("Объект", "ООО Ромашка"),
        ("Обработчик", "ПередЗагрузкойОбъекта"),
        ("ОписаниеОшибки", "{Обработка.Х.Модуль(12)}: Метод объекта не обнаружен (Найти)"),
        ("ПозицияМодуля", "{(1)}:ОбъектМетода.ПКО(Параметры[0])"),
        title="Ошибка в обработчике события ПередЗагрузкойОбъекта",
    )
    + "\n{ОбщийМодуль.ОбщегоНазначения.Модуль(6421)}:Выполнить(СтрокаВызова);\n\n"
    + "[ОшибкаВоВремяВыполненияВстроенногоЯзыка, ОшибкаИспользованияВстроенногоЯзыка]\n"
    + "\n".join([field("Текст", "Пароль = 123;"), field("КСообщенияОбОшибках", "22")])
    + "\n{Обработка.Х.МодульОбъекта(4833)}:ВызватьИсключение СтрокаСообщения;"
)


def test_record_is_parsed_without_values_stack_and_code():
    assert parse_record(HANDLER) == {
        "title": "Ошибка в обработчике события ПередЗагрузкойОбъекта",
        "code": "22",
        "ИмяПКО": "Контрагенты",
        "Обработчик": "ПередЗагрузкойОбъекта",
        "ТипОбъекта": "Контрагент",
        "Объект": "ООО Ромашка",
        "reason": "Метод объекта не обнаружен (Найти)",
        "withheld": 1,  # «Текст» пишет исполнитель, и код в нём — не на своём месте
        "length": len(HANDLER),
    }


@pytest.mark.parametrize("inside", [True, False])
def test_nested_record_shows_every_level(inside):
    """Вложенная запись стоит в описании ошибки либо после «по причине:»."""
    inner = record(
        ("ИмяПКО", "Договоры"), ("Обработчик", "ПриЗагрузке"), ("ОписаниеОшибки", "Нет прав")
    )
    if inside:
        text = record(("ИмяПКО", "Контрагенты"), ("ОписаниеОшибки", "{Модуль(1)}: Сбой записи"))
        text += f"\n{inner}\n" + field("ПозицияМодуля", "{(1)}:А();")
    else:
        text = f"{HANDLER}\nпо причине:\n{{Модуль(2)}}: {inner}"
    found = parse_record(text)
    assert found["nested"] is True and found.get("withheld", 0) == (0 if inside else 1)
    assert found["ИмяПКО"] == ["Контрагенты", "Договоры"]
    assert found["reason"][-1] == "Нет прав"


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ('Ошибка проверки\nПоле "ИНН" не заполнено', 'Ошибка проверки; Поле "ИНН" не заполнено'),
        # Позиция у первой строки — ещё не стек: продолжение сообщения не теряется.
        (
            '{Модуль(1)}: Ошибка записи\nПоле "ИНН" не заполнено\n{Модуль(2)}:А();',
            'Ошибка записи; Поле "ИНН" не заполнено',
        ),
        ("\n  \nЭлемент не выбран!", "Элемент не выбран!"),
        ("Сбой\n{ОбщийМодуль.Х.Модуль(1)}:Секрет = 1;", "Сбой"),
        ("{М(1)}: Сбой\n{М(2)}:А();\n{М(3)}: Нет прав", "Сбой; Нет прав"),
        # Список реквизитов обработчика, а не категория платформы: та стоит после стека.
        ("{М(1)}: Не заполнены:\n[ИНН]\n[КПП]", "Не заполнены:; [ИНН]; [КПП]"),
        ("{ОбщийМодуль.Х.Модуль(1)}: Сбой", "Сбой"),
        ("Вызов (Выполнить): {(1, 121)}: Ожидается имя", "Вызов (Выполнить): Ожидается имя"),
        ("{(1, 5)}: Ожидается выражение\nА = <<?>>Б;", "Ожидается выражение"),
        ("{М(1)}: Сбой\n{М(2)}:А();\nпо причине:\n{М(3)}: Нет прав", "Сбой; Нет прав"),
        ("Сбой\n{М(1)}:А();\n\n[ОшибкаДоступа, ОшибкаСети]", "Сбой"),
        ("Завершение: сбой;\nОбъектов: 0", "Завершение: сбой;; Объектов: 0"),
        ("Попытка изменения данных", "Попытка изменения данных"),
        (r"Нет файла C:\Users\x.xml' и \\srv\share\y", "Нет файла <путь>' и <путь>"),
        # Шаблон исполнителя, имя файла без кавычек (БСП381:4577–4581, БСП343:4246).
        (
            r"Ошибка записи в файл: C:\exchange\protocol.txt. Описание ошибки: Доступ запрещен",
            "Ошибка записи в файл: <путь> Описание ошибки: Доступ запрещен",
        ),
        ("Нет файла /data/private/МАРКЕР", "Нет файла <путь>"),
        ("Адрес https://u:p@host/МАРКЕР не ответил", "Адрес <путь> не ответил"),
        ("Пароль: «МАРКЕР» не подошёл", "Пароль: <скрыто> не подошёл"),
        ("Деление 1/2 и/или 3/4/5", "Деление 1/2 и/или 3/4/5"),
    ],
)
def test_message_is_kept(text, shown):
    assert parse_record(text)["title"] == shown
    assert parse_record(text).get("withheld", 0) == (1 if "<<?>>" in text else 0)


@pytest.mark.parametrize(
    "code",
    [
        'Объект.ИНН = "МАРКЕР"',
        "ЗаполнитьРеквизит(МАРКЕР);",
        "Если Объект.МАРКЕР",
        "Если Истина Тогда",
        "Для Каждого МАРКЕР Из Список Цикл",
        "Возврат МАРКЕР",
        "ВызватьИсключение МАРКЕР",
        "Попытка",
        "КонецЕсли",
        "МАРКЕР;",
        "| МАРКЕР КАК Имя",
        '"МАРКЕР",',
        "// МАРКЕР",
        "А <<?>>МАРКЕР",
        "ВЫБРАТЬ МАРКЕР",
        "\tЗначение = МАРКЕР",
        "\tЗначение                =  МАРКЕР",  # не той ширины
    ],
)
@pytest.mark.parametrize("before", ["", "Сообщение\n", "{Модуль(1)}: ", "{Модуль(1)}: Сбой\n"])
def test_code_is_withheld_with_everything_after_it(code, before):
    text = f"{before}{code}\nМАРКЕР строкой ниже"
    shown, withheld = read_message(text)
    assert MARK not in "".join(shown) and withheld == 2
    found = parse_record(text)
    assert MARK not in str(found) and found["withheld"] == 2
    assert ("parsed" in found) is (not shown)


LINES = {
    "message": "{Модуль(1)}: Сбой %d",
    "stack": "{Модуль(1)}:Вызов(МАРКЕР);",
    "prose": "Фраза %d",
    "code": "А = МАРКЕР %d",
    "cause": "по причине:",
    "category": "[ОшибкаДоступа]",
}


def test_every_order_of_lines():
    """Ожидания — по таблице: ни кода, ни потерянной молча фразы."""
    for kinds in product(LINES, repeat=5):
        text = "\n".join(
            LINES[kind] % n if "%d" in LINES[kind] else LINES[kind] for n, kind in enumerate(kinds)
        )
        expected, doubtful = [], 0
        for block in _blocks(kinds):
            stack = bool(block) and block[0][1] == "stack"
            if stack:
                # Категория входит в стек, пока после него не встретилась чужая строка.
                tail = [kind for _, kind in block[1:]]
                while tail and tail[0] == "category":
                    tail.pop(0)
                doubtful += len(tail)
                continue
            bad = next((i for i, (_, kind) in enumerate(block) if kind == "code"), len(block))
            words = {"message": "Сбой %d", "prose": "Фраза %d", "category": "[ОшибкаДоступа]"}
            expected += [words[kind].replace("%d", str(n)) for n, kind in block[:bad]]
            doubtful += len(block) - bad
        assert read_message(text) == (expected, doubtful), kinds


def _blocks(kinds):
    """Строка со скобкой и «по причине:» начинают новый кусок текста."""
    blocks = [[]]
    for n, kind in enumerate(kinds):
        if kind in ("cause", "message", "stack"):
            blocks.append([])
        if kind != "cause":
            blocks[-1].append((n, kind))
    return blocks


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("я" * 400, "я" * 300 + "…"),
        (r"Нет файла C:\Общие файлы\x.xml", "Нет файла <путь>"),
        ("Пароль: «два МАРКЕР» не подошёл", "Пароль: <скрыто> не подошёл"),
    ],
)
def test_mask_over_words_is_announced(text, shown):
    assert read_message(text) == ([shown], 1)


@pytest.mark.parametrize("tail", ["\nНет прав", "\nЗначение поля: МАРКЕР"])
def test_line_after_the_stack_is_announced(tail):
    found = parse_record(HANDLER + tail)
    assert MARK not in str(found) and found["withheld"] == 2


@pytest.mark.parametrize("name", ["Текст", "КонвертируемоеЗначение", "Обработчик"])
@pytest.mark.parametrize("forged", ["Объект", "ИмяПКО", "ПКО", "Источник"])
@pytest.mark.parametrize("gap", ["", "\nещё строка"])
def test_field_inside_a_value_is_withheld(name, forged, gap):
    """Номер в порядке исполнителя не больше предыдущего — строка чужого значения."""
    text = record(("ИмяПКО", "Контрагенты"), (name, "Начало")) + gap + "\n" + field(forged, MARK)
    found = parse_record(text)
    assert MARK not in str(found)
    assert found["withheld"] == (2 if gap and name == "Обработчик" else 1)


def test_field_after_a_value_of_several_lines_is_withheld():
    text = record(("Значение", "Начало")) + "\nвторая строка\n" + field("Объект", MARK)
    found = parse_record(f"{text}\n{field('КСообщенияОбОшибках', '26')}")
    assert MARK not in str(found) and found["withheld"] == 1 and found["code"] == "26"


def test_reason_is_a_whole_message():
    text = record(("ОписаниеОшибки", '{Модуль(1)}: Ошибка записи\nПоле "ИНН" не заполнено'))
    assert parse_record(text)["reason"] == 'Ошибка записи; Поле "ИНН" не заполнено'
    found = parse_record(record(("ОписаниеОшибки", "Ошибка записи\nА = МАРКЕР")))
    assert found["reason"] == "Ошибка записи" and found["withheld"] == 1
    found = parse_record(f"{HANDLER}\nпо причине:\n{{Модуль(1)}}: Нет прав")
    assert found["reason"] == ["Метод объекта не обнаружен (Найти)", "Нет прав"]


def test_note_of_the_executor_is_not_a_second_error():
    """«Текст» исполнитель пишет рядом с описанием той же ошибки (БСП381:722, 9009)."""
    found = parse_record(
        record(("ОписаниеОшибки", "{М(1)}: Нет прав"), ("Текст", "Имя табличной части: Товары"))
    )
    assert found["reason"] == "Нет прав" and found["note"] == "Имя табличной части: Товары"
    assert "nested" not in found and "withheld" not in found


@pytest.mark.parametrize("name", ["Значение", "КонвертируемоеЗначение", "УзелПланаОбмена"])
def test_data_is_never_shown(name):
    assert parse_record(record((name, f"{MARK}\n{MARK}"))) == {
        "title": "Ошибка в обработчике",
        "length": len(record((name, f"{MARK}\n{MARK}"))),
    }


def test_shortened_text_is_announced():
    found = parse_record("\n".join("абвгдеж"))
    assert found["title"] == "а; б; в; г; д; ещё строк: 2" and found["withheld"] == 2
    assert parse_record(record(("Объект", "я" * 400)))["withheld"] == 1


def test_place_of_several_lines_and_bad_code_are_announced():
    assert parse_record(record(("Объект", f"Товар\n{MARK}")))["withheld"] == 1
    found = parse_record(record(("КСообщенияОбОшибках", MARK)))
    assert found["withheld"] == 1 and MARK not in str(found)


def test_cut_hides_what_it_tore():
    text = HANDLER.replace("Пароль = 123;", f"А\n<вырезано>\n{MARK}\n" + field("Объект", MARK))
    found = parse_record(text, 50_000)
    assert MARK not in str(found) and found["code"] == "22" and found["text_cut"] is True


@pytest.mark.parametrize("text", ["", "\n\t", "{Модуль(1)}:А();"])
def test_unreadable_record_is_not_lost(text):
    assert parse_record(text, 77) == {"parsed": False, "length": 77}


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("{М(1)}:А(МАРКЕР)", "база отказала ("),
        ("Нет прав", "Нет прав ("),
        (
            "Нет прав\nЕсли база разделена, укажите область",
            "Нет прав (показана не вся причина, строк не показано: 1; ",
        ),
        ("А = МАРКЕР", "база отказала (показана не вся причина, строк не показано: 1; "),
        (
            "\n".join("абвгдеж"),
            "а; б; в; г; д; ещё строк: 2 (показана не вся причина, строк не показано: 2; ",
        ),
    ],
)
def test_refusal_tells_what_is_not_shown(text, shown):
    assert refusal(text, "файл") == f"{shown}полный текст — файл)"
