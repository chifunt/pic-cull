"""
The real command-line entrypoint, run as a separate process.

`python piccull.py FOLDER` is executed through runpy with only mainloop()
replaced by a short script that presses keys inside PicCull's own window
and then closes it.
"""

import json
import os
import subprocess
import sys
import textwrap

from conftest import ROOT, snapshot

SCRIPT = os.path.join(ROOT, "piccull.py")

DRIVER = textwrap.dedent("""
    import gc, json, os, runpy, sys
    import customtkinter as ctk

    def scripted_mainloop(root, *a, **k):
        app = next(o for o in gc.get_objects() if type(o).__name__ == "PicCull")
        app.wait_for_preview()
        report = {"title": root.title(), "shown": os.path.basename(app.displayed_path or ""),
                  "status": app.status_label.cget("text")}
        root.focus_force()
        for seq in KEYS:
            root.event_generate(seq)
            app.wait_for_preview()
        report["after_keys_shown"] = os.path.basename(app.displayed_path or "")
        report["after_keys_status"] = app.status_label.cget("text")
        print("REPORT " + json.dumps(report))
        app.close()

    ctk.CTk.mainloop = scripted_mainloop
    KEYS = sys.argv[2:]
    sys.argv = [%r, sys.argv[1]]
    runpy.run_path(%r, run_name="__main__")
""") % (SCRIPT, SCRIPT)


def run_entrypoint(folder, *keys):
    proc = subprocess.run([sys.executable, "-c", DRIVER, str(folder), *keys],
                          capture_output=True, text=True, timeout=60, cwd=ROOT)
    assert proc.returncode == 0, proc.stderr
    line = next(l for l in proc.stdout.splitlines() if l.startswith("REPORT "))
    return json.loads(line[len("REPORT "):])


def test_help_runs_without_opening_a_window():
    proc = subprocess.run([sys.executable, SCRIPT, "--help"], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0
    assert "folder of images to open at startup" in proc.stdout


def test_missing_folder_argument_fails_cleanly(tmp_path):
    proc = subprocess.run([sys.executable, SCRIPT, str(tmp_path / "nope")],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 2
    assert "not a folder" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_entrypoint_opens_folder_and_culls_with_keyboard(shapes):
    report = run_entrypoint(shapes, "<Key-Right>", "<Key-Down>")
    assert report["title"] == "PicCull — shapes"
    assert report["shown"] == "01_red_circle.png"
    assert report["after_keys_shown"] == "03_blue_triangle.png"
    assert "Moved 02_green_square.png to pic-culled" in report["after_keys_status"]
    assert sorted(snapshot(str(shapes))) == ["01_red_circle.png", "03_blue_triangle.png",
                                             "04_orange_diamond.png", "pic-culled/02_green_square.png"]


def test_entrypoint_cull_then_undo_round_trip(shapes):
    before = snapshot(str(shapes))
    undo = "<Command-Key-z>" if sys.platform == "darwin" else "<Control-Key-z>"
    report = run_entrypoint(shapes, "<Key-Down>", "<Key-Down>", undo, undo)
    assert report["after_keys_shown"] == "01_red_circle.png"
    after = snapshot(str(shapes))
    assert after == before
