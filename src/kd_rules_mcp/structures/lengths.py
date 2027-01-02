"""Помещается ли значение источника в реквизит приёмника по длине типа.

Ноль в структуре — «без предела»: оба источника структур пишут квалификатор всегда. Что делает
платформа с тем, что не поместилось: конец строки теряется, число за пределом заменяется наибольшим
допустимым, лишние знаки после запятой округляются.
"""

from collections.abc import Collection
from typing import NamedTuple


class Limits(NamedTuple):
    """Длина строки, всего цифр числа и цифр после запятой; ноль — без предела."""

    string: int = 0
    digits: int = 0
    fraction: int = 0


UNLIMITED = Limits()
LIMIT_COLUMNS = "p.string_length, p.number_length, p.number_precision"
"""Столбцы `properties AS p` в порядке полей `Limits`."""


def shorter(
    source_types: Collection[str], source: Limits, target_types: Collection[str], target: Limits
) -> str:
    """Чем приёмник короче: «строка 11 → 9», «число 17,5 → 15,3»; пусто — не короче.

    У составного типа строка сравнивается со строкой, число с числом: остальное — вопрос типов.
    """
    found = []
    both = set(source_types) & set(target_types)
    if "Строка" in both and target.string and not 0 < source.string <= target.string:
        found.append(f"строка {source.string or 'без предела'} → {target.string}")
    if "Число" in both and target.digits and not _number_fits(source, target):
        given = f"{source.digits},{source.fraction}" if source.digits else "без предела"
        found.append(f"число {given} → {target.digits},{target.fraction}")
    return "; ".join(found)


def _number_fits(source: Limits, target: Limits) -> bool:
    return (
        source.digits > 0
        and source.fraction <= target.fraction
        and source.digits - source.fraction <= target.digits - target.fraction
    )
