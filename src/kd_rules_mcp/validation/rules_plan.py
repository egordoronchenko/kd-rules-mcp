"""План обмена этих правил: одно решение для проверок, сохранения и сборки расширения.

Порядок: переданное имя → парные правила регистрации → папка файла → единственный план структуры.
Папка `ExchangePlans/<план>` называет план прямо. Обычная папка (`…/ПравилаОбмена/<план>/`, снятые
из базы правила `rules/<план>/`) — только когда её имя равно имени плана одной из структур, поэтому
правилам регистрации она уступает без отказа. Имя плана 1С от регистра не зависит, наружу идёт имя
из структуры.
"""

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import get_close_matches
from pathlib import Path

from kd_rules_mcp.errors import Kd2Error

PARAMETER = "parameter"
REGISTRATION = "registration_rules"
FOLDER = "folder"
SINGLE = "single_plan"

_ORIGIN_RU = {
    PARAMETER: "назван параметром exchange_plan",
    REGISTRATION: "назван правилами регистрации",
    FOLDER: "назван папкой файла",
}
_PASS = "передайте имя плана в exchange_plan"
_PREFIX = "планобмена."


@dataclass(frozen=True, slots=True)
class PlanClues:
    """Чем назван план правил. `folders` — каталоги пути файла, от внешнего к внутреннему."""

    asked: str = ""
    registration: str = ""
    folders: tuple[str, ...] = ()

    @property
    def dump_folder(self) -> str:
        """План, названный каталогом `ExchangePlans/<план>` выгрузки конфигурации."""
        for index, part in enumerate(self.folders[:-1]):
            if part.casefold() == "exchangeplans":
                return self.folders[index + 1]
        return ""


@dataclass(frozen=True, slots=True)
class RulesPlan:
    """План в одной структуре: имя из неё и откуда взято; `name` пуст — `reason` говорит почему."""

    name: str | None
    origin: str | None = None
    reason: str = ""


def plan_name_from_path(path: Path | str | None) -> str | None:
    """Имя плана обмена, если файл правил лежит в каталоге `ExchangePlans/<Имя>`."""
    return plan_clues(rules_path=path).dump_folder or None


def plan_clues(
    asked: str | None = None,
    registration: str | None = None,
    rules_path: Path | str | None = None,
) -> PlanClues:
    """Собирает указания на план и отказывает, если они противоречат друг другу."""
    clues = PlanClues(
        _bare(asked), _bare(registration), Path(rules_path).parts[:-1] if rules_path else ()
    )
    if not clues.registration:
        return clues
    if clues.asked:
        if not _same(clues.asked, clues.registration):
            raise Kd2Error(
                f"В exchange_plan передан план «{clues.asked}», а правила регистрации — плана "
                f"«{clues.registration}»"
            )
    elif clues.dump_folder and not _same(clues.dump_folder, clues.registration):
        raise Kd2Error(
            f"Правила обмена лежат в плане «{clues.dump_folder}», а правила регистрации — плана "
            f"«{clues.registration}»"
        )
    return clues


def resolve_plans(clues: PlanClues, sides: Sequence[sqlite3.Connection | None]) -> list[RulesPlan]:
    """План правил в каждой структуре, в порядке `sides`.

    Имя выбирается одно на все стороны и ищется в каждой: у стороны, где такого плана нет, он не
    определён. Не назван ничем — у каждой стороны свой единственный план.
    """
    names = [_plan_names(side) if side is not None else None for side in sides]
    name, origin = _named(clues, [item for known in names if known for item in known])
    return [_side_plan(known, name, origin) for known in names]


def require_asked_plan(clues: PlanClues, sides: Sequence[sqlite3.Connection | None]) -> None:
    """Переданного плана нет ни в одной структуре — ошибка с похожими именами.

    Структур нет — сверять не с чем, и проверки, которым нужен план, всё равно пропускаются.
    """
    opened = [side for side in sides if side is not None]
    if not clues.asked or not opened:
        return
    known = sorted({name for side in opened for name in _plan_names(side)})
    if any(_same(name, clues.asked) for name in known):
        return
    folded = {name.casefold(): name for name in known}
    close = [folded[item] for item in get_close_matches(clues.asked.casefold(), folded, n=5)]
    hint = ", ".join(close) if close else "нет"
    raise Kd2Error(f"План обмена «{clues.asked}» в структурах не найден; похожие: {hint}")


def _named(clues: PlanClues, known: Sequence[str]) -> tuple[str, str]:
    for name, origin in (
        (clues.asked, PARAMETER),
        (clues.registration, REGISTRATION),
        (clues.dump_folder, FOLDER),
    ):
        if name:
            return name, origin
    folders = {item.casefold() for item in clues.folders}
    matched = {item.casefold(): item for item in known if item.casefold() in folders}
    if len(matched) == 1:
        return next(iter(matched.values())), FOLDER
    return "", ""


def _side_plan(known: list[str] | None, name: str, origin: str) -> RulesPlan:
    if known is None:
        return RulesPlan(None, reason="структура не передана")
    if name:
        for item in known:
            if _same(item, name):
                return RulesPlan(item, origin)
        return RulesPlan(
            None,
            reason=f"плана обмена «{name}» ({_ORIGIN_RU[origin]}) в структуре нет; если план "
            f"другой, {_PASS}",
        )
    if len(known) == 1:
        return RulesPlan(known[0], SINGLE)
    if not known:
        return RulesPlan(None, reason="в структуре нет планов обмена")
    return RulesPlan(
        None,
        reason=f"план обмена этих правил не определён: в структуре их {len(known)}, папка файла ни "
        f"один не называет — {_PASS}",
    )


def _plan_names(connection: sqlite3.Connection) -> list[str]:
    rows = connection.execute(
        "SELECT name FROM objects WHERE kind = 'ПланОбмена' AND is_group = 0 ORDER BY name"
    )
    return [str(row[0]) for row in rows]


def _bare(name: str | None) -> str:
    text = (name or "").strip()
    return text[len(_PREFIX) :] if text.casefold().startswith(_PREFIX) else text


def _same(left: str, right: str) -> bool:
    return left.casefold() == right.casefold()
