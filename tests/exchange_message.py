"""Синтетические сообщения обмена КД 2 для тестов `message_read`: имена и данные вымышлены.

Разметка повторяет писателя БСП: заголовок — БСП:4462-4469, правила внутри сообщения —
БСП:5593-5735, объект — БСП:857-868, ссылка с идентификатором — БСП:12253-12268,
пустое свойство — БСП:12230-12239, удаление — БСП:1511-1523, данные узлов — БСП:16920-16926.
"""

RULES_ID = "11111111-aaaa-4000-8000-000000000001"
PARTNER = "СправочникСсылка.Партнеры"
CONTRACTOR = "СправочникСсылка.Контрагенты"
INVOICE = "ДокументСсылка.Счет"
CONTRACT = "СправочникСсылка.Договоры"
CURRENCY = "СправочникСсылка.Валюты"

DEFAULT_RULES = (
    ("Партнер", PARTNER, CONTRACTOR),
    ("Счет", INVOICE, CONTRACT),
    ("Валюта", CURRENCY, CURRENCY),
)


def uid(number: int) -> str:
    return f"00000000-0000-4000-8000-{number:012d}"


def pko(code: str, source: str, target: str) -> str:
    return (
        f"<Правило><Код>{code}</Код><Источник>{source}</Источник><Приемник>{target}</Приемник>"
        "</Правило>"
    )


def rules(*items: tuple[str, str, str], rules_id: str = RULES_ID) -> str:
    body = "".join(pko(*item) for item in items)
    return (
        f"<ПравилаОбмена><ВерсияФормата>2.01</ВерсияФормата><Ид>{rules_id}</Ид>"
        "<ДатаВремяСоздания>2026-01-02T03:04:05</ДатаВремяСоздания>"
        f"<ПравилаКонвертацииОбъектов><Группа><Код>Г</Код>{body}</Группа>"
        "</ПравилаКонвертацииОбъектов></ПравилаОбмена>\n"
    )


def message(
    *body: str,
    head: str | None = None,
    rules_id: str = RULES_ID,
    close: bool = True,
) -> bytes:
    """Файл сообщения; каждый элемент верхнего уровня — с новой строки."""
    head = rules(*DEFAULT_RULES, rules_id=rules_id) if head is None else head
    text = (
        '<ФайлОбмена ВерсияФормата="2.0" ДатаВыгрузки="2026-01-02T10:00:00"'
        ' ИмяКонфигурацииИсточника="Склад" ИмяКонфигурацииПриемника="Учет"'
        f' ИдПравилКонвертации="{rules_id}">\n{head}'
        '<ДанныеПоОбмену ПланОбмена="ОбменСкладУчет" Кому="УЧ" ОтКого="СК"'
        ' НомерИсходящегоСообщения="7" НомерВходящегоСообщения="3"/>\n'
    )
    text += "\n".join(body)
    return (text + ("\n</ФайлОбмена>\n" if close else "")).encode()


def value(name: str, text: str | None, kind: str = "Строка") -> str:
    """Свойство со значением; `None` — свойство без вложенных элементов, то есть пустое."""
    inner = "" if text is None else f"<Значение>{text}</Значение>"
    return f'<Свойство Имя="{name}" Тип="{kind}">{inner}</Свойство>'


def link(ref: str | None, source: str, target: str, fields: str = "", attrs: str = "") -> str:
    """Элемент `Ссылка`: с идентификатором или только с полями поиска."""
    own = (
        f'<Свойство Имя="{{УникальныйИдентификатор}}" Тип="Строка" ТипИсточника="{source}"'
        f' ТипПриемника="{target}"><Значение>{ref}</Значение></Свойство>'
        if ref is not None
        else ""
    )
    return f"<Ссылка{attrs}>{own}{fields}</Ссылка>"


def prop(name: str, kind: str, inner: str, rule: str = "") -> str:
    code = f' ИмяПКО="{rule}"' if rule else ""
    return f'<Свойство Имя="{name}" Тип="{kind}"{code}>{inner}</Свойство>'


def table(name: str, *rows: str) -> str:
    body = "".join(f"<Запись>{row}</Запись>" for row in rows)
    return f'<ТабличнаяЧасть Имя="{name}">{body}</ТабличнаяЧасть>'


def record(
    rule: str,
    source: str,
    target: str,
    ref: str | None,
    body: str = "",
    *,
    search: str = "",
    number: int | None = None,
    close: bool = True,
) -> str:
    """Объект верхнего уровня, выгруженный целиком."""
    attrs = f' Нпп="{number}"' if number is not None else ""
    return (
        f'<Объект{attrs} Тип="{target}" ИмяПравила="{rule}">'
        f"{link(ref, source, target, search, attrs)}\n{body}" + ("</Объект>" if close else "")
    )


def partner(ref: str | None, body: str = "", **options) -> str:
    return record("Партнер", PARTNER, CONTRACTOR, ref, body, **options)


def invoice(ref: str | None, body: str = "", **options) -> str:
    return record("Счет", INVOICE, CONTRACT, ref, body, **options)


def deletion(ref: str | None, source: str = PARTNER, target: str = CONTRACTOR) -> str:
    code = f' УникальныйИдентификатор="{ref}"' if ref is not None else ""
    return f'<УдалениеОбъекта ТипИсточника="{source}" ТипПриемника="{target}"{code}/>'


def owner(ref: str | None, fields: str = "", attrs: str = "") -> str:
    """Реквизит «Владелец» со ссылкой на партнёра."""
    return prop("Владелец", CONTRACTOR, link(ref, PARTNER, CONTRACTOR, fields, attrs))
