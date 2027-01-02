"""Текст ошибки обмена: что из него показать агенту.

Строку показывают или нет по её месту в сообщении, а не по признакам плохого: список плохого
полным не бывает. Место не понять — строка не показывается и считается в `withheld`, полный текст
остаётся в отчёте. Слова самого сообщения показываются как есть: что в них написал автор
исключения, проверить нельзя.
"""

import re
from typing import Any

from kd_rules_mcp.live.codegen.exchange_log import CUT, TEXT

_SHOWN = 300
_LINES = 5
# Поля в том порядке, в каком их пишет исполнитель (`ЗаписьПротоколаОбмена`, БСП381:4508–4533,
# БСП343:4179–4202).
_ORDER = {
    name: number
    for number, name in enumerate(
        (
            *("ИмяПКО", "ИмяПОД", "Нпп", "ГНпп", "Источник", "ТипОбъекта", "Свойство", "Значение"),
            *("ТипЗначения", "ПКО", "ПКС", "ПКГС", "ПВД", "ПОД", "Объект", "СвойствоПриемника"),
            *("КонвертируемоеЗначение", "Обработчик", "ОписаниеОшибки", "ПозицияМодуля", "Текст"),
            *("КСообщенияОбОшибках", "УзелПланаОбмена"),
        )
    )
}
_CODE, _REASON = "КСообщенияОбОшибках", "ОписаниеОшибки"
_PLACES = (
    "ИмяПКО",
    "ИмяПОД",
    "ПКО",
    "ПКС",
    "ПКГС",
    "ПВД",
    "ПОД",
    "Обработчик",
    "ТипОбъекта",
    "Объект",
    "Источник",
    "Свойство",
    "СвойствоПриемника",
    "ТипЗначения",
)
"""В ответ — чем назвать место; значения реквизитов, стек и код — только в отчёт."""
_DATA = {"Значение", "КонвертируемоеЗначение", "Нпп", "ГНпп", "УзелПланаОбмена"}
"""Значения данных: эти поля не показываются никогда, вместе с продолжением."""
_TEXT, _STACK = "Текст", "ПозицияМодуля"
# Имя дополнено до 22 знаков, за ним « =  » (БСП381:4647, 4681; БСП343:4344).
_FIELD = re.compile(rf"\t+(?=.{{22}} =(?:  |$))({'|'.join(_ORDER)}) * =(?:  )?(.*)")
_CAUSE = "по причине:"
_CATEGORY = re.compile(r"\[\w+(?:, *\w+)*\]")
_POSITION = re.compile(r"\{[^{}]*\([\d, ()]+\)\}:?")
_INNER_POSITION = re.compile(r"\{[^{}]*\([\d, ()]+\)\}:?\s*")
_CODE_AFTER_POSITION = re.compile(r"\{[^{}]*\([\d, ()]+\)\}:\S")
# Оператор встроенного языка — присваивание, вызов либо начинается с ключевого слова; «Состояние:
# Выполнено;» пишет сама БСП. Слова, которыми начинается и обычная фраза, — только целой строкой.
_NOT_PROSE = re.compile(
    r"(?i)<<\?>>|=|\w\(|\)\s*;$|^[^:]*;$|^(?://|[#&~|\"'+,.)])"
    r"|^(?:если|иначеесли|для каждого|пока|возврат|перем|вызватьисключение|выполнить|выбрать"
    r"|if|elsif|for each|while|return|var|raise|select)\b"
    r"|^(?:иначе|попытка|исключение|else|try|except|конец\w*|end\w*)$"
)
# Имя папки бывает с пробелом, поэтому путь кончается пробелом только в последней части.
_PART = r"[^\\/:*?\"'«»<>|]+[\\/](?![\\/])"
_MASKS = (
    (re.compile(rf"(?:\b[A-Za-z]:[\\/]|\\\\)(?:{_PART})*[^\s\\/\"'«»<>|]*"), "<путь>"),
    (re.compile(r"(?i)\b(?:https?|file)://[^\s\"'«»<>|]*"), "<путь>"),
    (re.compile(r"(?<![\w/<])/(?:[^\s/\"'«»<>|]+/)+[^\s\"'«»<>|]*"), "<путь>"),
    (
        re.compile(r"(?i)\b(pwd|password|пароль)\s*:\s*(?:\"[^\"]*\"?|'[^']*'?|«[^»]*»?|[^\s;]+)"),
        r"\1: <скрыто>",
    ),
)


def brief(line: str) -> str:
    line = line.strip()
    return line if len(line) <= _SHOWN else line[:_SHOWN] + "…"


def _masked(line: str) -> tuple[str, bool]:
    """Строка без путей и пароля; истина — показана не вся или с путём мог уйти и текст."""
    lost = False

    def hide(match: re.Match[str], mask: str) -> str:
        nonlocal lost
        lost = lost or " " in match[0].split(":", 1)[-1].strip()
        return match.expand(mask)

    for pattern, mask in _MASKS:
        line = pattern.sub(lambda match, mask=mask: hide(match, mask), line)
    return brief(line), lost or len(line) > _SHOWN


def read_message(text: str, place: str = "start") -> tuple[list[str], int]:
    """Строки сообщения и сколько строк не показано по сомнению.

    Платформа пишет `{Модуль(N)}: сообщение`, ниже его продолжение, стек `{Модуль(N)}:код` и, если
    есть вложенная причина, «по причине:» и такое же сообщение. Молча пропускается только стек с
    категорией ошибки: остальное либо показано, либо посчитано.
    """
    shown: list[str] = []
    withheld = 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line or (place == "stack" and _CATEGORY.fullmatch(line)):
            continue
        if line.casefold() == _CAUSE:
            place = "start"
            continue
        position = _POSITION.match(line)
        if position is not None:
            rest = line[position.end() :]
            place = "stack" if rest and not rest.startswith(" ") else "start"
            line = rest.strip()
            if place == "stack" or not line:
                continue
        if (
            place in ("stack", "doubt")
            or line == CUT
            or _CODE_AFTER_POSITION.search(line)
            or _NOT_PROSE.search(_INNER_POSITION.sub("", line))
        ):
            place = "doubt"
            withheld += 1
            continue
        place = "open"
        line, lost = _masked(_INNER_POSITION.sub("", line))
        withheld += lost
        shown.append(line)
    return shown, withheld


def _joined(shown: list[str], withheld: int) -> tuple[str, int]:
    """Строки одной строкой и счёт непоказанного: «Поле "ИНН" не заполнено» бывает второй."""
    rest = max(len(shown) - _LINES, 0)
    text = "; ".join(shown[:_LINES]) + (f"; ещё строк: {rest}" if rest else "")
    return text, withheld + rest


def refusal(text: str, where: str) -> str:
    """Отказ базы одной строкой: причина, сказано ли о ней не всё, и где её полный текст."""
    shown, withheld = _joined(*read_message(text))
    lost = f"показана не вся причина, строк не показано: {withheld}; " if withheld else ""
    return f"{shown or 'база отказала'} ({lost}полный текст — {where})"


def _opens(line: str) -> bool:
    """С этой строки может начаться вложенная запись."""
    line = line.strip()
    position = _POSITION.match(line)
    return line.casefold() == _CAUSE or (
        position is not None and line[position.end() :].startswith(" ")
    )


def _fields(
    text: str,
) -> tuple[list[str], dict[str, list[str]], list[tuple[str, str, str]], int]:
    """Заголовок, места, сообщения (поле, текст, откуда его читать) и число непонятных строк.

    Поле с номером не больше предыдущего — строка внутри чужого значения, если только перед ним не
    началась вложенная запись: её открывают «ОписаниеОшибки», «по причине:» и новое сообщение.
    """
    title: list[str] = []
    found: dict[str, list[str]] = {}
    messages: list[tuple[str, str, str]] = []
    withheld = 0
    last, name = -1, ""
    nested = torn = False

    def more(line: str) -> None:
        kind, body, place = messages[-1]
        messages[-1] = (kind, f"{body}\n{line}", place)

    for line in text.splitlines():
        match = _FIELD.fullmatch(line)
        if match is None:
            if not line.strip():
                continue
            if not name:
                title.append(line)
            elif name in (_REASON, _TEXT, _CODE, _STACK):
                more(line)
                nested = nested or (name != _TEXT and _opens(line))
            else:
                torn = True
                withheld += name not in _DATA
            continue
        name, value = match[1], match[2].strip()
        number = _ORDER[name]
        if nested and number <= last:
            last, nested, torn = -1, False, False
        if name in (_CODE, _STACK):
            last, nested = max(last, number), False
            messages.append((_REASON, "", "stack"))
            if name == _CODE and value.isdigit():
                found.setdefault(name, []).append(value)
            elif name == _CODE and value:
                withheld += 1
        elif name in _DATA:
            last, nested = max(last, number), False
        elif torn or number <= last:
            withheld += 1
            name, torn = _TEXT, True
            messages.append((_TEXT, "", "doubt"))
        elif name in (_REASON, _TEXT):
            last, nested = number, name == _REASON
            messages.append((name, value, "start"))
        else:
            last, nested = number, False
            found.setdefault(name, []).append(brief(value))
            withheld += len(value) > _SHOWN
    return title, found, messages, withheld


def parse_record(text: str, length: int | None = None) -> dict[str, Any]:
    """Место и причина из текста записи.

    Поле повторилось с другим значением — запись внутри записи: к какой ошибке какое относится, по
    тексту не узнать, поэтому отдаются все значения по порядку.
    """
    heading, found, messages, withheld = _fields(text)
    title, doubtful = _joined(*read_message("\n".join(heading)))
    withheld += doubtful
    for kind, body, place in messages:
        shown, doubtful = _joined(*read_message(body, place))
        withheld += doubtful
        found.setdefault(kind, []).append(shown)
    record: dict[str, Any] = {"title": title} if title else {}
    nested = False
    for target, values in (
        ("code", found.get(_CODE, [])),
        *((place, found.get(place, [])) for place in _PLACES),
        ("reason", found.get(_REASON, [])),
        ("note", found.get(_TEXT, [])),
    ):
        shown = list(dict.fromkeys(value for value in values if value))
        if shown:
            nested = nested or len(shown) > 1
            record[target] = shown[0] if len(shown) == 1 else shown
    if nested:
        record["nested"] = True
    if not record:
        record["parsed"] = False
    if withheld:
        record["withheld"] = withheld
    size = len(text) if length is None else length
    return record | {"length": size} | ({"text_cut": True} if size > TEXT else {})
