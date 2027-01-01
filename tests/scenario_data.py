"""Сценарии живых проверок для тестов: имена и данные вымышлены."""

import copy
from typing import Any

REF = "a9e10001-0000-4000-8000-000000000003"
OBJECT = "Справочник.Элемент"
TARGET_OBJECT = "Справочник.Позиция"


def reuse(**changes: Any) -> dict[str, Any]:
    """Постоянная запись: приход, правка, повтор."""
    return {
        "version": 1,
        "title": "Имя обновляется, дубля нет",
        "plan": "План",
        "source": "source.sandbox",
        "target": "target.sandbox",
        "record": {
            "object": OBJECT,
            "mode": "reuse",
            "ref": REF,
            "marker": {"attribute": "Наименование", "prefix": "ТЕСТ"},
            "values": {"Наименование": "ТЕСТ запись"},
        },
        "target_record": {
            "object": TARGET_OBJECT,
            "marker_attribute": "Наименование",
            "find": {"Наименование": "Наименование"},
        },
        "steps": [
            {"exchange": {}},
            {"expect": {"rows": 1, "values": {"Наименование": "ТЕСТ запись"}}},
            {"write": {"Наименование": "ТЕСТ запись, правка"}},
            {"exchange": {}},
            {
                "expect": {
                    "rows": 1,
                    "same_object": True,
                    "values": {"Наименование": "ТЕСТ запись, правка"},
                }
            },
        ],
        "finish": "restore",
    } | copy.deepcopy(changes)


def new(**changes: Any) -> dict[str, Any]:
    """Новая запись на каждый прогон."""
    data = reuse()
    data["record"] = {
        "object": OBJECT,
        "mode": "new",
        "marker": {"attribute": "Наименование", "prefix": "ТЕСТ"},
        "values": {"Наименование": "ТЕСТ {run}"},
    }
    data["steps"] = [
        {"exchange": {}},
        {"expect": {"rows": 1, "values": {"Наименование": "ТЕСТ {run}"}}},
        {"write": {"Наименование": "ТЕСТ {run} правка"}},
        {"exchange": {}},
        {
            "expect": {
                "rows": 1,
                "same_object": True,
                "values": {"Наименование": "ТЕСТ {run} правка"},
            }
        },
    ]
    del data["finish"]
    return data | copy.deepcopy(changes)
