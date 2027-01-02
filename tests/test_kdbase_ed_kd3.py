"""Адаптер КД 3: текст исполняемого сценария, изоляция базы и синтетические потери, без 1С."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from lxml import etree

from kd_rules_mcp.authoring.ed.format_package import format_package_data, render_format_package
from kd_rules_mcp.ed.reader import read_manager_text
from kd_rules_mcp.ed.writer import render
from kd_rules_mcp.ed.writer_import import import_manager
from kdbase import ed_kd3_check as adapter
from tests.data.ed.format_package.model import BASE, OWN, sample_model

DATA = Path(__file__).parent / "data" / "ed"
KEYS = {
    "ИсточникЗагрузки": "1",
    "ПомещенныеФайлы": "files",
    "Конвертация": "base.Справочники.Конвертации.ПустаяСсылка()",
    "СоздатьНовуюКонвертацию": "true",
    "ИмяНовойКонвертации": "name",
    "Конфигурация": "sampleRef.Конфигурация",
    "ИмяМенеджераКонвертации": '"МенеджерОбменаЧерезУниверсальныйФормат"',
    "ТолькоОбработчики": "false",
    "ИтерацияЗагрузки": "1",
}


def assert_scenario_contract(text: str) -> None:
    """Проверяется именно исполняемый код, не описание вызовов в комментарии."""
    code = re.sub(r"^\s*//.*$", "", text, flags=re.MULTILINE)
    for expression in (
        'new ActiveXObject("V83.COMConnector")',
        "connector.Connect(connection)",
        "base.Обработки.ВыгрузкаМодуля.Создать()",
        "processor.Конвертация = ref",
        "processor.ВыполнитьВыгрузкуМодулей()",
        "result.МенеджерОбменаЧерезУниверсальныйФормат.ПолучитьТекст()",
        "base.Обработки.ЗагрузкаМодуляМенеджера."
        "ВыполнитьЗагрузкуМодуляМенеджера(parameters, address)",
        'base.ПоместитьВоВременноеХранилище(undefined, base.NewObject("УникальныйИдентификатор"))',
        "base.ПолучитьИзВременногоХранилища(address)",
        "if (!result.Успешно) throw new Error",
        'if (result.Свойство("СообщениеОРезультате"))',
        'file.Вставить("ПолноеИмя", input)',
        'file.Вставить("Хранение", input)',
        'file.Вставить("ЭтоРасширение", false)',
        "files.Добавить(file)",
        'new ActiveXObject("ADODB.Stream")',
        'stream.Charset = "utf-8"',
        "stream.Position = 3",
        'environment("KD3_USER")',
        'environment("KD3_PASSWORD")',
        "var text = redact(String(value))",
        'record("error", error.message)',
        'WScript.StdErr.WriteLine("ОШИБКА " + redact(String(error.message)))',
        "WScript.Quit(exitCode)",
    ):
        assert expression in code
    for key, value in KEYS.items():
        assert f'parameters.Вставить("{key}", {value})' in code
    assert code.count('new ActiveXObject("V83.COMConnector")') == 1
    assert code.count("connect(args[1])") == 1
    assert "Справочник.СоставыКонвертаций КАК С" in code
    assert "С.ЭлементКонвертации = П.Ссылка И С.Владелец = &К И С.Отключить = ЛОЖЬ" in code
    assert "П.ПометкаУдаления = ЛОЖЬ И П.ВременнаяКопия = ЛОЖЬ" in code
    for catalog in (
        "ПравилаКонвертацииОбъектов",
        "ПравилаОбработкиДанных",
        "ПравилаКонвертацииПредопределенныхДанных",
        "Алгоритмы",
    ):
        assert f'"{catalog}"' in code
    assert "Справочник.ПравилаКонвертацииСвойств КАК ПКС" in code
    assert 'propertyQuery + "НЕ ПКС.ЭтоГруппа И " + owners' in code
    assert 'propertyQuery + "ПКС.ЭтоГруппа И " + owners' in code
    assert "ПКС.Владелец В (ВЫБРАТЬ С.ЭлементКонвертации" in code
    assert "ПКС.ПометкаУдаления = ЛОЖЬ" in code
    assert 'query.УстановитьПараметр("К", ref)' in code
    assert "selection.Получить(0)" in code
    assert "base.String(enumerator.item().ВерсияФормата)" in code
    assert "Base64Строка" not in code
    assert not re.search(r"catch\s*\([^)]*\)\s*\{\s*\}", code)


def test_scenario_contract() -> None:
    assert_scenario_contract(adapter.SCENARIO.read_text(encoding="utf-8"))


def test_scenario_is_es3() -> None:
    text = adapter.SCENARIO.read_text(encoding="utf-8")
    assert not re.search(r"\b(?:JSON|let|const)\b|=>|\.(?:forEach|map)\s*\(", text)
    assert not re.search(r",\s*[}\]]", text)


def pilot() -> str:
    text = (DATA / "writer" / "pilot.bsl").read_text(encoding="utf-8-sig")
    text = text.replace("(PilotManager)", "(Образец от 01.01.2020 00:00:00)")
    return text + (
        "\nФункция Подключаемый_ИдентификаторМодуля() Экспорт\n"
        '\tВозврат "11111111-1111-1111-1111-111111111111";\nКонецФункции\n'
    )


def generated(text: str) -> str:
    return text.replace(
        "(Образец от 01.01.2020 00:00:00)", "(Круг от 05.10.2026 12:00:00)"
    ).replace("11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222")


def counts(text: str) -> dict[str, int]:
    document = read_manager_text(text)
    return {kind: document.counts[kind] for kind in adapter.KINDS}


def escaped(value: str) -> str:
    return (
        value.replace("\\", "\\\\").replace("\t", "\\t").replace("\r", "\\r").replace("\n", "\\n")
    )


def result_text(command: str, name: str, text: str) -> str:
    values = {
        "protocol": "1",
        "command": command,
        "status": "OK",
        "conversion_count": "1",
        "conversion.0.name": name,
        "conversion.0.manager_version": "2",
        "conversion.0.format_version": "1.0",
        # Намеренно ложное число: оно не должно влиять на сверку состава.
        "loader_message": "Загружено правил: 999",
        **{f"conversion.0.count.{key}": str(value) for key, value in counts(text).items()},
    }
    return "".join(f"{key}\t{escaped(value)}\n" for key, value in values.items())


class FakeCscript:
    """Проверяет файл сценария при каждом вызове и имитирует удаление входа загрузчиком."""

    def __init__(self, original_base: Path, returned: str):
        self.original_base = original_base
        self.returned = returned
        self.calls: list[list[str]] = []
        self.uploads: list[bytes] = []

    def __call__(self, argv: list[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
        assert options == {"capture_output": True, "timeout": adapter.TIMEOUT_S, "check": False}
        assert argv[:4] == ["cscript.exe", "//nologo", "//E:jscript", "//U"]
        raw = Path(argv[4]).read_bytes()
        assert raw.startswith(b"\xff\xfe")
        assert_scenario_contract(raw[2:].decode("utf-16-le"))
        copied = Path(argv[6])
        assert copied.resolve() != self.original_base.resolve()
        assert str(self.original_base) not in argv
        assert copied.name == "base" and copied.parent.name.startswith("kd3-")
        assert (copied / "1Cv8.1CD").read_bytes() == b"synthetic-base"
        assert (copied / "nested" / "synthetic.txt").read_text() == "copy-all"
        self.calls.append(argv)
        name = "Образец"
        if argv[5] == "roundtrip":
            upload = Path(argv[8])
            assert upload.parent == copied.parent
            self.uploads.append(upload.read_bytes())
            upload.unlink()
            name = argv[9]
            assert argv[10] == "Образец"
            Path(argv[11]).write_text(self.returned, encoding="utf-8", newline="")
        elif argv[5] == "export":
            assert argv[8] == "Образец"
            Path(argv[9]).write_text(self.returned, encoding="utf-8", newline="")
        Path(argv[7]).write_text(result_text(argv[5], name, self.returned), encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, b"", b"")


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, FakeCscript]:
    base = tmp_path / "original-base"
    (base / "nested").mkdir(parents=True)
    (base / "1Cv8.1CD").write_bytes(b"synthetic-base")
    (base / "nested" / "synthetic.txt").write_text("copy-all")
    monkeypatch.setattr(adapter, "RUNS", tmp_path / "runs")
    monkeypatch.delenv("KD3_USER", raising=False)
    monkeypatch.delenv("KD3_PASSWORD", raising=False)
    monkeypatch.setenv("KD3_BASE", str(base))
    fake = FakeCscript(base, generated(pilot()))
    monkeypatch.setattr(adapter.subprocess, "run", fake)
    return base, fake


@pytest.mark.parametrize("command", ["list", "export", "roundtrip"])
def test_commands_copy_base_and_encode_scenario(
    command: str,
    isolated: tuple[Path, FakeCscript],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base, fake = isolated
    source = tmp_path / "module.bsl"
    source.write_bytes(pilot().encode("utf-8"))
    snapshot = source.read_bytes()
    args = [command]
    if command == "export":
        args += ["Образец", str(tmp_path / "export.bsl")]
    elif command == "roundtrip":
        args += [str(source), "--like", "Образец", "--report", str(tmp_path / "report.json")]
    assert adapter.main(["--base", str(base), *args]) == 0
    out = capsys.readouterr().out
    assert "ИТОГ OK\nКОНЕЦ\n" in out
    assert source.read_bytes() == snapshot
    assert (base / "1Cv8.1CD").read_bytes() == b"synthetic-base"
    assert sorted(p.name for p in base.iterdir()) == ["1Cv8.1CD", "nested"]
    assert len(fake.calls) == 1
    # Копия базы после запуска удаляется, папка запуска с текстами остаётся.
    copied = Path(fake.calls[0][6])
    assert not copied.exists() and copied.parent.is_dir()
    if command == "export":
        assert (tmp_path / "export.bsl").read_bytes().decode("utf-8") == fake.returned
    if command == "roundtrip":
        assert fake.uploads == [snapshot]
        assert not Path(fake.calls[0][8]).exists()
        assert "СОСТАВ ПКО | 1 | 1 | 1" in out
        # Только строки отчёта: в пути папки запуска цифры случайные.
        assert not any("999" in line for line in out.splitlines() if "|" in line)


def test_keep_base_leaves_the_copy(isolated: tuple[Path, FakeCscript]) -> None:
    base, fake = isolated
    assert adapter.main(["--base", str(base), "list", "--keep-base"]) == 0
    assert (Path(fake.calls[0][6]) / "1Cv8.1CD").is_file()


@pytest.mark.parametrize("mode", ["preserve", "canonical"])
def test_via_writer_uses_real_server(
    mode: str,
    isolated: tuple[Path, FakeCscript],
    tmp_path: Path,
) -> None:
    _, fake = isolated
    source = tmp_path / "module.bsl"
    raw = ("\ufeff" + pilot().replace("\n", "\r\n")).encode("utf-8")
    source.write_bytes(raw)
    model = import_manager(read_manager_text(raw.decode("utf-8")), project_id="kd3-check")[0]
    expected = render(model, "preserve" if mode == "preserve" else "canonical").data
    assert adapter.main(["roundtrip", str(source), "--like", "Образец", "--via-writer", mode]) == 0
    assert fake.uploads == [expected]
    assert source.read_bytes() == raw


def test_credentials_not_in_arguments_output_or_reports(
    isolated: tuple[Path, FakeCscript],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, fake = isolated
    secrets = ["synthetic-user-secret", 'synthetic-password-"secret']
    monkeypatch.setenv("KD3_USER", secrets[0])
    monkeypatch.setenv("KD3_PASSWORD", secrets[1])
    assert adapter.main(["list"]) == 0
    assert not any(secret in str(fake.calls) + capsys.readouterr().out for secret in secrets)
    for path in adapter.RUNS.rglob("*"):
        if path.suffix in (".js", ".tsv", ".json"):
            assert all(secret.encode("utf-8") not in path.read_bytes() for secret in secrets)
            assert all(secret.encode("utf-16-le") not in path.read_bytes() for secret in secrets)

    def failed(argv: list[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
        assert not any(secret in str(argv) for secret in secrets)
        return subprocess.CompletedProcess(
            argv, 1, b"", ("Ошибка " + " / ".join(secrets)).encode("utf-16-le")
        )

    monkeypatch.setattr(adapter.subprocess, "run", failed)
    assert adapter.main(["list"]) == 1
    out = capsys.readouterr().out
    assert "<скрыто>" in out and "ИТОГ ОШИБКА" in out
    assert not any(secret in out for secret in secrets)
    report = tmp_path / "secret-report.json"
    adapter._write_report(report, {"notice": secrets[1]})
    assert secrets[1] not in report.read_text(encoding="utf-8")
    assert "secret" not in report.read_text(encoding="utf-8")


def test_missing_base_does_not_start_cscript(
    isolated: tuple[Path, FakeCscript],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, fake = isolated
    assert adapter.main(["list", "--base", str(tmp_path / "missing")]) == 1
    out = capsys.readouterr().out
    assert "1Cv8.1CD" in out and "ИТОГ ОШИБКА\nКОНЕЦ\n" in out
    assert not fake.calls and not adapter.RUNS.exists()


def test_roundtrip_creates_unique_conversion_each_time(
    isolated: tuple[Path, FakeCscript],
    tmp_path: Path,
) -> None:
    _, fake = isolated
    source = tmp_path / "module.bsl"
    source.write_text(pilot(), encoding="utf-8")
    for _ in range(2):
        assert adapter.main(["roundtrip", str(source), "--like", "Образец"]) == 0
    assert fake.calls[0][9] != fake.calls[1][9]
    assert Path(fake.calls[0][6]) != Path(fake.calls[1][6])


@pytest.mark.parametrize("problem", ["timeout", "exit", "stderr", "missing", "status", "command"])
def test_process_errors_are_protocol_errors(
    problem: str,
    isolated: tuple[Path, FakeCscript],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def failed(argv: list[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
        if problem == "timeout":
            raise subprocess.TimeoutExpired(argv, options["timeout"])
        if problem in ("status", "command"):
            text = result_text("list", "Образец", pilot())
            text = (
                text.replace("status\tOK", "status\tERROR\nerror\tошибка 1С")
                if problem == "status"
                else text.replace("command\tlist", "command\texport")
            )
            Path(argv[7]).write_text(text, encoding="utf-8")
        code = 7 if problem == "exit" else 0
        stderr = "Ошибка платформы".encode("utf-16-le") if problem == "stderr" else b""
        return subprocess.CompletedProcess(argv, code, b"", stderr)

    monkeypatch.setattr(adapter.subprocess, "run", failed)
    assert adapter.main(["list"]) == 1
    out = capsys.readouterr().out
    assert "ИТОГ ОШИБКА\nКОНЕЦ\n" in out and "Traceback" not in out
    if problem == "timeout":
        assert "таймаут 300" in out
    if problem == "exit":
        assert "код 7" in out
    if problem == "stderr":
        assert "Ошибка платформы" in out
    if problem == "status":
        assert "ошибка 1С" in out


@pytest.mark.parametrize(
    "filename", ["writer/empty.bsl", "writer/pilot.bsl", "writer/positions.bsl", "schema/rules.bsl"]
)
def test_clean_synthetic_roundtrip(filename: str) -> None:
    text = (DATA / filename).read_text(encoding="utf-8-sig")
    report = adapter.compare_texts(text, "\ufeff" + text.replace("\n", "\r\n"), counts(text))
    assert report["status"] == "OK"
    assert not report["text_changes"] and not report["model_changes"]
    assert report["model_equal"] and report["canonical_equal"]


def test_only_generator_fields_are_masked() -> None:
    text = pilot()
    report = adapter.compare_texts(
        text, "\ufeff" + generated(text).replace("\n", "\r\n"), counts(text)
    )
    assert report["status"] == "OK" and report["equal_after_mask"]
    assert not report["model_changes"]
    body = '\nПроцедура Своя()\n\tВозврат "33333333-3333-3333-3333-333333333333";\nКонецПроцедуры\n'
    changed = body.replace("33333333", "44444444")
    changes = adapter.text_changes(text + body, generated(text) + changed)
    assert any(c.kind == "изменена строка" and c.procedure == "Своя" for c in changes)
    assert adapter.mask(text).count("<уид>") == 1


def probe() -> str:
    text = pilot()
    text = text.replace(
        "#Область ОбработчикиКонвертации",
        (
            "#Область Алгоритмы\nПроцедура СвояВАлгоритмах() Экспорт\n"
            "\tПроба = 1;\nКонецПроцедуры\n#КонецОбласти\n\n"
            "Процедура СвояВСлужебнойОбласти()\n\tПроба = 2;\nКонецПроцедуры\n\n"
            "#Область ОбработчикиКонвертации\n"
            "Процедура ПКО_Должности_ПриОтправкеДанных("
            "ДанныеИБ, ДанныеXDTO, КомпонентыОбмена, СтекВыгрузки)\n"
            "\t// Тело обработчика переносится как есть\n\tПроба = 3;\nКонецПроцедуры"
        ),
    )
    text = text.replace(
        "Процедура ДобавитьПКО_Должности(ПравилаКонвертации)\n",
        (
            "Процедура ДобавитьПКО_Должности(ПравилаКонвертации)\n"
            "\t// Комментарий описания правила\n"
        ),
    )
    return text + "\nПроцедура СвояВКонцеМодуля()\n\tПроба = 4;\nКонецПроцедуры\n"


def without_routine(text: str, name: str) -> str:
    routine = next(r for r in read_manager_text(text).routines if r.name == name)
    return text[: routine.span.char_start] + text[routine.span.char_end :]


def _direction_module(*, receive_handlers: bool) -> str:
    handlers = ""
    if receive_handlers:
        handlers = (
            "Процедура ПКО_А_ПриКонвертацииДанныхXDTO("
            "ДанныеXDTO, ПолученныеДанные, КомпонентыОбмена)\n"
            "КонецПроцедуры\n"
            "Процедура ПКО_А_ПередЗаписьюПолученныхДанных("
            "ПолученныеДанные, ДанныеИБ, КонвертацияСвойств, КомпонентыОбмена)\n"
            "КонецПроцедуры\n"
        )
    return (
        "Функция ВерсияФорматаМенеджераОбмена() Экспорт\n"
        '\tВозврат "2";\n'
        "КонецФункции\n"
        "Процедура ЗаполнитьПравилаКонвертацииОбъектов("
        "НаправлениеОбмена, ПравилаКонвертации) Экспорт\n"
        '\tЕсли НаправлениеОбмена = "Отправка" Тогда\n'
        "\t\tДобавитьПКО_А_Отправка(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n"
        '\tЕсли НаправлениеОбмена = "Получение" Тогда\n'
        "\t\tДобавитьПКО_А(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n"
        "КонецПроцедуры\n"
        "Процедура ДобавитьПКО_А_Отправка(ПравилаКонвертации)\n"
        "\tПравилоКонвертации = ОбменДаннымиXDTOСервер."
        "ИнициализироватьПравилоКонвертацииОбъекта(ПравилаКонвертации);\n"
        '\tПравилоКонвертации.ИмяПКО = "А_Отправка";\n'
        "\tПравилоКонвертации.ОбъектДанных = Метаданные.Справочники.Образец;\n"
        '\tПравилоКонвертации.ОбъектФормата = "Catalog.Sample";\n'
        "КонецПроцедуры\n"
        "Процедура ДобавитьПКО_А(ПравилаКонвертации)\n"
        "\tПравилоКонвертации = ОбменДаннымиXDTOСервер."
        "ИнициализироватьПравилоКонвертацииОбъекта(ПравилаКонвертации);\n"
        '\tПравилоКонвертации.ИмяПКО = "А";\n'
        "\tПравилоКонвертации.ОбъектДанных = Метаданные.Справочники.Образец;\n"
        '\tПравилоКонвертации.ОбъектФормата = "Catalog.Sample";\n'
        "КонецПроцедуры\n"
        "Процедура СвояВКонцеМодуля()\n"
        "\tПроба = 1;\n"
        "КонецПроцедуры\n" + handlers
    )


def test_predict_losses_adds_lost_receive_handlers() -> None:
    document = read_manager_text(_direction_module(receive_handlers=True))
    predicted = adapter.predict_losses(document)
    assert predicted == [
        "СвояВКонцеМодуля",
        "ПКО_А_ПриКонвертацииДанныхXDTO",
        "ПКО_А_ПередЗаписьюПолученныхДанных",
    ]


def test_predict_losses_without_direction_change() -> None:
    text = (
        "Функция ВерсияФорматаМенеджераОбмена() Экспорт\n"
        '\tВозврат "2";\n'
        "КонецФункции\n"
        "Процедура ЗаполнитьПравилаКонвертацииОбъектов("
        "НаправлениеОбмена, ПравилаКонвертации) Экспорт\n"
        '\tЕсли НаправлениеОбмена = "Получение" Тогда\n'
        "\t\tДобавитьПКО_А(ПравилаКонвертации);\n"
        "\tКонецЕсли;\n"
        "КонецПроцедуры\n"
        "Процедура ДобавитьПКО_А(ПравилаКонвертации)\n"
        "\tПравилоКонвертации = ОбменДаннымиXDTOСервер."
        "ИнициализироватьПравилоКонвертацииОбъекта(ПравилаКонвертации);\n"
        '\tПравилоКонвертации.ИмяПКО = "А";\n'
        "\tПравилоКонвертации.ОбъектДанных = Метаданные.Справочники.Образец;\n"
        '\tПравилоКонвертации.ОбъектФормата = "Catalog.Sample";\n'
        "КонецПроцедуры\n"
        "Процедура СвояВКонцеМодуля()\n"
        "\tПроба = 1;\n"
        "КонецПроцедуры\n"
        "Процедура ПКО_А_ПриКонвертацииДанныхXDTO("
        "ДанныеXDTO, ПолученныеДанные, КомпонентыОбмена)\n"
        "КонецПроцедуры\n"
    )
    assert adapter.predict_losses(read_manager_text(text)) == ["СвояВКонцеМодуля"]


def test_prediction_matches_actual_lost_procedures() -> None:
    text = probe()
    predicted = adapter.predict_losses(read_manager_text(text))
    assert predicted == ["СвояВСлужебнойОбласти", "СвояВКонцеМодуля"]
    returned = without_routine(without_routine(text, predicted[0]), predicted[1])
    report = adapter.compare_texts(text, returned, counts(returned))
    assert report["status"] == "РАЗЛИЧИЯ"
    assert report["actual_losses"] == predicted and report["prediction_matches"]
    assert len([c for c in report["text_changes"] if c["kind"] == "потеряна процедура"]) == 2
    assert any(
        c["action"] == "delete" and "СвояВКонцеМодуля" in c["address"]
        for c in report["model_changes"]
    )
    assert not report["notices"]


def test_description_loss_and_changed_line_are_classified() -> None:
    text = probe()
    returned = text.replace("\t// Комментарий описания правила\n", "").replace(
        '"Справочник.Должности";', '"Справочник.Другой";'
    )
    report = adapter.compare_texts(text, returned, counts(returned))
    lost = [c for c in report["text_changes"] if c["kind"] == "потеряны строки в описании правила"]
    assert any(c["procedure"] == "ДобавитьПКО_Должности" and c["count"] == 1 for c in lost)
    assert any(
        c["kind"] == "изменена строка"
        and c["procedure"] == "ДобавитьПКО_Должности"
        and c["line_before"] > 1
        for c in report["text_changes"]
    )
    assert report["status"] == "РАЗЛИЧИЯ"
    assert not report["prediction_matches"] and report["notices"]
    assert any("ПКО/Должности" in c["address"] for c in report["model_changes"])


def test_adjacent_lost_description_and_changed_property_are_separate() -> None:
    returned = pilot()
    line = next(
        line
        for line in returned.splitlines()
        if 'ДобавитьПКС(СвойстваШапки, "Наименование",' in line
    )
    modified = line.replace('"Наименование");', '"Наименование", 0, "", "urn:extra");')
    original = returned.replace(
        line, "\tОбменДаннымиXDTOСервер.СвояИнициализация();\n\n" + modified
    )
    changes = adapter.text_changes(original, returned)
    lost = [c for c in changes if c.kind == "потеряны строки в описании правила"]
    changed = [c for c in changes if c.kind == "изменена строка"]
    assert len(lost) == 1 and lost[0].count == 2
    assert len(changed) == 1 and changed[0].before == (modified[:80],)
    assert changed[0].after == (line[:80],)


def test_report_lines_are_short_and_other_differences_count() -> None:
    text = pilot()
    returned = text + "// " + "д" * 200 + "\n"
    changes = adapter.text_changes(text, returned)
    assert any(c.kind == "прочее" for c in changes)
    assert all(len(line) <= 80 for c in changes for line in (*c.before, *c.after))
    report = adapter.compare_texts(text, text, {**counts(text), "pks": 999})
    assert report["status"] == "РАЗЛИЧИЯ" and report["notices"]
    assert report["composition"]["pks"] == {"original": 2, "returned": 2, "base": 999}


@pytest.mark.parametrize("with_losses", [False, True])
def test_dry_run_never_copies_or_connects(
    with_losses: bool,
    isolated: tuple[Path, FakeCscript],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, fake = isolated
    module = tmp_path / "module.bsl"
    module.write_text(probe() if with_losses else pilot(), encoding="utf-8")
    assert adapter.main(["roundtrip", str(module), "--dry-run"]) == int(with_losses)
    out = capsys.readouterr().out
    assert "прогноз без базы" in out
    assert "ИТОГ " + ("РАЗЛИЧИЯ" if with_losses else "OK") in out
    assert not fake.calls and not adapter.RUNS.exists()


@pytest.mark.parametrize("calls", [True, False])
def test_dry_run_of_breaking_module_is_not_ok(
    calls: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Стек областей пуст — загрузка прервётся на чтении: «потерь нет» говорить нельзя."""
    text = "// #КонецОбласти\n" + pilot()
    if not calls:
        text = "\n".join(line for line in text.split("\n") if "\tДобавитьПКО_" not in line)
    module = tmp_path / "module.bsl"
    module.write_text(text, encoding="utf-8")
    assert adapter.main(["roundtrip", str(module), "--dry-run"]) == 1
    out = capsys.readouterr().out
    assert "ПРОГНОЗ НЕПОЛОН загрузка прервётся" in out
    assert "процедуры: нет" not in out and "ИТОГ OK" not in out


def _dry_run(text: str, folder: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    module = folder / "module.bsl"
    module.write_text(text, encoding="utf-8")
    code = adapter.main(["roundtrip", str(module), "--dry-run"])
    return code, capsys.readouterr().out


def test_dry_run_with_known_loss_and_break_is_incomplete(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Известная потеря не отменяет того, что остальное посчитать нельзя."""
    text = "// #КонецОбласти\n" + pilot() + "\nПроцедура Своя()\nА = 1;\nКонецПроцедуры\n"
    code, out = _dry_run(text, tmp_path, capsys)
    assert code == 1
    assert "Своя" in out and "ИТОГ ПРОГНОЗ НЕПОЛОН" in out and "ИТОГ РАЗЛИЧИЯ" not in out


def _plain_pko(name: str) -> str:
    return (
        f"Процедура ДобавитьПКО_{name}(ПравилаКонвертации)\n"
        "\tПравилоКонвертации = ОбменДаннымиXDTOСервер."
        "ИнициализироватьПравилоКонвертацииОбъекта(ПравилаКонвертации);\n"
        f'\tПравилоКонвертации.ИмяПКО = "{name}";\n'
        "\tПравилоКонвертации.ОбъектДанных = Метаданные.Справочники.Образец;\n"
        '\tПравилоКонвертации.ОбъектФормата = "Catalog.Sample";\n'
        "КонецПроцедуры\n"
    )


@pytest.mark.parametrize(
    ("extra", "names", "reason"),
    [
        (
            "#Область Алгоритмы\n" + _plain_pko("Проба") + "#КонецОбласти\n",
            ("Проба",),
            "за алгоритм",
        ),
        (
            _plain_pko("Я" * 50 + "1") + _plain_pko("Я" * 50 + "2"),
            ("Я" * 50 + "1", "Я" * 50 + "2"),
            "под кодом «" + "Я" * 50 + "»",
        ),
    ],
    ids=["algorithm", "same_code"],
)
def test_dry_run_with_unknown_loader_direction_is_incomplete(
    extra: str,
    names: tuple[str, ...],
    reason: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Загрузка не прервётся, но направление ПКО у загрузчика неизвестно: прогноз неполон."""
    code, out = _dry_run(f"{pilot()}\n{extra}", tmp_path, capsys)
    gaps = [line for line in out.splitlines() if line.startswith("ПРОГНОЗ НЕПОЛОН ")]
    assert code == 1 and "ИТОГ ПРОГНОЗ НЕПОЛОН" in out
    assert len(gaps) == len(names) and all(reason in line for line in gaps)
    assert all(f"ПКО «{name}»" in line for name, line in zip(names, gaps, strict=True))
    assert "процедуры: нет" not in out


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("А" * 150, None),
        ("А" * 151, "имя длиннее 150 знаков"),
        ("А_ПриОбработкеБ", "имя содержит «_ПриОбработке»"),
    ],
)
def test_dry_run_names_pod_lost_by_name(
    name: str, reason: str | None, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Наименование ПОД в КД 3 — 150 знаков (Catalogs/ПравилаОбработкиДанных.xml:44)."""
    old = "ДобавитьПОД_Должности_Отправка"
    assert old in pilot()
    code, out = _dry_run(pilot().replace(old, f"ДобавитьПОД_{name}"), tmp_path, capsys)
    assert code == int(reason is not None)
    assert ("ИТОГ OK" if reason is None else "ИТОГ ПРОГНОЗ НЕПОЛОН") in out
    assert reason is None or f"ДобавитьПОД_{name}: {reason}" in out


@pytest.mark.parametrize(("length", "code"), [(50, 0), (51, 1)])
def test_dry_run_names_long_algorithm(
    length: int, code: int, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Код алгоритма в КД 3 — 50 знаков (Catalogs/Алгоритмы.xml:43)."""
    name = "А" * length
    text = (
        f"{pilot()}\n#Область Алгоритмы\n\nПроцедура {name}()\nБ = 1;\nКонецПроцедуры\n"
        "#КонецОбласти\n"
    )
    result, out = _dry_run(text, tmp_path, capsys)
    assert result == code
    assert (f"алгоритм «{name}»: имя длиннее 50 знаков" in out) == bool(code)
    assert "ИТОГ " + ("ПРОГНОЗ НЕПОЛОН" if code else "OK") in out


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("А" * 50, None),
        ("А" * 51, "имя длиннее 50 знаков"),
        ("А" * 50 + " ", "загрузчик прочтёт имя как"),
        ("А;Б", "загрузчик прочтёт имя как «АБ»"),
        ('А"Б;В', "загрузчик прочтёт имя как «А»"),
        ('А"' + "В" * 51, "загрузчик прочтёт имя как «А»"),
        ("КонецЕслиА", "загрузчик не узнает строку с именем"),
    ],
)
def test_dry_run_names_renamed_predefined_rule(
    name: str, reason: str | None, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Имя ПКПД читается без «;» и крайних пробелов (ManagerModule.bsl:2473-2494)."""
    head = "ПредопределенныхДанных(НаправлениеОбмена, ПравилаКонвертации) Экспорт"
    assert head in pilot()
    rule = (
        "\nПравилоКонвертации = ПравилаКонвертации.Добавить();"
        f'\nПравилоКонвертации.ИмяПКПД = "{name.replace(chr(34), chr(34) * 2)}";'
    )
    code, out = _dry_run(pilot().replace(head, head + rule), tmp_path, capsys)
    assert code == int(reason is not None)
    assert "ИТОГ " + ("ПРОГНОЗ НЕПОЛОН" if reason else "OK") in out
    assert reason is None or f"ПКПД «{name}»: {reason}" in out


def test_dry_run_reads_predefined_name_as_loader(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Строку с именем ПКПД загрузчик ищет с учётом регистра (ManagerModule.bsl:1698)."""
    head = "ПредопределенныхДанных(НаправлениеОбмена, ПравилаКонвертации) Экспорт"
    rule = "\nПравилоКонвертации = ПравилаКонвертации.Добавить();\nправилоКонвертации.имяПКПД = "
    code, out = _dry_run(pilot().replace(head, f'{head}{rule}"Б";'), tmp_path, capsys)
    assert code == 1 and "ПКПД «Б»: загрузчик не узнает строку с именем" in out


@pytest.mark.parametrize(
    ("tail", "read"),
    [
        ("", True),
        ("Прочее", True),
        ('Если НаправлениеОбмена = "Отправка" Тогда', False),
        ('Если НаправлениеОбмена = "Получение" Тогда', False),
        ("КонецЕсли", False),
        ("КонецЕсли ПараметрСеанса_ВспомогательныеДанныеED.Получить(", True),
        ('КонецЕсли Если НаправлениеОбмена = "Отправка" Тогда', False),
    ],
)
def test_dry_run_predefined_line_follows_loader_branches(
    tail: str, read: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Служебные части строки загрузчик проверяет раньше имени (ManagerModule.bsl:1682-1698)."""
    head = "ПредопределенныхДанных(НаправлениеОбмена, ПравилаКонвертации) Экспорт"
    rule = "\nПравилоКонвертации = ПравилаКонвертации.Добавить();\nПравилоКонвертации.ИмяПКПД = "
    code, out = _dry_run(pilot().replace(head, f'{head}{rule}"А"; // {tail}'), tmp_path, capsys)
    assert code == int(not read)
    assert ("ПКПД «А»: загрузчик не узнает строку с именем" in out) == (not read)


def test_dry_run_pod_among_algorithms_has_one_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Алгоритм загрузчик узнаёт раньше, чем разбирает имя (ManagerModule.bsl:894-899)."""
    text = (
        f"{pilot()}\n#Область Алгоритмы\nПроцедура ДобавитьПОД_Х_ПриОбработке(ПравилаОбработки)\n"
        "А = 1;\nКонецПроцедуры\n#КонецОбласти\n"
    )
    code, out = _dry_run(text, tmp_path, capsys)
    assert code == 1
    assert "ДобавитьПОД_Х_ПриОбработке: загрузчик примет ПОД за алгоритм" in out
    assert "имя содержит" not in out


def test_result_format_roundtrip_and_rejects_malformed(tmp_path: Path) -> None:
    result = tmp_path / "result.tsv"
    value = "Проверка\tстроки\r\nи\\пути"
    result.write_text("protocol\t1\nstatus\tOK\necho\t" + escaped(value) + "\n", encoding="utf-8")
    assert adapter.parse_result(result)["echo"] == value
    for invalid in (
        "status\tOK\n",
        "protocol\t1\nstatus\tOK\nstatus\tOK\n",
        "protocol\t1\nstatus\tOK\necho\t\\z\n",
    ):
        result.write_text(invalid, encoding="utf-8")
        with pytest.raises(adapter.CheckError):
            adapter.parse_result(result)


@pytest.mark.skipif(sys.platform != "win32", reason="cscript доступен только в Windows")
def test_cscript_selftest_without_connection(tmp_path: Path) -> None:
    executable = shutil.which("cscript.exe")
    if executable is None:
        pytest.skip("cscript не установлен")
    script = tmp_path / "scenario.js"
    script.write_bytes(
        b"\xff\xfe" + adapter.SCENARIO.read_text(encoding="utf-8").encode("utf-16-le")
    )
    result = tmp_path / "result.tsv"
    value = "Проба\tстроки\nи\\пути"
    try:
        process = subprocess.run(
            [
                executable,
                "//nologo",
                "//E:jscript",
                "//U",
                str(script),
                "selftest",
                str(result),
                value,
            ],
            capture_output=True,
            timeout=30,
            check=False,
        )
    except PermissionError:
        pytest.skip("Запуск cscript запрещён песочницей")
    if process.returncode and b"Access is denied" in process.stdout and not result.exists():
        pytest.skip("Песочница запрещает cscript загрузить настройки WSH (Access is denied)")
    assert process.returncode == 0, process.stderr.decode("utf-16-le", errors="replace")
    assert not process.stderr
    assert not result.read_bytes().startswith(b"\xef\xbb\xbf")
    values = adapter.parse_result(result)
    assert values == {"protocol": "1", "command": "selftest", "echo": value, "status": "OK"}


def assert_format_contract(text: str) -> None:
    """Контракт эталона КД 3 и справки платформы проверяется в исполняемом тексте."""
    code = re.sub(r"^\s*//.*$", "", text, flags=re.MULTILINE)
    for expression in (
        "base.Обработки.ЗагрузкаСтруктурыФормата.Создать()",
        "processor.ИмяОсновногоПакетаXDTO = uri",
        "processor.ИмяФайлаРасширенияФормата = extensionPath",
        "processor.ДобавлятьТолькоНовыеОбъектыСвойстваЗначения = false",
        'base.Справочники.ВерсииФормата.НайтиПоРеквизиту("ПространствоИмен", uri)',
        'parameters.Вставить("СпособЗагрузки", ref.Пустая() ? 0 : 1)',
        'parameters.Вставить("ВерсияФормата", processor.ВерсияФормата)',
        'parameters.Вставить("ДобавлятьТолькоНовые", false)',
        'parameters.Вставить("ЭтоРасширение", extensionPath !== "")',
        'parameters.Вставить("ИмяОсновногоПакетаXDTO", processor.ИмяОсновногоПакетаXDTO)',
        'parameters.Вставить("РодительВерсии", parent)',
        'parameters.Вставить("ШаблонПространстваИмен", template)',
        'parameters.Вставить("НомерВерсииФормата", number)',
        'parameters.Вставить("ДанныеДляЗагрузки", files)',
        "base.Обработки.ЗагрузкаСтруктурыФормата.ВыполнитьЗагрузкуФормата(parameters, address)",
        "!result.Успех",
        "return result.ВерсияФормата",
        "base.Обработки.ВыгрузкаСтруктурыФормата.ВыполнитьВыгрузку(parameters, address)",
        "result.ФлагОшибки",
        'result.РезультатВыгрузки.Записать(folder + "\\\\returned.xsd")',
        "base.СоздатьФабрикуXDTO(files)",
        "base.ФабрикаXDTO.ПрочитатьXML(reader,",
        'base.ФабрикаXDTO.Тип("http://v8.1c.ru/8.1/xdto", "Package")',
        'base.ФабрикаXDTO.Тип("http://v8.1c.ru/8.1/xdto", "Model")',
        "model.package.Добавить(packet)",
        'base.NewObject("ФабрикаXDTO", model, imported.Пакеты)',
        "factory.ЭкспортСхемыXML(uris)",
        "packet.Зависимости",
        "schema.ПространствоИмен",
        "schema.ОбновитьЭлементDOM()",
        'base.NewObject("ЗаписьDOM").Записать(schema.ЭлементDOM, writer)',
        "if (baseRef.Пустая())",
        'stageFiles("load-base", "")',
        'stageFiles("load-extension", extensionPath)',
        "fso.CopyFile(all[k], target, true)",
        'record("extension_loaded", true)',
        'rows.push(key + "\\t" + text)',
        'text.replace(/\\\\/g, "\\\\\\\\").replace(/\\t/g, "\\\\t")',
        'text.replace(/\\r/g, "\\\\r").replace(/\\n/g, "\\\\n")',
    ):
        assert expression in code


def test_format_scenario_contract() -> None:
    assert_format_contract(adapter.SCENARIO.read_text(encoding="utf-8"))


def format_xsd() -> str:
    """Синтетический ответ платформы: объект, ключ, ТЧ со строкой, перечисление."""
    return f'''<xs:schema xmlns:xs="{adapter.XS}" xmlns:tns="{OWN}"
        targetNamespace="{OWN}" elementFormDefault="qualified">
      <xs:complexType name="Item"><xs:sequence>
        <xs:element name="Key" type="tns:ItemKey"/>
        <xs:element name="Rows" type="tns:ItemRows" minOccurs="0"/>
      </xs:sequence></xs:complexType>
      <xs:complexType name="ItemKey"><xs:sequence>
        <xs:element name="Code" type="xs:string"/>
      </xs:sequence></xs:complexType>
      <xs:complexType name="ItemRows"><xs:sequence>
        <xs:element name="Row" type="tns:ItemRowsRow" minOccurs="0" maxOccurs="unbounded"/>
      </xs:sequence></xs:complexType>
      <xs:complexType name="ItemRowsRow"><xs:sequence>
        <xs:element name="Amount" type="xs:decimal"/>
      </xs:sequence></xs:complexType>
      <xs:simpleType name="Color"><xs:restriction base="xs:string">
        <xs:enumeration value="Red"/><xs:enumeration value="Green"/>
      </xs:restriction></xs:simpleType>
    </xs:schema>'''


class FormatCscript:
    def __init__(self, bases: list[Path], returned: str, error: str = ""):
        self.bases = bases
        self.returned = returned
        self.error = error
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
        assert options == {"capture_output": True, "timeout": adapter.TIMEOUT_S, "check": False}
        assert argv[:4] == ["cscript.exe", "//nologo", "//E:jscript", "//U"]
        script = Path(argv[4]).read_bytes()
        assert script.startswith(b"\xff\xfe")
        assert_scenario_contract(script[2:].decode("utf-16-le"))
        assert_format_contract(script[2:].decode("utf-16-le"))
        assert all(str(source) not in argv for source in self.bases)
        assert Path(argv[6], "1Cv8.1CD").read_bytes() == b"synthetic-base"
        self.calls.append(argv)
        values = {"protocol": "1", "command": argv[5], "status": "OK"}
        if self.error:
            values.update(status="ERROR", error=self.error)
        elif argv[5] == "base-export":
            assert argv[9] == BASE
            schema = Path(argv[8]) / "schema-0.xsd"
            schema.write_text(
                f'<xs:schema xmlns:xs="{adapter.XS}" targetNamespace="{BASE}"/>', encoding="utf-8"
            )
            values.update({"schema_count": "1", "schema.0.path": str(schema)})
        else:
            assert argv[5] == "format-load" and argv[9:12] == [OWN, BASE, "1.20"]
            binary = Path(argv[8])
            assert binary.name == "Package.bin" and binary.is_file()
            assert etree.fromstring(binary.read_bytes()).get("targetNamespace") == OWN
            assert all(Path(p).is_file() for p in argv[13:])
            run = Path(argv[12])
            assert run.name.endswith("-format")
            (run / "extension.xsd").write_text(format_xsd(), encoding="utf-8")
            (run / "returned.xsd").write_text(self.returned, encoding="utf-8")
            values.update(extension_loaded="true", base_loaded="false")
        Path(argv[7]).write_text(
            "".join(f"{key}\t{escaped(value)}\n" for key, value in values.items()), encoding="utf-8"
        )
        return subprocess.CompletedProcess(argv, int(bool(self.error)), b"", b"")


@pytest.mark.parametrize("folder", [False, True])
@pytest.mark.parametrize("from_base", [False, True])
def test_format_load_inputs_copies_and_report(
    folder: bool,
    from_base: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = tmp_path / "kd3 original"
    bsp = tmp_path / "bsp original"
    for path in (base, bsp):
        path.mkdir()
        (path / "1Cv8.1CD").write_bytes(b"synthetic-base")
    model = sample_model()
    source = tmp_path / ("пакет" if folder else "пакет.json")
    if folder:
        for name, content in render_format_package(model).items():
            target = source / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
    else:
        source.write_text(
            json.dumps(format_package_data(model), ensure_ascii=False), encoding="utf-8"
        )
    snapshot = {str(p): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    fake = FormatCscript([base, bsp], format_xsd())
    monkeypatch.setattr(adapter, "RUNS", tmp_path / "runs")
    monkeypatch.setattr(adapter.subprocess, "run", fake)
    args = ["format-load", str(source), "--base", str(base)]
    if folder:
        args += ["--base-version", "1.20"]
    if from_base:
        args += ["--base-from", str(bsp)]
    else:
        schema = tmp_path / "base.xsd"
        schema.write_text(
            f'<xs:schema xmlns:xs="{adapter.XS}" targetNamespace="{BASE}"/>', encoding="utf-8"
        )
        args += ["--base-xsd", str(schema)]
    assert adapter.main(args) == 0
    assert [call[5] for call in fake.calls] == (["base-export"] if from_base else []) + [
        "format-load"
    ]
    assert all(Path(path).read_bytes() == content for path, content in snapshot.items())
    if folder:
        submitted = Path(fake.calls[-1][8])
        assert (
            submitted.read_bytes()
            == (source / "XDTOPackages" / model.metadata_name / "Ext" / "Package.bin").read_bytes()
        )
    assert all(not Path(call[6]).exists() for call in fake.calls)
    report = json.loads(next(adapter.RUNS.rglob("report.json")).read_text(encoding="utf-8"))
    assert report["base_checked"] and report["status"] == "OK" and report["losses"] == []


@pytest.mark.parametrize(
    "loss", ["type", "property", "key", "table", "row", "enumeration", "bounds"]
)
def test_format_losses_are_structural(loss: str, tmp_path: Path) -> None:
    root = etree.fromstring(format_xsd().encode())
    paths = {
        "type": './/*[@name="Item"]',
        "property": './/*[@name="Rows"]',
        "key": './/*[@name="ItemKey"]',
        "table": './/*[@name="ItemRows"]',
        "row": './/*[@name="Amount"]',
        "enumeration": './/*[@value="Green"]',
        "bounds": './/*[@name="Row"]',
    }
    node = root.find(paths[loss])
    assert node is not None
    if loss == "bounds":
        node.set("maxOccurs", "1")
    else:
        parent = node.getparent()
        assert parent is not None
        parent.remove(node)
    expected, returned = tmp_path / "expected.xsd", tmp_path / "returned.xsd"
    expected.write_text(format_xsd(), encoding="utf-8")
    returned.write_bytes(etree.tostring(root))
    report = adapter.compare_format(sample_model(), expected, returned)
    assert report["status"] == "ПОТЕРИ" and report["losses"]
    if loss in ("key", "table"):
        assert any(item["role"] == loss for item in report["losses"])


def test_format_dry_run_has_no_base_or_files(
    isolated: tuple[Path, FakeCscript],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, fake = isolated
    assert adapter.main(["format-load", str(DATA / "writer/format-package.json"), "--dry-run"]) == 0
    assert not fake.calls and not adapter.RUNS.exists()
    output = capsys.readouterr().out
    assert "ПЛАН" in output and "внешние типы и потери не проверены" in output


def test_format_empty_returned_is_loss_and_prefix_changes_are_equal(tmp_path: Path) -> None:
    expected, returned = tmp_path / "expected.xsd", tmp_path / "returned.xsd"
    expected.write_text(format_xsd(), encoding="utf-8")
    returned.write_text(format_xsd().replace("tns", "other").replace("xs", "xsd"), encoding="utf-8")
    assert adapter.compare_format(sample_model(), expected, returned)["status"] == "OK"
    returned.write_text(
        f'<xs:schema xmlns:xs="{adapter.XS}" targetNamespace="{OWN}"/>', encoding="utf-8"
    )
    assert adapter.compare_format(sample_model(), expected, returned)["status"] == "ПОТЕРИ"


def test_format_base_type_loss(tmp_path: Path) -> None:
    expected, returned = tmp_path / "expected.xsd", tmp_path / "returned.xsd"
    text = (
        format_xsd()
        .replace(
            '<xs:complexType name="Item"><xs:sequence>',
            '<xs:complexType name="Item"><xs:complexContent>'
            '<xs:extension base="tns:ItemKey"><xs:sequence>',
        )
        .replace(
            "</xs:sequence></xs:complexType>",
            "</xs:sequence></xs:extension></xs:complexContent></xs:complexType>",
            1,
        )
    )
    expected.write_text(text, encoding="utf-8")
    returned.write_text(format_xsd(), encoding="utf-8")
    report = adapter.compare_format(sample_model(), expected, returned)
    assert report["status"] == "ПОТЕРИ"
    assert any(item["address"].endswith("/base") for item in report["losses"])


@pytest.mark.parametrize("error", [False, True])
def test_format_exit_codes_and_escaped_exception(
    error: bool,
    isolated: tuple[Path, FakeCscript],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base, _ = isolated
    source = tmp_path / "package.json"
    source.write_text(json.dumps(format_package_data(sample_model())), encoding="utf-8")
    schema = tmp_path / "base.xsd"
    schema.write_text(
        f'<xs:schema xmlns:xs="{adapter.XS}" targetNamespace="{BASE}"/>', encoding="utf-8"
    )
    secret = 'synthetic-password-"secret'
    monkeypatch.setenv("KD3_PASSWORD", secret)
    detail = "Ошибка базы\tстрока\r\nпуть\\файл " + secret if error else ""
    fake = FormatCscript([base], format_xsd().replace('value="Green"', 'value="Blue"'), detail)
    monkeypatch.setattr(adapter.subprocess, "run", fake)
    assert adapter.main(["format-load", str(source), "--base-xsd", str(schema)]) == (
        1 if error else 2
    )
    output = capsys.readouterr().out
    assert secret not in output
    assert "ИТОГ " + ("ОШИБКА" if error else "ПОТЕРИ") in output
    report_file = next(adapter.RUNS.rglob("report.json"))
    assert secret not in report_file.read_text(encoding="utf-8")
    if error:
        assert "Ошибка базы" in output and "<скрыто>" in output


def test_format_bad_input_never_connects(
    isolated: tuple[Path, FakeCscript],
    tmp_path: Path,
) -> None:
    _, fake = isolated
    source = tmp_path / "invalid.json"
    source.write_text(
        '{"base_namespace":"urn:base","base_version":"1.0","types":[]}', encoding="utf-8"
    )
    assert adapter.main(["format-load", str(source), "--dry-run"]) == 1
    assert not fake.calls and not adapter.RUNS.exists()
