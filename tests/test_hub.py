"""Tests for Hardware Knowledge Hub. Standard library only:

    python3 -m unittest discover -s tests -v
"""
import csv
import http.client
import importlib.util
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "hub_package" / "template"
sys.path.insert(0, str(ROOT))

import hub_package  # noqa: E402

WORK = None      # a temporary directory for the whole run
PROJECT = None   # a fresh project created by `hardware-knowledge-hub init`
kb = None        # that project's kb.py, so tests never write into the repository


def setUpModule():
    global WORK, PROJECT, kb
    WORK = Path(tempfile.mkdtemp(prefix="hub-test-")).resolve()
    PROJECT = WORK / "project"
    with mock.patch.object(sys, "argv", ["hardware-knowledge-hub", "init", str(PROJECT)]), \
            mock.patch("builtins.print"):
        hub_package.main()
    spec = importlib.util.spec_from_file_location("project_kb", PROJECT / "hardware" / "knowledge" / "kb.py")
    kb = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(kb)


def tearDownModule():
    shutil.rmtree(WORK, ignore_errors=True)


class InitTest(unittest.TestCase):
    def test_new_project_has_notes_editor_and_prints(self):
        for path in ("AGENTS.md", "CLAUDE.md", "hardware/CLAUDE.md", "hardware/knowledge/knowledge.json",
                     "hardware/knowledge/ui/index.html", "hardware/cad/parameters.json"):
            self.assertTrue((PROJECT / path).is_file(), path)
        self.assertTrue(list((PROJECT / "hardware" / "print").glob("*.stl")))

    def test_refuses_an_existing_directory(self):
        with mock.patch.object(sys, "argv", ["hardware-knowledge-hub", "init", str(PROJECT)]), \
                mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            hub_package.main()

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_node_cli_creates_the_same_project(self):
        target = WORK / "from-node"
        subprocess.run(["node", str(ROOT / "cli.cjs"), "init", str(target)], check=True, capture_output=True)
        self.assertEqual((target / "hardware" / "knowledge" / "knowledge.json").read_bytes(),
                         (TEMPLATE / "hardware" / "knowledge" / "knowledge.json").read_bytes())


class RenderTest(unittest.TestCase):
    def test_table_escapes_pipes_and_pads_short_rows(self):
        lines = kb.table(["Part", "Note"], [["a|b", "two\nlines"], ["only one"]])
        self.assertEqual(lines[0], "| Part | Note |")
        self.assertEqual(lines[2], "| a\\|b | two lines |")
        self.assertEqual(lines[3], "| only one |  |")

    def test_empty_table_says_so(self):
        self.assertEqual(kb.table(["Part"], []), ["(none yet)", ""])

    def test_each_section_type(self):
        text = kb.render({"sections": [
            {"title": "Rules", "type": "list", "items": ["first", "second"]},
            {"title": "Parts", "type": "table", "intro": "On hand.", "columns": ["Part"], "rows": [["Pi 5"]]},
            {"title": "Open questions", "text": "None."},
        ]})
        self.assertTrue(text.startswith("# Hardware knowledge\n"))
        self.assertIn("## Rules\n\n- first\n- second\n", text)
        self.assertIn("## Parts\n\nOn hand.\n\n| Part |\n|---|\n| Pi 5 |\n", text)
        self.assertTrue(text.endswith("## Open questions\n\nNone.\n"))

    def test_generated_notes_match_the_data(self):
        """The same check as `kb.py check`: hardware/CLAUDE.md must be regenerated after editing the JSON."""
        self.assertEqual(kb.OUT.read_text(), kb.render(kb.load()))


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class CsvTest(unittest.TestCase):
    def export(self, section):
        # Load the real editor script, leaving its asynchronous page setup idle.
        script = """
const fs = require('node:fs');
const vm = require('node:vm');
const context = vm.createContext({
  document: {getElementById: () => ({})},
  window: {addEventListener() {}},
  fetch: () => new Promise(() => {}),
});
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
process.stdout.write(context.tableCsv(JSON.parse(fs.readFileSync(0, 'utf8'))));
"""
        result = subprocess.run(
            ["node", "-e", script, str(PROJECT / "hardware" / "knowledge" / "ui" / "app.js")],
            input=json.dumps(section).encode(), capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return list(csv.reader(io.StringIO(result.stdout.decode(), newline="")))

    def test_quotes_headers_and_cells(self):
        expected = [
            ["Part, name", 'Size "mm"', "Notes"],
            ['Bolt, M3', '3"', "first\nsecond"],
            ["Pi", "5", "one\rtwo\r\nthree"],
            ["传感器", "", "plain"],
        ]
        self.assertEqual(self.export({"columns": expected[0], "rows": expected[1:]}), expected)

    def test_keeps_column_count_and_empty_values(self):
        self.assertEqual(self.export({
            "columns": ["Part", "Count", "Note"],
            "rows": [["Bolt", 0, False], ["Nut"], [None, "", "ok", "not a column"]],
        }), [["Part", "Count", "Note"], ["Bolt", "0", "false"], ["Nut", "", ""], ["", "", "ok"]])

    def test_empty_table_has_headers(self):
        self.assertEqual(self.export({"columns": ["Part", "Count"], "rows": []}), [["Part", "Count"]])


class ParametersTest(unittest.TestCase):
    def setUp(self):
        self.before = kb.PARAMS.read_text()
        self.addCleanup(kb.PARAMS.write_text, self.before)
        self.key = json.loads(self.before)["parameters"][0]["key"]

    def test_saves_a_number_and_keeps_the_label(self):
        kb.save_params({"values": {self.key: 12.5}})
        first = json.loads(kb.PARAMS.read_text())["parameters"][0]
        self.assertEqual(first["value"], 12.5)
        self.assertEqual(first["label"], json.loads(self.before)["parameters"][0]["label"])

    def test_rejects_unknown_keys_and_non_numbers(self):
        for values in ({"no_such_dimension": 1}, {self.key: "12"}, {self.key: True}):
            with self.assertRaises(ValueError):
                kb.save_params({"values": values})
        self.assertEqual(kb.PARAMS.read_text(), self.before)


class ModelListTest(unittest.TestCase):
    def setUp(self):
        self.doc = json.loads(kb.PARAMS.read_text())
        self.addCleanup(kb.PARAMS.write_bytes, kb.PARAMS.read_bytes())

    def configure(self, models):
        kb.PARAMS.write_text(json.dumps({**self.doc, "models": models}))

    def demo(self, name):
        out = WORK / name
        subprocess.run([sys.executable, str(kb.HERE / "build_demo.py"), str(out)], check=True, capture_output=True)
        return {p.name for p in (out / "api" / "preview").iterdir()}

    def test_starter_project_keeps_all_six_previews_after_a_save(self):
        expected = {"box_v2", "tray", "camera_housing", "wheel_sensor", "ultrasonic_box", "rear_box"}
        kb.save_params({"values": {}})
        self.assertEqual({m["preview"] for m in kb.cad_models()}, expected)
        self.assertEqual(self.demo("all-models"), expected)

    def test_missing_preview_still_reports_the_model(self):
        self.configure([{"script": "enclosure.py", "preview": "tray"}])
        path = kb.PREVIEW_DIR / "tray.json"
        self.addCleanup(path.write_bytes, path.read_bytes())
        path.unlink()
        result = subprocess.run([sys.executable, str(kb.HERE / "build_demo.py"), str(WORK / "missing")],
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Missing: tray", result.stderr)

    def test_one_model_selects_its_script_and_only_its_preview(self):
        self.configure([{"script": "enclosure.py", "preview": "tray"}])
        with mock.patch.object(kb, "python", return_value=sys.executable), \
                mock.patch.object(kb.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
            self.assertTrue(kb.rebuild()["ok"])
        self.assertEqual([Path(c.args[0][1]).name for c in run.call_args_list], ["enclosure.py", "preview.py"])
        self.assertEqual(self.demo("one-model"), {"tray"})

    def test_script_without_component_preview(self):
        script = kb.PARAMS.parent / "bracket.py"
        script.write_text("import sys\nprint('bracket', sys.argv[1])\n")
        self.addCleanup(script.unlink)
        self.configure([{"script": script.name}])
        with mock.patch.object(kb, "python", return_value=sys.executable):
            result = kb.rebuild()
        self.assertTrue(result["ok"], result["log"])
        self.assertIn("bracket --out", result["log"])
        self.assertEqual(self.demo("script-only"), set())

    def test_no_models_needs_neither_cad_nor_preview_files(self):
        self.configure([])
        with mock.patch.object(kb, "python", return_value=None):
            self.assertTrue(kb.rebuild()["ok"])
            self.assertTrue(kb.build_preview()["ok"])
        self.assertEqual(self.demo("no-models"), set())
        out = WORK / "no-meshes"
        subprocess.run([sys.executable, str(kb.PREVIEW), "--out", str(out)], check=True, capture_output=True)
        self.assertEqual(list(out.glob("*.json")), [])

    def test_invalid_entries_stop_the_whole_build_before_any_script_runs(self):
        first = {"script": "box_v2.py", "preview": "box_v2"}
        with mock.patch.object(kb, "python", return_value=sys.executable), \
                mock.patch.object(kb.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
            for entry in (first, "bad", {}, {"script": "../knowledge/kb.py"}, {"script": "unknown.py"},
                          {"script": "parameters.json"}, {"script": "enclosure.py", "preview": "../tray"},
                          {"script": "enclosure.py", "preview": "box_v2"}):
                with self.subTest(entry=entry):
                    self.configure([first, entry])
                    result = kb.rebuild()
                    self.assertFalse(result["ok"])
                    self.assertIn("models", result["log"])
                    run.assert_not_called()


class OpenModelTest(unittest.TestCase):
    def open(self, name, app, returncode=0):
        done = mock.Mock(returncode=returncode, stderr="")
        with mock.patch.object(kb.sys, "platform", "darwin"), \
                mock.patch.object(kb.subprocess, "run", return_value=done) as run:
            return kb.open_model(name, app), run

    def test_slicers_get_the_plate_when_there_is_one(self):
        result, run = self.open("camera_plate.stl", "bambu")
        self.assertEqual(result, {"opened": "camera_plate.3mf"})
        self.assertEqual(run.call_args.args[0][:3], ["open", "-a", "BambuStudio"])

    def test_freecad_gets_the_step_file(self):
        self.assertEqual(self.open("camera_cap.stl", "freecad")[0], {"opened": "camera_cap.step"})

    def test_falls_back_to_the_stl(self):
        self.assertEqual(self.open("rear_box_lid.stl", "prusa")[0], {"opened": "rear_box_lid.stl"})

    def test_rejects_unknown_apps_and_files_outside_print(self):
        for name, app in (("camera_cap.stl", "calculator"), ("../knowledge/kb.py", "bambu"),
                          ("missing.stl", "bambu"), ("camera_cap.step", "bambu")):
            with self.assertRaises(ValueError):
                self.open(name, app)

    def test_reports_an_app_that_is_not_installed(self):
        with self.assertRaisesRegex(ValueError, "Could not open OrcaSlicer"):
            self.open("camera_cap.stl", "orca", returncode=1)

    def test_linux_uses_the_installed_slicer_and_plate(self):
        with mock.patch.object(kb.sys, "platform", "linux"), \
                mock.patch("shutil.which", return_value="/opt/bin/bambu-studio") as which, \
                mock.patch.object(kb.subprocess, "Popen") as launch:
            self.assertEqual(kb.open_model("camera_plate.stl", "bambu"), {"opened": "camera_plate.3mf"})
        which.assert_called_once_with("bambu-studio")
        launch.assert_called_once_with(["/opt/bin/bambu-studio", str(kb.PRINT / "camera_plate.3mf")])

    def test_windows_finds_apps_under_program_files(self):
        for app, relative, target in (
            ("freecad", "FreeCAD 1.0/bin/FreeCAD.exe", "camera_cap.step"),
            ("bambu", "Bambu Studio/bambu-studio.exe", "camera_cap.stl"),
            ("orca", "OrcaSlicer/orca-slicer.exe", "camera_cap.stl"),
            ("prusa", "Prusa3D/PrusaSlicer/prusa-slicer.exe", "camera_cap.stl"),
        ):
            with self.subTest(app=app), tempfile.TemporaryDirectory(dir=WORK) as root, \
                    mock.patch.object(kb.sys, "platform", "win32"), \
                    mock.patch.dict(kb.os.environ, {"ProgramFiles": root}, clear=True), \
                    mock.patch.object(kb.subprocess, "Popen") as launch:
                exe = Path(root) / relative
                exe.parent.mkdir(parents=True)
                exe.touch()
                self.assertEqual(kb.open_model("camera_cap.stl", app), {"opened": target})
                launch.assert_called_once_with([str(exe), str(kb.PRINT / target)])

    def test_windows_uses_only_absolute_path_entries_for_portable_installs(self):
        with tempfile.TemporaryDirectory(dir=WORK) as folder, \
                mock.patch.dict(kb.os.environ, {"PATH": folder}, clear=True):
            exe = Path(folder) / "bambu-studio.exe"
            exe.touch()
            self.assertEqual(kb.windows_executable("bambu"), str(exe))
            kb.os.environ["PATH"] = "."
            with mock.patch.object(Path, "is_file", return_value=True):
                self.assertIsNone(kb.windows_executable("bambu"))

    def test_missing_apps_and_invalid_requests_never_launch(self):
        with mock.patch.object(kb.sys, "platform", "linux"), mock.patch("shutil.which", return_value=None), \
                mock.patch.object(kb.subprocess, "Popen") as launch:
            with self.assertRaisesRegex(ValueError, "Could not open OrcaSlicer"):
                kb.open_model("camera_cap.stl", "orca")
            with self.assertRaisesRegex(ValueError, "unknown 3D app"):
                kb.open_model("camera_cap.stl", "calculator")
            with self.assertRaisesRegex(ValueError, "unknown model"):
                kb.open_model("../knowledge/kb.py", "bambu")
            launch.assert_not_called()

    def test_a_failed_launch_is_reported_to_the_editor(self):
        with mock.patch.object(kb.sys, "platform", "linux"), mock.patch("shutil.which", return_value="/bin/freecad"), \
                mock.patch.object(kb.subprocess, "Popen", side_effect=OSError("launch failed")), \
                self.assertRaisesRegex(ValueError, "Could not open FreeCAD"):
            kb.open_model("camera_cap.stl", "freecad")

    def test_other_systems_get_a_clear_message(self):
        with mock.patch.object(kb.sys, "platform", "other"), self.assertRaisesRegex(ValueError, "macOS"):
            kb.open_model("camera_cap.stl", "bambu")


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), kb.Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        patcher = mock.patch.object(kb, "PORT", self.port)
        patcher.start()
        self.addCleanup(patcher.stop)

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        payload = None if body is None else json.dumps(body)
        connection.request(method, path, payload, headers or {})
        response = connection.getresponse()
        return response.status, response.read()

    def test_preview_left_from_an_earlier_build_is_not_served(self):
        self.addCleanup(kb.PARAMS.write_bytes, kb.PARAMS.read_bytes())
        self.assertEqual(self.request("GET", "/api/preview/tray")[0], 200)
        kb.PARAMS.write_text(json.dumps({"parameters": [], "models": []}))
        self.assertEqual(self.request("GET", "/api/preview/tray")[0], 404)
        self.assertTrue((kb.PREVIEW_DIR / "tray.json").is_file())

    def test_serves_the_editor_and_the_data(self):
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"<title>Hardware knowledge</title>", page)
        status, data = self.request("GET", "/api/knowledge")
        self.assertEqual(json.loads(data), kb.load())
        status, models = self.request("GET", "/api/models")
        self.assertEqual({m["name"] for m in json.loads(models)}, {p.name for p in kb.PRINT.glob("*.stl")})

    def test_serves_only_its_own_files(self):
        for path in ("/../kb.py", "/stl/../knowledge/knowledge.json", "/stl/camera_cap.step",
                     "/api/preview/../../parameters", "/nothing.html"):
            self.assertEqual(self.request("GET", path)[0], 404, path)

    def test_render_previews_without_saving(self):
        before = kb.OUT.read_text()
        status, body = self.request("POST", "/api/render", {"sections": [{"title": "Draft", "text": "Not saved."}]})
        self.assertEqual(status, 200)
        self.assertIn("## Draft", json.loads(body)["markdown"])
        self.assertEqual(kb.OUT.read_text(), before)

    def test_save_writes_the_json_and_the_notes(self):
        original = kb.load()
        self.addCleanup(kb.save, original)
        edited = json.loads(json.dumps(original))
        edited["sections"].append({"title": "Added by a test", "text": "Hello."})
        status, _ = self.request("POST", "/api/save", edited)
        self.assertEqual(status, 200)
        self.assertEqual(kb.load(), edited)
        self.assertIn("## Added by a test", kb.OUT.read_text())

    def test_oversized_request_is_refused(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        connection.putrequest("POST", "/api/save")
        connection.putheader("Content-Length", "6000000")
        connection.endheaders()
        self.assertEqual(connection.getresponse().status, 400)

    def test_bad_data_is_a_400_not_a_crash(self):
        self.assertEqual(self.request("POST", "/api/save", {"sections": [{"type": "table"}]})[0], 400)

    def test_other_websites_cannot_write(self):
        status, _ = self.request("POST", "/api/save", kb.load(), {"Origin": "https://example.com"})
        self.assertEqual(status, 403)

    def test_read_only_copy_refuses_changes(self):
        with mock.patch.object(kb, "READONLY", True):
            self.assertEqual(self.request("POST", "/api/save", kb.load())[0], 403)
            self.assertEqual(self.request("POST", "/api/render", kb.load())[0], 200)
            self.assertEqual(json.loads(self.request("GET", "/api/config")[1]), {"readonly": True})


class DemoTest(unittest.TestCase):
    """docs/demo is the static copy GitHub Pages serves. It is built from the template and must not drift from it."""

    @classmethod
    def setUpClass(cls):
        cls.demo = WORK / "demo"
        subprocess.run([sys.executable, str(PROJECT / "hardware" / "knowledge" / "build_demo.py"), str(cls.demo)],
                       check=True, capture_output=True)

    def test_demo_is_read_only_and_complete(self):
        self.assertEqual(json.loads((self.demo / "api" / "config").read_text()), {"readonly": True})
        self.assertIn("Bike Logger demo", (self.demo / "index.html").read_text())
        models = {m["name"] for m in json.loads((self.demo / "api" / "models").read_text())}
        self.assertEqual(models, {p.name for p in (self.demo / "stl").iterdir()})

    def test_refuses_to_overwrite(self):
        result = subprocess.run([sys.executable, str(PROJECT / "hardware" / "knowledge" / "build_demo.py"),
                                 str(self.demo)], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("empty output directory", result.stderr)

    def test_committed_demo_matches_the_template(self):
        published = ROOT / "docs" / "demo"
        files = lambda base: {p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file()}  # noqa: E731
        self.assertEqual(files(published), files(self.demo), "rebuild docs/demo (see CONTRIBUTING.md)")
        stale = [name for name in sorted(files(published))
                 if name != "api/models"  # holds file times, which differ on every build
                 and (published / name).read_bytes() != (self.demo / name).read_bytes()]
        self.assertEqual(stale, [], "rebuild docs/demo (see CONTRIBUTING.md)")


class PackagingTest(unittest.TestCase):
    def test_pypi_and_npm_versions_agree(self):
        python = re.search(r'^version = "(.+)"$', (ROOT / "pyproject.toml").read_text(), re.M).group(1)
        node = json.loads((ROOT / "package.json").read_text())["version"]
        self.assertEqual(python, node)

    def test_template_has_no_caches_or_private_files(self):
        unwanted = [p.relative_to(TEMPLATE).as_posix() for p in TEMPLATE.rglob("*")
                    if p.name in ("__pycache__", ".DS_Store", ".env") or p.suffix == ".pyc"]
        self.assertEqual(unwanted, [])


if __name__ == "__main__":
    unittest.main()
