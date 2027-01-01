"""Что завершение сценария обещает по каждой базе и сдержано ли обещание (design Р9).

Решение одно на всех: по `promise` предпросмотр называет возвратный обмен, завершение его проводит,
а итоговая сверка (`judge`) судит о прочитанном. Функции чистые: базы здесь не читаются.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from kd_rules_mcp.live.scenario import REFERENCE, WHOLE, Value, Values
from kd_rules_mcp.live.scenario_checks import OK, Found, Observed, same_cell, value_state

State = Values | Found | None
"""Состояние записи источника: записанные значения, прочитанная запись или «записи нет»."""
# Формы, при которых значения объекта точно или возможно дошли; `None` — сообщение не разобрано.
_CARRYING = frozenset({WHOLE, "uncertain", None})


@dataclass(frozen=True, slots=True)
class Facts:
    """Что прогон сделал и прочитал; для предпросмотра — что сделает, если всё пойдёт по плану."""

    finish: str
    ref: str
    initial: Values
    """Исходные значения источника."""
    key: Values
    """Ключ приёмника для исходных значений: каким каждое хранит приёмник."""
    names: tuple[str, ...]
    """Реквизиты, которые читаются у записей приёмника."""
    wants: frozenset[str]
    """Формы объекта, которых ждут обмены сценария; `whole` — ждёт передачу значений."""
    rows: int = 1
    """Сколько записей приёмника ждёт сценарий, самое большее."""
    possible: tuple[State, ...] = (None,)
    """Какой запись источника может быть: последнее прочитанное, затем посланное без ответа."""
    forms: frozenset[str | None] = frozenset()
    """Формы объекта во всех посланных сообщениях."""
    stale: bool = False
    """В источник послана запись, которую обмен с объектом целиком ещё не довёз."""
    settled: bool = False
    """Последним целиком принят объект с исходными значениями."""
    all_keys: bool = True
    """Последнее чтение приёмника искало по всем ключам, по которым читали до прогона."""
    before: Observed = field(default_factory=lambda: Observed(0, ()))
    """Приёмник до прогона."""
    baseline: Observed | None = None
    """Приёмник после обмена с исходными значениями до первого шага `write`."""
    baseline_form: str | None = None
    history: tuple[Observed, ...] = ()
    """Приёмник после каждого прочитанного обмена."""
    last: Observed | None = None
    """Приёмник после последнего обмена; пусто, если обмена не было или он не прочитан."""


@dataclass(frozen=True, slots=True)
class Promise:
    """Обещанное состояние обеих баз."""

    source: tuple[State, ...]
    """Годится любое из состояний; пусто — значения не обещаны."""
    source_may_miss: bool
    back: bool
    """Нужен возвратный обмен."""
    target: bool = False
    """Обещано ли что-то по приёмнику: без прочитанного обмена сказать нечего."""
    sample: Mapping[str, Found] = field(default_factory=dict)
    """Записи приёмника, с которыми сверяется прочитанное."""
    needed: frozenset[str] = frozenset()
    """Записи, которые обязаны остаться."""
    values: bool = True
    """Сверять ли реквизиты и пометку, а не только состав."""
    proven: bool = True
    """Образец доказан: расхождение — `failed`, а не `unchecked`."""
    as_before: bool = True
    """Годится ли состояние образца; нет — реквизит обязан получить исходное значение."""
    initial: Values = field(default_factory=dict)
    """Значения, которые сами говорят о возврате, что бы ни было в образце."""
    fresh: Values | None = None
    """Какой может быть запись, созданная прогоном; `None` — новых записей быть не должно."""
    known: frozenset[str] = frozenset()
    """Записи, которые чтение после обменов уже видело: если есть, других новых быть не должно."""
    most: int | None = None
    """Сколько записей может остаться в приёмнике: возврат не должен оставить дубль."""


def promise(facts: Facts) -> Promise:
    """Единственное место, где решается, к чему завершение приводит базы."""
    wants_whole = WHOLE in facts.wants
    reached = wants_whole or bool(facts.forms & _CARRYING)
    may_miss = None in facts.possible
    before = {item.ref: item for item in facts.before.records}
    seen = {ref for observed in facts.history for ref in observed.refs}
    # Прогон остановился раньше и по части ключей не искал: такую запись чтение и не найдёт.
    kept = {ref for ref in before if facts.all_keys or ref == facts.ref or ref in seen}
    if facts.finish == "restore":
        source: tuple[State, ...] = (facts.initial,)
        most = max(facts.rows, facts.before.count)
        back = facts.stale and reached
        # Образец — обмен, который передал исходные значения так, как ждёт сценарий.
        sample = facts.baseline if facts.baseline is not None and facts.baseline.complete else None
        expected = frozenset({WHOLE}) if wants_whole else facts.wants
        if sample is not None and facts.baseline_form in expected:
            return Promise(
                source,
                may_miss,
                back,
                target=True,
                sample=before | {item.ref: item for item in sample.records},
                needed=frozenset(sample.refs | kept),
                most=most,
            )
        return Promise(
            source,
            may_miss,
            back,
            target=True,
            sample=before,
            needed=frozenset(kept | seen),
            # Значения передаются: прежнее состояние само могло остаться от оборванного прогона и
            # годится, только если исходные значения дошли и его не изменили. Не передаются —
            # приёмник обязан остаться прежним, даже если объект всё-таки ушёл.
            proven=not wants_whole,
            as_before=facts.settled or not wants_whole,
            initial=facts.key if wants_whole else {},
            # По ссылке приёмник вправе создать запись; если объект не ждали вовсе — нет.
            fresh=facts.key if wants_whole or (REFERENCE in facts.wants and not reached) else None,
            known=frozenset(seen),
            most=most,
        )
    keep = facts.finish == "keep"
    source = facts.possible if keep else ()
    last = facts.last if facts.last is not None and facts.last.complete else None
    if last is None and facts.forms:
        return Promise(source, may_miss, back=False)
    records = last.records if last is not None else ()
    return Promise(
        source,
        may_miss,
        back=False,
        target=True,
        sample=before | {item.ref: item for item in records},
        needed=frozenset(last.refs if last is not None else kept),
        values=keep,
    )


def judge(
    facts: Facts, source: list[Found] | None, target: Observed | None
) -> tuple[list[str], list[str]]:
    """Не сдержанное и не доказанное; `None` — база не прочитана, это называет сам прогон."""
    wanted = promise(facts)
    failed = _judge_source(wanted, facts.ref, source)
    if target is None or not target.complete or not wanted.target:
        return failed, []
    failed += [
        f"в приёмнике нет записи {ref}" for ref in sorted(wanted.needed) if ref not in target.refs
    ]
    extra: list[Found] = []
    doubts: list[str] = []
    for item in target.records:
        sample = wanted.sample.get(item.ref)
        new = wanted.fresh is not None and (not wanted.known or item.ref in wanted.known)
        if sample is None and not new:
            extra.append(item)
        elif wanted.values:
            wrong = _wrong(wanted, sample, item, facts.names)
            if wrong:
                place = failed if wanted.proven and sample is not None else doubts
                place.append(f"в приёмнике у записи {item.ref} другое: {', '.join(wrong)}")
    if extra:
        failed.append(f"в приёмнике остались лишние записи: {_listed(extra)}")
    elif wanted.most is not None and target.count > wanted.most:
        failed.append(
            f"в приёмнике записей {target.count}, а сценарий ждёт не больше {wanted.most}: "
            f"{_listed(target.records)}"
        )
    if doubts:
        doubts = [
            "вернулся ли приёмник к исходным значениям, не доказано — ни один обмен сценария "
            f"не прошёл с ними до правки: {'; '.join(doubts)}"
        ]
    return failed, doubts


def _listed(records: Iterable[Found]) -> str:
    return ", ".join(f"«{item.name}» ({item.ref})" for item in records)


def _judge_source(wanted: Promise, ref: str, source: list[Found] | None) -> list[str]:
    if source is None:
        return []
    if not source:
        return [] if wanted.source_may_miss else [f"в источнике нет тестовой записи {ref}"]
    wrongs = [unlike(state, source[0]) for state in wanted.source if state is not None]
    if not wrongs or not all(wrongs):
        return []
    return [f"в источнике не то, что обещано: {', '.join(wrongs[0])}"]


def _wrong(wanted: Promise, sample: Found | None, item: Found, names: Iterable[str]) -> list[str]:
    """Реквизиты приёмника, о которых нельзя сказать, что они вернулись."""
    values = wanted.initial if sample is not None else wanted.fresh or {}
    initial = {name.casefold(): value for name, value in values.items()}
    wrong = []
    for name in names:
        value = initial.get(name.casefold())
        if value is not None and _equals(value, item, name):
            continue
        same = sample is not None and same_cell(sample.cell(name), item.cell(name))
        if same and wanted.as_before:
            continue
        wrong.append(name)
    deleted = sample.deleted if sample is not None else False
    return wrong + (["пометка удаления"] if item.deleted != deleted else [])


def _equals(value: Value, item: Found, name: str) -> bool:
    return value_state(value, item.cell(name))[0] == OK


def same_values(left: Values, right: Values) -> bool:
    """Одни и те же значения, как бы они ни были записаны: 1.50 и 1.5 — одно число."""
    return all(value_state(value, right[name].cell())[0] == OK for name, value in left.items())


def different(values: Values, found: Found) -> list[str]:
    return [name for name, value in values.items() if not _equals(value, found, name)]


def unlike(state: Values | Found, found: Found) -> list[str]:
    """Чем запись отличается от состояния; записанная прогоном на удаление не помечена."""
    if isinstance(state, Found):
        wrong = [
            name for name, cell in state.cells.items() if not same_cell(cell, found.cell(name))
        ]
        deleted = state.deleted
    else:
        wrong, deleted = different(state, found), False
    return wrong + (["пометка удаления"] if found.deleted != deleted else [])
