"""Чем ПКС уходит в сообщение (реквизит или `ЗначениеПараметра`) и группы внутри групп.

Общее для трассы, проверок поиска, плана обмена и сверки: иначе они разойдутся в ответах.
"""

from typing import Literal

from kd_rules_mcp.kd2.model import ExchangeRules, Node, rule_code
from kd_rules_mcp.validation.address import pks_address, pks_segments, side_kind

ExportKind = Literal["field", "parameter", "subconto", "identifier", "group"]
_EXPORT_HANDLERS = ("ПередВыгрузкой", "ПриВыгрузке", "ПослеВыгрузки")
_SIMPLE_TYPES = frozenset({"Строка", "Число", "Булево", "Дата"})
NESTED_GROUP = (
    "группа внутри группы: конец вложенной загрузчик БСП примет за конец внешней, "
    "а конец внешней — за начало новой группы и прочтёт в неё следующие узлы"
)


def simple_export(node: Node) -> bool:
    """Упрощённая выгрузка пишет обычное свойство и имя параметра не учитывает (БСП:5474-5480).

    Обработчик загрузчик определяет по непустому тексту, поэтому один комментарий её уже отключает
    (БСП:5405-5415). Тип сравнивается с учётом регистра, пробелы сняты только справа (БСП:4262).
    """
    source, target = node.child("Источник"), node.child("Приемник")
    if source is None or target is None or node.values.get("ПолучитьИзВходящихДанных") is True:
        return False
    kind = str(source.attrs.get("Тип", "")).rstrip()
    return (
        kind in _SIMPLE_TYPES
        and kind == str(target.attrs.get("Тип", "")).rstrip()
        and not rule_code(node.get("КодПравилаКонвертации")).strip()
        and not any(str(node.values.get(event) or "").strip() for event in _EXPORT_HANDLERS)
    )


def export_kind(node: Node) -> ExportKind:
    """Ветка `ВыгрузитьСвойства`, в которую попадёт ПКС, в порядке БСП (БСП:12197-12323).

    `subconto` и `identifier` выгрузка завершает раньше, чем посмотрит на имя параметра: первая
    пишет узлы субконто, вторая — UUID источника под именем `{УникальныйИдентификатор}`. Группа
    попадает в них раньше своей ветки, и тогда её свойства не выгружаются (БСП:12269).
    """
    if not node.is_group and simple_export(node):
        return "field"
    if side_kind(node, "Приемник") == "ВидыСубконтоСчета":
        return "subconto"
    if rule_code(node.get("Код")).rstrip() == "{УникальныйИдентификатор}":
        return "identifier"
    if node.is_group:
        return "group"
    return "parameter" if parameter_name(node) else "field"


def parameter_name(node: Node) -> str:
    """`ИмяПараметраДляПередачи`, как его прочтёт БСП: пробелы сняты только справа (БСП:4336)."""
    return str(node.values.get("ИмяПараметраДляПередачи") or "").rstrip()


def sent_parameter(node: Node) -> str:
    """Имя параметра, если ПКС уходит узлом `ЗначениеПараметра`, иначе пустая строка."""
    return parameter_name(node) if export_kind(node) == "parameter" else ""


def nested_groups(rules: ExchangeRules) -> list[str]:
    """Адреса групп ПКС внутри групп ПКС: такой файл БСП читает со сбоем (БСП:5162-5234, 5500-5514).

    `ЗагрузитьСвойства` не различает начало и конец элемента `Группа`, а `ЗагрузитьПКГС` начала
    вложенной не разбирает и выходит на первом же конце.
    """
    root = rules.root.child("ПравилаКонвертацииОбъектов")
    found: list[str] = []
    for owner in root.walk() if root is not None else ():
        properties = owner.child("Свойства") if owner.kind.name == "pko" else None
        if properties is not None:
            found.extend(pks_address(owner.code, path) for path in _inner_groups(properties, ""))
    return found


def _inner_groups(container: Node, prefix: str) -> list[str]:
    found: list[str] = []
    for segment, item in zip(pks_segments(container), container.items, strict=True):
        if item.is_group:
            if prefix:
                found.append(f"{prefix}{segment}")
            found.extend(_inner_groups(item, f"{prefix}{segment}/"))
    return found
