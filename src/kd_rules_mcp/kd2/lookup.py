"""Выбор ПКО исполнителем: по коду из ПКС или по типу значения источника.

Индекс строится один раз на файл. Код и `Источник` сравниваются без учёта регистра;
при повторе действует последнее ПКО в порядке файла, включая вложенные группы.
"""

from dataclasses import dataclass

from kd_rules_mcp.kd2.model import ExchangeRules, Node, rule_code


@dataclass(frozen=True, slots=True)
class RulesIndex:
    """ПКО файла: код и `Источник` в `casefold()` → последнее правило."""

    by_code: dict[str, Node]
    by_source: dict[str, Node]


def index_rules(rules: ExchangeRules) -> RulesIndex:
    """Собрать индекс ПКО. Узел `Отключить` у ПКО исполнитель пропускает."""
    by_code: dict[str, Node] = {}
    by_source: dict[str, Node] = {}
    for pko in rules.pko():
        # Код читается с `СокрП` (БСП:4351); `Правила` — Структура, поиск без учёта регистра,
        # повтор кода перезаписывает предыдущее ПКО (БСП:13928, БСП:5991).
        code = rule_code(pko.get("Код")).strip().casefold()
        if code:
            by_code[code] = pko
        # Нет кода в ПКС — последнее ПКО с этим `Источник` (БСП:5701, БСП:6939–6941).
        source = str(pko.get("Источник") or "").strip().casefold()
        if source:
            by_source[source] = pko
    return RulesIndex(by_code, by_source)


def rule_for(rules_index: RulesIndex, code: str, type_name: str) -> tuple[Node, bool] | None:
    """ПКО для значения свойства и признак явного выбора.

    Непустой `code` — поиск по коду (`Правила[ИмяПКО]`, БСП:12340); нет такого ПКО — `None`.
    Пустой код — последнее ПКО с `Источник`, равным `type_name`. Нет — `None`.
    """
    wanted = rule_code(code).strip()
    if wanted:
        found = rules_index.by_code.get(wanted.casefold())
        return (found, True) if found is not None else None
    found = rules_index.by_source.get(str(type_name).strip().casefold())
    return (found, False) if found is not None else None
