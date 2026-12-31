"""Направление ПКО, которое выставит загрузчик «Конвертации данных 3».

Повторяет ЗагрузкаМодуляМенеджера: сначала области процедуры ДобавитьПКО_<код>
(reference/kd3-cfg/DataProcessors/ЗагрузкаМодуляМенеджера/Ext/ManagerModule.bsl:2309-2327),
затем построчный поиск в теле ЗаполнитьПравилаКонвертацииОбъектов (1583, 2346-2383).
Сравнение строк — как СтрНайти, с учётом регистра.
"""

from __future__ import annotations

from dataclasses import dataclass

from kd_rules_mcp.ed.model import (
    EdDocument,
    ObjectRule,
    PredefinedRule,
    Routine,
    RuleUse,
    SourceFile,
)

SEND = "send"
RECEIVE = "receive"
_BOTH = frozenset({SEND, RECEIVE})
_FILL = "ЗаполнитьПравилаКонвертацииОбъектов"
_PKO_PREFIX = "ДобавитьПКО_"
_PKPD_FILL = "ЗаполнитьПравилаКонвертацииПредопределенныхДанных"
_PKPD_NAME = "ПравилоКонвертации.ИмяПКПД"
_PKPD_DIRECTIONS = (
    'Если НаправлениеОбмена = "Отправка" Тогда',
    'Если НаправлениеОбмена = "Получение" Тогда',
)
_PKPD_CONDITION = "ПараметрСеанса_ВспомогательныеДанныеED.Получить("
# reference/kd3-cfg/DataProcessors/ЗагрузкаМодуляМенеджера/Ext/ManagerModule.bsl:2417-2442
_SERVICE_REGIONS = (
    "ЗаполнитьПравилаОбработкиДанных",
    "ПОД",
    "ЗаполнитьПравилаКонвертацииОбъектов",
    "ПКО_ЕстьПолучение",
    "ПКО_ТолькоОтправка",
    "Конвертация_Параметры_ПОД_ПередОбработкой",
    "Конвертация_Параметры_ПОД_ПриОбработке",
    "Конвертация_Параметры_ПОД_ВыборкаДанных",
    "Конвертация_Параметры_ПКО_ПередОтправкойДанных",
    "Конвертация_Параметры_ПКО_ПриОтправкеДанных",
    "Конвертация_Параметры_ПКО_ПриКонвертацииДанныхXDTO",
    "Конвертация_Параметры_ПКО_ПередЗаписьюПолученныхДанных",
    "ПрограммныйИнтерфейс",
    "ПроцедурыКонвертации",
    "ОбщегоНазначения",
    "СлужебныеПроцедурыИФункции",
    "Алгоритмы",
    "ОбработчикиКонвертации",
)
# reference/kd3-cfg/DataProcessors/ВыгрузкаМодуля/Ext/ObjectModule.bsl:2576-2597, 2609-2637
SEND_EVENTS = ("ПриОтправкеДанных",)
RECEIVE_EVENTS = (
    "ПриПолученииЗапросаВыгрузкиОбъекта",
    "ПриУдаленииОбъектаИБ",
    "ПриКонвертацииДанныхXDTO",
    "ПередЗаписьюПолученныхДанных",
    "ПослеКонвертацииОбъекта",
    "ПослеЗагрузкиВсехДанных",
)
_LOADING_BREAKS = "загрузка прервётся: «#КонецОбласти» без открытой области"
_BUILTIN_AFTER_LOAD = "ПослеЗагрузкиВсехДанных"
# Код ПКО в КД 3 — строка этой длины, лишнее отбрасывается при записи:
# reference/kd3-cfg/Catalogs/ПравилаКонвертацииОбъектов.xml:43, ManagerModule.bsl:1527 и 1584.
CODE_LENGTH = 50
# То же у ПКПД и алгоритмов (…/Catalogs/ПравилаКонвертацииПредопределенныхДанных.xml:43,
# Алгоритмы.xml:43; ManagerModule.bsl:1234, 1755), у ПОД — наименование в 150 знаков
# (ПравилаОбработкиДанных.xml:44; ManagerModule.bsl:1342).
POD_NAME_LENGTH = 150
_POD_PREFIX = "ДобавитьПОД_"
# Служебные части имени в порядке проверки загрузчика: они ищутся подстрокой и у процедуры самого
# правила (reference/kd3-cfg-3.1.6.18/…/ManagerModule.bsl:898-911, 912-943).
_PKO_PARTS = (
    "_ПриОтправкеДанных",
    "_ПриПолученииЗапросаВыгрузкиОбъекта",
    "_ПриУдаленииОбъектаИБ",
    "_ПослеКонвертацииОбъекта",
    "_ПриКонвертацииДанныхXDTO",
    "_ПослеЗагрузкиВсехДанных",
    "_ПередЗаписьюПолученныхДанных",
)
_POD_PARTS = ("_ПриОбработке", "_ВыборкаДанных")
_SELECTION = "_ВыборкаДанных"
# reference/kd3-cfg/DataProcessors/ЗагрузкаМодуляМенеджера/Ext/ManagerModule.bsl:2160-2174
_ALGORITHMS_START = ("// АЛГОРИТМЫ", "#Область Алгоритмы", "//  Алгоритмы")
_ALGORITHMS_END = (
    "// ПАРАМЕТРЫ КОНВЕРТАЦИИ",
    "#Область Параметры",
    "ЗаполнитьПараметрыКонвертации",
    "ОбработчикиКонвертации",
)


@dataclass(frozen=True, slots=True)
class LoaderDirection:
    """Итог загрузчика и модели для одного ПКО документа.

    `lost` — направления модуля, которых не будет после загрузки, `gained` — лишние. `cut_code` —
    код, под которым КД 3 запомнит правило, если он не равен имени; `code_problem` — почему он
    другой или почему правило не появится вовсе (тогда `cut_code` пуст). `call_line` — точный вызов
    потерянного направления. `lost_routines` зависит только от загрузчика: генератор не выводит
    обработчики остальных направлений, даже если ПКО в модуле не вызвано.
    """

    pko: ObjectRule
    loader: frozenset[str] | None
    loader_reason: str | None
    model: frozenset[str] | None
    model_reason: str | None
    decided_region: str | None
    decided_line: int | None
    decided_text: str | None
    call_line: int | None
    lost: frozenset[str]
    gained: frozenset[str]
    cut_code: str | None
    code_problem: str | None
    lost_routines: tuple[str, ...]
    not_exported: bool
    lost_after_load_ref: str | None
    lost_search: bool


@dataclass(frozen=True, slots=True)
class _RegionDecision:
    directions: frozenset[str]
    region: str | None


@dataclass(frozen=True, slots=True)
class _TextDecision:
    directions: frozenset[str]
    line: int | None
    text: str | None


def loader_directions(document: EdDocument) -> tuple[LoaderDirection, ...]:
    """По одному итогу на каждое ПКО, в порядке документа."""
    source = document.files[0] if document.files else None
    lines = _file_lines(source) if source is not None else []
    offsets = source.line_offsets if source is not None else ()
    fills = [routine for routine in document.routines if _FILL in routine.name]
    algorithms = algorithm_routines(document)
    regions = _open_regions(document, lines)
    if regions is None:
        return tuple(_unknown(document, rule, _LOADING_BREAKS) for rule in document.pko)
    # Регистр не различаем: одинаковы ли для базы коды «а» и «А», по коду КД 3 не видно.
    # Алгоритм загрузчик узнаёт раньше имени, вторым ПКО он не станет (ManagerModule.bsl:894-898).
    codes = [
        (_stored_code(rule.procedure_name)[0] or "").casefold()
        for rule in document.pko
        if _routine_id(document, rule) not in algorithms
    ]
    duplicate = {code for code in codes if code and codes.count(code) > 1}
    result: list[LoaderDirection] = []
    for rule in document.pko:
        result.append(_one(document, rule, lines, offsets, fills, duplicate, algorithms, regions))
    return tuple(result)


def loading_break(document: EdDocument) -> str | None:
    """Почему загрузка модуля прервётся целиком: тогда о правилах по отдельности сказать нечего."""
    source = document.files[0] if document.files else None
    broken = source is not None and _open_regions(document, _file_lines(source)) is None
    return _LOADING_BREAKS if broken else None


def lost_pod_reason(procedure_name: str) -> str | None:
    """Почему КД 3 запомнит ПОД под другим именем (…:833-840, 898-911); `None` — под своим."""
    if not procedure_name.startswith(_POD_PREFIX):
        return f"процедура названа не «{_POD_PREFIX}…» с учётом регистра"
    part = next((part for part in _POD_PARTS if part in procedure_name), None)
    if part is None and procedure_name.count(_POD_PREFIX) > 1:
        part = _POD_PREFIX
    if part is not None:
        return f"имя содержит «{part}»"
    if len(procedure_name) - len(_POD_PREFIX) > POD_NAME_LENGTH:
        return f"имя длиннее {POD_NAME_LENGTH} знаков"
    return None


def renamed_entities(document: EdDocument) -> list[str]:
    """ПОД, ПКПД и алгоритмы, которые КД 3 не вернёт прежними, с причиной."""
    algorithms = algorithm_routines(document)
    by_span = {routine.span: routine.entity_id for routine in document.routines}
    long = f"имя длиннее {CODE_LENGTH} знаков"
    found: list[tuple[str, str]] = []
    result: list[str] = []
    for pod in document.pod:
        # Алгоритм загрузчик узнаёт раньше, чем смотрит на имя (ManagerModule.bsl:894-899).
        if by_span.get(pod.span) in algorithms:
            result.append(f"{pod.procedure_name}: загрузчик примет ПОД за алгоритм")
        elif (reason := lost_pod_reason(pod.procedure_name)) is not None:
            found.append((pod.procedure_name, reason))
    lines = _file_lines(document.files[0]) if document.files else []
    for rule in document.pkpd:
        stored = _pkpd_name(document, rule, lines)
        if stored is None:
            result.append(
                f"ПКПД «{rule.name}»: загрузчик не узнает строку с именем, правило пропадёт"
            )
        elif len(stored) > CODE_LENGTH:
            found.append((f"ПКПД «{rule.name}»", long))
        elif stored != rule.name:
            found.append((f"ПКПД «{rule.name}»", f"загрузчик прочтёт имя как «{stored}»"))
    for routine in document.routines:
        if routine.entity_id in algorithms and len(routine.name) > CODE_LENGTH:
            found.append((f"алгоритм «{routine.name}»", long))
    result += [f"{name}: {reason}, под своим именем не вернётся" for name, reason in found]
    return result


def _pkpd_name(document: EdDocument, rule: PredefinedRule, lines: list[str]) -> str | None:
    """Имя ПКПД, как его прочтёт загрузчик; `None` — строку с именем он не узнает.

    Процедуру и строку он ищет подстрокой с учётом регистра, но сначала проверяет служебные части
    всей строки вместе с комментарием: условие направления и «КонецЕсли» её пропускают. Имя
    берёт между первыми двумя кавычками без «;» и крайних пробелов, поэтому удвоенная кавычка
    внутри имени его обрывает
    (reference/kd3-cfg-3.1.6.18/…/ManagerModule.bsl:809, 1676-1711, 2473-2494).
    """
    span = rule.span
    if not any(
        _PKPD_FILL in routine.name
        and routine.span.char_start <= span.char_start < routine.span.char_end
        for routine in document.routines
    ):
        return None
    for line in lines[span.line_start - 1 : span.line_end]:
        text = line.strip()
        if _PKPD_NAME in text and not text.startswith("//") and not _pkpd_skipped(text):
            return _text_after_equals(text)
    return None


def _pkpd_skipped(line: str) -> bool:
    """Ветки разбора строки до имени ПКПД, по порядку загрузчика (ManagerModule.bsl:1682-1695)."""
    if any(mark in line for mark in _PKPD_DIRECTIONS):
        return True
    return _PKPD_CONDITION not in line and "КонецЕсли" in line


def direction_events(directions: frozenset[str]) -> tuple[str, ...]:
    """События, которые генератор выводит только для этих направлений."""
    groups = ((SEND, SEND_EVENTS), (RECEIVE, RECEIVE_EVENTS))
    return tuple(event for direction, group in groups if direction in directions for event in group)


def algorithm_routines(document: EdDocument) -> frozenset[str]:
    """Идентификаторы процедур, которые загрузчик примет за алгоритмы.

    Границы он ищет подстрокой в каждой строке модуля, конец запоминает один раз
    (reference/kd3-cfg/…/ManagerModule.bsl:2160-2207, 2331-2333).
    """
    source = document.files[0] if document.files else None
    if source is None:
        return frozenset()
    ends = {routine.span.line_end: routine.entity_id for routine in document.routines}
    regions: list[str] = []
    start = 0
    finished = False
    found: set[str] = set()
    for number, line in enumerate(_file_lines(source), 1):
        if any(mark in line for mark in _ALGORITHMS_START):
            start = number + 1
        elif any(mark in line for mark in _ALGORITHMS_END) and 0 < start < number:
            finished = True
        if "#Область" in line:
            regions.append(line.replace("#Область", "").strip())
        elif "#КонецОбласти" in line and regions:
            closed = regions.pop()
            finished = finished or (closed == "Алгоритмы" and 0 < start < number)
        if number in ends and 0 < start <= number and not finished:
            found.add(ends[number])
    return frozenset(found)


def _open_regions(document: EdDocument, lines: list[str]) -> dict[str, tuple[str, ...]] | None:
    """Области, открытые на последней строке процедуры, как их видит загрузчик.

    Директиву он ищет подстрокой с учётом регистра, поэтому комментарий `// #Область Отправка`
    открывает область, а `#область` — нет; у пустого стека обращение по индексу −1 прерывает
    загрузку (reference/kd3-cfg-3.1.6.18/…/ManagerModule.bsl:2191-2200). `None` — прервётся.
    """
    ends = {routine.span.line_end: routine.entity_id for routine in document.routines}
    stack: list[str] = []
    found: dict[str, tuple[str, ...]] = {}
    for number, line in enumerate(lines, 1):
        if "#Область" in line:
            stack.append(line.replace("#Область", "").strip())
        elif "#КонецОбласти" in line:
            if not stack:
                return None
            stack.pop()
        if number in ends:
            found[ends[number]] = tuple(stack)
    return found


def _unknown(document: EdDocument, rule: ObjectRule, reason: str) -> LoaderDirection:
    uses = _uses_of(document, rule)
    model, model_reason = _model_direction(uses)
    return LoaderDirection(
        pko=rule,
        loader=None,
        loader_reason=reason,
        model=model,
        model_reason=model_reason,
        decided_region=None,
        decided_line=None,
        decided_text=None,
        call_line=uses[0].span.line_start if uses else None,
        lost=frozenset(),
        gained=frozenset(),
        cut_code=None,
        code_problem=None,
        lost_routines=(),
        not_exported=False,
        lost_after_load_ref=None,
        lost_search=False,
    )


def _call_line(uses: list[RuleUse], lost: frozenset[str]) -> int | None:
    """Первый вызов потерянного направления, а если потерь нет — просто первый."""
    chosen = next((use for use in uses if use.direction in lost or use.direction == "both"), None)
    if not lost or chosen is None:
        chosen = uses[0] if uses else None
    return chosen.span.line_start if chosen is not None else None


def _one(
    document: EdDocument,
    rule: ObjectRule,
    lines: list[str],
    offsets: tuple[int, ...],
    fills: list[Routine],
    duplicate: set[str],
    algorithms: frozenset[str],
    regions: dict[str, tuple[str, ...]],
) -> LoaderDirection:
    uses = _uses_of(document, rule)
    model, model_reason = _model_direction(uses)
    code = _pko_code(rule.procedure_name)
    saved, problem = _stored_code(rule.procedure_name)
    loader, loader_reason, region, line, text = _loader_direction(
        document, rule, code, lines, offsets, fills, duplicate, algorithms, regions
    )
    lost: frozenset[str] = frozenset()
    gained: frozenset[str] = frozenset()
    lost_routines: tuple[str, ...] = ()
    not_exported = False
    lost_ref: str | None = None
    lost_search = False
    known = bool(uses) and loader is not None and model is not None
    if known and model is not None and loader is not None:
        lost = model - loader
        gained = loader - model
        not_exported = not loader and bool(model)
        if RECEIVE in lost:
            lost_ref = _after_load_algorithm_ref(document, rule, code, algorithms)
            lost_search = bool(rule.search_sets)
    if loader is not None:
        lost_routines = _lost_routines(document, rule, code, loader, algorithms)
    return LoaderDirection(
        pko=rule,
        loader=loader,
        loader_reason=loader_reason,
        model=model,
        model_reason=model_reason,
        decided_region=region,
        decided_line=line,
        decided_text=text,
        call_line=_call_line(uses, lost),
        lost=lost,
        gained=gained,
        cut_code=saved if problem is not None else None,
        code_problem=problem,
        lost_routines=lost_routines,
        not_exported=not_exported,
        lost_after_load_ref=lost_ref,
        lost_search=lost_search,
    )


def _loader_direction(
    document: EdDocument,
    rule: ObjectRule,
    code: str,
    lines: list[str],
    offsets: tuple[int, ...],
    fills: list[Routine],
    duplicate: set[str],
    algorithms: frozenset[str],
    regions: dict[str, tuple[str, ...]],
) -> tuple[frozenset[str] | None, str | None, str | None, int | None, str | None]:
    saved, problem = _stored_code(rule.procedure_name)
    routine_id = _routine_id(document, rule)
    if routine_id in algorithms:
        return None, "загрузчик примет ПКО за алгоритм", None, None, None
    if saved is not None and saved.casefold() in duplicate:
        return None, f"КД 3 запомнит под кодом «{saved}» больше одного ПКО", None, None, None
    if saved is None:
        return frozenset(), None, None, None, None
    region = _region_direction(rule.procedure_name, regions.get(routine_id or "", ()))
    if region.directions:
        return region.directions, None, region.region, None, None
    fill = _fill_for(fills, rule)
    if fill is None:
        return None, "нет процедуры ЗаполнитьПравилаКонвертацииОбъектов", None, None, None
    if problem is not None:
        # Процедуру ищут точно по записанному коду и не находят (ManagerModule.bsl:2366-2369).
        return frozenset(), None, None, None, None
    text = _text_direction(fill, code, lines, offsets)
    return text.directions, None, None, text.line, text.text


def _region_direction(procedure_name: str, regions: tuple[str, ...]) -> _RegionDecision:
    """Обход открытых областей от внутренней к внешней, признаки накапливаются."""
    send = False
    receive = False
    decided: str | None = None
    for raw in reversed(regions):
        name = raw.strip()
        folded = name.lower()
        if "отправкаиполучение" in folded or "отправка_и_получение" in folded:
            send = True
            receive = True
            decided = name
        elif "отправка" in folded:
            send = True
            decided = name
        elif "получение" in folded:
            receive = True
            decided = name
        if procedure_name.find(name) >= 0 or _service_region(name):
            continue
        break
    directions = frozenset(flag for flag, on in ((SEND, send), (RECEIVE, receive)) if on)
    return _RegionDecision(directions, decided if directions else None)


def _service_region(name: str) -> bool:
    return any(marker in name for marker in _SERVICE_REGIONS)


def _routine_id(document: EdDocument, rule: ObjectRule) -> str | None:
    return next((r.entity_id for r in document.routines if r.span == rule.span), None)


def _fill_for(fills: list[Routine], rule: ObjectRule) -> Routine | None:
    """Последняя выше ПКО, а если такой нет — первая в модуле (ManagerModule.bsl:514-521, 813)."""
    found: Routine | None = fills[0] if fills else None
    for fill in fills:
        if fill.span.char_start < rule.span.char_start:
            found = fill
    return found


def _text_direction(
    fill: Routine, code: str, lines: list[str], offsets: tuple[int, ...]
) -> _TextDecision:
    needle = _PKO_PREFIX + code
    direction = ""
    body = fill.body_span
    for index, offset in enumerate(offsets):
        # body_span.line_start часто указывает на строку заголовка: начало диапазона —
        # конец заголовка, а не первая строка тела.
        if offset < body.char_start or offset >= body.char_end:
            continue
        number = index + 1
        if not 1 <= number <= len(lines):
            continue
        raw = lines[number - 1]
        # reference/kd3-cfg/…/ManagerModule.bsl:2288-2291 — снимается один первый символ табуляции.
        stripped = raw[1:] if raw.startswith("\t") else raw
        if stripped.startswith("//") or stripped.strip() == "":
            continue
        if "НаправлениеОбмена" in stripped:
            direction = _text_after_equals(stripped)
            continue
        if "КонецЕсли" in stripped:
            direction = ""
            continue
        if needle in stripped:
            if direction == "Отправка":
                found = frozenset({SEND})
            elif direction == "Получение":
                found = frozenset({RECEIVE})
            else:
                found = _BOTH
            return _TextDecision(found, number, raw)
    return _TextDecision(frozenset(), None, None)


def _text_after_equals(line: str) -> str:
    """reference/kd3-cfg/…/ManagerModule.bsl:2473-2494."""
    pos = line.find("=")
    if pos < 0:
        return ""
    result = line[pos + 1 :].strip().replace(";", "")
    if '"' in result:
        first = result.find('"')
        second = result.find('"', first + 1)
        if first >= 0 and second >= 0:
            result = result[first + 1 : second].strip()
    return result


def _model_direction(uses: list[RuleUse]) -> tuple[frozenset[str] | None, str | None]:
    if not uses:
        return frozenset(), None
    directions: set[str] = set()
    for use in uses:
        if use.direction is None:
            return None, "направление в модуле неизвестно"
        if use.direction == "both":
            directions.update(_BOTH)
        elif use.direction in (SEND, RECEIVE):
            directions.add(use.direction)
        else:
            return None, "направление в модуле неизвестно"
    return frozenset(directions), None


def _uses_of(document: EdDocument, rule: ObjectRule) -> list[RuleUse]:
    matched: list[RuleUse] = []
    for use in document.rule_uses:
        same_id = use.rule_id == rule.entity_id
        same_name = (
            use.rule_id is None and use.target_name.casefold() == rule.procedure_name.casefold()
        )
        if same_id or same_name:
            matched.append(use)
    return matched


def _pko_code(procedure_name: str) -> str:
    if procedure_name.startswith(_PKO_PREFIX):
        return procedure_name[len(_PKO_PREFIX) :]
    folded = procedure_name.casefold()
    prefix = _PKO_PREFIX.casefold()
    if folded.startswith(prefix):
        return procedure_name[len(_PKO_PREFIX) :]
    return procedure_name


def _stored_code(procedure_name: str) -> tuple[str | None, str | None]:
    """Код в КД 3 и почему он не равен имени правила; `None` вместо кода — ПКО не появится.

    Загрузчик разбирает имя процедуры подстроками: служебная часть в имени правила уводит его
    в ветку обработчика, где отрезаются первые четыре знака, а не `ДобавитьПКО_`
    (reference/kd3-cfg-3.1.6.18/…/ManagerModule.bsl:831-834, 898-943, 1527).
    """
    if not procedure_name.startswith(_PKO_PREFIX):
        return None, f"процедура названа не «{_PKO_PREFIX}…» с учётом регистра"
    if _POD_PREFIX in procedure_name:
        return None, f"имя содержит «{_POD_PREFIX}», загрузчик примет его за правило обработки"
    for part in _PKO_PARTS:
        if part in procedure_name:
            return procedure_name[4:].replace(part, "")[:CODE_LENGTH], f"имя содержит «{part}»"
    if _SELECTION in procedure_name:
        return procedure_name[4:][:CODE_LENGTH], f"имя содержит «{_SELECTION}»"
    code = procedure_name.replace(_PKO_PREFIX, "")
    if code != procedure_name[len(_PKO_PREFIX) :]:
        return code[:CODE_LENGTH], f"имя содержит «{_PKO_PREFIX}»"
    long = len(code) > CODE_LENGTH
    return code[:CODE_LENGTH], f"имя длиннее {CODE_LENGTH} знаков" if long else None


def _lost_routines(
    document: EdDocument,
    rule: ObjectRule,
    code: str,
    loader: frozenset[str],
    algorithms: frozenset[str],
) -> tuple[str, ...]:
    # Обработчики ищут правило по полному имени, а записано другое: теряются все.
    cut = _stored_code(rule.procedure_name)[1] is not None
    events = direction_events(_BOTH if cut else _BOTH - loader)
    wanted = {f"ПКО_{code}_{event}".casefold() for event in events}
    names: list[str] = []
    if not loader or cut:
        names.append(rule.procedure_name)
    for routine in document.routines:
        if routine.name.casefold() in wanted and routine.entity_id not in algorithms:
            names.append(routine.name)
    return tuple(names)


def _after_load_algorithm_ref(
    document: EdDocument, rule: ObjectRule, code: str, algorithms: frozenset[str]
) -> str | None:
    builtin = f"ПКО_{code}_{_BUILTIN_AFTER_LOAD}".casefold()
    for binding in rule.events:
        if binding.event != _BUILTIN_AFTER_LOAD or not binding.target_name.strip():
            continue
        target = binding.target_name.strip()
        routine = next(
            (item for item in document.routines if item.name.casefold() == target.casefold()),
            None,
        )
        if (
            target.casefold() == builtin
            and routine is not None
            and routine.entity_id not in algorithms
        ):
            return None
        return target
    return None


def _file_lines(source: SourceFile) -> list[str]:
    text = source.text
    lines: list[str] = []
    offsets = source.line_offsets
    for index, offset in enumerate(offsets):
        end = offsets[index + 1] if index + 1 < len(offsets) else len(text)
        line = text[offset:end]
        if line.endswith("\n"):
            line = line[:-1]
        if line.endswith("\r"):
            line = line[:-1]
        lines.append(line)
    return lines
