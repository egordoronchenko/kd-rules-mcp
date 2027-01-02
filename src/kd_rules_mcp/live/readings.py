"""Строгое чтение значения из текста: одна грамматика на вид, догадок нет.

Ей пользуются чтение объявленного типа и сверка текстов, у которых тип не объявлен: равны ли они
хотя бы при одном типе. Грамматики не пересекаются, поэтому иное прочтение у текста одно.
"""

import re
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal, InvalidOperation

EMPTY_UUID = "00000000-0000-0000-0000-000000000000"
EMPTY_DATE = "0001-01-01T00:00:00"
MAX_DIGITS = 60
"""Столько цифр в записи числа без показателя; у числа платформы их не больше 38."""

_NUMBER = re.compile(r"[+-]?(?:[0-9]{1,3}(?:[ \u00a0\u202f][0-9]{3})+|[0-9]+)(?:[.,][0-9]+)?")
_SPACES = re.compile(r"[ \u00a0\u202f]")
_TIME = r"(?:{sep}([0-9]{{1,2}}):([0-9]{{2}}):([0-9]{{2}}))?"
_ISO = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})" + _TIME.format(sep="[T ]"))
_RUSSIAN = re.compile(r"([0-9]{2})\.([0-9]{2})\.([0-9]{4})" + _TIME.format(sep=" "))
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_BOOLEANS = {
    "true": "true",
    "истина": "true",
    "да": "true",
    "false": "false",
    "ложь": "false",
    "нет": "false",
}


def short_number(value: Decimal) -> Decimal | None:
    """Число, чью запись можно построить; `None` — не конечно или слишком длинно."""
    if not value.is_finite():
        return None
    digits, exponent = value.as_tuple()[1:]
    assert isinstance(exponent, int)
    size = len(digits) + exponent if exponent >= 0 else max(len(digits), -exponent)
    return value if size <= MAX_DIGITS else None


def read_number(text: str) -> Decimal | None:
    """Пробел — разделитель групп по три, запятая и точка — только десятичные."""
    if len(text) > 2 * MAX_DIGITS or _NUMBER.fullmatch(text) is None:
        return None
    try:
        return short_number(Decimal(_SPACES.sub("", text).replace(",", ".")))
    except InvalidOperation:
        return None


def read_date(text: str) -> str | None:
    """Дата в виде ответа базы; без времени — начало дня. Пояс и доли секунды не читаются."""
    if (found := _ISO.fullmatch(text)) is not None:
        year, month, day, *time = found.groups()
    elif (found := _RUSSIAN.fullmatch(text)) is not None:
        day, month, year, *time = found.groups()
    else:
        return None
    try:
        hour, minute, second = (int(part or 0) for part in time)
        moment = datetime(int(year), int(month), int(day), hour, minute, second)
    except ValueError:
        return None
    return moment.isoformat()


def read_boolean(text: str) -> str | None:
    return _BOOLEANS.get(text.casefold())


def read_uuid(text: str) -> str | None:
    folded = text.casefold()
    return folded if _UUID.fullmatch(folded) is not None else None


READERS: dict[str, Callable[[str], Decimal | str | None]] = {
    "number": read_number,
    "date": read_date,
    "boolean": read_boolean,
    "uuid": read_uuid,
}


def other_reading(text: str) -> tuple[str, Decimal | str] | None:
    """Вид и значение, которыми был бы этот текст, будь у колонки не строковый тип."""
    stripped = text.strip()
    for kind, read in READERS.items():
        value = read(stripped)
        if value is not None:
            return kind, value
    return None


def reads_empty(text: str) -> bool:
    """Текст — пустая дата или пустая ссылка, если колонку объявить датой или `uuid`."""
    return other_reading(text) in (("date", EMPTY_DATE), ("uuid", EMPTY_UUID))
