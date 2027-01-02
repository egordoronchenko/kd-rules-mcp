"""Какие файлы сервер читает: таблица 2.1 протокола `release-1-24-followups`.

Список инструментов берётся у самого сервера: новый параметр с путём без строки в `READS`,
`WRITES` или `NOT_FILES` роняет тест.
"""

import io
import json
import os
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest
from lxml import etree
from mcp import Client

from kd_rules_mcp.ed.schema.model import EdSchema
from kd_rules_mcp.errors import Kd2Error
from kd_rules_mcp.server import create_server
from kd_rules_mcp.service import Kd2Service, PathMap, Settings

DATA = Path(__file__).parent / "data"
RULES = DATA / "exchange_rules.xml"

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


_XDTO = {"format_version": "1.8"}
_LIVE = {"base": "bp.dev", "plan": "П"}
_PAIR = {
    "source": "bp.dev",
    "target": "do.dev",
    "plan": "П",
    "object": "Справочник.Т",
    "ref": "00000000-0000-0000-0000-000000000001",
}
_KIT = {"node_properties": {}, "exchange_plan": "П", "project_id": "{rules}"}

Build = Callable[[str, str], dict[str, Any]]
"""Аргументы вызова: проверяемый путь и годная папка, где он не нужен."""
READS: dict[tuple[str, str], Build] = {
    ("rules_open", "path"): lambda p, ok: {"path": p},
    ("rules_diff", "left"): lambda p, ok: {"left": p, "right": ok},
    ("rules_diff", "right"): lambda p, ok: {"left": f"{ok}/r.xml", "right": p},
    ("rules_pack", "folder"): lambda p, ok: {"folder": p},
    ("rules_pack", "exchange_rules"): lambda p, ok: {"exchange_rules": p},
    ("rules_pack", "correspondent_rules"): lambda p, ok: {"correspondent_rules": p},
    ("rules_pack", "registration_rules"): lambda p, ok: {"registration_rules": p},
    ("structure_load_xml", "configuration_path"): lambda p, ok: {
        "structure_id": "x",
        "configuration_path": p,
    },
    ("structure_load_xml", "extension_paths"): lambda p, ok: {
        "structure_id": "x",
        "configuration_path": ok,
        "extension_paths": [p],
    },
    ("structure_load_project", "extension_paths"): lambda p, ok: {
        "project": "bp",
        "extension_paths": [p],
    },
    ("structure_load_md83exp", "path"): lambda p, ok: {"structure_id": "x", "path": p},
    ("message_read", "path"): lambda p, ok: {"path": p},
    ("data_compare", "source"): lambda p, ok: {"source": p, "target": [], "key": ["К"]},
    ("data_compare", "target"): lambda p, ok: {"source": [], "target": p, "key": ["К"]},
    ("live_rules_check", "files"): lambda p, ok: {**_LIVE, "files": p},
    ("live_rules_install", "files"): lambda p, ok: {**_LIVE, "files": p},
    ("live_exchange_run", "source_rules"): lambda p, ok: {**_PAIR, "source_rules": p},
    ("live_exchange_run", "target_rules"): lambda p, ok: {**_PAIR, "target_rules": p},
    ("live_scenario_run", "path"): lambda p, ok: {"path": p},
    ("ed_open", "path"): lambda p, ok: {"path": p},
    ("ed_open", "configuration_path"): lambda p, ok: {
        "path": ok,
        "configuration_path": p,
        "extensions": [ok],
    },
    ("ed_open", "extensions"): lambda p, ok: {
        "path": ok,
        "configuration_path": ok,
        "extensions": [p],
    },
    ("ed_schema_open", "path"): lambda p, ok: {**_XDTO, "path": p},
    ("ed_schema_open", "imports"): lambda p, ok: {**_XDTO, "path": ok, "imports": {"urn:x": p}},
    ("ed_schema_open", "extensions"): lambda p, ok: {**_XDTO, "path": ok, "extensions": [p]},
    ("ed_routes", "path"): lambda p, ok: {"path": p},
    ("ed_routes", "extensions"): lambda p, ok: {"path": ok, "extensions": [p]},
    ("registration_retarget", "source"): lambda p, ok: {
        **_KIT,
        "source": {"configuration_path": p},
    },
}
WRITES = {
    ("rules_save", "path"),
    ("rules_pack", "path"),
    ("handlers_export", "folder"),
    ("handlers_extension_build", "folder"),
    ("live_scenario_save", "path"),
    ("registration_retarget", "delivery"),
    ("ed_authoring_build", "output_dir"),
    ("ed_authoring_build", "delivery"),
    ("workspace_list", "folder"),
    ("download_link", "path"),
}
"""Своя, более узкая граница: рабочая папка и `rules_dir`, проверяется до обращения к диску."""
ELSEWHERE = {
    ("ed_create", "configuration_path"): "test_ed_create_reads_only_connected",
    ("ed_create", "extensions"): "test_ed_create_reads_only_connected",
    ("ed_authoring_build", "format_package"): "test_format_package_reads_only_connected",
}
NOT_FILES = {
    ("handlers_locate", "file_name"): "имя файла из handlers_export",
    ("handlers_queries", "file"): "имя файла из handlers_export",
    ("ed_locate", "file_id"): "идентификатор",
    ("project_exchanges", "exchange"): "идентификатор",
    ("live_base_check", "exchange"): "идентификатор",
    ("ed_validate", "route_profile_id"): "идентификатор снимка",
    ("ed_routes", "profile_id"): "идентификатор снимка",
    ("ed_route_compare", "left_profile_id"): "идентификатор снимка",
    ("ed_route_compare", "right_profile_id"): "идентификатор снимка",
    ("live_scenario_save", "expected_sha256"): "хеш",
    ("rules_save", "expected_sha256"): "хеш",
    ("ed_authoring_build", "extension"): "имя расширения",
    ("registration_retarget", "extension"): "имя расширения",
    **{
        (tool, "key"): "адрес правила"
        for tool in ("rules_get", "rule_create", "rule_update", "rule_delete")
    },
    ("handlers_extension_build", "structure_id"): "идентификатор",
    ("handlers_extension_build", "exchange_plan"): "имя плана",
    ("rules_validate", "exchange_plan"): "имя плана",
    ("ed_open", "project"): "папка из каталога",
    ("ed_schema_open", "project"): "папка из каталога",
    ("ed_schema_open", "package"): "имя пакета",
    ("ed_routes", "project"): "папка из каталога",
    ("ed_routes", "configuration"): "имя в каталоге",
    ("ed_migration_draft", "rules"): "идентификаторы открытых проектов",
    ("ed_authoring_candidates", "text"): "подстрока",
    ("ed_authoring_build", "section"): "раздел ответа",
}
_PATH_NAME = re.compile(r"path|folder|file|dump|dir$|extensions?$|imports|package$|delivery")
_PATH_TEXT = re.compile(r"\b(?:path|paths|folder|file|files|XML|ZIP|dump|directory)\b")


@pytest.fixture
def place(live_service: Kd2Service, tmp_path: Path) -> Kd2Service:
    """Два подключённых проекта, рабочая папка и неподключённая папка `чужое`."""
    live_service.workspace.root.mkdir(parents=True, exist_ok=True)
    (tmp_path / "чужое").mkdir()
    shutil.copy(RULES, tmp_path / "bp" / "r.xml")
    shutil.copy(RULES, tmp_path / "чужое" / "есть.scenario.json")
    (tmp_path / "bp" / "Configuration.xml").write_text("<x/>", encoding="utf-8")

    # Обращение к базе до отказа в пути стало бы ошибкой `internal`: у такого доступа нет методов.
    live_service.live_access_factory = lambda *_: object()  # type: ignore[assignment]
    return live_service


async def _refusal(client: Client, tool: str, arguments: dict[str, Any]) -> str:
    result = await client.call_tool(tool, arguments)
    assert result.is_error, (tool, arguments, result.structured_content)
    text = "".join(getattr(item, "text", "") for item in result.content)
    found = json.loads(text[text.index("{") :])
    assert found["code"] != "internal", found
    return str(found["message"])


async def test_every_path_parameter_is_classified(place: Kd2Service) -> None:
    known = READS.keys() | WRITES | ELSEWHERE.keys() | NOT_FILES.keys()
    async with Client(create_server(place)) as client:
        tools = (await client.list_tools()).tools
    seen, unknown = set(), []
    for tool in tools:
        for name, schema in tool.input_schema.get("properties", {}).items():
            seen.add((tool.name, name))
            if schema.get("type") in ("boolean", "integer"):
                continue
            text = str(schema.get("description", ""))
            by_name = _PATH_NAME.search(name) and "_structure" not in name
            if (by_name or _PATH_TEXT.search(text)) and (tool.name, name) not in known:
                unknown.append((tool.name, name, text))
    assert not unknown
    assert known <= seen, known - seen


@pytest.mark.parametrize("tool,parameter", READS)
async def test_outside_file_is_refused_alike(
    place: Kd2Service, tmp_path: Path, tool: str, parameter: str
) -> None:
    """Чужой файл не читается, и по отказу не видно, есть ли он; как подключить — видно."""
    outside = tmp_path / "чужое"
    shutil.copy(DATA / "registration_rules.xml", tmp_path / "bp" / "registration.xml")
    opened = place.rules_open(str(tmp_path / "bp" / "registration.xml"))["project_id"]
    async with Client(create_server(place)) as client:
        answers = []
        for name in ("есть.scenario.json", "нету.scenario.json"):
            path = str(outside / name)
            arguments = READS[tool, parameter](path, str(tmp_path / "bp"))
            if arguments.get("project_id") == "{rules}":
                arguments["project_id"] = opened
            message = await _refusal(client, tool, arguments)
            # Строка в `data_compare` бывает самими данными: её отказ не повторяет.
            assert (path in message) == (tool != "data_compare"), message
            answers.append(message.replace(path, "ПУТЬ"))
    assert answers[0] == answers[1]
    assert "projects.local.yaml" in answers[0] and "rules_dir" in answers[0], answers[0]


def _link(target: Path, link: Path) -> None:
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


REFUSED, MISSING, READ = "отказ", "не найден", "читается"


def _outcome(service: Kd2Service, path: str) -> str:
    try:
        service.rules_diff(path, path, False, False, None, 0, 10)
    except Kd2Error as error:
        text = str(error)
        assert path in text, text
        if "projects.local.yaml" in text:
            return REFUSED
        assert "не найден" in text, text
        return MISSING
    return READ


@pytest.mark.parametrize(
    "written,present,absent",
    [
        ("{t}/workspace/{f}", READ, MISSING),
        ("{t}/bp/{f}", READ, MISSING),
        ("{f}", READ, MISSING),
        ("sub/../{f}", READ, MISSING),
        ("{t}/чужое/{f}", REFUSED, REFUSED),
        ("{t}/workspace/../чужое/{f}", REFUSED, REFUSED),
        ("../чужое/{f}", REFUSED, REFUSED),
        ("{t}/чужое/../bp/{f}", READ, MISSING),
        ("{t}/workspace2/{f}", REFUSED, REFUSED),
        ("{t}/bp/наружу/{f}", REFUSED, REFUSED),
        ("{t}/bp/внутрь/{f}", READ, MISSING),
        ("{t}/чужое/внутрь/{f}", REFUSED, REFUSED),
    ],
)
def test_path_table(
    place: Kd2Service, tmp_path: Path, written: str, present: str, absent: str
) -> None:
    (tmp_path / "workspace2").mkdir()
    for folder in ("workspace", "bp", "do", "чужое", "workspace2"):
        shutil.copy(RULES, tmp_path / folder / "есть.xml")
    _link(tmp_path / "чужое", tmp_path / "bp" / "наружу")
    _link(tmp_path / "do", tmp_path / "bp" / "внутрь")
    _link(tmp_path / "do", tmp_path / "чужое" / "внутрь")
    for name, expected in (("есть.xml", present), ("нет.xml", absent)):
        assert _outcome(place, written.format(t=tmp_path, f=name)) == expected, name


def test_live_rules_folder_is_connected_by_itself(tmp_path: Path) -> None:
    """Папка живых правил вне папок проектов: читается она, а не папка вокруг неё."""
    rules = tmp_path / "живые" / "ПланА"
    rules.mkdir(parents=True)
    for folder in (rules, rules.parent):
        shutil.copy(RULES, folder / "есть.xml")
    places: dict[str, Any] = {"cache_dir": tmp_path / "cache", "workspace": tmp_path / "ws"}
    service = Kd2Service(Settings(**places, rules_dirs={"p": rules}))
    assert _outcome(service, str(rules / "есть.xml")) == READ
    assert _outcome(service, str(rules / "нет.xml")) == MISSING
    assert service.rules_open(str(rules / "есть.xml"))["project_id"]
    assert _outcome(service, str(rules.parent / "есть.xml")) == REFUSED
    # Читать позволяет именно эта настройка.
    assert _outcome(Kd2Service(Settings(**places)), str(rules / "есть.xml")) == REFUSED


def test_outside_path_is_not_touched(
    place: Kd2Service, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Отказ — по записи пути: обращение к чужому серверу само по себе утечка."""
    touched: list[str] = []
    for name in ("stat", "lstat", "open", "scandir", "readlink"):
        original = getattr(os, name)

        def spy(path: Any, *args: Any, _original: Any = original, **kwargs: Any) -> Any:
            touched.append(str(path))
            return _original(path, *args, **kwargs)

        monkeypatch.setattr(os, name, spy)
    for path in (r"\\nowhere.invalid\share\r.xml", str(tmp_path / "чужое" / "есть.scenario.json")):
        assert _outcome(place, path) == REFUSED
    assert not [item for item in touched if "nowhere" in item or "чужое" in item]


def test_foreign_path_of_another_system(tmp_path: Path) -> None:
    """Путь, который карта путей не переводит, получает тот же отказ."""
    service = Kd2Service(
        Settings(
            cache_dir=tmp_path / "cache",
            workspace=tmp_path / "workspace",
            path_map=PathMap(((r"X:\ws", str(tmp_path / "workspace")),)),
        )
    )
    (tmp_path / "workspace").mkdir(exist_ok=True)
    shutil.copy(RULES, tmp_path / "workspace" / "r.xml")
    assert _outcome(service, r"X:\ws\r.xml") == READ
    assert _outcome(service, r"X:\other\r.xml") == REFUSED
    # `..` сворачивается до перевода картой: вне карты такого пути не было бы.
    assert _outcome(service, r"X:\чужое\..\ws\r.xml") == READ
    assert _outcome(service, r"X:\ws\..\other\r.xml") == REFUSED


@pytest.mark.skipif(os.name != "nt", reason="написания путей Windows")
def test_other_spellings_of_a_windows_path(place: Kd2Service, tmp_path: Path) -> None:
    import ctypes

    folder = tmp_path / "bp" / "длинное имя папки"
    folder.mkdir()
    shutil.copy(RULES, folder / "есть.xml")
    short = ctypes.create_unicode_buffer(1000)
    ctypes.windll.kernel32.GetShortPathNameW(str(folder), short, 1000)
    for written in (str(folder).upper(), str(folder).swapcase(), rf"\\?\{folder}", short.value):
        assert _outcome(place, rf"{written}\есть.xml") == READ, written
        assert _outcome(place, rf"{written}\нет.xml") in (REFUSED, MISSING), written
    outside = str(tmp_path / "чужое")
    for written in (outside.upper(), rf"\\?\{outside}", rf"\\?\{tmp_path}\bp\..\чужое"):
        assert _outcome(place, rf"{written}\есть.scenario.json") == REFUSED, written


def test_catalogue_dump_outside_the_project_folder(place: Kd2Service, tmp_path: Path) -> None:
    """Выгрузка из каталога проектов — подключённая: каталог пишет владелец."""
    shutil.copytree(DATA / "xmldump" / "main", tmp_path / "dumps" / "main")
    catalog = place.settings.projects_file
    text = catalog.read_text(encoding="utf-8").replace("dump: main", "dump: ../dumps/main", 1)
    catalog.write_text(text, encoding="utf-8")
    loaded = place.structure_load_project("bp")
    path = str(tmp_path / "dumps" / "main")
    place.structure_load_xml("again", path)
    with pytest.raises(Kd2Error, match=r"projects\.local\.yaml"):
        place.structure_load_xml("other", str(tmp_path / "dumps"))
    assert loaded["counts"]


def test_broken_catalogue_does_not_block_connected_folders(
    place: Kd2Service, tmp_path: Path
) -> None:
    place.settings.projects_file.write_text("projects: [", encoding="utf-8")
    assert place.rules_open(str(tmp_path / "bp" / "r.xml"))["project_id"]


def test_picked_file_linked_outside(place: Kd2Service, tmp_path: Path) -> None:
    """Файл комплекта, который инструмент выбирает сам, проверяется так же, как запрошенный."""
    kit = tmp_path / "workspace" / "комплект"
    kit.mkdir()
    outside = tmp_path / "чужое" / "ExchangeRules.xml"
    shutil.copy(RULES, outside)
    try:
        (kit / "ExchangeRules.xml").symlink_to(outside)
        (kit / "CorrespondentExchangeRules.xml").symlink_to(outside)
    except OSError:
        pytest.skip("символические ссылки на файлы не разрешены")
    with pytest.raises(Kd2Error, match=r"projects\.local\.yaml"):
        place.rules_pack(str(kit), "", "", "", "", False)
    with pytest.raises((Kd2Error, ValueError), match=r"projects\.local\.yaml"):
        place._live_files(str(kit))


def test_saved_project_survives_disconnection(tmp_path: Path) -> None:
    """Папку отключили: исходный файл не читается, сам проект открыт."""
    folder = tmp_path / "p"
    folder.mkdir()
    shutil.copy(RULES, folder / "r.xml")
    settings = Settings(
        cache_dir=tmp_path / "cache", workspace=tmp_path / "ws", project_dirs={"p": folder}
    )
    project = Kd2Service(settings).rules_open(str(folder / "r.xml"))["project_id"]
    after = Kd2Service(Settings(cache_dir=tmp_path / "cache", workspace=tmp_path / "ws"))
    assert after.rules_overview(project)["counts"]
    with pytest.raises(Kd2Error, match=r"projects\.local\.yaml"):
        after.rules_open(str(folder / "r.xml"))
    assert project in [item["project_id"] for item in after.rules_projects()["projects"]]


@pytest.mark.parametrize("name", ["../../чужое/Утечка", r"..\..\чужое\Утечка", "..", "C:Утечка"])
@pytest.mark.parametrize("tag", ["Catalog", "CommonModule", "ExchangePlan", "XDTOPackage"])
def test_object_name_written_as_a_path(
    place: Kd2Service, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tag: str, name: str
) -> None:
    """`Configuration.xml` присылают и через ссылку закачки: имя не выводит чтение из выгрузки."""
    dump = tmp_path / "workspace" / "dump"
    shutil.copytree(DATA / "xmldump" / "main", dump)
    config = dump / "Configuration.xml"
    text = config.read_text(encoding="utf-8")
    config.write_text(
        text.replace("<ChildObjects>", f"<ChildObjects><{tag}>{name}</{tag}>", 1), encoding="utf-8"
    )
    # Чужой файл есть и читается: без проверки имени сервер дошёл бы до него.
    foreign = tmp_path / "workspace" / "чужое" / "Утечка.xml"
    foreign.parent.mkdir()
    shutil.copy(next((dump / "Catalogs").glob("*.xml")), foreign)
    touched: list[str] = []
    for module, function in ((os, "stat"), (os, "open"), (io, "open"), (etree, "parse")):
        original = getattr(module, function)

        def spy(path: Any, *args: Any, _original: Any = original, **kwargs: Any) -> Any:
            touched.append(str(path))
            return _original(path, *args, **kwargs)

        monkeypatch.setattr(module, function, spy)
    calls = {
        "routes": lambda: place.ed_routes(path=str(dump)),
        "layers": lambda: place.ed_open(
            str(dump), configuration_path=str(dump), extensions=[str(DATA / "xmldump" / "ext")]
        ),
        "structure": lambda: place.structure_load_xml("x", str(dump)),
    }
    place.settings.project_dirs["data"] = DATA
    readers = {"Catalog": ["structure"], "XDTOPackage": ["routes"]}.get(tag, ["routes", "layers"])
    for reader in readers:
        with pytest.raises(Kd2Error, match="записано как путь") as error:
            calls[reader]()
        assert f"«{name}»" in str(error.value)
    assert any("Configuration.xml" in item for item in touched)
    assert not [item for item in touched if "Утечка" in item]
    assert "x" not in place.store.ids()


@pytest.mark.parametrize("parameter", ["configuration_path", "extensions"])
def test_ed_create_reads_only_connected(place: Kd2Service, tmp_path: Path, parameter: str) -> None:
    dump = str(DATA / "xmldump" / "main")
    place.settings.project_dirs["data"] = DATA
    texts = []
    for name in ("есть.scenario.json", "нету"):
        path = str(tmp_path / "чужое" / name)
        asked: dict[str, Any] = {"configuration_path": dump}
        asked |= {parameter: path if parameter == "configuration_path" else [path]}
        with pytest.raises(Kd2Error, match=r"projects\.local\.yaml") as error:
            place.ed_create("м", plan="П", format_version="1.8", **asked)
        texts.append(str(error.value).replace(path, ""))
    assert texts[0] == texts[1]


def test_format_package_reads_only_connected(place: Kd2Service, tmp_path: Path) -> None:
    """Пакет формата читает один помощник — и для модели, и для сборки."""
    for name in ("есть.scenario.json", "нету"):
        with pytest.raises(Kd2Error) as error:
            path = str(tmp_path / "чужое" / name)
            place._authoring_format_package(path, cast(EdSchema, object()), "1.8")
        details = getattr(error.value, "details", {})
        assert "projects.local.yaml" in f"{error.value} {details}", name


def test_registration_neighbour_of_disconnected_folder(tmp_path: Path) -> None:
    """Папку исходных правил отключили: соседний файл не читается, и ответ это говорит."""
    folder = tmp_path / "p"
    folder.mkdir()
    shutil.copy(RULES, folder / "r.xml")
    shutil.copy(DATA / "registration_rules.xml", folder / "RegistrationRules.xml")
    places = tmp_path / "cache", tmp_path / "ws"
    before = Kd2Service(
        Settings(cache_dir=places[0], workspace=places[1], project_dirs={"p": folder})
    )
    project = before.rules_open(str(folder / "r.xml"))["project_id"]
    documents, errors, _ = before._trace_registration_documents(project)
    assert [name for name, _ in documents] == ["RegistrationRules.xml"] and not errors
    documents, errors, _ = Kd2Service(Settings(*places))._trace_registration_documents(project)
    assert not documents and "не подключена" in errors[0]
