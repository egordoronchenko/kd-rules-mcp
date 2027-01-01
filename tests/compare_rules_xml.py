"""Короткие правила КД 2 для тестов сверки: ПКО, свойства, группы табличных частей."""

from pathlib import Path

from kd_rules_mcp.kd2.model import ExchangeRules
from kd_rules_mcp.kd2.rules_io import load_rules

SYNC = "<СинхронизироватьПоИдентификатору>true</СинхронизироватьПоИдентификатору>"
PROCEED = (
    "<ПродолжитьПоискПоПолямПоискаЕслиПоИдентификаторуНеНашли>true"
    "</ПродолжитьПоискПоПолямПоискаЕслиПоИдентификаторуНеНашли>"
)
SEQUENCE = (
    "<ПоследовательностьПолейПоиска>СтрокаИменСвойствПоиска = 1;</ПоследовательностьПолейПоиска>"
)


def tag(name: str, text: str) -> str:
    return f"<{name}>{text}</{name}>"


def pks(
    source: str, target: str = "", *, type: str = "", code: str = "", extra="", attrs=""
) -> str:
    declared = f' Тип="{type}"' if type else ""
    rule = tag("КодПравилаКонвертации", code) if code else ""
    return (
        f'<Свойство {attrs}><Источник Имя="{source}" Вид="Реквизит"{declared}/>'
        f'<Приемник Имя="{target or source}" Вид="Реквизит"/>{rule}{extra}</Свойство>'
    )


def search(source: str, target: str = "", **kwargs) -> str:
    return pks(source, target, attrs='Поиск="true"', **kwargs)


def group(
    source: str,
    target: str,
    *columns: str,
    kind: str = "ТабличнаяЧасть",
    target_kind: str = "ТабличнаяЧасть",
    extra: str = "",
    attrs: str = "",
) -> str:
    return (
        f'<Группа {attrs}><Источник Имя="{source}" Вид="{kind}"/>'
        f'<Приемник Имя="{target}" Вид="{target_kind}"/>{extra}{"".join(columns)}</Группа>'
    )


def pko(
    code: str,
    source: str,
    target: str,
    *properties: str,
    extra: str = "",
    values: dict[str, str] | None = None,
) -> str:
    pairs = "".join(
        tag("Значение", tag("Источник", left) + tag("Приемник", right))
        for left, right in (values or {}).items()
    )
    return tag(
        "Правило",
        tag("Код", code)
        + tag("Источник", source)
        + tag("Приемник", target)
        + extra
        + tag("Свойства", "".join(properties))
        + tag("Значения", pairs),
    )


def write_rules(path: Path, *rules: str, events: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "<ПравилаОбмена><ВерсияФормата>2.01</ВерсияФормата>"
        f"<Источник>А</Источник><Приемник>Б</Приемник>{events}"
        + tag("ПравилаКонвертацииОбъектов", "".join(rules))
        + "</ПравилаОбмена>",
        encoding="utf-8",
    )
    return path


def read_rules(tmp_path: Path, *rules: str, events: str = "") -> ExchangeRules:
    loaded = load_rules(write_rules(tmp_path / "rules.xml", *rules, events=events))
    assert isinstance(loaded, ExchangeRules)
    return loaded
