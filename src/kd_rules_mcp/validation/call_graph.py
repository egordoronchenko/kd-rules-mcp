"""Граф полей, явных вызовов и алгоритмов; один источник фактов для трассы и проверок."""

import re
from collections import defaultdict, deque
from dataclasses import dataclass, field, replace
from typing import Any

from kd_rules_mcp.kd2.bsl_flow import dotted_text
from kd_rules_mcp.kd2.bsl_text import bsl_code, code_matches, join_code, strip_comments
from kd_rules_mcp.kd2.model import ExchangeRules, Node, object_name, rule_code
from kd_rules_mcp.kd2.queries import assignment_expression, statement_assignment, tokens
from kd_rules_mcp.validation.address import (
    pks_address,
    pkz_address,
    rule_address,
    side_name,
    walk_pks,
)
from kd_rules_mcp.validation.handler_flow import (
    REFERENCE,
    WHOLE,
    CallBy,
    HandlerFlow,
    Mode,
    literal_mode,
    live_code,
    merge_modes,
    rule_name,
)
from kd_rules_mcp.validation.handlers import Handler, HandlerFile, handler_sources


@dataclass(frozen=True, slots=True)
class CallEdge:
    """Ребро принадлежит исходному обработчику; `chain` — узлы DAG с объединёнными путями.

    `mode` — дойдёт ли вызов до ПКО и запросит ли объект целиком, с учётом обработчиков самого ПКО.
    """

    target: str
    address: str
    kind: str
    chain: tuple[dict[str, Any], ...] = ()
    callers: tuple[str, ...] = ()
    mode: Mode = REFERENCE


@dataclass(frozen=True, slots=True)
class Branch:
    """Ветка ПВД в порядке загрузки; флаг группы не наследуется (БСП:6768, БСП:6868–6882)."""

    node: Node
    order: int
    disabled: bool
    first_for_type: bool
    target: str


@dataclass(frozen=True, slots=True)
class _Occurrence:
    """Один исходный вызов: аргументы нужны проверке входящих данных, позиции — трассе."""

    handler: Handler
    location: HandlerFile
    site: dict[str, Any]
    target: str
    incoming: str
    kind: str
    # None — режим решают обработчики свойства, которые присвоили имя.
    mode: Mode | None = None
    call: CallBy = "named"


@dataclass(slots=True)
class CallGraph:
    """Связи модели и исходные вызовы без произведения путей через алгоритмы."""

    edges: list[CallEdge]
    index: dict[str, tuple[Node, bool]]
    branches: list[Branch]
    occurrences: list[_Occurrence] = field(repr=False)
    sources: dict[str, tuple[Handler, HandlerFile]] = field(repr=False)
    flow: HandlerFlow = field(repr=False)
    # Режим ПКО по всем вызовам, по коду без регистра; пустой или нет в словаре — не вызывается.
    modes: dict[str, Mode] = field(default_factory=dict, repr=False)
    # Место, которое может вызвать любое правило: имя ПКО вычисляется или код не виден.
    anyone: str = ""
    # ПКО, которые при любом вызове отменяют выгрузку сами: код без регистра → где.
    refused: dict[str, str] = field(default_factory=dict, repr=False)

    @property
    def targets(self) -> set[str]:
        """Цели, до вызова которых код доходит; неизвестный динамический код не придумывается."""
        return {edge.target.casefold() for edge in self.edges if edge.target and edge.mode.variants}

    def exported_whole(self, code: str) -> bool | None:
        """Запрашивает ли хоть один вызов объект целиком; `None` — не видно.

        Ветка, где объект запрошен целиком, даёт «да»: выполнится ли её условие, не решается.
        """
        variants = self.modes.get(code.strip().casefold(), Mode()).variants
        if "whole" in variants:
            return True
        return None if "unread" in variants else False

    def unreachable_doubt(self, code: str) -> str:
        """Почему ПКО без связей всё же может быть вызван; пусто — не может."""
        return "" if code.strip().casefold() in self.refused else self.anyone

    def mode_reason(self, code: str) -> str:
        """Почему режим ПКО не виден."""
        return self.modes.get(code.strip().casefold(), Mode()).reason

    def from_address(self, address: str, *, properties: bool = False) -> list[CallEdge]:
        """Исходящие связи адреса и вызванных алгоритмов; каждый исходный вызов один раз."""

        def matches(value: str) -> bool:
            return value == address or (properties and value.startswith(f"{address} / "))

        return [
            edge
            for edge in self.edges
            if matches(edge.address) or any(matches(caller) for caller in edge.callers)
        ]


def scope_call(edge: CallEdge, roots: set[str]) -> CallEdge:
    """Оставляет в DAG маршруты из обработчиков текущей трассы, без чужих вызывающих."""
    if not edge.chain:
        return edge
    nodes = {site["id"]: site for site in edge.chain}
    pending = [
        site["id"]
        for site in edge.chain
        if any(
            site["address"] == root or site["address"].startswith(f"{root} / ") for root in roots
        )
    ]
    reached: set[str] = set()
    while pending:
        point = pending.pop()
        if point in reached:
            continue
        reached.add(point)
        pending.extend(nodes[point].get("next", ()))
    # Для входящего вызова выбранного ПКО сохраняем исходное место вызова в алгоритме,
    # но не добавляем маршруты из обработчиков других объектов.
    if not reached:
        reached = {site["id"] for site in edge.chain if site["role"] == "call"}
    chain = tuple(
        {**site, "next": [point for point in site["next"] if point in reached]}
        if "next" in site
        else site
        for site in edge.chain
        if site["id"] in reached
    )
    callers = tuple(
        address for address in edge.callers if any(s["address"] == address for s in chain)
    )
    return replace(edge, chain=chain, callers=callers)


def node_index(rules: ExchangeRules) -> dict[str, tuple[Node, bool]]:
    """Полные адреса. Группы ПКО/ПВД не выключают потомков; группы ПКС выключают.

    Файл с группой ПКС внутри группы БСП читает со сбоем, и чем он обернётся, граф не вычисляет:
    об этом говорит `format.nested_group`.
    """
    found: dict[str, tuple[Node, bool]] = {}

    def visit(node: Node) -> None:
        # ЗагрузитьПКО не читает Отключить: БСП:5667–5860, БСП:5845.
        disabled = _disabled(node) if node.kind.name == "pvd" else False
        found[rule_address(node)] = node, disabled
        if node.kind.name == "pko":
            properties = node.child("Свойства")
            if properties is not None:
                parents: dict[str, bool] = {}
                for path, prop in walk_pks(properties):
                    parents[path] = parents.get(path.rpartition("/")[0], False) or _disabled(prop)
                    found[pks_address(node.code, path)] = prop, parents[path]
            values = node.child("Значения")
            if values is not None:
                for value in values.walk():
                    found[pkz_address(node.code, side_name(value, "Источник"))] = (
                        value,
                        _disabled(value),
                    )
        for child in (*node.children.values(), *node.items):
            if child.kind.name not in ("pks", "pks_group", "pks_list", "pkz", "pkz_list"):
                visit(child)

    visit(rules.root)
    return found


def _targets(expression: str, nesting: int = 0) -> tuple[list[str], bool]:
    """Известные ветви тернарного кода и признак оставшейся динамической ветви."""
    if nesting >= 30:
        return [], True
    parts = tokens(expression)
    if len(parts) == 1 and parts[0].string and parts[0].closed:
        return ([parts[0].value] if parts[0].value else []), False
    names = _target_names(expression)
    if parts and parts[0].value == "?" and len(parts) > 1:
        arguments = _call_arguments(expression, parts[1].start)
        if arguments and len(arguments) == 3:
            left, left_unknown = _targets(arguments[1], nesting + 1)
            right, right_unknown = _targets(arguments[2], nesting + 1)
            return [*left, *right], left_unknown or right_unknown
    return names, True


def _rule_targets(expression: str) -> tuple[list[str], bool]:
    """`ПКОСвойств = Правила.Имя`: правило под именем; `Неопределено` цели не называет."""
    items = tuple(tokens(expression))
    name = rule_name(items)
    if name:
        return [name], False
    return [], not (len(items) == 1 and items[0].value.casefold() in ("неопределено", "undefined"))


@dataclass(frozen=True, slots=True)
class _Call:
    """Вызов ПКО или выбор правила в тексте: позиция, цели и остаток, который не прочитан."""

    at: int
    targets: list[str]
    unknown: bool
    incoming: str
    expression: str
    mode: Mode | None


_DEAD = Mode(frozenset(), "код до этого места не доходит")


def _explicit_calls(code: str, masked: str) -> list[_Call]:
    """Общий разбор трёх вызовов: входящие и код — БСП:321, БСП:2289, БСП:13604."""
    found: list[_Call] = []
    for match in _EXPORT_CALL.finditer(masked):
        arguments = _call_arguments(code, match.end() - 1)
        if arguments is None:
            continue
        incoming_at, name_at = _EXPORT_ARGUMENTS[match.group(1).casefold()]
        expression = arguments[name_at - 1] if len(arguments) >= name_at else ""
        incoming = arguments[incoming_at - 1].strip() if len(arguments) >= incoming_at else ""
        names, unknown = _targets(expression)
        # Явная выгрузка целого объекта по умолчанию, в том числе из ПКС (БСП:321–330).
        by_rule = match.group(1).casefold() == "выгрузитьпоправилу" and len(arguments) >= 7
        mode = literal_mode(arguments[6]) if by_rule else WHOLE
        found.append(_Call(match.start(), names, unknown, incoming, expression, mode))
    return found


def build_call_graph(rules: ExchangeRules) -> CallGraph:
    """Читает каждое тело один раз, алгоритмы связывает как DAG без раскрытия путей."""
    index = node_index(rules)
    sources = {loc.name: (h, loc) for h, loc in handler_sources(rules)}
    flow = HandlerFlow(
        _algorithms(rules),
        _event(rules, "ПередКонвертациейОбъекта"),
        {id(node): address for address, (node, _disabled) in index.items()},
    )
    algorithm_files = {
        h.address: name for name, (h, _) in sources.items() if h.file_prefix == "Алгоритм"
    }
    by_name = {
        node.code.casefold(): algorithm_files.get(rule_address(node)) for node in rules.algorithms()
    }
    defaults: dict[str, Node] = {}
    for pko in rules.pko():
        if str(pko.get("Источник")).strip():
            # Каждый ПКО перезаписывает менеджер типа, в том числе с атрибутом Отключить:
            # БСП:5845, БСП:6947; подбор без имени — БСП:6977–6997.
            defaults[object_name(pko.get("Источник"))] = pko
    edges: list[CallEdge] = []
    branches: list[Branch] = []
    seen_types: set[str] = set()
    for order, pvd in enumerate(rules.pvd(), 1):
        key = object_name(pvd.get("ОбъектВыборки"))
        disabled = _disabled(pvd)
        code = _conversion_code(pvd)
        target = code or (defaults[key].code if key in defaults else "")
        first = not disabled and key not in seen_types
        if not disabled and key:
            seen_types.add(key)
        branches.append(Branch(pvd, order, disabled, first, target))
        if not disabled and target:
            edges.append(
                CallEdge(
                    target, rule_address(pvd), "field" if code else "branch_properties", mode=WHOLE
                )
            )
    for address, (node, disabled) in index.items():
        if (
            not disabled
            and node.kind.name in ("pks", "pks_group", "pkz")
            and (target := _conversion_code(node))
        ):
            mode = flow.property_mode(node, target, "rule")
            edges.append(CallEdge(target, address, "field", mode=mode))
        if not disabled and flow.by_type(node):
            # Без кода ПКС выбирает менеджер фактического типа значения:
            # Ссылка не ставится напрямую: БСП:12620–12625; выбор — БСП:12908,
            # БСП:12985–12991, БСП:13131–13158; последнее ПКО — БСП:5845, БСП:6947.
            targets = dict.fromkeys(
                defaults[key].code
                for value_type in source_types(node)
                if "." in value_type and (key := object_name(value_type)) in defaults
            )
            edges.extend(
                CallEdge(
                    target,
                    address,
                    "type_lookup",
                    mode=flow.property_mode(node, target, "type"),
                )
                for target in targets
            )

    occurrences: list[_Occurrence] = []
    # Для ссылки на алгоритм храним только исходный узел и вызываемый файл.
    references: list[tuple[str, str, dict[str, Any]]] = []
    for name, (h, loc) in sources.items():
        if index.get(h.address, (rules.root, False))[1]:
            continue
        text = dotted_text(h.text)
        code, masked = strip_comments(text), bsl_code(text)
        lexical = tokens(h.text)
        live = live_code(h.text) if flow.runs(index[h.address][0], h.event) else ""

        def add(
            at: int,
            call: _Call,
            kind: str,
            by: CallBy = "named",
            lines: int = 0,
            live=live,
            h=h,
            loc=loc,
        ) -> None:
            """Вызов в позиции `at`; до которого код не доходит, остаётся в перечне без режима."""
            site = call_site(h, loc, at)
            site["line"] += lines
            site["handler_line"] += lines
            mode = call.mode if live[at : at + 1].strip() else _DEAD
            for target in call.targets:
                occurrences.append(_Occurrence(h, loc, site, target, call.incoming, kind, mode, by))
            if call.unknown:
                site = {**site, "target_expression": call.expression[:200]}
                occurrences.append(
                    _Occurrence(h, loc, site, "", call.incoming, "dynamic_call", mode, by)
                )

        for pos, token in enumerate(lexical):
            by = None if token.string else _RULE_VARIABLES.get(token.value.casefold())
            if by is not None and statement_assignment(lexical, pos):
                expression = assignment_expression(h.text, lexical, pos + 1)
                found = _rule_targets(expression) if by == "object" else _targets(expression)
                call = _Call(pos, *found, "", expression, None)
                add(token.start, call, "pko_assignment", "key" if by == "key" else "named")
        for call in _explicit_calls(code, masked):
            add(call.at, call, "call")
        for execute in _EXECUTE_STRING.finditer(code):
            if not masked[execute.start() : execute.start() + len("Выполнить")].strip():
                continue
            # Тот же декодер, что у запросов: убирает | и удвоенные кавычки, сохраняя строки.
            nested = tokens(execute.group(1))[0].value
            inner = live_code(nested)
            for call in _explicit_calls(strip_comments(nested), bsl_code(nested)):
                if not inner[call.at : call.at + 1].strip():
                    call = replace(call, mode=_DEAD)
                lines = nested.count("\n", 0, call.at)
                add(execute.start(1), call, "execute_string", lines=lines)
        for match in _ALGORITHM.finditer(masked):
            target_file = by_name.get(match.group(1).casefold())
            if (
                target_file
                and target_file != name
                and live[match.start() : match.start() + 1].strip()
            ):
                references.append((name, target_file, call_site(h, loc, match.start())))

    incoming_refs: dict[str, list[tuple[str, str, dict[str, Any]]]] = defaultdict(list)
    for ref in references:
        incoming_refs[ref[1]].append(ref)
    groups: dict[tuple[str, str, str], list[_Occurrence]] = defaultdict(list)
    for occurrence in occurrences:
        key = (
            occurrence.location.name,
            occurrence.target.casefold(),
            "algorithm_call" if occurrence.handler.file_prefix == "Алгоритм" else occurrence.kind,
        )
        groups[key].append(occurrence)
    for (name, _target, _kind), group in groups.items():
        origin = group[0]
        ancestors: set[str] = {name}
        queue = deque([name])
        links: list[tuple[str, str, dict[str, Any]]] = []
        adjacency: dict[str, set[str]] = defaultdict(set)
        while queue:
            for ref in incoming_refs.get(queue.popleft(), []):
                # Осекаем только цикл текущего терминального вызова; общие ветви ромба сохраняем.
                pending = [ref[1]]
                reached: set[str] = set()
                while pending:
                    point = pending.pop()
                    if point not in reached:
                        reached.add(point)
                        pending.extend(adjacency[point])
                if ref[0] in reached:
                    continue
                adjacency[ref[0]].add(ref[1])
                links.append(ref)
                if ref[0] not in ancestors:
                    ancestors.add(ref[0])
                    queue.append(ref[0])
        chain = [
            dict(
                site,
                role="algorithm",
                id=f"{source}:{site['handler_line']}:algorithm:{target}",
                callee=target,
            )
            for source, target, site in links
        ]
        chain.extend(
            dict(o.site, role="call", id=f"{name}:{o.site['handler_line']}:call") for o in group
        )
        # Узлы и рёбра DAG, не список всех маршрутов. На ромбе число узлов линейно.
        unique = {site["id"]: site for site in chain}
        chain = sorted(
            unique.values(), key=lambda site: (site["role"] == "call", site["file"], site["line"])
        )
        for site in chain:
            if "callee" in site:
                site["next"] = [node["id"] for node in chain if node["file"] == site["callee"]]
        callers = tuple(
            dict.fromkeys(sources[file][0].address for file in sources if file in ancestors)
        )
        nodes = [
            index[sources[file][0].address][0]
            for file in sources
            if file in ancestors
            and sources[file][0].file_prefix != "Алгоритм"
            and sources[file][0].address in index
        ]
        mode = merge_modes(_occurrence_mode(flow, nodes, occurrence) for occurrence in group)
        edges.append(
            CallEdge(
                origin.target, origin.handler.address, origin.kind, tuple(chain), callers, mode
            )
        )
    by_code: dict[str, Node] = {}
    for pko in rules.pko():
        by_code.setdefault(rule_code(pko.code).strip().casefold(), pko)
    edges = [
        replace(edge, mode=flow.through(pko, edge.mode))
        if (pko := by_code.get(edge.target.strip().casefold())) is not None
        else replace(edge, mode=edge.mode.settled())
        for edge in edges
    ]
    graph = CallGraph(edges, index, branches, occurrences, sources, flow)
    possible = _possible_calls(graph)
    graph.anyone = possible[0].reason if possible else ""
    graph.modes = _pko_modes(graph, by_code, possible)
    graph.refused = _refused(flow, by_code)
    return graph


def _occurrence_mode(flow: HandlerFlow, nodes: list[Node], occurrence: _Occurrence) -> Mode:
    """Режим вызова по всем обработчикам, откуда код исполняется.

    У явного вызова режим свой, у имени, которое задал обработчик, — режим свойства.

    Вне свойства имя ПКО задаёт ветка ПВД, а она выгружает объект целиком (БСП381:12847–12890).
    """
    if not nodes:
        return Mode(frozenset(), "алгоритм не вызывается")
    if occurrence.mode is not None:
        return occurrence.mode
    return merge_modes(
        flow.property_mode(node, occurrence.target, occurrence.call)
        if node.kind.name in ("pks", "pks_group")
        else WHOLE
        for node in {id(node): node for node in nodes}.values()
    )


def _call_place(edge: CallEdge) -> str:
    """Обработчик и строка вызова; у связи без обработчика — адрес правила."""
    site = next((item for item in edge.chain if item["role"] == "call"), None)
    if site is None:
        return edge.address
    return f"{site['address']}, {site['handler']}, строка {site['handler_line']}"


def _possible_calls(graph: CallGraph) -> list[Mode]:
    """Вызовы, цель которых не видна: имя ПКО вычисляется, код собирается, тип не записан."""
    found = [
        replace(edge.mode, reason=f"{_call_place(edge)}: имя ПКО в вызове вычисляется")
        for edge in graph.edges
        if not edge.target and edge.mode.variants
    ]
    if opaque := _opaque_code(graph):
        found.append(Mode(frozenset({"whole"}), opaque))
    replaced: list[Mode] = []
    untyped: list[Mode] = []
    for address, (node, disabled) in graph.index.items():
        if disabled or node.kind.name != "pks":
            continue
        if (mode := graph.flow.by_any_type(node, True)).variants:
            reason = f"значение свойства задаёт обработчик ({mode.reason or address})"
            replaced.append(replace(mode, reason=reason))
        elif not source_types(node) and (mode := graph.flow.by_any_type(node, False)).variants:
            # ПКО выбирает тип фактического значения (БСП:12485–12497).
            reason = f"у свойства нет ни кода правила, ни типа ({address})"
            untyped.append(replace(mode, reason=reason))
    # Одинаковые варианты дают один ответ, а таких свойств в правилах сотни.
    unique: dict[frozenset[str], Mode] = {}
    for mode in (*found, *replaced, *untyped):
        unique.setdefault(mode.variants, mode)
    return list(unique.values())


def source_types(node: Node) -> list[str]:
    """Типы источника, записанные у свойства."""
    source = node.child("Источник")
    raw = str(source.attrs.get("Тип", "")) if source is not None else ""
    return [part.strip() for part in raw.split(",") if part.strip()]


def _pko_modes(graph: CallGraph, by_code: dict[str, Node], anyone: list[Mode]) -> dict[str, Mode]:
    """Режим каждого ПКО: все его вызовы и `anyone` — вызовы, цель которых не видна.

    Такой вызов целью этот ПКО не доказывает, поэтому «целиком» из него — «не видно».
    """
    found: dict[str, list[Mode]] = defaultdict(list)
    for edge in graph.edges:
        if edge.target:
            found[edge.target.strip().casefold()].append(edge.mode)
    modes: dict[str, Mode] = {}
    # «Любой» вызов достаётся и ПКО, которого никто не называет.
    for code in dict.fromkeys([*found, *by_code]):
        mode = merge_modes(found[code])
        pko = by_code.get(code)
        # Сомнение уже есть — второе места не уточнит.
        if mode.variants & {"whole", "unread"} or pko is None:
            modes[code] = mode
            continue
        for possible in anyone:
            through = graph.flow.through(pko, Mode(possible=possible))
            if "unread" in through.variants:
                mode = merge_modes([mode, through])
                break
        modes[code] = mode
    return modes


def _refused(flow: HandlerFlow, by_code: dict[str, Node]) -> dict[str, str]:
    """ПКО, чьи обработчики до выгрузки объекта ставят `Отказ = Истина` на всех путях."""
    found: dict[str, str] = {}
    for code, pko in by_code.items():
        modes = [flow.through(pko, mode) for mode in (WHOLE, REFERENCE)]
        if not any(mode.variants for mode in modes):
            found[code] = modes[0].reason
    return found


def _opaque_code(graph: CallGraph) -> str:
    """Включённый обработчик выгрузки, который исполняет код, которого не видно."""
    for handler, _location in graph.sources.values():
        if handler.event in _LOAD_EVENTS or graph.index.get(handler.address, (None, False))[1]:
            continue
        code = _ALGORITHM_EXECUTE.sub(
            "", _EXECUTE_STRING.sub("", strip_comments(live_code(handler.text)))
        )
        if _EXECUTE_OPAQUE.search(bsl_code(code)):
            return f"{handler.address}, {handler.event}: исполняется код, которого не видно"
    return ""


def call_graph(rules: ExchangeRules) -> list[CallEdge]:
    """Совместимый список рёбер; исходная пара алгоритм → цель представлена один раз."""
    return build_call_graph(rules).edges


def validation_evidence(
    rules: ExchangeRules, code: str, graph: CallGraph | None = None
) -> list[dict[str, Any]]:
    """Места вызовов графа; адрес ПКС всегда содержит ПКО и путь свойства."""
    graph = graph or build_call_graph(rules)
    evidence: list[dict[str, Any]] = []
    for edge in graph.edges:
        if edge.target.casefold() != code.casefold():
            continue
        if edge.chain:
            evidence.extend(
                {"kind": edge.kind, **site} for site in edge.chain if site["role"] == "call"
            )
        else:
            evidence.append({"kind": edge.kind, "address": edge.address})
    return evidence


@dataclass(frozen=True, slots=True)
class _PksReference:
    """Ссылающееся свойство и режим из общего графа."""

    address: str
    mode: Mode


def _pks_references(
    rules: ExchangeRules, graph: CallGraph | None = None
) -> dict[str, list[_PksReference]]:
    graph = graph or build_call_graph(rules)
    found: dict[str, list[_PksReference]] = {}
    for edge in graph.edges:
        if edge.target and edge.mode.variants and "/ ПКС " in edge.address:
            reference = _PksReference(edge.address, edge.mode)
            if reference not in found.setdefault(edge.target, []):
                found[edge.target].append(reference)
    return found


def _export_calls(
    rules: ExchangeRules, algorithms: dict[str, str], graph: CallGraph | None = None
) -> list[tuple[str, str, str]]:
    """Проверка входящих данных читает ровно те же вызовы, что трасса."""
    graph = graph or build_call_graph(rules)
    result: list[tuple[str, str, str]] = []
    for occurrence in graph.occurrences:
        if not occurrence.target or occurrence.kind == "pko_assignment":
            continue
        if occurrence.mode == _DEAD:
            continue
        # Алгоритм вне всех вызывающих обработчиков не является входящим вызовом объекта.
        callers = [
            edge
            for edge in graph.edges
            if edge.target.casefold() == occurrence.target.casefold()
            and edge.address == occurrence.handler.address
        ]
        files = {site["file"] for edge in callers for site in edge.chain}
        for file, (handler, _) in graph.sources.items():
            if handler.file_prefix == "Алгоритм" or file not in files:
                continue
            if handler.event not in (
                "ПередВыгрузкой",
                "ПриВыгрузке",
                "ПослеВыгрузки",
                "ПослеВыгрузкиВФайл",
                "ПоследовательностьПолейПоиска",
                "ПередОбработкойПравила",
                "ПередВыгрузкойОбъекта",
                "ПослеВыгрузкиОбъекта",
                "ПослеОбработкиПравила",
                "ПередКонвертациейОбъекта",
                "ПослеЗагрузкиПравилОбмена",
                "ПередВыгрузкойДанных",
                "ПослеВыгрузкиДанных",
                "ПередЗагрузкойОбъекта",
                "ПослеЗагрузкиОбъекта",
                "ПослеЗагрузкиДанных",
                "ПередОбработкойВыгрузки",
                "ПослеОбработкиВыгрузки",
            ):
                continue
            expanded = _expand(handler.text, algorithms)
            result.append((occurrence.target, occurrence.incoming, strip_comments(expanded.code)))
    return result


def _conversion_code(node: Node) -> str:
    return rule_code(node.get("КодПравилаКонвертации")).strip()


def call_site(handler: Handler, location: HandlerFile, position: int) -> dict[str, Any]:
    """Позиция в исходном обработчике → строка обёртки и строка тела, обе с единицы."""
    line = handler.text.count("\n", 0, position) + 1
    return {
        "address": handler.address,
        "handler": handler.event,
        "file": location.name,
        "line": line + location.line_offset,
        "handler_line": line,
    }


def _target_names(expression: str, nesting: int = 0) -> list[str]:
    """Только литерал либо ветви тернарного выражения; строки условия не являются целями."""
    if nesting >= 30:
        return []
    parts = tokens(expression)
    if len(parts) == 1 and parts[0].string and parts[0].closed:
        return [parts[0].value] if parts[0].value else []
    if len(parts) < 4 or parts[0].value != "?" or parts[1].value != "(":
        return []
    depth = 0
    for pos, token in enumerate(parts[1:], 1):
        if token.string:
            continue
        if token.value == "(":
            depth += 1
        elif token.value == ")":
            depth -= 1
            if depth == 0 and pos != len(parts) - 1:
                return []
    arguments = _call_arguments(expression, parts[1].start)
    if depth or arguments is None or len(arguments) != 3:
        return []
    return [*_target_names(arguments[1], nesting + 1), *_target_names(arguments[2], nesting + 1)]


# Переменные свойства, которые выбирают ПКО: имя, имя для вида субконто и само правило.
_RULE_VARIABLES = {"имяпко": "name", "имяпковидсубконто": "key", "пкосвойств": "object"}


# Загрузка ничего не выгружает: её код режим ПКО не меняет.
_LOAD_EVENTS = frozenset(
    {"ПередЗагрузкой", "ПриЗагрузке", "ПослеЗагрузки", "ПоследовательностьПолейПоиска"}
    | {"ПередЗагрузкойДанных", "ПослеЗагрузкиДанных", "ПередЗагрузкойОбъекта"}
    | {"ПослеЗагрузкиОбъекта", "ПослеЗагрузкиПараметра", "ПослеЗагрузкиПараметров"}
    | {"ПередУдалениемОбъекта", "ПриПолученииИнформацииОбУдалении"}
)


_ALGORITHM = re.compile(
    r"(?<![\w.])Алгоритмы\s*\.\s*([^\W\d]\w*)\b(?!\s*\()",
    re.IGNORECASE,
)


_EXECUTE_OPAQUE = re.compile(r'(?<![\w.])Выполнить\s*\(\s*(?!")', re.IGNORECASE)


_ALGORITHM_EXECUTE = re.compile(
    r"(?<![\w.])Выполнить\s*\(\s*Алгоритмы\s*\.\s*([^\W\d]\w*)\b\s*\)",
    re.IGNORECASE,
)


_EXECUTE_STRING = re.compile(
    r'(?<![\w.])Выполнить\s*\(\s*("(?:[^"]|"")*")\s*\)',
    re.IGNORECASE,
)


_EXPORT_CALL = re.compile(
    r"(?<![\w.])(ВыгрузитьПоПравилу|ВыгрузитьРегистр|ВыгрузкаОбъектаВыборки)\s*\(",
    re.IGNORECASE,
)


_EXPORT_ARGUMENTS = {
    "выгрузитьпоправилу": (3, 5),
    "выгрузитьрегистр": (3, 5),
    "выгрузкаобъектавыборки": (4, 9),
}


@dataclass(frozen=True, slots=True)
class _Text:
    """Развёрнутый текст обработчиков и признак непрозрачности."""

    code: str
    opaque: bool


def _call_arguments(code: str, open_paren: int) -> list[str] | None:
    """Аргументы вызова, `open_paren` — индекс «(». `None` — скобка не закрыта."""
    depth = 0
    start = open_paren + 1
    arguments: list[str] = []
    index = open_paren
    in_string = False
    while index < len(code):
        char = code[index]
        if in_string:
            if char == '"':
                if index + 1 < len(code) and code[index + 1] == '"':
                    index += 2
                    continue
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                arguments.append(code[start:index])
                return arguments
        elif char == "," and depth == 1:
            arguments.append(code[start:index])
            start = index + 1
        index += 1
    return None


def _unescape_string(literal: str) -> str:
    text = literal.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        text = text[1:-1]
    return text.replace('""', '"')


def _expand(text: str, algorithms: dict[str, str], seen: set[str] | None = None) -> _Text:
    """Текст с телами вызванных алгоритмов и кодом из `Выполнить("…")`, без мёртвых операторов.

    Непрозрачен `Выполнить` не со строкой и алгоритм, которого в правилах нет.
    """
    if seen is None:
        seen = set()
    if not text.strip():
        return _Text("", False)
    text = dotted_text(live_code(text))
    code = bsl_code(text)
    opaque = _EXECUTE_OPAQUE.search(code) is not None
    parts = [text]
    for execute in code_matches(_EXECUTE_STRING, text):
        # Литерал исполняется как код: декодер тот же, что у графа (без `|` и `""`).
        executed = _expand(tokens(execute.group(1))[0].value, algorithms, seen)
        parts.append(executed.code)
        opaque = opaque or executed.opaque
    for match in _ALGORITHM.finditer(code):
        key = match.group(1).casefold()
        if key in seen:
            continue
        seen.add(key)
        body = algorithms.get(key)
        if body is None:
            opaque = True
            continue
        nested = _expand(body, algorithms, seen)
        parts.append(nested.code)
        opaque = opaque or nested.opaque
    return _Text(join_code(parts), opaque)


def _algorithms(rules: ExchangeRules) -> dict[str, str]:
    found: dict[str, str] = {}
    for node in rules.algorithms():
        name = str(node.attrs.get("Имя", "")).strip()
        if name:
            found[name.casefold()] = str(node.get("Текст"))
    return found


def handler_code(text: str, rules: ExchangeRules) -> str:
    """Тело обработчика вместе с телами вызванных алгоритмов, без комментариев."""
    return strip_comments(_expand(text, _algorithms(rules)).code)


def _event(rules: ExchangeRules, name: str) -> str:
    value = rules.root.get(name)
    return value if isinstance(value, str) else ""


def _disabled(node: Node) -> bool:
    flag = node.attrs.get("Отключить")
    return flag is True or flag == "true"


PKS_HANDLERS = ("ПередВыгрузкой", "ПриВыгрузке", "ПослеВыгрузки")


PKO_HANDLERS = (
    "ПередВыгрузкой",
    "ПриВыгрузке",
    "ПослеВыгрузки",
    "ПослеВыгрузкиВФайл",
    "ПередЗагрузкой",
    "ПриЗагрузке",
    "ПослеЗагрузки",
)
