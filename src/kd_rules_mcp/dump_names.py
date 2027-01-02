"""Имя объекта в выгрузке конфигурации: из него складывается путь к файлу."""

from kd_rules_mcp.errors import StructureFormatError

_SEPARATORS = frozenset("/\\:\0")


def dump_name(name: str) -> str:
    """Имя как есть или ошибка: `../../чужое/Имя` увело бы чтение за пределы выгрузки."""
    if _SEPARATORS.isdisjoint(name) and name.strip(". ") == name.strip():
        return name
    raise StructureFormatError(
        f"В выгрузке конфигурации имя объекта записано как путь: «{name[:200]}»; файл не читается"
    )
