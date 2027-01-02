"""Паспорт базы: подставная платформа проверяет код и отдаёт текст OK JSON / ОШИБКА."""

import copy
import json
import re
import shutil
import sqlite3
from pathlib import Path

import pytest
import yaml

from kd_rules_mcp.errors import Kd2Error, LiveBaseRefusedError, LiveStageError
from kd_rules_mcp.live.codegen.base import base_check_code
from kd_rules_mcp.live.response import literal
from kd_rules_mcp.projects import ProjectConfigError
from kd_rules_mcp.service import Kd2Service, Settings
from kd_rules_mcp.service.views import extended_structure_id
from tests.test_read_paths import _link

DATA = Path(__file__).parent / "data" / "xmldump"


class Database:
    """Проверяет вызванные выражения, наличие изолированных разделов и ответ платформы."""

    def __init__(self):
        self.codes: list[str] = []
        self.error = False
        self.payload = {
            "connection": 'Srvr="server";Ref="bp_dev";',
            "configuration": {
                "name": "Тестовая",
                "synonym": "Тестовая конфигурация",
                "version": "1.0.0.1",
            },
            "platform": "8.3.27.1",
            "user": {"name": "Агент", "full_name": "Агент обмена"},
            "universal_xml": True,
            "bsp": "3.1.12",
            "extensions": [
                {"name": "Расширение", "version": "0.1.0.1", "active": True},
                {"name": "Отключённое", "version": "1", "active": False},
            ],
            "plans": [{"name": "План", "exists": True, "bsp": True, "xdto": False, "rib": False}],
        }

    def execute(self, code: str) -> str:
        assert not any(marker in code for marker in ("\r", "\n", "//"))
        # Формы, которых платформа не принимает (живая проба 25.10.2026): метода
        # Метаданные.РасширенияКонфигурации() нет, «Новый X().Свойство» не компилируется.
        assert "Метаданные.РасширенияКонфигурации" not in code
        assert not re.search(r"Новый [А-Яа-яЁё]+\(\)\.", code)
        assert not re.search(
            r"\b(?:Записать|Удалить|НачатьТранзакцию|УстановитьПривилегированныйРежим)\b", code
        )
        assert code.startswith("Попытка ") and "ЗаписатьJSON(Запись, Данные)" in code
        for expression in (
            "СтрокаСоединенияИнформационнойБазы()",
            "Метаданные.Имя",
            "Метаданные.Синоним",
            "Метаданные.Версия",
            "СведенияСистемы = Новый СистемнаяИнформация;",
            "СведенияСистемы.ВерсияПриложения",
            "СтандартныеПодсистемыСервер.ВерсияБиблиотеки()",
            'Новый Структура("name,full_name", ИмяПользователя(), ПолноеИмяПользователя())',
            'Метаданные.Обработки.Найти("УниверсальныйОбменДаннымиXML") <> Неопределено',
            "РасширенияКонфигурации.Получить()",
            "Р.Активно",
            "Метаданные.ПланыОбмена.Найти(Имя) <> Неопределено",
            "ОбменДаннымиПовтИсп.ПланыОбменаБСП().Найти(Имя) <> Неопределено",
            "ОбменДаннымиПовтИсп.ЭтоПланОбменаXDTO(Имя)",
            "ОбменДаннымиПовтИсп.ЭтоПланОбменаРаспределеннойИнформационнойБазы(Имя)",
        ):
            assert expression in code
        sections = ("connection", "configuration", "platform", "user", "universal_xml", "bsp")
        for section in (*sections, "extensions", "plans"):
            assert (
                f'Данные.Вставить("{section}_error", '
                "КраткоеПредставлениеОшибки(ИнформацияОбОшибке()))" in code
            )
        assert code.count("Попытка") >= 10
        all_plans = "Имена = ОбменДаннымиПовтИсп.ПланыОбменаБСП();" in code
        if all_plans:
            assert 'Данные.Вставить("all", Истина)' in code
            assert "ВерсииФорматаОбмена" not in code
        else:
            assert (
                'ОбменДаннымиСервер.ЗначениеНастройкиПланаОбмена(Имя, "ВерсииФорматаОбмена")'
                in code
            )
            assert 'ОбменДаннымиСервер.ЗначениеНастройкиПланаОбмена(Имя, "ФорматОбмена")' in code
            assert "Версии.Добавить(Строка(КЗ.Ключ))" in code
            for plan in self.payload["plans"]:
                assert f"Имена.Добавить({literal(plan['name'])});" in code
        self.codes.append(code)
        if self.error:
            return "ОШИБКА Не удалось прочитать базу"
        payload = copy.deepcopy(self.payload)
        if all_plans:
            payload["all"] = True
        return "OK " + json.dumps(payload, ensure_ascii=False)


@pytest.fixture
def setup(tmp_path: Path):
    folder = tmp_path / "bp"
    folder.mkdir()
    (folder / ".dev.env").write_text(
        "IB_USER=test-agent\nIB_PASSWORD=test-only\n", encoding="utf-8"
    )
    (folder / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"data": {"url": "http://unused/data"}}}), encoding="utf-8"
    )
    base = {
        "role": "песочница",
        "configuration": "full",
        "connection": 'Srvr="server";Ref="bp_dev";',
        "data_mcp": "data",
        "dev_env": ".dev.env",
    }
    projects = {
        "bp": {
            "name": "bp",
            "mcp_config": ".mcp.json",
            "configurations": {"full": {"dump": "main"}},
            "bases": {"dev": base, "prod": {**base, "role": "боевая"}},
        },
        "do": {"name": "do", "configurations": {"full": {"dump": "main"}}},
    }
    profile = {
        "id": "bp-do",
        "plan": "План",
        "technology": "kd2",
        "sides": [{"project": "bp", "base": "dev"}, {"project": "do"}],
    }
    path = tmp_path / "projects.yaml"
    path.write_text(
        yaml.safe_dump({"projects": projects, "exchanges": [profile]}, allow_unicode=True),
        encoding="utf-8",
    )
    service = Kd2Service(
        Settings(
            projects_file=path,
            project_dirs={"bp": folder},
            cache_dir=tmp_path / "cache",
            workspace=tmp_path / "ws",
        )
    )
    for name in ("main", "ext"):
        shutil.copytree(DATA / name, folder / name)
    service.store.load_xml("bp-full", folder / "main", [folder / "ext"])
    database = Database()
    service.live_access_factory = lambda access: database
    return service, database


def check(result: dict, name: str) -> dict:
    return next(c for c in result["checks"] if c["check"] == name)


def rewrite(service: Kd2Service, mutate) -> None:
    path = service.settings.projects_file
    body = yaml.safe_load(path.read_text(encoding="utf-8"))
    mutate(body)
    path.write_text(yaml.safe_dump(body, allow_unicode=True), encoding="utf-8")


def test_same_base_fresh_structure(setup) -> None:
    service, database = setup
    result = service.live_base_check("bp.dev")
    assert result["status"] == "OK"
    assert result["base"] == "bp.dev"
    assert result["connection"] == {"srvr": "server", "ref": "bp_dev"}
    assert result["configuration"]["version"] == "1.0.0.1"
    assert result["bsp"] == "3.1.12" and result["platform"] == "8.3.27.1"
    assert result["user"] == {"name": "Агент", "full_name": "Агент обмена"}
    assert result["universal_xml"] is True
    assert all(c["status"] == "ok" for c in result["checks"])
    assert result["problems"] == result["warnings"] == 0
    assert result["stages"][0]["stage"] == "БАЗА"
    assert len(database.codes) == 1
    assert Path(result["protocol_path"]).is_file()


def test_other_ref_is_error_but_run_ok(setup) -> None:
    service, database = setup
    database.payload["connection"] = 'Srvr="server";Ref="other";'
    result = service.live_base_check("bp.dev")
    identity = check(result, "base.identity")
    assert identity["status"] == "error"
    assert "bp_dev" in identity["message"] and "other" in identity["message"]
    assert result["status"] == "OK" and result["problems"] == 1


@pytest.mark.parametrize(
    "field,value,fragments",
    [
        ("version", "2.0", ["1.0.0.1", "2.0"]),
        ("name", "Другая", ["Тестовая", "Другая"]),
    ],
)
def test_stale_structure(setup, field, value, fragments) -> None:
    service, database = setup
    database.payload["configuration"][field] = value
    result = service.live_base_check("bp.dev")
    stale = check(result, "base.structure")
    assert stale["status"] == "warning" and "устарела" in stale["message"]
    assert all(s in stale["message"] for s in fragments)
    assert result["warnings"] == 1


def test_extension_difference_is_warning(setup) -> None:
    service, database = setup
    database.payload["extensions"] = [{"name": "Другое", "version": "1", "active": True}]
    result = service.live_base_check("bp.dev")
    stale = check(result, "base.structure")
    assert stale["status"] == "warning"
    assert "расширение" in stale["message"] and "другое" in stale["message"]


def test_missing_structure_warns_and_proposes_load(setup) -> None:
    service, _ = setup
    service.store.path("bp-full").unlink()
    result = service.live_base_check("bp.dev")
    assert check(result, "base.structure")["status"] == "warning"
    assert result["steps"] == [
        {"tool": "structure_load_project", "arguments": {"project": "bp", "configuration": "full"}}
    ]


def test_wrong_technology_reports_versions(setup) -> None:
    service, database = setup
    database.payload["plans"][0].update(
        xdto=True, versions=["1.18", "1.19"], format="EnterpriseData"
    )
    result = service.live_base_check("bp.dev", exchange="bp-do")
    assert check(result, "base.technology")["status"] == "error"
    assert result["plans"][0]["technology"] == "ed"
    assert result["plans"][0]["versions"] == ["1.18", "1.19"]
    assert result["plans"][0]["format"] == "EnterpriseData"


def test_bsp_section_error_preserves_other_sections(setup) -> None:
    service, database = setup
    del database.payload["bsp"]
    database.payload["bsp_error"] = "Нет функции библиотеки"
    result = service.live_base_check("bp.dev")
    assert result["status"] == "OK"
    assert result["bsp"] is None and result["bsp_error"] == "Нет функции библиотеки"
    assert result["configuration"] == database.payload["configuration"]
    assert result["plans"][0]["exists"] is True


def test_code_error_fails_base_stage(setup) -> None:
    service, database = setup
    database.error = True
    with pytest.raises(LiveStageError) as caught:
        service.live_base_check("bp.dev")
    stage = caught.value.details["stages"][0]
    assert stage["stage"] == "БАЗА" and stage["code"] == "live_code"
    assert caught.value.details["status"] == "ОШИБКА"


def test_production_refused_before_adapter(setup) -> None:
    service, database = setup
    created = []
    service.live_access_factory = lambda access: created.append(access) or database
    with pytest.raises(LiveBaseRefusedError, match="не песочница"):
        service.live_base_check("bp.prod")
    assert created == [] and database.codes == []


def test_no_plan_or_profile_reads_all_bsp_plans(setup) -> None:
    service, database = setup
    rewrite(service, lambda data: data.update(exchanges=[]))
    result = service.live_base_check("bp.dev")
    assert "Имена = ОбменДаннымиПовтИсп.ПланыОбменаБСП();" in database.codes[0]
    # Все планы БСП — обзор: сверять план и технологию не с чем, технология видна в plans.
    assert not any(c["check"] in ("base.plan", "base.technology") for c in result["checks"])
    assert result["plans"][0]["technology"] == "kd2"


def test_unknown_exchange_refused_before_adapter(setup) -> None:
    service, database = setup
    created = []
    service.live_access_factory = lambda access: created.append(access) or database
    with pytest.raises(ProjectConfigError, match="bp-do"):
        service.live_base_check("bp.dev", exchange="absent")
    assert created == [] and database.codes == []


def test_connection_never_exposes_credentials(setup) -> None:
    service, database = setup
    database.payload["connection"] += 'Usr="private-user";Pwd="private-password";Other="hidden";'
    result = service.live_base_check("bp.dev")
    assert set(result["connection"]) == {"srvr", "ref"}
    serialized = json.dumps(result, ensure_ascii=False)
    assert all(
        s not in serialized for s in ("Usr", "Pwd", "private-user", "private-password", "hidden")
    )
    assert "private-password" not in Path(result["protocol_path"]).read_text(encoding="utf-8")


def test_plan_literal_escapes_quotes_newline_and_comment(setup) -> None:
    service, database = setup
    name = 'План";\n// строка'
    database.payload["plans"][0]["name"] = name
    result = service.live_base_check("bp.dev", plan=name)
    assert f"Имена.Добавить({literal(name)});" in database.codes[0]
    assert result["plans"][0]["name"] == name
    assert check(result, "base.technology")["status"] == "skipped"


@pytest.mark.parametrize("connection", ["srvr=SERVER; ref=BP_DEV;", 'SrVr="SERVER";ReF="BP_DEV";'])
def test_identity_is_case_insensitive(setup, connection) -> None:
    service, database = setup
    database.payload["connection"] = connection
    database.payload["configuration"]["name"] = "тестовая"
    database.payload["extensions"][0]["name"] = "РАСШИРЕНИЕ"
    result = service.live_base_check("bp.dev")
    assert check(result, "base.identity")["status"] == "ok"
    assert check(result, "base.structure")["status"] == "ok"


def test_file_identity_normalizes_separators_and_trailing_slash(setup) -> None:
    service, database = setup
    rewrite(
        service,
        lambda data: data["projects"]["bp"]["bases"]["dev"].update(
            connection='File="C:/Bases/BP/";'
        ),
    )
    database.payload["connection"] = 'file="c:\\bases\\bp";'
    result = service.live_base_check("bp.dev")
    assert check(result, "base.identity")["status"] == "ok"


def test_other_kind_of_base_is_error(setup) -> None:
    """Файловая база против серверной в настройке — другая база, а не «не с чем сверить»."""
    service, database = setup
    database.payload["connection"] = 'File="C:/Bases/BP";'
    result = service.live_base_check("bp.dev")
    assert check(result, "base.identity")["status"] == "error"
    assert result["problems"] == 1


def test_partial_identity_is_warning(setup) -> None:
    """В настройке только Ref, в базе ещё и Srvr — сверена часть адреса, не `ok`."""
    service, _ = setup
    rewrite(
        service,
        lambda data: data["projects"]["bp"]["bases"]["dev"].update(connection='Ref="bp_dev";'),
    )
    identity = check(service.live_base_check("bp.dev"), "base.identity")
    assert identity["status"] == "warning" and "ref" in identity["message"]


def test_exchange_without_this_base_refused_before_adapter(setup) -> None:
    service, database = setup
    rewrite(service, lambda data: data["exchanges"][0]["sides"][0].update(base="prod"))
    with pytest.raises(ProjectConfigError, match="не сторона обмена"):
        service.live_base_check("bp.dev", exchange="bp-do")
    assert database.codes == []


def test_rib_plan_is_not_kd2(setup) -> None:
    service, database = setup
    database.payload["plans"][0]["rib"] = True
    result = service.live_base_check("bp.dev", exchange="bp-do")
    assert result["plans"][0]["technology"] == "rib"
    assert check(result, "base.technology")["status"] == "error"


def test_unread_rib_flag_claims_no_technology(setup) -> None:
    service, database = setup
    del database.payload["plans"][0]["rib"]
    database.payload["plans"][0]["rib_error"] = "Метод не найден"
    result = service.live_base_check("bp.dev", exchange="bp-do")
    assert result["plans"][0]["technology"] is None
    assert result["plans"][0]["rib_error"] == "Метод не найден"
    assert check(result, "base.technology")["status"] == "error"


@pytest.mark.parametrize(
    "patch", [{"exists": False, "bsp": False}, {"bsp": False}, {"error": "Не прочитан"}]
)
def test_missing_or_unread_plan_is_error(setup, patch) -> None:
    service, database = setup
    database.payload["plans"][0].update(patch)
    result = service.live_base_check("bp.dev")
    assert check(result, "base.plan")["status"] == "error"
    assert result["status"] == "OK"


def test_codegen_all_plans_has_no_format_version_calls() -> None:
    code = base_check_code(None)
    assert "ВерсииФорматаОбмена" not in code and "ФорматОбмена" not in code


@pytest.mark.parametrize("section", ["user", "universal_xml"])
def test_user_and_universal_xml_section_errors_are_isolated(setup, section: str) -> None:
    """Ошибка раздела пользователя или обработки — в `<раздел>_error`, остальное прочитано."""
    service, database = setup
    del database.payload[section]
    database.payload[f"{section}_error"] = "Нет доступа"
    result = service.live_base_check("bp.dev")
    assert result["status"] == "OK"
    assert result[section] is None and result[f"{section}_error"] == "Нет доступа"
    assert result["bsp"] == "3.1.12" and result["plans"][0]["exists"] is True


def test_missing_universal_xml_is_false_not_error(setup) -> None:
    service, database = setup
    database.payload["universal_xml"] = False
    database.payload["user"] = {"name": "", "full_name": ""}
    result = service.live_base_check("bp.dev")
    assert result["universal_xml"] is False
    assert result["user"] == {"name": "", "full_name": ""}
    assert all(c["status"] == "ok" for c in result["checks"])


@pytest.mark.parametrize(
    "patch",
    [{"user": {"name": "Агент"}}, {"user": "Агент"}, {"universal_xml": "да"}],
)
def test_malformed_user_or_universal_xml_is_parse_error(setup, patch: dict) -> None:
    service, database = setup
    database.payload.update(patch)
    with pytest.raises(LiveStageError) as caught:
        service.live_base_check("bp.dev")
    assert caught.value.details["stages"][0]["code"] == "live_parse"


_HERE = ("localhost", "127.0.0.1", "::1", ".", "LocalHost", "localhost:1541", "[::1]:1541")


def _is_local(name: str) -> bool:
    """Имя из `_HERE` с портом или без; список записан отдельно от кода."""
    return name in _HERE or name.casefold() in ("localhost", "localhost:1641")


@pytest.mark.parametrize(
    "configured,actual,status",
    [
        ("srv", "SRV", "ok"),
        *(("srv", name, "warning") for name in _HERE),
        *((name, "srv", "warning") for name in _HERE),
        ("localhost", "LOCALHOST", "ok"),
        ("localhost:1541", "localhost:1541", "ok"),
        ("localhost", "127.0.0.1", "warning"),
        ("localhost", "localhost:1541", "warning"),
        ("localhost:1541", "srv:1641", "warning"),
        ("a", "b", "error"),
        ("a.local", "a", "error"),
        ("localhost2", "srv", "error"),
        ("127.0.0.11", "srv", "error"),
        ("srv", "srv:1541", "warning"),
        ("srv:1541", "srv", "warning"),
        ("srv:1541", "SRV:1541", "ok"),
        ("srv:1541", "srv:1641", "error"),
        ("a:1541", "b:1541", "error"),
        ("fe80::1", "fe80::2", "error"),
    ],
)
def test_server_name_seen_from_the_server(setup, configured, actual, status) -> None:
    """Таблица 2.5: база называет сервер так, как видит его он сам."""
    service, database = setup
    rewrite(
        service,
        lambda data: data["projects"]["bp"]["bases"]["dev"].update(
            connection=f'Srvr="{configured}";Ref="bp_dev";'
        ),
    )
    database.payload["connection"] = f'Srvr="{actual}";Ref="bp_dev";'
    identity = check(service.live_base_check("bp.dev"), "base.identity")
    assert identity["status"] == status, identity
    assert configured in identity["message"] and actual in identity["message"]
    if status == "warning":
        assert "не доказано" in identity["message"]
        # Сверено только имя базы; местное имя названо местным, а разный порт — портом.
        assert "имя базы" in identity["message"]
        local = any(_is_local(name) for name in (configured, actual))
        assert ("местн" in identity["message"]) is local
    if status == "error":
        assert "имени одного сервера" in identity["message"]


@pytest.mark.parametrize("server", ["server", *_HERE])
def test_other_base_name_is_error_whatever_the_server(setup, server) -> None:
    service, database = setup
    database.payload["connection"] = f'Srvr="{server}";Ref="other";'
    result = service.live_base_check("bp.dev")
    identity = check(result, "base.identity")
    assert identity["status"] == "error" and result["problems"] == 1
    assert "имени одного сервера" not in identity["message"]


def _extension(folder: Path, name: str, version: str = "1") -> Path:
    """Выгрузка расширения без объектов."""
    folder.mkdir(parents=True)
    folder.joinpath("Configuration.xml").write_text(
        '<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses"><Configuration><Properties>'
        f"<Name>{name}</Name><Version>{version}</Version>"
        "<ConfigurationExtensionPurpose>Customization</ConfigurationExtensionPurpose>"
        "</Properties><ChildObjects/></Configuration></MetaDataObject>",
        encoding="utf-8",
    )
    return folder


@pytest.fixture
def extended(setup, tmp_path: Path):
    """Структура проекта собрана из его выгрузки; в базе стоит ещё расширение `Обработчики`."""
    service, database = setup
    rewrite(
        service,
        lambda body: body["projects"]["bp"]["configurations"]["full"].update(extensions=["ext"]),
    )
    service.structure_load_project("bp")
    database.payload["extensions"] = [
        *database.payload["extensions"],
        {"name": "Обработчики", "version": "2", "active": True},
    ]
    return service


def test_step_adds_the_extension_and_the_structure_matches(extended: Kd2Service) -> None:
    service = extended
    kit = _extension(service.workspace.root / "комплект" / "extension", "Обработчики", "2")
    _extension(service.workspace.root / "прежний" / "extension", "Обработчики", "1")
    own = service.store.meta("bp-full")
    result = service.live_base_check("bp.dev")
    assert check(result, "base.structure")["structure_id"] == "bp-full"
    (step,) = result["steps"]
    assert step == {
        "tool": "structure_load_project",
        "arguments": {"project": "bp", "configuration": "full", "extension_paths": [str(kit)]},
    }
    loaded = service.structure_load_project(
        "bp", "full", extension_paths=step["arguments"]["extension_paths"]
    )
    assert loaded["structure_id"] == "bp-full+Обработчики"
    assert loaded["extensions"][-1] == "Обработчики"
    assert service.store.meta("bp-full") == own
    after = service.live_base_check("bp.dev")
    assert check(after, "base.structure")["status"] == "ok"
    assert check(after, "base.structure")["structure_id"] == "bp-full+Обработчики"
    assert "steps" not in after
    # Папка комплекта целиком — то же расширение.
    assert service.structure_load_project("bp", "full", extension_paths=[str(kit.parent)])["reused"]


def test_step_asks_for_a_folder_it_cannot_choose(extended: Kd2Service) -> None:
    service = extended
    (step,) = service.live_base_check("bp.dev")["steps"]
    assert "extension_paths" not in step["arguments"]
    assert "«Обработчики»" in step["fill"]["extension_paths"]
    for name in ("первый", "второй"):
        _extension(service.workspace.root / name, "Обработчики", "2")
    (step,) = service.live_base_check("bp.dev")["steps"]
    assert "extension_paths" not in step["arguments"] and "fill" in step


def test_wrong_extension_paths_are_refused(extended: Kd2Service, tmp_path: Path) -> None:
    service = extended
    kit = str(_extension(service.workspace.root / "комплект", "Обработчики", "2"))
    twice = str(_extension(service.workspace.root / "копия", "обработчики", "2"))
    (service.workspace.root / "пусто").mkdir()
    for paths, structure_id, text in (
        ([str(tmp_path / "bp" / "ext")], None, "уже есть"),
        ([kit, twice], None, "дважды"),
        ([str(service.workspace.root / "пусто")], None, "Нет выгрузки расширения"),
        ([kit], "bp-full", "структура самого проекта"),
        ([kit], "BP-Full", "структура самого проекта"),
    ):
        with pytest.raises(Kd2Error, match=text):
            service.structure_load_project(
                "bp", "full", structure_id=structure_id, extension_paths=paths
            )


def test_case_of_an_identifier_never_replaces_a_structure(
    extended: Kd2Service, tmp_path: Path
) -> None:
    """В Windows `BP-FULL.sqlite` и `bp-full.sqlite` — один файл."""
    service, own = extended, extended.store.meta("bp-full")
    main, ext = str(tmp_path / "bp" / "main"), str(tmp_path / "bp" / "ext")
    for load in (
        lambda: service.structure_load_project("bp", "full", structure_id="BP-FULL"),
        lambda: service.structure_load_xml("Bp-full", main, [ext]),
        lambda: service.store.load_md83exp("bp-Full", Path(main) / "Configuration.xml"),
    ):
        with pytest.raises(Kd2Error, match=r"«bp-full».*регистром"):
            load()
    assert service.store.meta("bp-full") == own
    assert service.store.ids() == ["bp-full"]


def test_structure_of_another_dump_is_not_the_base(setup, tmp_path: Path) -> None:
    """Имена и версии те же, а собрана структура не из выгрузки проекта."""
    service, _database = setup
    service.store.load_xml("bp-full", DATA / "main", [DATA / "ext"])
    result = service.live_base_check("bp.dev")
    structure = check(result, "base.structure")
    assert structure["status"] == "warning"
    assert "не из выгрузки проекта" in structure["message"]
    (step,) = result["steps"]
    assert step["tool"] == "structure_load_project" and step["arguments"]["force"] is True
    rewrite(
        service,
        lambda body: body["projects"]["bp"]["configurations"]["full"].update(extensions=["ext"]),
    )
    service.structure_load_project("bp", "full", force=True)
    assert check(service.live_base_check("bp.dev"), "base.structure")["status"] == "ok"


@pytest.mark.parametrize("structure_id", ["bp-full", "bp-full+Обработчики"])
def test_other_version_of_an_extension_is_named(
    setup, extended: Kd2Service, structure_id: str
) -> None:
    """Одна мера у структуры проекта и у собранной с добавленным расширением."""
    service = extended
    kit = _extension(service.workspace.root / "комплект", "Обработчики", "2")
    service.structure_load_project("bp", "full", extension_paths=[str(kit)])
    assert check(service.live_base_check("bp.dev"), "base.structure")["status"] == "ok"
    _service, database = setup
    name = "Расширение" if structure_id == "bp-full" else "Обработчики"
    for item in database.payload["extensions"]:
        if item["name"] == name:
            item["version"] = "999"
    result = service.live_base_check("bp.dev")
    structure = check(result, "base.structure")
    # Состав расширений тот же, что у расширенной структуры: причина названа у неё.
    assert (structure["status"], structure["structure_id"]) == ("warning", "bp-full+Обработчики")
    old = "0.1.0.1" if structure_id == "bp-full" else "2"
    assert f"{name}: в структуре «{old}», в базе «999»" in structure["message"]
    if name == "Обработчики":
        (step,) = result["steps"]
        assert "«Обработчики» версии 999" in step["fill"]["extension_paths"]


def test_versions_unknown_to_an_old_structure(setup) -> None:
    service, _database = setup
    with sqlite3.connect(service.store.path("bp-full")) as connection:
        connection.execute("DELETE FROM meta WHERE key = 'extension_versions'")
    connection.close()
    result = service.live_base_check("bp.dev")
    structure = check(result, "base.structure")
    assert structure["status"] == "warning" and "прежней версией сервера" in structure["message"]
    assert result["steps"][0]["tool"] == "structure_load_project"


@pytest.mark.parametrize("place", ["workspace", "rules"])
def test_search_for_an_extension_stays_inside(
    extended: Kd2Service, tmp_path: Path, place: str
) -> None:
    """Сервер ищет выгрузку сам и не читает то, что читать не дал бы по запросу."""
    service = extended
    outside = _extension(tmp_path / "outside" / "ext", "Обработчики", "2")
    root = service.workspace.root
    if place == "rules":
        root = tmp_path / "bp" / "rules"
        root.mkdir()
        rewrite(service, lambda body: body["projects"]["bp"].update(rules_dir="rules"))
        assert service.rules_dirs() == {"bp": root}
    _link(outside.parent, root / "linked")
    (step,) = service.live_base_check("bp.dev")["steps"]
    assert "extension_paths" not in step["arguments"]
    # Ссылка внутрь подключённой папки — обычная папка.
    inside = _extension(tmp_path / "bp" / "builds" / "ext", "Обработчики", "2")
    _link(inside.parent, root / "own")
    (step,) = service.live_base_check("bp.dev")["steps"]
    assert step["arguments"]["extension_paths"] == [str(inside)]


def test_long_names_keep_structures_apart() -> None:
    names = ["Расширение" * 7 + tail for tail in ("А", "Б")]
    left, right = (extended_structure_id("bp-full", [name]) for name in names)
    assert len(left) == len(right) == 64 and left != right
    assert extended_structure_id("bp-full", []) == "bp-full"
