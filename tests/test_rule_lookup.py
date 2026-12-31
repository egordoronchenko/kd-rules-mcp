"""Выбор ПКО по коду и по типу источника: последнее правило, группы, регистр."""

from pathlib import Path

from kd_rules_mcp.kd2.lookup import index_rules, rule_for
from kd_rules_mcp.kd2.model import ExchangeRules
from kd_rules_mcp.kd2.rules_io import load_rules


def _load(tmp_path: Path, body: str) -> ExchangeRules:
    path = tmp_path / "rules.xml"
    path.write_text(
        "<ПравилаОбмена><ВерсияФормата>2.01</ВерсияФормата>"
        "<Источник>А</Источник><Приемник>Б</Приемник>"
        f"<ПравилаКонвертацииОбъектов>{body}</ПравилаКонвертацииОбъектов>"
        "</ПравилаОбмена>",
        encoding="utf-8",
    )
    rules = load_rules(path)
    assert isinstance(rules, ExchangeRules)
    return rules


def _pko(code: str, source: str, target: str = "") -> str:
    dest = target or source
    return (
        f"<Правило><Код>{code}</Код>"
        f"<Источник>{source}</Источник><Приемник>{dest}</Приемник>"
        "<Свойства/><Значения/></Правило>"
    )


def test_rule_for_explicit_code(tmp_path):
    index = index_rules(_load(tmp_path, _pko("Виды", "ПеречислениеСсылка.Виды")))
    found = rule_for(index, "Виды", "")
    assert found is not None and found[1] is True and found[0].code == "Виды"


def test_rule_for_implicit_last_source(tmp_path):
    index = index_rules(
        _load(
            tmp_path,
            _pko("Первое", "ПеречислениеСсылка.Виды") + _pko("Второе", "ПеречислениеСсылка.Виды"),
        )
    )
    found = rule_for(index, "", "ПеречислениеСсылка.Виды")
    assert found is not None and found[1] is False and found[0].code == "Второе"


def test_rule_for_code_other_case_and_spaces(tmp_path):
    index = index_rules(_load(tmp_path, _pko("Виды", "ПеречислениеСсылка.Виды")))
    found = rule_for(index, "виды   ", "")
    assert found is not None and found[0].code == "Виды"


def test_rule_for_same_code_uses_last(tmp_path):
    index = index_rules(
        _load(
            tmp_path,
            _pko("Виды", "ПеречислениеСсылка.Виды", "ПеречислениеСсылка.Первые")
            + _pko("Виды", "ПеречислениеСсылка.Виды", "ПеречислениеСсылка.Вторые"),
        )
    )
    found = rule_for(index, "Виды", "")
    assert found is not None
    assert str(found[0].get("Приемник")) == "ПеречислениеСсылка.Вторые"


def test_rule_for_nested_group(tmp_path):
    body = "<Группа><Код>Г</Код>" + _pko("Виды", "ПеречислениеСсылка.Виды") + "</Группа>"
    index = index_rules(_load(tmp_path, body))
    found = rule_for(index, "Виды", "")
    assert found is not None and found[0].code == "Виды"
    implicit = rule_for(index, "", "ПеречислениеСсылка.Виды")
    assert implicit is not None and implicit[0].code == "Виды"


def test_rule_for_missing_is_none(tmp_path):
    index = index_rules(_load(tmp_path, _pko("Виды", "ПеречислениеСсылка.Виды")))
    assert rule_for(index, "Нет", "") is None
    assert rule_for(index, "", "ПеречислениеСсылка.Иные") is None


def test_rule_for_disabled_pko_still_chosen(tmp_path):
    body = (
        '<Правило Отключить="true"><Код>Виды</Код>'
        "<Источник>ПеречислениеСсылка.Виды</Источник>"
        "<Приемник>ПеречислениеСсылка.Виды</Приемник>"
        "<Свойства/><Значения/></Правило>"
    )
    index = index_rules(_load(tmp_path, body))
    found = rule_for(index, "Виды", "")
    assert found is not None and found[0].code == "Виды"
