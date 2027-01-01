"""`message_read`: что на самом деле лежит в сохранённом сообщении обмена КД 2.

Читатель — `kd2/message.py`; здесь путь, перевод имени реквизита по открытым правилам и советы.
Ответ показывает содержимое файла, а не результат загрузки: поиск в приёмнике, замещение
и обработчики загрузки в нём не видны.
"""

import io
from collections.abc import Sequence
from typing import Any

from kd_rules_mcp.errors import Kd2Error
from kd_rules_mcp.kd2.message import (
    MessageData,
    ObjectQuery,
    PropertyName,
    cut,
    normalized_ref,
    read_header,
    read_message,
)
from kd_rules_mcp.kd2.model import ExchangeRules, Node
from kd_rules_mcp.service.base import ServiceBase
from kd_rules_mcp.service.views import page_limit, slice_rows
from kd_rules_mcp.validation.address import pks_address, pks_segments, side_kind, side_name
from kd_rules_mcp.validation.pks_export import sent_parameter
from kd_rules_mcp.validation.property_trace import parse_property_name

_NOTE = "Содержимое файла, а не результат загрузки в приёмник"
_NEXT = {
    "absent": (
        "Объекта в сообщении нет. Почему: rules_trace этого объекта (отбор и обработчики ПВД, ПКО)"
        " и live_registration_check (зарегистрирован ли он на узле)"
    ),
    "uncertain": "Файл не доказывает ни наличия, ни отсутствия объекта: причины — в reasons",
    "reference_only": (
        "Передана только ссылка: приёмник найдёт или создаст объект по полям поиска, остальных"
        " реквизитов в сообщении нет. Почему объект не ушёл целиком: rules_trace"
    ),
    "deleted": "Передано только удаление объекта",
}


class MessageMixin(ServiceBase):
    """Чтение сохранённого сообщения КД 2."""

    def message_read(
        self,
        path: str,
        object: str | None = None,
        ref: str | None = None,
        property: str | None = None,
        project_id: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        object = (object or "").strip() or None
        ref = (ref or "").strip() or None
        if ref is not None and object is None:
            raise ValueError("ref требует object: тип («Справочник.Контрагенты») или код ПКО")
        if property is not None and ref is None:
            raise ValueError("property требует object и ref: реквизит ищется у одного объекта")
        if project_id is not None and property is None:
            raise ValueError(
                "project_id нужен только вместе с property: он переводит имя реквизита"
            )
        if ref is not None:
            normalized_ref(ref)
        if offset < 0:
            raise Kd2Error(f"Смещение страницы не может быть отрицательным: {offset}")
        limit = page_limit(limit)
        file = self._read_path(path)
        if not file.is_file():
            raise Kd2Error(f"«{path}» — не файл: передайте файл сообщения")
        names = _Names(property, self._message_rules(project_id)) if property is not None else None
        with file.open("rb") as stream:
            if names is not None:
                names.check(read_header(stream))
            query = None
            if object is not None:
                query = ObjectQuery(
                    object, ref, names.of if names is not None else None, False, offset, limit
                )
            data = read_message(stream, query)
        view = _message_view(data)
        if data.answer is None:
            return view | {
                "objects": slice_rows(data.objects, offset, limit),
                "record_sets": slice_rows(data.record_sets, offset, limit),
                "deletions": slice_rows(data.deletions, offset, limit),
                "service_elements": data.service_elements,
                "unknown_elements": slice_rows(data.unknown_elements, offset, limit),
            }
        if data.unknown_elements:
            view["unknown_elements"] = slice_rows(data.unknown_elements, 0, 20)
        view |= {"object": object, **data.answer}
        if ref is None:
            if not data.answer["type_found"]:
                view["next"] = (
                    f"«{object}» нет ни в правилах сообщения, ни в данных: проверьте имя;"
                    " типы и коды показывает message_read без object"
                )
            return view
        form = data.answer["form"]
        if form in _NEXT:
            view["next"] = _NEXT[form]
        if names is not None:
            names.describe(view, data)
        return view

    def _message_rules(self, project_id: str | None) -> dict[str, Any] | None:
        """Снимок нужного из проекта правил: чтение файла идёт без блокировки проектов."""
        if project_id is None:
            return None
        with self._lock:
            rules: ExchangeRules = self._exchange(project_id)
            return {
                "project_id": project_id,
                "id": str(rules.root.values.get("Ид", "")).strip(),
                "created": str(rules.root.values.get("ДатаВремяСоздания", "")).strip(),
                "pko": {pko.code.casefold(): _translations(pko) for pko in rules.pko()},
            }


def _message_view(data: MessageData) -> dict[str, Any]:
    header, exchange = data.header, data.exchange
    view: dict[str, Any] = {
        "note": _NOTE,
        "complete": data.complete,
        "source": header.get("ИмяКонфигурацииИсточника") or None,
        "target": header.get("ИмяКонфигурацииПриемника") or None,
        "exported_at": header.get("ДатаВыгрузки") or None,
        "exchange_plan": exchange.get("ПланОбмена") or None,
        "from_node": exchange.get("ОтКого") or None,
        "to_node": exchange.get("Кому") or None,
        "message_number": exchange.get("НомерИсходящегоСообщения") or None,
        "received_number": exchange.get("НомерВходящегоСообщения") or None,
        "rules_id": header.get("ИдПравилКонвертации") or data.rules_id or None,
        "rules_created": data.rules_created or None,
        "rules_in_message": len(data.rules),
    }
    if data.stopped is not None:
        view["stopped"] = data.stopped
    return view


# --- Имя реквизита источника ---------------------------------------------------------------------


def _translations(pko: Node) -> list[dict[str, Any]]:
    """ПКС правила: имя источника → под каким именем реквизит стоит в сообщении."""
    rows: list[dict[str, Any]] = []

    def visit(container: Node, prefix: str, table: tuple[str, str] | None, disabled: bool) -> None:
        for segment, item in zip(pks_segments(container), container.items, strict=True):
            path = f"{prefix}{segment}"
            source = side_name(item, "Источник").strip()
            target = side_name(item, "Приемник").strip()
            off = disabled or item.attrs.get("Отключить") is True
            row: dict[str, Any] = {
                # Пустое имя источника исполнитель берёт у приёмника (БСП:11271, БСП:11526-11534).
                "source": (source or target).casefold(),
                "source_table": table[0].casefold() if table else None,
                "table": table[1] if table else None,
                "parameter": False,
                "address": pks_address(pko.code, path),
                "disabled": off,
            }
            if item.is_group:
                kind = side_kind(item, "Приемник")
                # Остальные группы — простая группировка: их ПКС пишутся в сам объект
                # (БСП:11175-11178).
                if kind in ("ТабличнаяЧасть", "НаборЗаписейПоследовательности") or (
                    "НаборДвижений" in kind
                ):
                    rows.append(row | {"name": target})
                    visit(item, f"{path}/", (source or target, target), off)
                else:
                    visit(item, f"{path}/", table, off)
                continue
            parameter = sent_parameter(item).strip()
            if parameter or target:
                rows.append(row | {"name": parameter or target, "parameter": bool(parameter)})

    properties = pko.child("Свойства")
    if properties is not None:
        visit(properties, "", None, False)
    return rows


class _Names:
    """Имена реквизита в сообщении: там имена приёмника, имя источника переводят правила."""

    def __init__(self, property: str, rules: dict[str, Any] | None) -> None:
        self.leaf, self.table = parse_property_name(property)
        self.literal = PropertyName(self.leaf, self.table)
        self.rules = rules
        self.applied = False
        self.warnings: list[str] = []
        self.message_id = ""
        self.used: dict[str, list[dict[str, Any]]] = {}
        self.unknown_rules: list[str] = []

    def check(self, header: dict[str, str]) -> None:
        if self.rules is None:
            return
        self.message_id = header.get("ИдПравилКонвертации", "")
        own = self.rules["id"]
        self.applied = bool(own) and own.casefold() == self.message_id.casefold()
        if not self.applied:
            self.warnings.append(
                f"Идентификатор правил сообщения «{self.message_id}» не совпал с открытыми"
                f" правилами «{own}»: имя реквизита не переведено, ищется имя приёмника"
            )

    def of(self, codes: Sequence[str]) -> list[PropertyName]:
        if self.rules is None or not self.applied:
            return [self.literal]
        names: list[PropertyName] = []
        for code in codes:
            rows = self.rules["pko"].get(code.casefold())
            if rows is None:
                if code not in self.unknown_rules:
                    self.unknown_rules.append(code)
                continue
            table = self.table.casefold() if self.table else None
            found = [
                row
                for row in rows
                if row["source"] == self.leaf.casefold() and row["source_table"] == table
            ]
            self.used[code] = found
            names += [PropertyName(row["name"], row["table"], row["parameter"]) for row in found]
        # ПКС с таким именем источника нет: остаётся считать его именем приёмника.
        return list(dict.fromkeys(names)) or [self.literal]

    def describe(self, view: dict[str, Any], data: MessageData) -> None:
        """Перевод, предупреждения и совет по состоянию реквизита."""
        warnings = list(self.warnings)
        if self.rules is not None:
            translation: dict[str, Any] = {
                "project_id": self.rules["project_id"],
                "applied": self.applied,
                # Равный идентификатор не доказывает ту же версию правил: сравните даты.
                "rules_created": self.rules["created"] or None,
                "message_rules_created": data.rules_created or None,
            }
            if self.used:
                translated = [
                    {
                        "rule": code,
                        "names": [
                            {
                                "name": f"{row['table']}.{row['name']}"
                                if row["table"]
                                else row["name"],
                                "parameter": row["parameter"],
                                "address": row["address"],
                            }
                            | ({"disabled": True} if row["disabled"] else {})
                            for row in rows
                        ],
                    }
                    | ({} if rows else {"note": "ПКС с таким именем источника нет"})
                    for code, rows in self.used.items()
                ]
                translation |= cut("rules", translated, 20)
            view["translation"] = translation
            if self.unknown_rules:
                warnings.append(
                    "В открытых правилах нет ПКО: "
                    + ", ".join(self.unknown_rules[:20])
                    + (f" и ещё {more}" if (more := len(self.unknown_rules) - 20) > 0 else "")
                    + " — для них ищется имя приёмника"
                )
        if warnings:
            view["warnings"] = warnings
        # Есть сам объект — ответ о реквизите в нём: в ссылках на него реквизита и не бывает.
        # «Нет в сообщении» — только когда показаны все места, во всех его нет и сомнений нет.
        shown = view["places"] or view["references"]["items"]
        total = view["places_total"] or view["references"]["total"]
        states = {place["property"]["state"] for place in shown if "property" in place}
        if states != {"missing"} or len(shown) < total or "reasons" in view:
            return
        advice = f"Реквизита нет в сообщении: rules_trace с property=«{self.literal.text}»"
        if not self.applied:
            advice = (
                "Реквизита с таким именем нет, но в сообщении имена приёмника: если это имя"
                " источника, передайте project_id открытых правил этого обмена. Почему реквизит"
                f" не выгружен: rules_trace с property=«{self.literal.text}»"
            )
        view["next"] = f"{view['next']}. {advice}" if "next" in view else advice


# --- Прогон обмена -------------------------------------------------------------------------------


def run_message_view(message: bytes | None, object: str, ref: str) -> dict[str, Any]:
    """Поля прогона о сообщении: `message_object` и предупреждение. Выгрузки не было — пусто."""
    if message is None:
        return {}
    found = run_message_object(message, object, ref)
    warning = run_warning(found)
    return {"message_object": found} | ({"warnings": [warning]} if warning else {})


def run_message_object(message: bytes, object: str, ref: str) -> dict[str, Any]:
    """Поле `message_object` прогона. Сбой чтения прогон не останавливает: форма — `uncertain`."""
    try:
        data = read_message(
            io.BytesIO(message), ObjectQuery(object, ref, _no_names, source_type=True, limit=1)
        )
        answer = data.answer
        assert answer is not None
    except Exception as error:
        return {
            "form": "uncertain",
            "reasons": [{"reason": "message_not_read", "message": str(error)}],
        }
    result: dict[str, Any] = {"form": answer["form"]}
    if "reasons" in answer:
        result["reasons"] = answer["reasons"]
    place = data.main
    if place is not None:
        for name in ("line", "address", "rule", "rules", "source_type", "target_type", "complete"):
            # Полное число укороченного списка идёт вместе со списком.
            result |= {key: place[key] for key in (name, f"{name}_total") if key in place}
    result["places_total"] = answer["places_total"]
    result["references_total"] = answer["references"]["total"]
    if "exact" in answer["references"]:
        result["references_exact"] = False
    return result


def _no_names(_codes: Sequence[str]) -> Sequence[PropertyName]:
    return ()


def run_warning(found: dict[str, Any]) -> str | None:
    """Что проверить, если объект не ушёл целиком."""
    checks = {
        "absent": (
            "Объекта нет в выгруженном сообщении: проверьте отбор и обработчики ПВД (rules_trace)"
            " и регистрацию на узле (live_registration_check)"
        ),
        "reference_only": (
            "В сообщении только ссылка на объект, его реквизиты не выгружены: проверьте отбор ПВД и"
            " ПКО (rules_trace) и регистрацию на узле (live_registration_check)"
        ),
        "deleted": (
            "В сообщении только удаление объекта: проверьте отбор и обработчики ПВД (rules_trace)"
        ),
        "uncertain": (
            "Не доказано, что объект попал в сообщение: причины — в message_object.reasons,"
            " подробности — message_read по message_path"
        ),
    }
    return checks.get(found["form"])
