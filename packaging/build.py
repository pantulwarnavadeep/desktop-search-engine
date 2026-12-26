# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Build the Windows installer: dist/deskfind-setup-<version>.exe

    python packaging/build.py                  # everything
    python packaging/build.py --no-installer   # only the dist/deskfind folder (portable)

Steps: icon -> PyInstaller folder (tray app + CLI + the search and speech models) -> smoke
test of the built exe on demo files -> Inno Setup. Needs: pyinstaller (pip) and Inno Setup 6,
plus both ONNX models on this machine (`deskfind model status`, `deskfind voice status`).
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HERE = ROOT / "packaging"
BUILD = ROOT / "build"
DIST = ROOT / "dist"
sys.path.insert(0, str(ROOT))


def step(text: str) -> None:
    print(f"\n== {text}", flush=True)


def make_icon(out: Path) -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PIL import Image
    from PySide6.QtCore import QBuffer, QIODevice
    from PySide6.QtWidgets import QApplication

    from deskfind.tray import icon_pixmap

    _app = QApplication.instance() or QApplication([])
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    icon_pixmap(256, tile=True).save(buf, "PNG")
    png = out.with_suffix(".png")
    png.write_bytes(bytes(buf.data()))
    Image.open(png).save(out, sizes=[(s, s) for s in (16, 20, 24, 32, 40, 48, 64, 128, 256)])


def version_file(version: str, out: Path) -> None:
    nums = tuple(int(x) for x in (version.split(".") + ["0"] * 4)[:4])
    out.write_text(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={nums}, prodvers={nums}, mask=0x3f, flags=0x0, OS=0x40004,
                    fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'Navadeep Pantulwar'),
      StringStruct('FileDescription', 'deskfind'),
      StringStruct('FileVersion', '{version}'),
      StringStruct('LegalCopyright', 'Copyright (C) 2026 Navadeep Pantulwar. AGPL-3.0-or-later'),
      StringStruct('ProductName', 'deskfind'),
      StringStruct('ProductVersion', '{version}')])]),
        VarFileInfo([VarStruct('Translation', [1033, 1200])])])
""", encoding="utf-8")


def find_iscc() -> Path | None:
    candidates = [shutil.which("ISCC.exe") or "",
                  os.path.expandvars(r"%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"),
                  r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe", r"C:\Program Files\Inno Setup 6\ISCC.exe"]
    return next((Path(c) for c in candidates if c and Path(c).exists()), None)


def folder_mb(path: Path) -> float:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file()) / 2**20


def make_scan(out: Path) -> None:
    """A PDF that is only a picture of printed text, like a phone scan."""
    import pymupdf

    src = pymupdf.open()
    page = src.new_page()
    page.insert_text((72, 120), "Hydrology field report", fontsize=26)
    page.insert_text((72, 170), "Zebrafish tank water quality, week 3", fontsize=18)
    pix = page.get_pixmap(dpi=200)
    doc = pymupdf.open()
    doc.new_page(width=page.rect.width, height=page.rect.height).insert_image(page.rect, pixmap=pix)
    doc.save(out)


def say(text: str, out: Path) -> Path:
    """Windows' built-in offline voice speaking `text` into a 16 kHz WAV file."""
    script = ("Add-Type -AssemblyName System.Speech; "
              "$f = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo 16000, "
              "([System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen), "
              "([System.Speech.AudioFormat.AudioChannel]::Mono); "
              "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
              f"$s.SetOutputToWaveFile('{out}', $f); $s.Speak('{text}'); $s.Dispose()")
    subprocess.run(["powershell", "-NoProfile", "-Command", script], check=True, timeout=60)
    return out


def smoke_test(app_dir: Path) -> None:
    """The built CLI must index demo files with the bundled model and find the lab manual."""
    exe = app_dir / "deskfind.exe"
    env = {k: v for k, v in os.environ.items() if not k.startswith("DESKFIND_")}
    env.update(PYTHONIOENCODING="utf-8", HF_HUB_OFFLINE="1", PYTHONPATH="")
    with tempfile.TemporaryDirectory(prefix="deskfind-smoke-") as tmp:
        db, corpus = Path(tmp) / "index.db", Path(tmp) / "corpus"

        def run(*args: str) -> str:
            t = time.time()
            out = subprocess.run([str(exe), "--db", str(db), *args], env=env, capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=600)
            text = out.stdout + out.stderr
            print(f"   deskfind {' '.join(args[:2])}: exit {out.returncode} in {time.time() - t:.1f}s")
            if out.returncode:
                raise SystemExit(f"smoke test failed:\n{text}")
            return text

        run("demo", str(corpus))
        make_scan(corpus / "scan_0042.pdf")
        run("index", str(corpus))
        model = run("model", "status")
        if "_internal" not in model:
            raise SystemExit(f"the built app is not using its bundled model:\n{model}")
        answer = run("ask", "the last lab manual I saved in nov")
        if "Lab_Manual" not in answer:
            raise SystemExit(f"the built app did not find the lab manual:\n{answer}")
        answer = run("ask", "hydrology zebrafish report")                # only readable through Windows OCR
        if "scan_0042.pdf" not in answer:
            raise SystemExit(f"Windows OCR did not work in the built app:\n{answer}")
        spoken = say("find the last lab manual I saved in November", Path(tmp) / "spoken.wav")
        heard = run("voice", "transcribe", str(spoken))
        if "Query:   find the last lab manual I saved in November" not in heard:
            raise SystemExit(f"voice input did not work in the built app:\n{heard}")
        status = run("voice", "status")
        if "_internal" not in status or "ready" not in status:
            raise SystemExit(f"the built app is not using its bundled speech model:\n{status}")
        app = subprocess.run([str(app_dir / "deskfind-app.exe"), "--db", str(db), "tray", "--quit"], env=env,
                             timeout=60)                                  # Qt loads; nothing running -> 1
        err = db.with_name("watch.err")
        if app.returncode != 1 or (err.exists() and err.read_text(errors="replace").strip()):
            raise SystemExit(f"the tray app did not start cleanly (exit {app.returncode}):\n"
                             f"{err.read_text(errors='replace') if err.exists() else ''}")
        first_launch(app_dir, Path(tmp) / "never-used" / "index.db", env)
    print("   indexed demo files, found the lab manual and an OCR-only scan, understood a spoken question,\n"
          "   tray app loads, bundled models used, first launch on a PC that never ran deskfind works")


def first_launch(app_dir: Path, db: Path, env: dict) -> None:
    """Start the tray app like a new PC does: its index folder does not exist yet (v0.1.0 crashed here).

    Drawn off-screen, so nothing appears on this desktop; then it is asked to quit."""
    env = dict(env, QT_QPA_PLATFORM="offscreen")
    tray = [str(app_dir / "deskfind-app.exe"), "--db", str(db), "tray"]
    app = subprocess.Popen(tray + ["--background", "--delay", "0"], env=env)
    log, err = db.with_name("watch.log"), db.with_name("watch.err")
    deadline = time.time() + 60
    while app.poll() is None and time.time() < deadline:
        if log.exists() and "tray started" in log.read_text(errors="replace"):
            break
        time.sleep(0.5)
    running = app.poll() is None
    subprocess.run(tray + ["--quit"], env=env, timeout=60)
    try:
        code = app.wait(30)
    except subprocess.TimeoutExpired:
        app.kill()
        code = "did not quit"
    errors = err.read_text(errors="replace").strip() if err.exists() else ""
    if not running or code != 0 or errors:
        raise SystemExit(f"first launch on a new PC failed (exit {code}):\n{errors}\n"
                         f"{log.read_text(errors='replace') if log.exists() else 'no log written'}")
    print("   first launch with no index folder: started and quit cleanly")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--no-installer", action="store_true", help="stop after the portable folder")
    parser.add_argument("--no-test", action="store_true", help="skip the smoke test of the built exe")
    args = parser.parse_args()

    from deskfind import __version__
    from deskfind.embedder import model_dir, model_ready
    from deskfind.voice import voice_dir, voice_ready

    if not model_ready():
        print("The search model is not on this machine yet. Run:  python -m deskfind model convert")
        return 1
    if not voice_ready():
        print("The speech model is not on this machine yet. Run:  python -m deskfind voice convert")
        return 1
    BUILD.mkdir(exist_ok=True)
    started = time.time()

    step("icon and version info")
    icon, version_txt = BUILD / "deskfind.ico", BUILD / "version.txt"
    make_icon(icon)
    version_file(__version__, version_txt)

    step("PyInstaller (a few minutes)")
    env = dict(os.environ, DESKFIND_BUNDLE_MODEL=str(model_dir()), DESKFIND_BUNDLE_VOICE=str(voice_dir()),
               DESKFIND_ICON=str(icon),
               DESKFIND_VERSION_FILE=str(version_txt))
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--log-level", "WARN",
                    "--distpath", str(DIST), "--workpath", str(BUILD / "pyinstaller"), str(HERE / "deskfind.spec")],
                   env=env, check=True)
    app_dir = DIST / "deskfind"
    print(f"   {app_dir}: {folder_mb(app_dir):.0f} MB")

    unwanted = [n for n in ("torch", "transformers", "sentence_transformers") if (app_dir / "_internal" / n).exists()]
    if unwanted:
        raise SystemExit(f"left out on purpose but bundled anyway: {unwanted}")

    if not args.no_test:
        step("smoke test of the built app")
        smoke_test(app_dir)

    if not args.no_installer:
        step("Inno Setup")
        iscc = find_iscc()
        if not iscc:
            print("Inno Setup 6 not found (https://jrsoftware.org/isinfo.php); the portable folder is ready.")
            return 1
        subprocess.run([str(iscc), "/Q", f"/DAppVersion={__version__}", f"/DSourceDir={app_dir}",
                        f"/DOutputDir={DIST}", f"/DIconFile={icon}", str(HERE / "deskfind.iss")], check=True)
        setup = DIST / f"deskfind-setup-{__version__}.exe"
        print(f"   {setup}: {setup.stat().st_size / 2**20:.0f} MB")
    print(f"\nDone in {(time.time() - started) / 60:.1f} min.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
