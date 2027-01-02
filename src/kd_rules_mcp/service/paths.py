"""Пути агента и настройки сервера из окружения (`KD2_*`)."""

import ntpath
import os
import posixpath
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import urlsplit

from kd_rules_mcp.errors import Kd2Error
from kd_rules_mcp.projects import load_local, parse_project_dirs


@dataclass(frozen=True, slots=True)
class PathMap:
    """Соответствие префиксов путей агента и локальных путей сервера."""

    pairs: tuple[tuple[str, str], ...] = ()

    @classmethod
    def parse(cls, text: str) -> "PathMap":
        """`путь_агента=локальный;…`; пустая строка — пути не переводятся."""
        pairs: list[tuple[str, str]] = []
        for chunk in text.split(";"):
            if not chunk.strip():
                continue
            host, sep, local = chunk.partition("=")
            if not sep or not host.strip() or not local.strip():
                raise Kd2Error(f"Неверный элемент KD2_PATH_MAP: «{chunk}»")
            pairs.append((host.strip(), local.strip()))
        # Длинный префикс раньше: рабочая папка внутри смонтированного каталога проектов.
        pairs.sort(key=lambda pair: len(_norm(pair[0])), reverse=True)
        return cls(tuple(pairs))

    def to_local(self, path: str) -> Path:
        """Путь агента → локальный путь сервера."""
        for host, local in self.pairs:
            rest = _strip_prefix(path, host)
            if rest is not None:
                return Path(local, *rest)
        return Path(path)

    def to_host(self, path: Path | str) -> str:
        """Локальный путь сервера → путь агента (для ответов).

        Строка передаётся как есть: `Path` на Windows переписывает `/projects/…`
        в `\\projects\\…`, и префикс карты путей больше не совпадает.
        """
        text = path if isinstance(path, str) else str(path)
        for host, local in sorted(self.pairs, key=lambda pair: len(pair[1]), reverse=True):
            rest = _strip_prefix(text, local)
            if rest is not None:
                separator = "\\" if "\\" in host or ":" in host else "/"
                return separator.join([host.rstrip("\\/"), *rest])
        return text


def _norm(path: str) -> str:
    return path.replace("\\", "/").rstrip("/").casefold()


def _strip_prefix(path: str, prefix: str) -> list[str] | None:
    """Части пути после префикса или `None`, если путь не под ним (регистр не важен)."""
    norm_path, norm_prefix = _norm(path), _norm(prefix)
    if norm_path != norm_prefix and not norm_path.startswith(norm_prefix + "/"):
        return None
    tail = path.replace("\\", "/").rstrip("/")[len(norm_prefix) :]
    return [part for part in tail.split("/") if part]


def plain_path(path: str) -> str:
    r"""Абсолютный путь агента без `..` и без `\\?\`: папку по нему узнают до обращения к диску."""
    if PureWindowsPath(path).is_absolute() and (os.name == "nt" or not path.startswith("/")):
        text = path.replace("/", "\\")
        if text.casefold().startswith("\\\\?\\unc\\"):
            text = "\\\\" + text[8:]
        elif text.startswith("\\\\?\\") and text[5:6] == ":":
            text = text[4:]
        return ntpath.normpath(text)
    return posixpath.normpath(path) if PurePosixPath(path).is_absolute() else path


def long_name(path: Path) -> Path:
    """Короткое имя Windows (`PROGRA~1`) полностью; ссылки не раскрываются, нет файла — как было."""
    if sys.platform != "win32" or "~" not in str(path) or str(path).startswith("\\\\"):
        return path
    import ctypes

    buffer = ctypes.create_unicode_buffer(32768)
    size = ctypes.windll.kernel32.GetLongPathNameW(str(path), buffer, len(buffer))
    return Path(buffer.value) if 0 < size < len(buffer) else path


def _is_absolute(path: str) -> bool:
    r"""Абсолютный путь Windows (`C:\…`, `\\сервер\…`) или POSIX (`/…`)."""
    return PureWindowsPath(path).is_absolute() or PurePosixPath(path).is_absolute()


@dataclass(slots=True)
class Settings:
    """Настройки сервера из окружения."""

    cache_dir: Path = Path("cache")
    workspace: Path = Path("workspace")
    path_map: PathMap = field(default_factory=PathMap)
    host: str = "127.0.0.1"
    port: int = 8060
    # Общий секрет MCP (`KD2_TOKEN`); пусто — заголовок Authorization не проверяется.
    token: str | None = None
    # Общий файл проектов и папки проектов на этой машине (или в контейнере).
    projects_file: Path = Path("projects.yaml")
    project_dirs: dict[str, Path] = field(default_factory=dict)
    # Папки живых правил проектов (`rules_dir`), доступные на запись; пусто — из projects.yaml.
    rules_dirs: dict[str, Path] = field(default_factory=dict)
    # Подключённые на запись выгрузки расширений; ключ — проект.конфигурация.номер.
    extension_dirs: dict[str, Path] = field(default_factory=dict)
    # Папка скиллов сервера для справки (`KD2_REFERENCE_DIR`); пусто — рядом с исходниками.
    reference_dir: Path | None = None
    # Публичный адрес ссылок на файлы (`KD2_PUBLIC_URL`); пусто — схема и Host запроса.
    public_url: str | None = None
    # Срок ссылки по умолчанию, секунды (`KD2_LINK_TTL`); параметр инструмента не больше часа.
    link_ttl: int = 600
    # Предел тела закачки, байты (`KD2_UPLOAD_MAX_MB`, по умолчанию 64 МиБ).
    upload_max_bytes: int = 64 * 1024 * 1024
    # Имена и маски инструментов, которых нет в списке (`KD2_DISABLE_TOOLS`, через запятую).
    disabled_tools: tuple[str, ...] = ()
    # Режим поддержки (`KD2_READ_ONLY`): без инструментов, пишущих в папки проектов и в базы.
    read_only: bool = False

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        """`KD2_CACHE_DIR`, `KD2_WORKSPACE`, `KD2_PATH_MAP`, `KD2_HOST`, `KD2_PORT`, `KD2_TOKEN`,
        `KD2_PROJECTS_FILE`, `KD2_PROJECT_DIRS`, `KD2_RULES_DIRS`, `KD2_REFERENCE_DIR`,
        `KD2_PUBLIC_URL`, `KD2_LINK_TTL`, `KD2_UPLOAD_MAX_MB`, `KD2_DISABLE_TOOLS`,
        `KD2_READ_ONLY`.

        Без `KD2_PROJECT_DIRS` папки проектов берутся из `projects.local.yaml` рядом с
        `projects.yaml` (локальный запуск без Docker); без `KD2_RULES_DIRS` папки живых правил —
        `rules_dir` проектов от этих папок. Пустой `KD2_TOKEN` — токена нет.
        `KD2_PUBLIC_URL` — база ссылок на файлы (схема и хост обязательны); пусто — из запроса.
        `KD2_LINK_TTL` — срок по умолчанию в секундах (600), не больше 3600.
        `KD2_UPLOAD_MAX_MB` — предел закачки в мебибайтах (64).
        `KD2_DISABLE_TOOLS` — имена и маски инструментов через запятую, которых нет в списке.
        `KD2_READ_ONLY` — `1`/`true`/`yes`: скрыть инструменты с эффектом `project` и `sandbox`;
        `0`/`false`/`no`/пусто — выключено; другое значение — ошибка запуска.
        """
        source = os.environ if env is None else env
        projects_file = Path(source.get("KD2_PROJECTS_FILE", "projects.yaml"))
        dirs_text = source.get("KD2_PROJECT_DIRS", "")
        if dirs_text:
            dirs = parse_project_dirs(dirs_text)
        else:
            local = projects_file.with_name("projects.local.yaml")
            dirs = load_local(local).project_dirs if local.is_file() else {}
        return cls(
            cache_dir=Path(source.get("KD2_CACHE_DIR", "cache")),
            workspace=Path(source.get("KD2_WORKSPACE", "workspace")),
            path_map=PathMap.parse(source.get("KD2_PATH_MAP", "")),
            host=source.get("KD2_HOST", "127.0.0.1"),
            port=int(source.get("KD2_PORT", "8060")),
            token=source.get("KD2_TOKEN", "").strip() or None,
            projects_file=projects_file,
            project_dirs=dirs,
            rules_dirs=parse_project_dirs(source.get("KD2_RULES_DIRS", ""), "KD2_RULES_DIRS"),
            extension_dirs=parse_project_dirs(
                source.get("KD2_EXTENSION_DIRS", ""), "KD2_EXTENSION_DIRS"
            ),
            reference_dir=Path(text) if (text := source.get("KD2_REFERENCE_DIR", "")) else None,
            public_url=_public_url(source.get("KD2_PUBLIC_URL", "")),
            link_ttl=_bounded_int(source, "KD2_LINK_TTL", 600, maximum=3600),
            upload_max_bytes=_bounded_int(source, "KD2_UPLOAD_MAX_MB", 64, maximum=None)
            * 1024
            * 1024,
            disabled_tools=tuple(
                part.strip()
                for part in source.get("KD2_DISABLE_TOOLS", "").split(",")
                if part.strip()
            ),
            read_only=_flag(source, "KD2_READ_ONLY"),
        )


def _flag(source: Mapping[str, str], name: str) -> bool:
    """Логическая переменная окружения; непонятное значение — отказ, а не молчаливое «нет»."""
    raw = source.get(name, "").strip().lower()
    if raw in {"", "0", "false", "no"}:
        return False
    if raw in {"1", "true", "yes"}:
        return True
    raise Kd2Error(f"{name} «{raw}»: нужно 1/true/yes или 0/false/no")


def _public_url(text: str) -> str | None:
    """База ссылок. Пустая строка — не задана. Хвост `/` снимается, путь-префикс сохраняется."""
    raw = text.strip()
    if not raw:
        return None
    parts = urlsplit(raw)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise Kd2Error(f"KD2_PUBLIC_URL «{raw}» должен быть адресом http или https с хостом")
    return raw.rstrip("/")


def _bounded_int(source: Mapping[str, str], key: str, default: int, *, maximum: int | None) -> int:
    """Целое из окружения. Пусто — `default`. Меньше 1 или больше `maximum` — ошибка старта."""
    raw = source.get(key, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as error:
        raise Kd2Error(f"{key} «{raw}» должно быть целым числом") from error
    if value < 1 or (maximum is not None and value > maximum):
        limit = f" от 1 до {maximum}" if maximum is not None else " не меньше 1"
        raise Kd2Error(f"{key}={value}: нужно целое{limit}")
    return value
