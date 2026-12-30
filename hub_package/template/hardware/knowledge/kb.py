"""Hardware knowledge base: knowledge.json -> hardware/CLAUDE.md, plus the editing UI.

    python3 hardware/knowledge/kb.py build    # regenerate hardware/CLAUDE.md
    python3 hardware/knowledge/kb.py check    # fail if hardware/CLAUDE.md is out of date
    python3 hardware/knowledge/kb.py serve    # open the editor at http://127.0.0.1:8765

KB_READONLY=1 serves a read-only copy (the public one on murathanyildirim.com/bike-logger/hardware/, deployed by
hardware/knowledge/deploy.sh): nothing can be saved or rebuilt, and Claude's context shows hardware/CLAUDE.md only.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
DATA = HERE / "knowledge.json"
OUT = REPO / "hardware" / "CLAUDE.md"
UI = HERE / "ui"
PRINT = REPO / "hardware" / "print"
PARAMS = REPO / "hardware" / "cad" / "parameters.json"
PREVIEW = REPO / "hardware" / "cad" / "preview.py"
PREVIEW_DIR = REPO / "hardware" / "cad" / "out" / "preview"
PORT = int(os.environ.get("PORT", "8765"))  # the desktop app's preview may pick another port
READONLY = os.environ.get("KB_READONLY") == "1"

HEADER = (
    "# Hardware knowledge\n\n"
    "<!-- GENERATED from hardware/knowledge/knowledge.json by hardware/knowledge/kb.py. "
    "Do not edit by hand: edit the JSON (or run `python3 hardware/knowledge/kb.py serve`), then run `build`. -->\n\n"
    "Everything Claude needs to know about the physical build. For the software, see the root `CLAUDE.md`.\n"
)


def cell(text):
    return str(text).replace("|", "\\|").replace("\n", " ").strip()


def table(cols, rows):
    if not rows:
        return ["(none yet)", ""]
    out = ["| " + " | ".join(cell(c) for c in cols) + " |", "|" + "---|" * len(cols)]
    for row in rows:
        row = (list(row) + [""] * len(cols))[: len(cols)]
        out.append("| " + " | ".join(cell(c) for c in row) + " |")
    return out + [""]


def render_bike(s):
    """The bike section: frame geometry (drives the drawing on the Bike page) and where each part sits."""
    out = [f"Frame size: {s['size']}.\n", "Frame geometry (what the Bike page drawing is built from):\n"]
    out += table(["What", "Value", "Notes"], [[g["label"], f"{g['value']:g} {g['unit']}", g.get("help", "")] for g in s["geometry"]])
    keys = [g["key"] for g in s["geometry"] if all(g["key"] in v for v in s["sizes"].values())]
    label = {g["key"]: g["label"] for g in s["geometry"]}
    out += ["Geometry by frame size (high step):\n"]
    out += table(["What", *s["sizes"]], [[label[k], *(f"{v[k]:g}" for v in s["sizes"].values())] for k in keys])
    out += ["Where each part sits on the bike:\n"]
    out += table(["Part", "Where", "Status", "CAD model"],
                 [[m["label"], m["where"], m["status"], m.get("model") or "none"] for m in s["mounts"]])
    return out


def render(data):
    out = [HEADER]
    for s in data["sections"]:
        out.append(f"## {s['title']}\n")
        if s.get("intro"):
            out.append(s["intro"] + "\n")
        kind = s.get("type", "text")
        if kind == "table":
            out.extend(table(s["columns"], s["rows"]))
        elif kind == "bike":
            out.extend(render_bike(s))
        elif kind == "list":
            out.extend(f"- {item}" for item in s["items"])
            out.append("")
        else:
            out.append(s.get("text", "") + "\n")
    return "\n".join(out).rstrip() + "\n"


def load():
    return json.loads(DATA.read_text())


def save(data):
    DATA.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    OUT.write_text(render(data))


def context_files():
    """The files Claude reads for hardware work, in the order they load."""
    paths = [OUT] if READONLY else [REPO / "CLAUDE.md", OUT, *sorted((REPO / ".claude" / "skills").glob("*/SKILL.md"))]
    return [{"path": str(p.relative_to(REPO)), "text": p.read_text() if p.exists() else ""} for p in paths]


def save_params(body):
    """Write new values into parameters.json, keeping labels and help text. Rejects unknown keys and non-numbers."""
    doc = json.loads(PARAMS.read_text())
    known = {p["key"]: p for p in doc["parameters"]}
    for k, v in body["values"].items():
        if k not in known or isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ValueError(f"bad value for {k}")
        known[k]["value"] = v
    PARAMS.write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n")


def python():
    return next((p for p in (REPO / ".venv-cad" / "bin" / "python", REPO / ".venv" / "bin" / "python") if p.exists()), None)


BUILD_LOCK = threading.RLock()                 # one build at a time (preview and print files write the same folders)
STATUS = {"running": False, "ok": None, "log": "", "finished": 0.0}
AGAIN = threading.Event()                      # parameters were saved again while a build was running


def cad_models():
    """Read the project's build list afresh. Validate every script before running the first one."""
    models = json.loads(PARAMS.read_text(encoding="utf-8")).get("models", [])
    if not isinstance(models, list):
        raise ValueError("models must be a list in hardware/cad/parameters.json")
    scripts, previews = set(), set()
    for i, model in enumerate(models):
        script = model.get("script") if isinstance(model, dict) else None
        if not isinstance(script, str) or not re.fullmatch(r"[A-Za-z0-9_-]+\.py", script):
            raise ValueError(f"models[{i}]: expected a Python filename in hardware/cad")
        path = PARAMS.parent / script
        if path.is_symlink() or not path.is_file() or script in scripts:
            raise ValueError(f"models[{i}]: missing, linked or repeated script {script}")
        scripts.add(script)
        if "preview" in model:
            key = model["preview"]
            if not isinstance(key, str) or not key.isidentifier() or key in previews:
                raise ValueError(f"models[{i}]: invalid or repeated preview")
            previews.add(key)
    return models


def build_preview():
    """Regenerate the meshes the 3D view shows (hardware/cad/out/preview), from the saved parameters."""
    try:
        if not any("preview" in model for model in cad_models()):
            return {"ok": True, "log": "No component previews configured."}
    except (OSError, ValueError) as e:
        return {"ok": False, "log": str(e)}
    py = python()
    if py is None:
        return {"ok": False, "log": "No .venv-cad found. Run: python3 -m venv .venv-cad && .venv-cad/bin/pip install -r hardware/requirements.txt"}
    with BUILD_LOCK:
        r = subprocess.run([str(py), str(PREVIEW)], capture_output=True, text=True, timeout=600, check=False)
    return {"ok": r.returncode == 0, "log": (r.stdout + r.stderr).strip()[-3000:]}


def rebuild():
    with BUILD_LOCK:
        return _rebuild()


def _rebuild():
    """Run the project's CAD scripts and, if requested, build component previews."""
    try:
        models = cad_models()
    except (OSError, ValueError) as e:
        return {"ok": False, "log": str(e)}
    if not models:
        return {"ok": True, "log": "No CAD models configured."}
    py = python()
    if py is None:
        return {"ok": False, "log": "No .venv-cad found. Run: python3 -m venv .venv-cad && .venv-cad/bin/pip install -r hardware/requirements.txt"}
    logs, ok = [], True
    for model in models:
        script = PARAMS.parent / model["script"]
        r = subprocess.run([str(py), str(script), "--out", str(REPO / "hardware" / "print")], capture_output=True, text=True, timeout=600, check=False)
        ok = ok and r.returncode == 0
        logs.append(f"== {script.name}\n" + (r.stdout + r.stderr).strip())
        if not ok:
            break
    if ok and any("preview" in model for model in models):
        pv = build_preview()
        ok = pv["ok"]
        logs.append("== preview.py\n" + pv["log"])
    return {"ok": ok, "log": "\n".join(logs)[-3000:]}


def rebuild_in_background():
    """After parameters are saved: regenerate every STEP/STL/3MF in the background. Saving again meanwhile queues one more run."""
    if STATUS["running"]:
        AGAIN.set()
        return
    STATUS.update(running=True, ok=None, log="")

    def work():
        while True:
            AGAIN.clear()
            r = rebuild()
            if not AGAIN.is_set():
                STATUS.update(running=False, ok=r["ok"], log=r["log"], finished=time.time())
                return
    threading.Thread(target=work, daemon=True).start()


MODEL_APPS = {
    "bambu": ("BambuStudio", (".3mf", ".stl")),
    "orca": ("OrcaSlicer", (".3mf", ".stl")),
    "prusa": ("PrusaSlicer", (".3mf", ".stl")),
    "freecad": ("FreeCAD", (".step", ".stl")),
}


LINUX_COMMANDS = {
    "bambu": ("bambu-studio", "BambuStudio"),
    "orca": ("orca-slicer", "OrcaSlicer"),
    "prusa": ("prusa-slicer",),
    "freecad": ("freecad", "FreeCAD"),
}
WINDOWS_APPS = {
    "bambu": ("Bambu Studio/bambu-studio.exe",),
    "orca": ("OrcaSlicer/orca-slicer.exe",),
    "prusa": ("Prusa3D/PrusaSlicer/prusa-slicer.exe", "PrusaSlicer/prusa-slicer.exe"),
    "freecad": ("FreeCAD*/bin/FreeCAD.exe",),
}


def windows_executable(app):
    """Look in normal install folders first, then on PATH for portable installs."""
    for folder in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        root = Path(os.environ.get(folder, ""))
        if not root.is_absolute():
            continue
        if folder == "LOCALAPPDATA":
            root = root / "Programs"
        for pattern in WINDOWS_APPS[app]:
            for path in root.glob(pattern):
                if path.is_file():
                    return str(path)
    filename = Path(WINDOWS_APPS[app][0]).name
    for folder in os.get_exec_path():
        path = Path(folder) / filename
        if path.is_absolute() and path.is_file():
            return str(path)
    return None


def open_model(name, app):
    """Open a finished print in an allowlisted desktop app."""
    if app not in MODEL_APPS:
        raise ValueError("unknown 3D app")
    root = PRINT.resolve()
    stl = (root / Path(name).name).resolve()
    if stl.parent != root or stl.suffix != ".stl" or not stl.is_file():
        raise ValueError("unknown model")

    application, formats = MODEL_APPS[app]
    candidates = (stl.with_suffix(suffix).resolve() for suffix in formats)
    target = next((path for path in candidates if path.parent == root and path.is_file()), stl)
    error = f"Could not open {application}. "
    if sys.platform == "darwin":
        result = subprocess.run(["open", "-a", application, str(target)], capture_output=True, text=True, check=False)
        if result.returncode:
            raise ValueError(error + (result.stderr.strip() or "Check that the app is installed."))
        return {"opened": target.name}
    if sys.platform == "linux":
        paths = (shutil.which(command) for command in LINUX_COMMANDS[app])
        executable = next((path for path in paths if path), None)
    elif sys.platform == "win32":
        executable = windows_executable(app)
    else:
        raise ValueError("Opening 3D apps requires macOS, Linux or Windows. Open the file from hardware/print instead.")
    if not executable:
        raise ValueError(error + "Check that the app is installed and on PATH.")
    try:
        process = subprocess.Popen([executable, str(target)])
    except OSError as exc:
        raise ValueError(error + str(exc)) from exc
    # Let the editor reply without waiting for the user to close the app.
    threading.Thread(target=process.wait, daemon=True).start()
    return {"opened": target.name}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, body, ctype="application/json", status=200):
        body = body if isinstance(body, bytes) else body.encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/config":
            return self.send(json.dumps({"readonly": READONLY}))
        if self.path == "/api/knowledge":
            return self.send(DATA.read_bytes())
        if self.path == "/api/parameters":
            return self.send(PARAMS.read_bytes())
        if self.path == "/api/rebuild/status":
            return self.send(json.dumps(STATUS))
        if self.path.startswith("/api/preview/"):
            key = self.path.rsplit("/", 1)[1]
            f = (PREVIEW_DIR / (key + ".json")).resolve()
            try:
                listed = any(model.get("preview") == key for model in cad_models())
            except (OSError, ValueError) as e:
                return self.send(json.dumps({"error": str(e)}), status=400)
            if not listed or f.parent != PREVIEW_DIR.resolve() or not f.is_file():
                return self.send(json.dumps({"error": "not built yet"}), status=404)
            return self.send(f.read_bytes())
        if self.path == "/api/models":
            return self.send(json.dumps([{"name": p.name, "mtime": p.stat().st_mtime, "size": p.stat().st_size}
                                         for p in sorted(PRINT.glob("*.stl"))]))
        if self.path.startswith("/stl/"):
            f = (PRINT / self.path[5:].split("?")[0]).resolve()
            if f.parent != PRINT.resolve() or f.suffix != ".stl" or not f.is_file():
                return self.send("not found", "text/plain", 404)
            return self.send(f.read_bytes(), "model/stl")
        if self.path == "/api/context":
            return self.send(json.dumps(context_files()))
        name = "index.html" if self.path == "/" else self.path.lstrip("/")
        f = (UI / name).resolve()
        if f.parent != UI or not f.is_file():
            return self.send("not found", "text/plain", 404)
        ctype = {".html": "text/html", ".js": "text/javascript", ".css": "text/css"}.get(f.suffix, "text/plain")
        self.send(f.read_bytes(), ctype + "; charset=utf-8")

    def do_POST(self):
        # Read the body before answering, also when refusing: closing on unread data resets the connection and the
        # browser never sees the answer.
        try:
            size = int(self.headers.get("Content-Length", 0))
        except ValueError:
            size = -1
        if not 0 <= size <= 5_000_000:
            return self.send(json.dumps({"error": "request too large"}), status=400)
        body = self.rfile.read(size)
        if READONLY and self.path != "/api/render":  # rendering the preview changes nothing
            return self.send(json.dumps({"error": "This is a read-only copy: edit in the local editor"}), status=403)
        # Reject cross-site posts: only the page we serve may write.
        if not READONLY and self.headers.get("Origin") not in (None, f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"):
            return self.send("forbidden", "text/plain", 403)
        if self.path == "/api/rebuild":
            return self.send(json.dumps(rebuild()))
        if self.path == "/api/preview/build":
            return self.send(json.dumps(build_preview()))
        try:
            data = json.loads(body)
            if self.path in ("/api/open-model", "/api/open-in-studio"):
                app = "bambu" if self.path == "/api/open-in-studio" else data["app"]
                return self.send(json.dumps(open_model(data["name"], app)))
            if self.path == "/api/parameters":
                save_params(data)
                rebuild_in_background()
                return self.send(json.dumps({"saved": str(PARAMS.relative_to(REPO))}))
            text = render(data)
        except (ValueError, KeyError, TypeError) as e:
            return self.send(json.dumps({"error": str(e)}), status=400)
        if self.path == "/api/render":
            return self.send(json.dumps({"markdown": text}))
        if self.path == "/api/save":
            save(data)
            return self.send(json.dumps({"saved": str(OUT.relative_to(REPO)), "chars": len(text)}))
        self.send("not found", "text/plain", 404)


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "build"
    if cmd == "build":
        save(load())
        print(f"wrote {OUT.relative_to(REPO)}")
    elif cmd == "check":
        if not OUT.exists() or OUT.read_text() != render(load()):
            sys.exit("hardware/CLAUDE.md is out of date: run `python3 hardware/knowledge/kb.py build`")
        print("hardware/CLAUDE.md is up to date")
    elif cmd == "serve":
        try:
            server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
        except OSError:
            sys.exit(f"Port {PORT} is busy: the editor may already be running at http://127.0.0.1:{PORT}")
        print(f"Knowledge editor: http://127.0.0.1:{PORT}  (Ctrl+C to stop)")
        server.serve_forever()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
