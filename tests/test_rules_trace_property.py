"""Трасса одного реквизита: ПКС, остановки и текстовые упоминания."""

from pathlib import Path

import pytest

from kd_rules_mcp.errors import Kd2Error
from kd_rules_mcp.service import Kd2Service, Settings

pytestmark = pytest.mark.usefixtures("connected_inputs")


def _open(tmp_path: Path, xml: str, name: str = "ExchangeRules.xml") -> tuple[Kd2Service, str]:
    service = Kd2Service(Settings(cache_dir=tmp_path / "cache", workspace=tmp_path / "work"))
    source = tmp_path / name
    source.write_text(xml, encoding="utf-8")
    return service, service.rules_open(str(source))["project_id"]


def _wrap(body: str, extra: str = "") -> str:
    return (
        "<ПравилаОбмена><ВерсияФормата>2.01</ВерсияФормата>"
        f"<ПравилаКонвертацииОбъектов>{body}</ПравилаКонвертацииОбъектов>"
        f"{extra}</ПравилаОбмена>"
    )


def _pko(code: str, source: str, target: str, properties: str = "", handlers: str = "") -> str:
    return (
        f"<Правило><Код>{code}</Код><Источник>{source}</Источник>"
        f"<Приемник>{target}</Приемник>{handlers}"
        f"<Свойства>{properties}</Свойства></Правило>"
    )


def _pks(
    code: str,
    source: str,
    target: str,
    *,
    source_type: str = "",
    rule: str = "",
    search: bool = False,
    required: bool = False,
    disabled: bool = False,
    parameter: str = "",
    handlers: str = "",
) -> str:
    attrs = []
    if search:
        attrs.append('Поиск="true"')
    if required:
        attrs.append('Обязательное="true"')
    if disabled:
        attrs.append('Отключить="true"')
    attr = (" " + " ".join(attrs)) if attrs else ""
    source_attr = f'Тип="{source_type}"' if source_type else ""
    rule_xml = f"<КодПравилаКонвертации>{rule}</КодПравилаКонвертации>" if rule else ""
    param_xml = (
        f"<ИмяПараметраДляПередачи>{parameter}</ИмяПараметраДляПередачи>" if parameter else ""
    )
    target_xml = f'<Приемник Имя="{target}"/>' if target else ""
    return (
        f"<Свойство{attr}><Код>{code}</Код>"
        f'<Источник Имя="{source}" {source_attr}/>{target_xml}'
        f"{rule_xml}{param_xml}{handlers}</Свойство>"
    )


def _group(source: str, target: str, inner: str, *, disabled: bool = False) -> str:
    flag = ' Отключить="true"' if disabled else ""
    return f'<Группа{flag}><Источник Имя="{source}"/><Приемник Имя="{target}"/>{inner}</Группа>'


def _pvd(code: str, selection: str, rule: str, handlers: str = "") -> str:
    return (
        f"<ПравилаВыгрузкиДанных><Правило><Код>{code}</Код>"
        f"<ОбъектВыборки>{selection}</ОбъектВыборки>"
        f"<КодПравилаКонвертации>{rule}</КодПравилаКонвертации>"
        f"{handlers}</Правило></ПравилаВыгрузкиДанных>"
    )


HEADER_TABLE = _wrap(
    _pko(
        "Заказ",
        "ДокументСсылка.Заказ",
        "ДокументСсылка.Заказ",
        _pks("1", "Номенклатура", "Номенклатура", source_type="Строка")
        + _group(
            "Товары",
            "Товары",
            _pks("2", "Номенклатура", "Номенклатура", source_type="Строка"),
        ),
    ),
    _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
)


def test_rules_header_and_table(tmp_path: Path) -> None:
    service, pid = _open(tmp_path, HEADER_TABLE)
    rows = service.rules_trace(pid, "Заказ", property="Номенклатура")["property"]["rules"]["items"]
    assert [row["address"] for row in rows] == [
        "ПКО «Заказ» / ПКС Номенклатура",
        "ПКО «Заказ» / ПКС Товары/Номенклатура",
    ]
    assert rows[0]["group"] is None
    assert rows[1]["group"] == "ПКО «Заказ» / ПКС Товары"
    assert rows[0]["kind"] == "property" and rows[1]["kind"] == "property"
    assert rows[0]["pko"] == "Заказ" and rows[0]["depth"] == 0


def test_rules_table_path(tmp_path: Path) -> None:
    service, pid = _open(tmp_path, HEADER_TABLE)
    rows = service.rules_trace(pid, "Заказ", property="Товары.Номенклатура")["property"]["rules"][
        "items"
    ]
    assert [row["address"] for row in rows] == ["ПКО «Заказ» / ПКС Товары/Номенклатура"]
    assert rows[0]["side"] == "both"


def test_rules_target_name(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Лица",
            "СправочникСсылка.Лица",
            "СправочникСсылка.Лица",
            _pks("1", "ИНН", "НалоговыйНомер", source_type="Строка"),
        ),
        _pvd("Лица", "СправочникСсылка.Лица", "Лица"),
    )
    service, pid = _open(tmp_path, xml)
    rows = service.rules_trace(pid, "Лица", property="налоговыйномер")["property"]["rules"]["items"]
    assert len(rows) == 1
    assert rows[0]["side"] == "target"
    assert rows[0]["source"] == "ИНН"
    assert rows[0]["target"] == "НалоговыйНомер"


def test_rules_value_rule_by_type(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Заказ",
            "ДокументСсылка.Заказ",
            "ДокументСсылка.Заказ",
            _pks("1", "Контрагент", "Контрагент", source_type="СправочникСсылка.Лица"),
        )
        + _pko("Лица", "СправочникСсылка.Лица", "СправочникСсылка.Лица"),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    service, pid = _open(tmp_path, xml)
    row = service.rules_trace(pid, "Заказ", property="Контрагент")["property"]["rules"]["items"][0]
    assert row["value_rule"] == {
        "choice": "by_type",
        "type": "СправочникСсылка.Лица",
        "code": "Лица",
        "address": "ПКО «Лица»",
    }


@pytest.mark.parametrize("codes", [("Первое", "Второе"), ("Второе", "Первое")])
def test_rules_value_rule_by_type_is_the_last_one(tmp_path: Path, codes: tuple[str, str]) -> None:
    """Двух ПКО одного типа достаточно, чтобы порядок в файле решал, какое выбрано."""
    kind = "СправочникСсылка.Лица"
    xml = _wrap(
        _pko(
            "Заказ",
            "ДокументСсылка.Заказ",
            "ДокументСсылка.Заказ",
            _pks("1", "Контрагент", "Контрагент", source_type=kind),
        )
        + "".join(_pko(code, kind, kind) for code in codes),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    service, pid = _open(tmp_path, xml)
    row = service.rules_trace(pid, "Заказ", property="Контрагент")["property"]["rules"]["items"][0]
    rule = row["value_rule"]
    assert (rule["choice"], rule["code"]) == ("by_type", codes[-1])
    assert rule["address"] == f"ПКО «{codes[-1]}»"


@pytest.mark.parametrize(
    ("before", "expected"),
    [
        ("А = 1;", None),
        ('Значение = "Организации";', "обработчик выбирает значение без ПКО ("),
        ("Значение = Найти(1);", "обработчик выбирает ПКО по типу нового значения ("),
        ('ИмяПКО = "Заказ";', "обработчик выбирает ПКО «Заказ» ("),
        ("ИмяПКО = Найти(1);", "обработчик выбирает ПКО, имя которого вычисляется ("),
        (
            'Если А Тогда ИмяПКО = "Заказ"; КонецЕсли;',
            "в одной из веток обработчик выбирает ПКО «Заказ» (",
        ),
        ("Отказ = Истина;", "свойство не доходит до ПКО: "),
    ],
)
def test_value_rule_names_what_handlers_change(
    tmp_path: Path, before: str, expected: str | None
) -> None:
    """Строка правил не спорит с `cascades`: обработчик назван рядом с записанным выбором."""
    extra = f"<ПередВыгрузкой>{before}</ПередВыгрузкой>"
    prop = _pks("1", "Контрагент", "Контрагент", source_type="СправочникСсылка.Лица")
    xml = _wrap(
        _pko(
            "Заказ",
            "ДокументСсылка.Заказ",
            "ДокументСсылка.Заказ",
            prop.replace("</Свойство>", f"{extra}</Свойство>"),
        )
        + _pko("Лица", "СправочникСсылка.Лица", "СправочникСсылка.Лица"),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    service, pid = _open(tmp_path, xml)
    answer = service.rules_trace(pid, "Заказ", property="Контрагент")
    rule = answer["property"]["rules"]["items"][0]["value_rule"]
    assert (rule["choice"], rule["code"]) == ("by_type", "Лица")
    if expected is None:
        assert "handler" not in rule
    else:
        assert rule["handler"].startswith(expected) and "строка 1" in rule["handler"]


@pytest.mark.parametrize("shape", ["без типа", "составной", "из входящих"])
@pytest.mark.parametrize(
    ("before", "expected"),
    [
        ("", None),
        ("Отказ = Истина;", "свойство не доходит до ПКО: "),
        ('ИмяПКО = "Лица";', "обработчик выбирает ПКО «Лица» ("),
        ("Значение = 1;", "обработчик выбирает значение без ПКО ("),
    ],
)
def test_value_rule_names_handlers_when_rules_do_not_choose(
    tmp_path: Path, shape: str, before: str, expected: str | None
) -> None:
    """Что оставил обработчик, видно и тогда, когда сами правила ПКО не называют."""
    types = {"без типа": "", "составной": "СправочникСсылка.Лица,Строка"}
    prop = _pks("1", "Контрагент", "Контрагент", source_type=types.get(shape, "Строка"))
    extra = f"<ПередВыгрузкой>{before}</ПередВыгрузкой>"
    if shape == "из входящих":
        extra += "<ПолучитьИзВходящихДанных>true</ПолучитьИзВходящихДанных>"
    xml = _wrap(
        _pko(
            "Заказ",
            "ДокументСсылка.Заказ",
            "ДокументСсылка.Заказ",
            prop.replace("</Свойство>", f"{extra}</Свойство>"),
        )
        + _pko("Лица", "СправочникСсылка.Лица", "СправочникСсылка.Лица"),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    service, pid = _open(tmp_path, xml)
    answer = service.rules_trace(pid, "Заказ", property="Контрагент")
    rule = answer["property"]["rules"]["items"][0]["value_rule"]
    assert rule["choice"] == "unknown"
    assert rule.get("handler", "").startswith(expected or "") and ("handler" in rule) is bool(
        expected
    )


def test_rules_value_rule_unknown_type(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Заказ",
            "ДокументСсылка.Заказ",
            "ДокументСсылка.Заказ",
            _pks("1", "Контрагент", "Контрагент"),
        ),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    service, pid = _open(tmp_path, xml)
    row = service.rules_trace(pid, "Заказ", property="Контрагент")["property"]["rules"]["items"][0]
    assert row["value_rule"]["choice"] == "unknown"
    assert row["value_rule"]["code"] is None
    assert row["value_rule"]["address"] is None


def test_stops_disabled_group(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Заказ",
            "ДокументСсылка.Заказ",
            "ДокументСсылка.Заказ",
            _group(
                "Товары",
                "Товары",
                _pks("1", "Номенклатура", "Номенклатура", source_type="Строка"),
                disabled=True,
            ),
        ),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    service, pid = _open(tmp_path, xml)
    stops = service.rules_trace(pid, "Заказ", property="Номенклатура")["property"]["stops"]
    disabled = [item for item in stops if item["reason"] == "disabled"]
    assert len(disabled) == 1
    assert disabled[0]["by"] == "ПКО «Заказ» / ПКС Товары"
    assert disabled[0]["address"] == "ПКО «Заказ» / ПКС Товары/Номенклатура"


def test_stops_reference_only(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Заказ",
            "ДокументСсылка.Заказ",
            "ДокументСсылка.Заказ",
            _pks(
                "1",
                "Контрагент",
                "Контрагент",
                source_type="СправочникСсылка.Лица",
                rule="Лица",
            ),
        )
        + _pko(
            "Лица",
            "СправочникСсылка.Лица",
            "СправочникСсылка.Лица",
            _pks("1", "Код", "Код", source_type="Строка", search=True)
            + _pks("2", "Комментарий", "Комментарий", source_type="Строка"),
        ),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    service, pid = _open(tmp_path, xml)
    prop = service.rules_trace(pid, "Лица", property="Комментарий")["property"]
    reasons = [item["reason"] for item in prop["stops"] if item["address"].endswith("Комментарий")]
    assert "reference_only" in reasons
    search = service.rules_trace(pid, "Лица", property="Код")["property"]
    assert all(item["reason"] != "reference_only" for item in search["stops"])


def test_stops_rule_missing(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Заказ",
            "ДокументСсылка.Заказ",
            "ДокументСсылка.Заказ",
            _pks(
                "1",
                "Контрагент",
                "Контрагент",
                source_type="СправочникСсылка.Лица",
                rule="НетТакого",
            ),
        ),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    service, pid = _open(tmp_path, xml)
    stops = service.rules_trace(pid, "Заказ", property="Контрагент")["property"]["stops"]
    missing = [item for item in stops if item["reason"] == "rule_missing"]
    assert len(missing) == 1
    assert missing[0]["code"] == "НетТакого"


def test_stops_empty_lists_unchecked(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Заказ",
            "ДокументСсылка.Заказ",
            "ДокументСсылка.Заказ",
            _pks("1", "Номер", "Номер", source_type="Строка"),
        ),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    service, pid = _open(tmp_path, xml)
    prop = service.rules_trace(pid, "Заказ", property="Номер")["property"]
    assert prop["stops"] == []
    assert prop["stops_total"] == 0
    assert prop["unchecked"]
    text = " ".join(prop["unchecked"])
    assert "обработчик" in text
    assert "Данные" in text or "данные" in text


def test_stops_not_in_rules_with_mentions(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Заказ",
            "ДокументСсылка.Заказ",
            "ДокументСсылка.Заказ",
            _pks("1", "Номер", "Номер", source_type="Строка"),
            handlers="<ПриЗагрузке>Объект.Секрет = 1;</ПриЗагрузке>",
        ),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    service, pid = _open(tmp_path, xml)
    prop = service.rules_trace(pid, "Заказ", property="Секрет")["property"]
    assert prop["rules"]["items"] == []
    assert any(item["reason"] == "not_in_rules" for item in prop["stops"])
    assert prop["stops"][0]["address"] == "ПКО «Заказ»"
    assert any(row["name"] == "Секрет" for row in prop["mentions"]["items"])


def test_mentions_pko_handler(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Лица",
            "СправочникСсылка.Лица",
            "СправочникСсылка.Лица",
            _pks("1", "ИНН", "ИНН", source_type="Строка"),
            handlers="<ПриЗагрузке>Объект.ИНН = Источник.ИНН;</ПриЗагрузке>",
        ),
        _pvd("Лица", "СправочникСсылка.Лица", "Лица"),
    )
    service, pid = _open(tmp_path, xml)
    items = service.rules_trace(pid, "Лица", property="ИНН")["property"]["mentions"]["items"]
    hit = next(row for row in items if row["event"] == "ПриЗагрузке")
    assert hit["address"] == "ПКО «Лица»"
    assert hit["line"] == 1
    assert hit["match"] == "text"
    assert "ИНН" in hit["fragment"]


def test_mentions_algorithm(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Лица",
            "СправочникСсылка.Лица",
            "СправочникСсылка.Лица",
            _pks("1", "ИНН", "ИНН", source_type="Строка"),
            handlers="<ПередВыгрузкой>Выполнить(Алгоритмы.Проверка);</ПередВыгрузкой>",
        ),
        _pvd("Лица", "СправочникСсылка.Лица", "Лица")
        + (
            '<Алгоритмы><Алгоритм Имя="Проверка"><Текст>А = Объект.ИНН;'
            "</Текст></Алгоритм></Алгоритмы>"
        ),
    )
    service, pid = _open(tmp_path, xml)
    items = service.rules_trace(pid, "Лица", property="ИНН")["property"]["mentions"]["items"]
    assert any(row["address"] == "алгоритм «Проверка»" and row["name"] == "ИНН" for row in items)


def test_mentions_skip_comment(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Лица",
            "СправочникСсылка.Лица",
            "СправочникСсылка.Лица",
            _pks("1", "ИНН", "ИНН", source_type="Строка"),
            handlers="<ПриЗагрузке>// Объект.ИНН = 1;</ПриЗагрузке>",
        ),
        _pvd("Лица", "СправочникСсылка.Лица", "Лица"),
    )
    service, pid = _open(tmp_path, xml)
    items = service.rules_trace(pid, "Лица", property="ИНН")["property"]["mentions"]["items"]
    assert items == []


def test_mentions_skip_foreign_rule(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Лица",
            "СправочникСсылка.Лица",
            "СправочникСсылка.Лица",
            _pks("1", "ИНН", "ИНН", source_type="Строка"),
        )
        + _pko(
            "Чужой",
            "СправочникСсылка.Чужой",
            "СправочникСсылка.Чужой",
            handlers="<ПриЗагрузке>Объект.ИНН = 1;</ПриЗагрузке>",
        ),
        _pvd("Лица", "СправочникСсылка.Лица", "Лица"),
    )
    service, pid = _open(tmp_path, xml)
    items = service.rules_trace(pid, "Лица", property="ИНН")["property"]["mentions"]["items"]
    assert all(row["address"] != "ПКО «Чужой»" for row in items)


def test_rules_trace_without_property_unchanged(tmp_path: Path) -> None:
    service, pid = _open(tmp_path, HEADER_TABLE)
    trace = service.rules_trace(pid, "Заказ")
    assert "property" not in trace
    assert set(trace) == {
        "object",
        "found",
        "status",
        "direction",
        "depth",
        "static",
        "depth_limited",
        "registration",
        "branches",
        "pko",
        "calls",
        "cascades",
        "events",
    }


def test_stops_cascade_does_not_cancel_root(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Заказ",
            "ДокументСсылка.Заказ",
            "ДокументСсылка.Заказ",
            _pks(
                "1",
                "Контрагент",
                "Контрагент",
                source_type="СправочникСсылка.Лица",
                rule="Лица",
            ),
        )
        + _pko(
            "Лица",
            "СправочникСсылка.Лица",
            "СправочникСсылка.Лица",
            _pks("1", "ИНН", "ИНН", source_type="Строка"),
        ),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    service, pid = _open(tmp_path, xml)
    prop = service.rules_trace(pid, "Заказ", property="ИНН")["property"]
    assert any(row["pko"] == "Лица" for row in prop["rules"]["items"])
    missing = [item for item in prop["stops"] if item["reason"] == "not_in_rules"]
    assert missing and missing[0]["address"] == "ПКО «Заказ»"


def test_stops_required_without_search_not_reference_only(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Заказ",
            "ДокументСсылка.Заказ",
            "ДокументСсылка.Заказ",
            _pks(
                "1",
                "Контрагент",
                "Контрагент",
                source_type="СправочникСсылка.Лица",
                rule="Лица",
            ),
        )
        + _pko(
            "Лица",
            "СправочникСсылка.Лица",
            "СправочникСсылка.Лица",
            _pks("1", "Код", "Код", source_type="Строка", required=True),
        ),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    service, pid = _open(tmp_path, xml)
    stops = service.rules_trace(pid, "Лица", property="Код")["property"]["stops"]
    assert all(item["reason"] != "reference_only" for item in stops)


def test_stops_search_inside_group(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Заказ",
            "ДокументСсылка.Заказ",
            "ДокументСсылка.Заказ",
            _pks(
                "1",
                "Контрагент",
                "Контрагент",
                source_type="СправочникСсылка.Лица",
                rule="Лица",
            ),
        )
        + _pko(
            "Лица",
            "СправочникСсылка.Лица",
            "СправочникСсылка.Лица",
            _group("Товары", "Товары", _pks("1", "Код", "Код", source_type="Строка", search=True)),
        ),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    service, pid = _open(tmp_path, xml)
    stops = service.rules_trace(pid, "Лица", property="Код")["property"]["stops"]
    assert any(item["reason"] == "reference_only" for item in stops)


def test_stops_parameter_with_target(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Заказ",
            "ДокументСсылка.Заказ",
            "ДокументСсылка.Заказ",
            _pks("1", "Номер", "Номер", source_type="Строка", parameter="НомерДок"),
        ),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    service, pid = _open(tmp_path, xml)
    stops = service.rules_trace(pid, "Заказ", property="Номер")["property"]["stops"]
    hit = next(item for item in stops if item["reason"] == "no_target")
    assert "НомерДок" in hit["message"]


def test_stops_rule_missing_before_export_unchecked(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Заказ",
            "ДокументСсылка.Заказ",
            "ДокументСсылка.Заказ",
            _pks(
                "1",
                "Контрагент",
                "Контрагент",
                source_type="СправочникСсылка.Лица",
                rule="НетТакого",
                handlers='<ПередВыгрузкой>ИмяПКО = "Лица";</ПередВыгрузкой>',
            ),
        ),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    service, pid = _open(tmp_path, xml)
    prop = service.rules_trace(pid, "Заказ", property="Контрагент")["property"]
    assert all(item["reason"] != "rule_missing" for item in prop["stops"])
    assert any("ПередВыгрузкой" in phrase for phrase in prop["unchecked"])


def test_stops_dynamic_call_unchecked(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Заказ",
            "ДокументСсылка.Заказ",
            "ДокументСсылка.Заказ",
            _pks("1", "Лицо", "Лицо", rule="Лица"),
            handlers=(
                "<ПередВыгрузкой>ВыгрузитьПоПравилу(Источник,,,, ИмяПравила);</ПередВыгрузкой>"
            ),
        )
        + _pko(
            "Лица",
            "СправочникСсылка.Лица",
            "СправочникСсылка.Лица",
            _pks("1", "Номер", "Номер", source_type="Строка"),
        ),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    service, pid = _open(tmp_path, xml)
    prop = service.rules_trace(pid, "Лица", property="Номер")["property"]
    assert all(item["reason"] not in {"unreachable", "reference_only"} for item in prop["stops"])
    assert any(
        "ПКО «Заказ», ПередВыгрузкой, строка 1: имя ПКО в вызове вычисляется" in phrase
        for phrase in prop["unchecked"]
    )


def test_stops_node_mode_from_adjacent_registration(tmp_path: Path) -> None:
    kit = tmp_path / "kit"
    kit.mkdir()
    xml = _wrap(
        _pko(
            "Заказ",
            "ДокументСсылка.Заказ",
            "ДокументСсылка.Заказ",
            _pks(
                "1",
                "Контрагент",
                "Контрагент",
                source_type="СправочникСсылка.Лица",
                rule="Лица",
            ),
        )
        + _pko(
            "Лица",
            "СправочникСсылка.Лица",
            "СправочникСсылка.Лица",
            _pks("1", "Код", "Код", source_type="Строка", search=True)
            + _pks("2", "Комментарий", "Комментарий", source_type="Строка"),
        ),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    (kit / "ExchangeRules.xml").write_text(xml, encoding="utf-8")
    (kit / "RegistrationRules.xml").write_text(
        """<ПравилаРегистрации><ВерсияФормата>2.01</ВерсияФормата>
<ПравилаРегистрацииОбъектов><Правило Валидное="true">
<Код>ПРО1</Код><ОбъектМетаданныхИмя>Справочник.Лица</ОбъектМетаданныхИмя>
<РеквизитРежимаВыгрузки>ВыгружатьЛица</РеквизитРежимаВыгрузки>
</Правило></ПравилаРегистрацииОбъектов></ПравилаРегистрации>""",
        encoding="utf-8",
    )
    service = Kd2Service(Settings(cache_dir=tmp_path / "cache", workspace=tmp_path / "work"))
    pid = service.rules_open(str(kit / "ExchangeRules.xml"))["project_id"]
    prop = service.rules_trace(pid, "Лица", property="Комментарий")["property"]
    assert all(item["reason"] != "reference_only" for item in prop["stops"])
    assert any("режим" in phrase for phrase in prop["unchecked"])
    registration = service.rules_trace(pid, "Лица")["registration"]
    assert registration["available"] is True
    assert registration["items"][0]["РеквизитРежимаВыгрузки"] == "ВыгружатьЛица"


def test_rules_code_spaces_and_case(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Заказ",
            "ДокументСсылка.Заказ",
            "ДокументСсылка.Заказ",
            _pks(
                "1",
                "Контрагент",
                "Контрагент",
                source_type="СправочникСсылка.Лица",
                rule="  лица  ",
            ),
        )
        + _pko("Лица", "СправочникСсылка.Лица", "СправочникСсылка.Лица"),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    service, pid = _open(tmp_path, xml)
    row = service.rules_trace(pid, "Заказ", property="Контрагент")["property"]["rules"]["items"][0]
    assert row["value_rule"]["choice"] == "explicit"
    assert row["value_rule"]["code"] == "Лица"
    assert row["value_rule"]["address"] == "ПКО «Лица»"


def test_rules_two_pko_same_code(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Лица",
            "СправочникСсылка.Лица",
            "СправочникСсылка.Лица",
            _pks("1", "Первый", "Первый", source_type="Строка"),
        )
        + _pko(
            "Лица",
            "СправочникСсылка.Лица",
            "СправочникСсылка.Лица",
            _pks("1", "Второй", "Второй", source_type="Строка"),
        ),
        _pvd("Лица", "СправочникСсылка.Лица", "Лица"),
    )
    service, pid = _open(tmp_path, xml)
    trace = service.rules_trace(pid, "Лица", property="Второй")
    # Трасса объекта берёт последнее ПКО с кодом: раздел pko один, свойство второго видно.
    assert trace["pko"]["total"] == 1
    assert [row["source"] for row in trace["property"]["rules"]["items"]] == ["Второй"]
    first = service.rules_trace(pid, "Лица", property="Первый")["property"]
    assert first["rules"]["items"] == []
    assert any(item["reason"] == "not_in_rules" for item in first["stops"])


def test_rules_composite_type(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Заказ",
            "ДокументСсылка.Заказ",
            "ДокументСсылка.Заказ",
            _pks(
                "1",
                "Владелец",
                "Владелец",
                source_type="Строка,СправочникСсылка.Лица",
            ),
        ),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    service, pid = _open(tmp_path, xml)
    row = service.rules_trace(pid, "Заказ", property="Владелец")["property"]["rules"]["items"][0]
    assert row["value_rule"]["choice"] == "unknown"


def test_mentions_nested_algorithm_and_cycle(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Лица",
            "СправочникСсылка.Лица",
            "СправочникСсылка.Лица",
            _pks("1", "ИНН", "ИНН", source_type="Строка"),
            handlers="<ПередВыгрузкой>Выполнить(Алгоритмы.Первый);</ПередВыгрузкой>",
        ),
        _pvd("Лица", "СправочникСсылка.Лица", "Лица")
        + "<Алгоритмы>"
        + '<Алгоритм Имя="Первый"><Текст>Выполнить(Алгоритмы.Второй);'
        + "Выполнить(Алгоритмы.Первый);</Текст></Алгоритм>"
        + '<Алгоритм Имя="Второй"><Текст>А = Объект.ИНН;</Текст></Алгоритм>'
        + "</Алгоритмы>",
    )
    service, pid = _open(tmp_path, xml)
    items = service.rules_trace(pid, "Лица", property="ИНН")["property"]["mentions"]["items"]
    assert any(row["address"] == "алгоритм «Второй»" for row in items)


def test_mentions_bracket_and_search_fields(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Лица",
            "СправочникСсылка.Лица",
            "СправочникСсылка.Лица",
            _pks("1", "ИНН", "ИНН", source_type="Строка"),
            handlers=(
                '<ПриЗагрузке>Объект["ИНН"] = 1;</ПриЗагрузке>'
                '<ПоследовательностьПолейПоиска>"Наименование,ИНН"</ПоследовательностьПолейПоиска>'
            ),
        ),
        _pvd("Лица", "СправочникСсылка.Лица", "Лица"),
    )
    service, pid = _open(tmp_path, xml)
    items = service.rules_trace(pid, "Лица", property="ИНН")["property"]["mentions"]["items"]
    events = {row["event"] for row in items}
    assert "ПриЗагрузке" in events
    assert "ПоследовательностьПолейПоиска" in events


def test_rules_import_direction(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Лица",
            "СправочникСсылка.ИсточникЛиц",
            "СправочникСсылка.ПриемникЛиц",
            _pks("1", "ИНН", "ИНН", source_type="Строка"),
        ),
        _pvd("Лица", "СправочникСсылка.ИсточникЛиц", "Лица"),
    )
    service, pid = _open(tmp_path, xml)
    rows = service.rules_trace(pid, "Справочник.ПриемникЛиц", "import", property="ИНН")["property"][
        "rules"
    ]["items"]
    assert rows and rows[0]["pko"] == "Лица"


def test_stops_object_missing(tmp_path: Path) -> None:
    service, pid = _open(tmp_path, HEADER_TABLE)
    prop = service.rules_trace(pid, "НетОбъекта", property="Номенклатура")["property"]
    assert prop["stops"][0]["reason"] == "not_in_rules"
    assert prop["stops"][0]["address"] == ""


def test_rules_empty_and_two_dots(tmp_path: Path) -> None:
    service, pid = _open(tmp_path, HEADER_TABLE)
    with pytest.raises(Kd2Error, match="пустое"):
        service.rules_trace(pid, "Заказ", property="   ")
    with pytest.raises(Kd2Error, match="одной точки"):
        service.rules_trace(pid, "Заказ", property="А.Б.В")


def test_rules_and_mentions_paging(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Заказ",
            "ДокументСсылка.Заказ",
            "ДокументСсылка.Заказ",
            _pks("1", "Номенклатура", "Номенклатура", source_type="Строка")
            + _group(
                "Товары",
                "Товары",
                _pks("2", "Номенклатура", "Номенклатура", source_type="Строка"),
            ),
            handlers=(
                "<ПриЗагрузке>Объект.Номенклатура = 1;\nОбъект.Номенклатура = 2;</ПриЗагрузке>"
            ),
        ),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    service, pid = _open(tmp_path, xml)
    first = service.rules_trace(pid, "Заказ", property="Номенклатура", limit=1)
    assert first["property"]["rules"]["total"] == 2
    assert len(first["property"]["rules"]["items"]) == 1
    assert first["property"]["rules"]["has_more"] is True
    second = service.rules_trace(pid, "Заказ", property="Номенклатура", offset=1, limit=1)
    assert second["property"]["rules"]["items"][0]["group"] == "ПКО «Заказ» / ПКС Товары"
    mentions = first["property"]["mentions"]
    assert mentions["total"] >= 2
    assert len(mentions["items"]) == 1


def test_mentions_unsaved_edit_visible(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Лица",
            "СправочникСсылка.Лица",
            "СправочникСсылка.Лица",
            _pks("1", "ИНН", "ИНН", source_type="Строка"),
        ),
        _pvd("Лица", "СправочникСсылка.Лица", "Лица"),
    )
    service, pid = _open(tmp_path, xml)
    before = service.rules_trace(pid, "Лица", property="ИНН")["property"]["mentions"]["items"]
    assert before == []
    service.rule_update(pid, "pko", "Лица", fields={"ПриЗагрузке": "Объект.ИНН = 1;"})
    after = service.rules_trace(pid, "Лица", property="ИНН")["property"]["mentions"]["items"]
    assert any(row["event"] == "ПриЗагрузке" and row["name"] == "ИНН" for row in after)


def test_mentions_other_side_name(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Лица",
            "СправочникСсылка.Лица",
            "СправочникСсылка.Лица",
            _pks("1", "ИНН", "НалоговыйНомер", source_type="Строка"),
            handlers="<ПриЗагрузке>Объект.НалоговыйНомер = Объект.ИНН;</ПриЗагрузке>",
        ),
        _pvd("Лица", "СправочникСсылка.Лица", "Лица"),
    )
    service, pid = _open(tmp_path, xml)
    names = {
        row["name"]
        for row in service.rules_trace(pid, "Лица", property="ИНН")["property"]["mentions"]["items"]
    }
    assert names == {"ИНН", "НалоговыйНомер"}


def test_mentions_skip_method_call(tmp_path: Path) -> None:
    xml = _wrap(
        _pko(
            "Лица",
            "СправочникСсылка.Лица",
            "СправочникСсылка.Лица",
            _pks("1", "ИНН", "ИНН", source_type="Строка"),
            handlers="<ПриЗагрузке>Объект.ИНН();</ПриЗагрузке>",
        ),
        _pvd("Лица", "СправочникСсылка.Лица", "Лица"),
    )
    service, pid = _open(tmp_path, xml)
    items = service.rules_trace(pid, "Лица", property="ИНН")["property"]["mentions"]["items"]
    assert items == []


def _fresh(tmp_path: Path, xml: str) -> tuple[Kd2Service, str]:
    """Новое имя файла: повторное открытие того же пути вернуло бы прежний проект."""
    return _open(tmp_path, xml, f"rules{len(list(tmp_path.iterdir()))}.xml")


PERSON = _pko(
    "Лица",
    "СправочникСсылка.Лица",
    "СправочникСсылка.Лица",
    _pks("1", "Код", "Код", source_type="Строка", search=True)
    + _pks("2", "ИНН", "ИНН", source_type="Строка"),
    "{handlers}",
)


def _person(
    tmp_path: Path, link: str, order: str = "", person: str = "", name: str = "ИНН"
) -> dict:
    """Заказ с одной ПКС `link`; трасса реквизита `name` ПКО «Лица»."""
    xml = _wrap(
        _pko("Заказ", "ДокументСсылка.Заказ", "ДокументСсылка.Заказ", link, order)
        + PERSON.replace("{handlers}", person),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    service, pid = _fresh(tmp_path, xml)
    return service.rules_trace(pid, "Лица", property=name)["property"]


@pytest.mark.parametrize(
    ("link", "person", "hidden"),
    [
        (
            "<ПередВыгрузкой>ВыгрузитьОбъект = Параметры.Целиком;</ПередВыгрузкой>",
            "",
            "ПередВыгрузкой, строка 1: значение вычисляется",
        ),
        ("<ПриВыгрузке>ВыгрузитьОбъект = Истина;</ПриВыгрузке>", "", ""),
        ("", "<ПередВыгрузкой>ТолькоПолучитьУзелСсылки = Ложь;</ПередВыгрузкой>", ""),
        (
            "<ПередВыгрузкой>Выполнить(Параметры.Код);</ПередВыгрузкой>",
            "",
            "ПередВыгрузкой, строка 1: исполняется код, которого не видно",
        ),
    ],
)
def test_stops_reference_only_not_proven(
    tmp_path: Path, link: str, person: str, hidden: str
) -> None:
    """Обработчик может выгрузить объект целиком (БСП:12297-12304, 12406-12413, 14397)."""
    prop = _person(tmp_path, _pks("1", "Лицо", "Лицо", rule="Лица", handlers=link), person=person)
    assert prop["stops"] == []
    doubts = [phrase for phrase in prop["unchecked"] if "целиком или только ссылкой" in phrase]
    # Прочитанное «целиком» сомнений не оставляет: остальные ПКС исполняются.
    expected = f"ПКО «Заказ» / ПКС Лицо, {hidden}"
    assert len(doubts) == bool(hidden) and all(text.endswith(expected) for text in doubts)


def test_stops_reference_only_literal_false_and_comment(tmp_path: Path) -> None:
    code = "<ПриВыгрузке>ВыгрузитьОбъект = Ложь; // ВыгрузитьОбъект = Истина;</ПриВыгрузке>"
    prop = _person(tmp_path, _pks("1", "Лицо", "Лицо", rule="Лица", handlers=code))
    assert [item["reason"] for item in prop["stops"]] == ["reference_only"]
    prop = _person(tmp_path, _pks("1", "Лицо", "Лицо", rule="Лица"), name="Код")
    assert prop["stops"] == [] and any("только ищут" in text for text in prop["unchecked"])


@pytest.mark.parametrize(
    ("link", "order", "place"),
    [
        (_pks("1", "Лицо", "Лицо"), "", "ПКО «Заказ» / ПКС Лицо"),
        (
            _pks(
                "1",
                "Лицо",
                "Лицо",
                source_type="Строка",
                handlers="<ПередВыгрузкой>Значение = Найти(1);</ПередВыгрузкой>",
            ),
            "",
            "ПКО «Заказ» / ПКС Лицо",
        ),
        (
            _pks("1", "Номер", "Номер", source_type="Строка"),
            "<ПриВыгрузке>Выполнить(Параметры.Код);</ПриВыгрузке>",
            "ПКО «Заказ», ПриВыгрузке",
        ),
    ],
)
def test_stops_unreachable_not_proven(tmp_path: Path, link: str, order: str, place: str) -> None:
    """ПКО может выбрать тип фактического значения или непрозрачный код (БСП:12485-12497)."""
    prop = _person(tmp_path, link, order)
    assert prop["stops"] == []
    (doubt,) = [text for text in prop["unchecked"] if "недоступность не доказана" in text]
    assert "ПКО «Лица»" in doubt and place in doubt


def test_stops_unreachable_proven(tmp_path: Path) -> None:
    prop = _person(tmp_path, _pks("1", "Номер", "Номер", source_type="Строка"))
    assert [item["reason"] for item in prop["stops"]] == ["unreachable"]


def _order(tmp_path: Path, properties: str, name: str, handlers: str = "", extra: str = "") -> dict:
    xml = _wrap(
        _pko("Заказ", "ДокументСсылка.Заказ", "ДокументСсылка.Заказ", properties, handlers + extra),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    service, pid = _fresh(tmp_path, xml)
    return service.rules_trace(pid, "Заказ", property=name)["property"]


def test_parameter_without_sides_is_found_and_mentioned(tmp_path: Path) -> None:
    code = '<ПослеЗагрузки>Объект.Кассир = ПараметрыОбъекта["ПКассир"];</ПослеЗагрузки>'
    prop = _order(tmp_path, _pks("1", "", "", parameter="ПКассир"), "ПКассир", code)
    assert [row["side"] for row in prop["rules"]["items"]] == ["parameter"]
    assert [item["reason"] for item in prop["stops"]] == ["no_target"]
    assert prop["mentions"]["total"] == 1
    prop = _order(tmp_path, _pks("1", "Кассир", "", parameter="ПКассир"), "Кассир", code)
    assert {item["name"] for item in prop["mentions"]["items"]} == {"Кассир", "ПКассир"}


def test_parameter_of_simple_export_does_not_stop(tmp_path: Path) -> None:
    """Упрощённая выгрузка имя параметра не учитывает (БСП:5474-5480)."""
    simple = _pks("1", "ИНН", "ИНН", source_type="Строка", parameter="ПИНН")
    simple = simple.replace('<Приемник Имя="ИНН"/>', '<Приемник Имя="ИНН" Тип="Строка"/>')
    assert _order(tmp_path, simple, "ИНН")["stops"] == []


def test_empty_source_takes_target_name(tmp_path: Path) -> None:
    inner = _pks("1", "", "Количество", source_type="Число")
    group = _group("Товары", "Материалы", inner)
    assert _order(tmp_path, group, "Товары.Количество")["rules"]["total"] == 1
    group = _group("", "Товары", _pks("1", "Номенклатура", "Товар", source_type="Строка"))
    assert _order(tmp_path, group, "Товары.Номенклатура")["rules"]["total"] == 1


def test_mentions_names_in_literals(tmp_path: Path) -> None:
    code = (
        "<ПередВыгрузкой>А = Новый Структура(&quot;КПП, ИНН&quot;);\n"
        "З = Новый Запрос(&quot;ВЫБРАТЬ ИНН ИЗ Т&quot;);\n"
        "Сообщить(&quot;нет ИНН у лица&quot;);</ПередВыгрузкой>"
    )
    prop = _order(tmp_path, _pks("1", "ИНН", "ИНН", source_type="Строка"), "ИНН", code)
    assert [item["line"] for item in prop["mentions"]["items"]] == [1, 2]


def test_value_rule_of_incoming_data_and_subconto_is_unknown(tmp_path: Path) -> None:
    incoming = _pks("1", "Лицо", "Лицо", source_type="СправочникСсылка.Лица").replace(
        "</Свойство>", "<ПолучитьИзВходящихДанных>true</ПолучитьИзВходящихДанных></Свойство>"
    )
    subconto = _pks("1", "Лицо", "Лицо", rule="Нет").replace(
        '<Приемник Имя="Лицо"/>', '<Приемник Имя="Лицо" Вид="ВидыСубконтоСчета"/>'
    )
    for properties, reason in ((incoming, "входящих данных"), (subconto, "субконто")):
        prop = _order(tmp_path, properties, "Лицо")
        assert prop["rules"]["items"][0]["value_rule"]["choice"] == "unknown"
        assert prop["stops"] == []
        assert any(reason in phrase for phrase in prop["unchecked"])
        assert not any("Тип источника" in phrase for phrase in prop["unchecked"])


@pytest.mark.parametrize("inner_off", [False, True])
@pytest.mark.parametrize("outer_off", [False, True])
def test_group_inside_group_gives_no_reasons(
    tmp_path: Path, outer_off: bool, inner_off: bool
) -> None:
    """Файл с группой в группе БСП читает со сбоем: причин не называем (БСП:5162-5234)."""
    first = _group("Строки", "Строки", _pks("1", "Код", "Код"))
    second = _group("Ещё", "Ещё", _pks("2", "ИНН", "", source_type="Строка"), disabled=inner_off)
    properties = _group("Товары", "Товары", first + second, disabled=outer_off)
    prop = _order(tmp_path, properties, "ИНН")
    assert len(prop["rules"]["items"]) == 1
    assert prop["stops"] == []
    (nested,) = [phrase for phrase in prop["unchecked"] if "группа внутри группы" in phrase]
    assert nested.startswith("ПКО «Заказ» / ПКС Товары/Строки: ") and "загрузчик БСП" in nested
    missing = _order(tmp_path, properties, "Нет")["stops"]
    assert [item["reason"] for item in missing] == ["not_in_rules"]


def test_reference_name_with_synchronization(tmp_path: Path) -> None:
    sync = "<СинхронизироватьПоИдентификатору>true</СинхронизироватьПоИдентификатору>"
    properties = _pks("1", "Номер", "Номер", source_type="Строка")
    assert _order(tmp_path, properties, "Ссылка", sync)["stops"] == []
    assert _order(tmp_path, properties, "Ссылка")["stops"][0]["reason"] == "not_in_rules"


def test_depth_is_the_shortest_path(tmp_path: Path) -> None:
    def rule(code: str, properties: str) -> str:
        return _pko(code, f"СправочникСсылка.{code}", f"СправочникСсылка.{code}", properties)

    xml = _wrap(
        rule("А", _pks("1", "Б", "Б", rule="Б") + _pks("2", "В", "В", rule="В"))
        + rule("Б", _pks("1", "В", "В", rule="В"))
        + rule("В", _pks("1", "ИНН", "ИНН", source_type="Строка")),
        _pvd("А", "СправочникСсылка.А", "А"),
    )
    service, pid = _open(tmp_path, xml)
    rows = service.rules_trace(pid, "А", property="ИНН")["property"]["rules"]["items"]
    assert [(row["pko"], row["depth"]) for row in rows] == [("В", 1)]


def test_parameter_of_table_is_found_by_qualified_name(tmp_path: Path) -> None:
    inner = _pks("1", "Сумма", "", parameter="ПСумма")
    for properties in (_group("Строки", "Товары", inner), _group("Строки", "", inner)):
        for name in ("ПСумма", "Строки.ПСумма"):
            prop = _order(tmp_path, properties, name)
            assert [row["side"] for row in prop["rules"]["items"]] == ["parameter"], name
            assert [item["reason"] for item in prop["stops"]] == ["no_target"], name
    prop = _order(tmp_path, _group("Строки", "Товары", inner), "Товары.ПСумма")
    assert [row["side"] for row in prop["rules"]["items"]] == ["parameter"]
    prop = _order(tmp_path, _group("Строки", "Товары", inner), "Услуги.ПСумма")
    assert prop["rules"]["items"] == []
    assert [item["reason"] for item in prop["stops"]] == ["not_in_rules"]


def test_comment_in_handler_keeps_parameter(tmp_path: Path) -> None:
    """Наличие обработчика — непустой текст, комментария достаточно (БСП:5405-5415, 5474-5480)."""
    for text, reasons in (("// тест", ["no_target"]), ("  ", [])):
        zone = _pks(
            "1",
            "Зона",
            "Зона",
            source_type="Строка",
            parameter="Пар",
            handlers=f"<ПередВыгрузкой>{text}</ПередВыгрузкой>",
        ).replace("<Приемник ", '<Приемник Тип="Строка" ')
        assert 'Приемник Тип="Строка"' in zone
        stops = _order(tmp_path, zone, "Зона")["stops"]
        assert [item["reason"] for item in stops] == reasons, text


def test_special_property_is_not_called_a_parameter(tmp_path: Path) -> None:
    """UUID источника и субконто уходят до ветки с именем параметра (БСП:12246-12267)."""
    plain = _pks("1", "Зона", "Зона", parameter="Пар")
    uid = plain.replace("<Код>1<", "<Код>{УникальныйИдентификатор}<")
    subconto = plain.replace("<Приемник ", '<Приемник Вид="ВидыСубконтоСчета" ')
    for index, (zone, text) in enumerate(((uid, "UUID источника"), (subconto, "узлами субконто"))):
        assert zone != plain
        folder = tmp_path / str(index)
        folder.mkdir()
        section = _order(folder, zone, "Зона")
        assert section["stops"] == []
        assert any(text in item for item in section["unchecked"])


@pytest.mark.parametrize(
    ("source_type", "rule", "uid", "view", "choice", "text"),
    [
        ("СправочникСсылка.Х", "", True, "", "not_needed", "UUID источника"),
        ("Строка", "Нет", True, "", "not_needed", "UUID источника"),
        ("СправочникСсылка.Х", "", False, "ВидыСубконтоСчета ", "unknown", "узлами субконто"),
        ("Строка", "", False, "ВидыСубконтоСчета", "not_needed", ""),
    ],
)
def test_value_rule_follows_export_branch(
    tmp_path: Path, source_type: str, rule: str, uid: bool, view: str, choice: str, text: str
) -> None:
    """ПКО значения ищет только обычная ветка выгрузки (БСП:12197-12281)."""
    zone = _pks("1", "Зона", "Зона", source_type=source_type, rule=rule)
    zone = zone.replace("<Приемник ", f'<Приемник Тип="Строка" Вид="{view}" ')
    if uid:
        zone = zone.replace("<Код>1<", "<Код>{УникальныйИдентификатор}<")
    section = _order(tmp_path, zone, "Зона")
    assert section["stops"] == []
    assert section["rules"]["items"][0]["value_rule"]["choice"] == choice
    special = [item for item in section["unchecked"] if "субконто" in item or "UUID" in item]
    assert any(text in item for item in special) if text else special == []


@pytest.mark.parametrize("special", [True, False])
def test_special_group_children_are_not_exported(tmp_path: Path, special: bool) -> None:
    """Код UUID на группе срабатывает раньше выгрузки её свойств (БСП:12253-12275)."""
    code = "{УникальныйИдентификатор}" if special else "5"
    group = _group("", "", _pks("4", "Зона", "Зона"))
    group = group.replace("<Группа>", f"<Группа><Код>{code}</Код>", 1)
    section = _order(tmp_path, group, "Зона")
    assert any("до её свойств не доходит" in item for item in section["unchecked"]) == special


def test_missing_rule_by_type_speaks_of_filled_value(tmp_path: Path) -> None:
    """Пустая ссылка записывается до выбора ПКО (БСП:12436-12458)."""
    properties = _pks("1", "Лицо", "Лицо", source_type="СправочникСсылка.Нет")
    stop = _order(tmp_path, properties, "Лицо")["stops"][0]
    assert stop["reason"] == "rule_missing"
    assert "заполненное значение пропускается" in stop["message"]
    assert stop["evidence"] == ["БСП:12436-12458", "БСП:12464-12495"]


def _linked(count: int) -> str:
    """Заказ ссылается на `count` справочников, у каждого — своё ПКО и ссылка на следующий."""
    names = [f"Связь{number}" for number in range(count)]
    links = "".join(
        _pks(str(i), name, name, source_type=f"СправочникСсылка.{name}", rule=name)
        for i, name in enumerate(names)
    )
    body = _pko("Заказ", "ДокументСсылка.Заказ", "ДокументСсылка.Заказ", links)
    for i, name in enumerate(names):
        after = names[i + 1] if i + 1 < count else name
        body += _pko(
            name,
            f"СправочникСсылка.{name}",
            f"СправочникСсылка.{name}",
            _pks("1", "Далее", "Далее", source_type=f"СправочникСсылка.{after}", rule=after),
        )
    return _wrap(body, _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"))


def test_short_answer_counts_related_rules(tmp_path: Path) -> None:
    service, pid = _open(tmp_path, _linked(12))
    full = service.rules_trace(pid, "Заказ")
    short = service.rules_trace(pid, "Заказ", property="Связь3")
    for section in ("calls", "cascades", "events"):
        assert short[section] == {"total": full[section]["total"], "omitted": True}
    assert full["cascades"]["total"] > 12 and full["pko"]["total"] == 13
    assert short["pko"]["items"] == [
        {
            "address": "ПКО «Заказ»",
            "code": "Заказ",
            "source": "ДокументСсылка.Заказ",
            "target": "ДокументСсылка.Заказ",
            "reference_only": False,
            "unreachable": False,
        }
    ]
    for section in ("branches", "registration", "object", "found", "depth_limited"):
        assert short[section] == full[section]
    assert "без property" in short["note"]


def test_short_answer_keeps_the_stop_in_a_related_rule(tmp_path: Path) -> None:
    """Связанное ПКО в ответ не вошло, но раздел `property` называет его, ПКС и причину."""
    xml = _wrap(
        _pko(
            "Заказ",
            "ДокументСсылка.Заказ",
            "ДокументСсылка.Заказ",
            _pks("1", "Лицо", "Лицо", source_type="СправочникСсылка.Лица", rule="Лица"),
        )
        + _pko(
            "Лица",
            "СправочникСсылка.Лица",
            "СправочникСсылка.Лица",
            _pks("1", "ИНН", "ИНН", source_type="Строка", disabled=True),
        ),
        _pvd("Заказы", "ДокументСсылка.Заказ", "Заказ"),
    )
    service, pid = _open(tmp_path, xml)
    result = service.rules_trace(pid, "Заказ", property="ИНН")
    assert [row["code"] for row in result["pko"]["items"]] == ["Заказ"]
    row = result["property"]["rules"]["items"][0]
    address = "ПКО «Лица» / ПКС ИНН"
    assert (row["pko"], row["address"]) == ("Лица", address)
    # Остановка корневого ПКО (`not_in_rules`) есть всегда: нужна причина именно связанного правила.
    stops = [item for item in result["property"]["stops"] if item["address"] == address]
    assert [(item["reason"], item["by"]) for item in stops] == [("disabled", address)]


def test_answer_without_property_has_no_short_marks(tmp_path: Path) -> None:
    service, pid = _open(tmp_path, _linked(3))
    result = service.rules_trace(pid, "Заказ")
    assert "note" not in result and "property" not in result
    for section in ("calls", "cascades", "events"):
        assert set(result[section]) == {"items", "total", "offset", "limit", "has_more"}
    assert {"validation_evidence", "checks"} <= set(result["pko"]["items"][0])
