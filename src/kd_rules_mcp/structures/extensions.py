"""Какие расширения учтены в структуре и чья это папка выгрузки — без чтения всей выгрузки."""

import json
import os
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

from lxml import etree

from kd_rules_mcp.structures.xmldump import child, text

_CONFIGURATION = "Configuration.xml"
_DEPTH = 5
_NAMES = 5


def extension_names(meta: Mapping[str, object]) -> list[str]:
    """Расширения структуры в порядке наложения: в meta это JSON-строка."""
    raw = meta.get("extensions")
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return []
    return [str(item) for item in raw] if isinstance(raw, list) else []


def extension_versions(meta: Mapping[str, object]) -> dict[str, str] | None:
    """Имя расширения без регистра → версия из выгрузки; `None` — структура версий не хранит."""
    raw = meta.get("extension_versions")
    names = extension_names(meta)
    if not isinstance(raw, str):
        return None if names else {}
    return dict(zip((name.casefold() for name in names), json.loads(raw), strict=True))


def accounted(meta: Mapping[str, object]) -> str:
    """Фраза для замечания «в конфигурации этого нет»: что прочитано и как добавить остальное."""
    names = extension_names(meta)
    more = f" и ещё {len(names) - _NAMES}" if len(names) > _NAMES else ""
    read = f"Учтены расширения: {', '.join(names[:_NAMES])}{more}" if names else "Расширений нет"
    return (
        f"{read}. Если в базе есть другое, с обработчиками, добавьте его в структуру: "
        "structure_load_project, extension_paths"
    )


def dump_header(folder: Path) -> tuple[str, str] | None:
    """Имя и версия конфигурации или расширения из `Configuration.xml`; не выгрузка — `None`."""
    try:
        root = etree.parse(str(folder / _CONFIGURATION)).getroot()
    except (OSError, etree.XMLSyntaxError):
        return None
    properties = child(child(root, "Configuration"), "Properties")
    name = text(properties, "Name")
    return (name, text(properties, "Version")) if name else None


def extension_folder(folder: Path) -> Path:
    """Папка выгрузки расширения. У комплекта, который собрал сервер, она внутри — `extension`."""
    inner = folder / "extension"
    kit = not (folder / _CONFIGURATION).is_file() and (inner / _CONFIGURATION).is_file()
    return inner if kit else folder


def find_dumps(root: Path, readable: Callable[[Path], bool]) -> Iterator[Path]:
    """Папки выгрузок не глубже пяти уровней; служебные папки с точкой в начале пропускаются.

    Ссылка проверяется до чтения: из разрешённой папки она может вести куда угодно.
    """
    top = len(root.parts)
    # По ссылкам — везде одинаково: переход Windows `os.walk` за ссылку не считает.
    for current, folders, files in os.walk(root, followlinks=True):
        path = Path(current)
        linked = path != root and (path.is_symlink() or path.is_junction())
        if linked and not readable(path):
            folders.clear()
        elif _CONFIGURATION in files:
            folders.clear()
            if readable(path / _CONFIGURATION):
                yield path
        elif len(path.parts) - top >= _DEPTH:
            folders.clear()
        else:
            folders[:] = sorted(name for name in folders if not name.startswith("."))
