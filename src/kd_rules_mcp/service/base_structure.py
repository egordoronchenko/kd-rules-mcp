"""Сверка структуры проекта с базой для `live_base_check`: какая структура ей соответствует."""

from pathlib import Path
from typing import Any

from kd_rules_mcp.authoring.workspace import identity_path
from kd_rules_mcp.projects import resolve
from kd_rules_mcp.service.base import ServiceBase
from kd_rules_mcp.service.views import project_structure_id
from kd_rules_mcp.structures.extensions import (
    dump_header,
    extension_names,
    extension_versions,
    find_dumps,
)


class BaseStructureMixin(ServiceBase):
    """Проверка `base.structure`."""

    def _base_structure(
        self, project: str, configuration: str, data: dict[str, Any]
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Итог сверки и шаг, который её исправит.

        Сравниваются структура проекта и собранные из той же выгрузки с другими расширениями
        (`extension_paths`): базе соответствует любая из них, ответ называет какая.
        """
        own = project_structure_id(project, configuration)
        call = {"project": project, "configuration": configuration}
        dump = self._project_dump(project, configuration)
        states = {
            item: _state(item, self.store.meta(item), data, dump)
            for item in self._project_structures(own, dump)
        }
        for structure_id, (fresh, message) in states.items():
            if fresh:
                return _check("ok", message, structure_id), []
        if own not in states:
            return (
                _check("warning", f"Структура {own} не загружена"),
                [{"tool": "structure_load_project", "arguments": call}],
            )
        # Тот же состав расширений, но не совпало другое: об этой структуре и говорит ответ.
        active = {item["name"].casefold() for item in data["extensions"] if item["active"]}
        near = next(
            (
                item
                for item in states
                if {name.casefold() for name in extension_names(self.store.meta(item))} == active
            ),
            own,
        )
        check = _check("warning", f"Структура устарела или не сверена: {states[near][1]}", near)
        meta = self.store.meta(own)
        if near == own and dump is not None and _source_path(meta) != dump:
            # Вход прежний с виду, а выгрузка не та: без `force` структура не пересоберётся.
            return check, [{"tool": "structure_load_project", "arguments": call | {"force": True}}]
        if near == own and extension_versions(meta) is None:
            return check, [{"tool": "structure_load_project", "arguments": call}]
        known = {name.casefold() for name in extension_names(meta)}
        missing = [
            item
            for item in data["extensions"]
            if item["active"] and item["name"].casefold() not in known
        ]
        if not missing or data.get("extensions_error"):
            return check, []
        return check, [self._extension_step(project, call, missing)]

    def _project_dump(self, project: str, configuration: str) -> str | None:
        """Выгрузка конфигурации проекта; папка проекта не подключена — `None`."""
        folder = self.settings.project_dirs.get(project)
        if folder is None:
            return None
        config = self._catalog().configuration(project, configuration)
        return identity_path(resolve(folder, config.dump))

    def _project_structures(self, own: str, dump: str | None) -> list[str]:
        """Структура проекта — первой, за ней остальные, собранные из той же выгрузки."""
        ids = self.store.ids()
        others = [
            item
            for item in ids
            if dump is not None and item != own and _source_path(self.store.meta(item)) == dump
        ]
        return [*([own] if own in ids else []), *others]

    def _extension_step(
        self, project: str, call: dict[str, Any], missing: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Вызов со всеми недостающими расширениями; ненайденную папку назовёт агент."""
        folders = [self._extension_dump(project, item["name"], item["version"]) for item in missing]
        step: dict[str, Any] = {"tool": "structure_load_project", "arguments": dict(call)}
        found = [self._host(path) for path in folders if path is not None]
        if found:
            step["arguments"]["extension_paths"] = found
        lost = [
            f"«{item['name']}» версии {item['version']}"
            for item, path in zip(missing, folders, strict=True)
            if path is None
        ]
        if lost:
            step["fill"] = {
                "extension_paths": f"папка XML-выгрузки расширения {', '.join(lost)} "
                "(для комплекта сервера — папка комплекта)"
            }
        return step

    def _extension_dump(self, project: str, name: str, version: str) -> Path | None:
        """Единственная выгрузка этого расширения этой версии в папках правил и рабочей."""
        roots = [self.rules_dirs().get(project), self.workspace.root]
        found = {
            identity_path(folder): folder
            for root in roots
            if root is not None
            for folder in find_dumps(root, self._connected)
            if (header := dump_header(folder)) is not None
            and (header[0].casefold(), header[1]) == (name.casefold(), version)
        }
        return next(iter(found.values())) if len(found) == 1 else None


def _source_path(meta: dict[str, str]) -> str | None:
    path = meta.get("source_path", "")
    return identity_path(Path(path)) if meta.get("source") == "xml" and path else None


def _check(status: str, message: str, structure_id: str | None = None) -> dict[str, Any]:
    view = {"check": "base.structure", "status": status, "message": message}
    return view | {"structure_id": structure_id} if structure_id else view


def _state(
    structure_id: str, meta: dict[str, str], data: dict[str, Any], dump: str | None
) -> tuple[bool, str]:
    """Соответствует ли структура базе: источник, имя и версии конфигурации и расширений."""
    cached = {name.casefold() for name in extension_names(meta)}
    # Структура собирается из активных расширений; отключённое в базе не сравнивается.
    active = {item["name"].casefold(): item for item in data["extensions"] if item["active"]}
    config = data["configuration"]
    doubts = []
    if dump is None:
        doubts.append("папка проекта не подключена: откуда структура, не сверено")
    elif _source_path(meta) != dump:
        doubts.append("структура собрана не из выгрузки проекта")
    versions = extension_versions(meta)
    if versions is None:
        doubts.append("версии расширений не сверены: структура собрана прежней версией сервера")
    else:
        other = [
            f"{item['name']}: в структуре «{versions[name]}», в базе «{item['version']}»"
            for name, item in sorted(active.items())
            if name in versions and versions[name] != item["version"]
        ]
        if other:
            doubts.append(
                f"версии расширений разные: {'; '.join(other)} — обновите выгрузку расширения и "
                "соберите структуру заново"
            )
    fresh = (
        not doubts
        and meta.get("config_name", "").casefold() == config.get("name", "").casefold()
        and meta.get("config_version") == config.get("version")
        and cached == active.keys()
        and not data.get("configuration_error")
        and not data.get("extensions_error")
    )
    return fresh, "; ".join(
        (
            f"Структура {structure_id}: {meta.get('config_name')}, "
            f"версия {meta.get('config_version')}",
            f"база: {config.get('name')}, версия {config.get('version')}",
            f"расширения только в структуре: {sorted(cached - active.keys())}, "
            f"только в базе: {sorted(active.keys() - cached)}",
            *doubts,
        )
    )
