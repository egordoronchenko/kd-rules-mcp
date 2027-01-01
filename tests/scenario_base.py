"""Две базы для тестов сценария: исполняют разобранный текст кода, а не заготовленные ответы.

Код чтения и записи разбирается регулярными выражениями: если генератор потеряет проверку метки,
откат или сверку после записи, эмулятор откажет, а не промолчит.
"""

import base64
import copy
import hashlib
import re
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

from kd_rules_mcp.service import Kd2Service
from tests.exchange_message import link, message, prop, record, rules, value
from tests.test_live_tools import Database, ok

SOURCE_TYPE, TARGET_TYPE = "СправочникСсылка.Элемент", "СправочникСсылка.Позиция"
_TEXT = r'\("((?:[^"]|"")*)"\)'
_VALUE = rf"XMLЗначение\(Тип\({_TEXT}\), {_TEXT}\)"
_LETTERS = {"Строка": "s", "Число": "n", "Булево": "b", "Дата": "d"}

_DEFAULTS = {"Строка": "", "Число": "0", "Булево": "false", "Дата": "0001-01-01T00:00:00"}

Row = dict[str, Any]


def row(name: str, **more: Any) -> Row:
    return {"Наименование": name, "Пометка": False, "Проведен": False} | more


def reference_only(ref: str, own: Row) -> str:
    """Тело сообщения, где запись названа только ссылкой из другого объекта."""
    fields = value("Наименование", own["Наименование"])
    carrier = "a9e10001-0000-4000-8000-0000000000cc"
    return record(
        "Носитель",
        "СправочникСсылка.Носитель",
        "СправочникСсылка.НосительБ",
        carrier,
        prop("Элемент", TARGET_TYPE, link(ref, SOURCE_TYPE, TARGET_TYPE, fields), "Элемент"),
    )


def _number(text: str) -> str:
    """Без незначащих нулей; `normalize` не годится — округляет до точности контекста."""
    whole = format(Decimal(text), "f")
    whole = whole.rstrip("0").rstrip(".") if "." in whole else whole
    return "0" if whole == "-0" else whole


class Base(Database):
    """Записи одной таблицы, узлы и отказы на выбранном шаге."""

    def __init__(self, own: str, peer: str, table: str) -> None:
        super().__init__(own, peer)
        self.table = table
        self.rows: dict[str, Row] = {}
        self.lines: dict[str, list[tuple[str, str]]] = {}
        """Строки табличной части «Строки»: запись → имя и количество."""
        self.fields: dict[str, tuple[str, int]] = {
            "Наименование": ("Строка", 50),
            "Код": ("Строка", 9),
            "Сумма": ("Число", 0),
            "Активен": ("Булево", 0),
            "Срок": ("Дата", 0),
        }
        self.partner: Base | None = None
        self.deliver: Callable[[str, Row | None], None] = self._deliver
        self.transform: Callable[[Row], str | None] = lambda own: None
        """Тело сообщения вместо объекта целиком; `None` — объект уходит целиком."""
        self.import_error = ""
        self.outcome = "Выполнено"
        self.accept = True
        self.registered: str | None = None
        self.on: dict[str, Callable[[], str | None]] = {}
        """Вид вызова → вмешательство: текст ответа вместо исполнения, `None` — исполнить."""
        self.kinds: list[str] = []

    # --- Разбор кода -----------------------------------------------------------------------------

    def execute(self, code: str) -> str:
        kind = self.kind(code)
        self.kinds.append(kind)
        if kind in self.on:
            answer = self.on[kind]()
            if answer is not None:
                return answer
        handler = getattr(self, f"_on_{kind}", None)
        if handler is None:
            return super().execute(code)
        assert "\r" not in code and "\n" not in code and "//" not in code
        assert code.startswith("Попытка ") and code.endswith("КонецПопытки;")
        assert ".Удалить(" not in code and "Проведение" not in code
        assert "ОбменДанными.Загрузка" not in code
        self.codes.append(code)
        return handler(code)

    @staticmethod
    def kind(code: str) -> str:
        marks = (
            ('"enabled,nodes"', "nodes"),
            ("Образцы = Новый Массив", "describe"),
            ("КОЛИЧЕСТВО(*) КАК Число ИЗ", "count"),
            ("УстановитьСсылкуНового", "create"),
            ("УстановитьПометкуУдаления", "mark"),
            ("ПримененныеПравки", "write"),
            ("РезультатЗапроса = З.Выполнить()", "select"),
            ("ЗарегистрироватьИзменения", "register"),
            ("ВыполнитьВыгрузкуДляУзла", "export"),
            ("ВыполнитьОбменДаннымиДляУзла", "import"),
            ("РежимОткрытияФайла.Создать", "upload"),
            ('"included"', "content"),
            ("УдалитьФайлы", "cleanup"),
        )
        return next((name for mark, name in marks if mark in code), "other")

    def _on_describe(self, code: str) -> str:
        assert self._object(code) == self.table
        names = re.findall(rf"Имена\.Добавить\({_TEXT}\);", code)
        samples = re.findall(rf"Новый Структура\({_TEXT}, {_TEXT}, {_TEXT}, {_TEXT}\)", code)
        values = []
        for _, name, kind, text in samples:
            own, length = self.fields.get(self._name(name), ("", 0))
            kept = text[:length] if kind == "Строка" and length else text
            accepted = own == kind
            values.append(
                {
                    "accepted": accepted,
                    "exact": accepted and kept == text,
                    "text": kept if accepted else "",
                }
            )
        return ok(
            {
                "missing": [name for name in names if self._name(name) not in self.fields],
                "strings": [
                    n for n in names if self.fields.get(self._name(n), ("",))[0] == "Строка"
                ],
                "values": values,
            }
        )

    def _on_count(self, code: str) -> str:
        prefix = self._params(code)["Метка"][0]
        assert "Т.ПометкаУдаления И ПОДСТРОКА(Т.Наименование, 1," in code
        number = sum(r["Пометка"] and r["Наименование"].startswith(prefix) for r in self._all())
        return ok(
            {
                "columns": ["Число"],
                "count": 1,
                "rows": [[f"n{number}"]],
                "types": [],
                "refs": {},
                "read_at": "2027-01-01T00:00:00",
            }
        )

    def _all(self) -> list[Row]:
        return list(self.rows.values())

    @staticmethod
    def _params(code: str) -> dict[str, list[str]]:
        found = {
            name: [text]
            for name, _, text in re.findall(rf"З\.УстановитьПараметр\({_TEXT}, {_VALUE}\);", code)
        }
        # Список: `Список = Новый Массив; Список.Добавить(…); … З.УстановитьПараметр(…, Список);`
        for part in code.split("Список = Новый Массив; ")[1:]:
            items, _, rest = part.partition(" З.УстановитьПараметр(")
            name = re.match(rf"{_TEXT}, Список\);", rest)
            assert name is not None, rest[:60]
            found[name[1]] = [text for _, text in re.findall(_VALUE, items)]
        return found

    def _on_select(self, code: str) -> str:
        match = re.search(rf"З = Новый Запрос\({_TEXT}\)", code)
        assert match is not None
        query = match[1]
        params = self._params(code)
        head, _, where = query.partition(" ГДЕ ")
        if f"ИЗ {self.table}.Строки КАК Т" in head:
            return self._lines(head, where, params)
        assert f"ИЗ {self.table} КАК Т" in head
        columns = re.findall(r"(Т\.\w+|ЛОЖЬ) КАК (\w+)", head.split(" ИЗ ")[0])
        rows = [
            [self._cell(ref, own, source) for source, _ in columns]
            for ref, own in self.rows.items()
            if self._matches(ref, own, where, params)
        ]
        return ok(
            {
                "columns": [name for _, name in columns],
                "count": len(rows),
                "rows": rows,
                "types": [self.table],
                "refs": {"0": {ref: own["Наименование"] for ref, own in self.rows.items()}},
                "read_at": "2027-01-01T00:00:00",
            }
        )

    def _lines(self, head: str, where: str, params: dict[str, list[str]]) -> str:
        columns = re.findall(r"Т\.(\w+) КАК (\w+)", head.split(" ИЗ ")[0])
        assert {name for name, _ in columns} <= {"Ссылка", "Имя", "Кол"}, head
        rows = [
            [{"Ссылка": [0, ref], "Имя": f"s{name}", "Кол": f"n{count}"}[own] for own, _ in columns]
            for ref in self.rows
            if self._matches(ref, self.rows[ref], where, params)
            for name, count in self.lines.get(ref, ())
        ]
        return ok(
            {
                "columns": [name for _, name in columns],
                "count": len(rows),
                "rows": rows,
                "types": [self.table],
                "refs": {"0": {ref: own["Наименование"] for ref, own in self.rows.items()}},
                "read_at": "2027-01-01T00:00:00",
            }
        )

    def _cell(self, ref: str, own: Row, source: str) -> Any:
        name = source.removeprefix("Т.")
        if name == "Ссылка":
            return [0, ref]
        if name == "ЛОЖЬ":
            return "bfalse"
        if name in ("ПометкаУдаления", "Проведен"):
            flag = own["Пометка" if name == "ПометкаУдаления" else name]
            return "b" + ("true" if flag else "false")
        name = self._name(name)
        assert name in self.fields, name
        kind = self.fields[name][0]
        text = str(own.get(name, _DEFAULTS[kind]))
        # Платформа отдаёт число в каноническом виде: «1.50» → «1.5».
        return _LETTERS[kind] + (_number(text) if kind == "Число" else text)

    def _name(self, name: str) -> str:
        """Имя реквизита, как в метаданных: в коде 1С регистр любой."""
        return next((own for own in self.fields if own.casefold() == name.casefold()), name)

    def _equal(self, name: str, left: str, right: str) -> bool:
        """Равенство в запросе: строки без регистра и хвостовых пробелов, числа по величине."""
        kind = self.fields[name][0]
        if kind == "Число":
            return Decimal(left) == Decimal(right)
        if kind == "Строка":
            return left.rstrip(" ").casefold() == right.rstrip(" ").casefold()
        return left == right

    def _matches(self, ref: str, own: Row, where: str, params: dict[str, list[str]]) -> bool:
        if "Т.Ссылка В (&Записи)" in where:
            return ref in params["Записи"]
        if re.search(r"Т\.Ссылка = &Запись\b", where) and ref in params["Запись"]:
            return True
        first, *keys = where.split(" ИЛИ ")
        assert first == "Т.Ссылка = &Запись", where
        for key in keys:
            # Один полный ключ — скобка; внутри только равенства через И.
            assert key.startswith("(") and key.endswith(")"), where
            parts = [re.fullmatch(r"Т\.(\w+) = &(\w+)", part) for part in key[1:-1].split(" И ")]
            assert all(parts), where
            pairs = [
                (self._name(part[1]), params[part[2]][0]) for part in parts if part is not None
            ]
            if all(
                self._equal(name, str(own.get(name, _DEFAULTS[self.fields[name][0]])), text)
                for name, text in pairs
            ):
                return True
        return False

    @staticmethod
    def _object(code: str) -> str:
        match = re.search(rf"Метаданные\.НайтиПоПолномуИмени\({_TEXT}\)", code)
        assert match is not None
        return match[1]

    def _target_row(self, code: str) -> tuple[str, Row | None, str, str]:
        """UUID, запись и метка, которую проверяет сам код."""
        assert self._object(code) == self.table
        uid = re.search(rf"Новый УникальныйИдентификатор\({_TEXT}\)", code)
        marker = re.search(
            rf'Если ТипЗнч\(Объект\[{_TEXT}\]\) <> Тип\("Строка"\) Или Лев\(Объект\[{_TEXT}\], '
            rf"СтрДлина\({_TEXT}\)\) <> {_TEXT} Тогда ВызватьИсключение",
            code,
        )
        assert uid is not None and marker is not None
        start, commit = code.index("НачатьТранзакцию()"), code.index("ЗафиксироватьТранзакцию()")
        assert start < marker.start() < commit and "ОтменитьТранзакцию()" in code
        assert code.index("Проверка = Ссылка.ПолучитьОбъект()") < commit
        assert marker[1] == marker[2] and marker[3] == marker[4]
        return uid[1], self.rows.get(uid[1]), self._name(marker[1]), marker[3]

    def _values(self, code: str) -> dict[str, str]:
        found = re.findall(rf"ЗначениеПравки = {_VALUE}; Объект\[{_TEXT}\] = ЗначениеПравки;", code)
        assert found
        return {self._name(name): text for _, text, name in found}

    def _on_create(self, code: str) -> str:
        ref, own, marker, prefix = self._target_row(code)
        if own is not None:
            return "ОШИБКА запись с этим UUID уже есть"
        values = self._values(code)
        assert values[marker].startswith(prefix)
        self.rows[ref] = row("") | values
        self._register(ref)
        return ok({"ref": ref, "values": values})

    def _on_write(self, code: str) -> str:
        ref, own, marker, prefix = self._target_row(code)
        if own is None:
            return "ОШИБКА нет записи с этим UUID"
        if not own[marker].startswith(prefix):
            return "ОШИБКА у записи нет метки сценария: запись не менялась"
        values = self._values(code)
        assert code.count("у записи нет метки сценария") == 2
        own |= values | {"Пометка": False}
        self._register(ref)
        return ok({"ref": ref, "values": values})

    def _on_mark(self, code: str) -> str:
        ref, own, marker, prefix = self._target_row(code)
        if own is None:
            return "ОШИБКА нет записи с этим UUID"
        if not own[marker].startswith(prefix):
            return "ОШИБКА у записи нет метки сценария: запись не менялась"
        own["Пометка"] = True
        self._register(ref)
        return ok({"ref": ref})

    # --- Обмен -----------------------------------------------------------------------------------

    def _peer(self) -> dict[str, Any]:
        return self.nodes["nodes"][1]

    def _register(self, ref: str) -> None:
        tables = self._peer()["registration_tables"]
        tables[self.table] = tables.get(self.table, 0) + 1
        self._peer()["registrations"] = sum(tables.values())

    def _on_register(self, code: str) -> str:
        uid = re.search(rf"Новый УникальныйИдентификатор\({_TEXT}\)", code)
        assert uid is not None
        if uid[1] not in self.rows:
            return "ОШИБКА Нет объекта"
        self.registered = uid[1]
        self._peer()["registration_tables"] = {self.table: 1}
        self._peer()["registrations"] = 1
        return ok({})

    def _on_export(self, code: str) -> str:
        assert self.registered is not None
        own = self.rows[self.registered]
        body = self.transform(own)
        if body is None:
            body = record(
                "Элемент",
                SOURCE_TYPE,
                TARGET_TYPE,
                self.registered,
                value("Наименование", own["Наименование"]),
            )
        self._peer()["sent"] += 1
        head = rules(("Элемент", SOURCE_TYPE, TARGET_TYPE))
        return ok({"message": base64.b64encode(message(body, head=head)).decode()})

    def _on_import(self, code: str) -> str:
        assert 'Данные.Вставить("outcome"' in code
        if self.import_error:
            return ok(
                {
                    "messages": [],
                    "result": "Ошибка",
                    "warnings": False,
                    "error": self.import_error,
                    "outcome": "Ошибка",
                }
            )
        text = self.file.decode()
        if f'<Объект Тип="{TARGET_TYPE}"' not in text and f'ТипПриемника="{TARGET_TYPE}"' in text:
            self._refer(text)
            text = ""
        ref = re.search(r"<Объект.*?<Значение>([0-9a-f-]{36})</Значение>", text, re.S)
        if ref is not None:
            name = re.search(r'Имя="Наименование".*?<Значение>(.*?)</Значение>', text, re.S)
            self.deliver(ref[1], None if name is None else {"Наименование": name[1]})
        if self.accept:
            self._peer()["received"] += 1
        return ok(
            {
                "messages": [],
                "result": "Выполнено",
                "warnings": False,
                "error": "",
                "outcome": self.outcome,
            }
        )

    def _refer(self, text: str) -> None:
        """Только ссылка на запись: найденная не меняется, ненайденная создаётся по полям поиска."""
        link = re.search(
            rf'ТипПриемника="{TARGET_TYPE}"><Значение>([0-9a-f-]{{36}})</Значение></Свойство>'
            r'<Свойство Имя="Наименование".*?<Значение>(.*?)</Значение>',
            text,
            re.S,
        )
        assert link is not None, text
        if link[1] not in self.rows and all(r["Наименование"] != link[2] for r in self._all()):
            self.rows[link[1]] = row(link[2])

    def _deliver(self, ref: str, values: Row | None) -> None:
        """Правила, которые работают: поиск по UUID, затем по имени; значения замещаются."""
        values = values or {}
        found = ref if ref in self.rows else None
        if found is None:
            found = next(
                (
                    own
                    for own, r in self.rows.items()
                    if r["Наименование"] == values["Наименование"]
                ),
                None,
            )
        self.rows.setdefault(found or ref, row("")).update(values)

    def snapshot(self) -> dict[str, Row]:
        return copy.deepcopy(self.rows)


RULES = f"""<ПравилаОбмена><ВерсияФормата>2.01</ВерсияФормата><Источник>А</Источник>
<Приемник>Б</Приемник><ПравилаКонвертацииОбъектов><Правило><Код>Элемент</Код>
<СинхронизироватьПоИдентификатору>true</СинхронизироватьПоИдентификатору>
<Источник>{SOURCE_TYPE}</Источник><Приемник>{TARGET_TYPE}</Приемник><Свойства>
<Свойство><Код>1</Код><Источник Имя="Наименование" Вид="Реквизит" Тип="Строка"/>
<Приемник Имя="Наименование" Вид="Реквизит" Тип="Строка"/></Свойство></Свойства></Правило>
</ПравилаКонвертацииОбъектов></ПравилаОбмена>"""


class Stand:
    """Пара баз, сервис над ними и файл сценария в рабочей папке."""

    def __init__(self, service: Kd2Service) -> None:
        self.source = Base("SRC", "DST", "Справочник.Элемент")
        self.target = Base("DST", "SRC", "Справочник.Позиция")
        for base in (self.source, self.target):
            base.nodes["nodes"][1]["registration_tables"] = {base.table: 5}
        self.service = service
        service.live_access_factory = lambda access: (
            self.source if "source" in access.url else self.target
        )
        self.folder = service.settings.workspace / "scenarios"
        self.folder.mkdir(parents=True)
        (self.folder / "rules.xml").write_text(RULES, encoding="utf-8")
        self.path = str(self.folder / "check.scenario.json")

    @property
    def calls(self) -> list[str]:
        return self.source.kinds + self.target.kinds

    def save(self, document: dict[str, Any], approve: bool = True) -> dict[str, Any]:
        file = Path(self.path)
        known = hashlib.sha256(file.read_bytes()).hexdigest() if file.exists() else None
        return self.service.live_scenario_save(self.path, document, approve, known)

    def preview(self) -> dict[str, Any]:
        return self.service.live_scenario_run(self.path)

    def apply(self, shown: dict[str, Any]) -> dict[str, Any]:
        return self.service.live_scenario_run(self.path, "apply", shown["preview_hash"])

    def run(self, document: dict[str, Any], approve: bool = True) -> dict[str, Any]:
        self.save(document, approve)
        return self.apply(self.preview())


def checks(report: dict[str, Any]) -> dict[str, str]:
    """`шаг.проверка` → состояние; у шагов без проверок — их собственное."""
    found = {}
    for step in report["steps"]:
        name = str(step.get("step", "prepare"))
        found[name] = step["state"]
        found |= {f"{name}.{item['check']}": item["state"] for item in step.get("checks", ())}
    return found
