"""
Reproduce behaviour of the ORIGINAL PicCull (commit d720430) on synthetic
fixtures, without modifying it.

The baseline script builds its window and calls mainloop() at import time,
so this harness exec()s the original source with two seams patched:
  * tkinter.filedialog.askdirectory -> returns a synthetic temp directory
    (or "" to simulate pressing Cancel);
  * customtkinter.CTk.mainloop -> runs one scripted scenario, then exits.

Only temporary directories containing generated shape images are used.

Usage:  python tools/baseline_probe.py <path-to-baseline-piccull.py> [scenario]
"""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import traceback
import tkinter.filedialog

import customtkinter as ctk

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tests"))
import synthetic  # noqa: E402

SCENARIOS = {}


def scenario(fn):
    SCENARIOS[fn.__name__] = fn
    return fn


def listing(d):
    out = {}
    for root, _dirs, files in os.walk(d):
        for f in sorted(files):
            out[os.path.relpath(os.path.join(root, f), d)] = os.path.getsize(os.path.join(root, f))
    return out


def shown(app):
    """Which file name the preview label is actually displaying (if any)."""
    img = getattr(app.img_label, "image", None)
    return getattr(img, "_piccull_probe_src", None)


def call(app, method, *args):
    try:
        getattr(app, method)(*args)
        return "ok"
    except Exception as exc:  # record, do not hide
        return f"{type(exc).__name__}: {exc}"


@scenario
def cancel_dialog_desyncs_cull_target(app, tmp, pick):
    synthetic.make_set(tmp, 4)
    pick(tmp)
    app.open_directory()
    app.next_image(); app.next_image()
    before = {"index": app.index, "displayed": shown(app), "status": app.status_var.get()}
    pick("")  # user presses Cancel in the folder dialog
    app.open_directory()
    after_cancel = {"index": app.index, "displayed": shown(app), "status": app.status_var.get()}
    res = call(app, "cull_image")
    return {"before": before, "after_cancel": after_cancel, "cull": res, "files": listing(tmp)}


@scenario
def empty_folder_redirects_culls(app, tmp, pick):
    a = os.path.join(tmp, "A"); b = os.path.join(tmp, "B_empty")
    synthetic.make_set(a, 3); os.makedirs(b)
    pick(a); app.open_directory()
    pick(b); app.open_directory()
    status = app.status_var.get()
    res = call(app, "cull_image")
    return {"status_after_empty_load": status, "culled_dir": app.culled_dir, "cull": res, "files": listing(tmp)}


@scenario
def cull_last_image(app, tmp, pick):
    synthetic.make_set(tmp, 3)
    pick(tmp); app.open_directory()
    app.next_image(); app.next_image()
    res = call(app, "cull_image")
    return {"cull": res, "index": app.index, "remaining": len(app.image_paths),
            "status": app.status_var.get(), "prev_state": app.btn_prev.cget("state"),
            "cull_state": app.btn_cull.cget("state")}


@scenario
def corrupt_file_keeps_old_preview(app, tmp, pick):
    synthetic.make_set(tmp, 1)
    synthetic.write_not_an_image(os.path.join(tmp, "02_not_really.png"))
    pick(tmp); app.open_directory()
    first = sorted(app.image_paths)
    app.image_paths[:] = first  # make the order deterministic for the probe
    app.index = 0; app.show_image()
    res = call(app, "next_image")
    return {"next": res, "index": app.index, "current_path": os.path.basename(app.image_paths[app.index]),
            "displayed": shown(app), "status": app.status_var.get()}


@scenario
def truncated_png(app, tmp, pick):
    synthetic.write_truncated_png(os.path.join(tmp, "01_truncated.png"))
    pick(tmp)
    res = call(app, "open_directory")
    return {"open_directory": res, "status": app.status_var.get()}


@scenario
def huge_png(app, tmp, pick):
    synthetic.write_huge_header_png(os.path.join(tmp, "01_huge.png"))
    pick(tmp)
    res = call(app, "open_directory")
    return {"open_directory": res, "status": app.status_var.get()}


@scenario
def name_collision_in_culled(app, tmp, pick):
    synthetic.make_set(tmp, 2)
    os.makedirs(os.path.join(tmp, "pic-culled"))
    synthetic.draw_shape((0, 0, 0), "square").save(os.path.join(tmp, "pic-culled", "01_red_circle.png"))
    pick(tmp); app.open_directory()
    app.image_paths.sort(); app.index = 0
    res = call(app, "cull_image")
    return {"cull": res, "files": listing(tmp)}


@scenario
def rebinding_keeps_old_key(app, tmp, pick):
    synthetic.make_set(tmp, 3)
    pick(tmp); app.open_directory()
    app.open_settings()
    app.keybindings_entries["cull_image"].delete(0, "end")
    app.keybindings_entries["cull_image"].insert(0, "<c>")
    app.apply_settings()
    old_still_bound = bool(app.master.bind("<Down>"))
    app.keybindings_entries["cull_image"].delete(0, "end")
    app.keybindings_entries["cull_image"].insert(0, "not a key")
    bad = call(app, "apply_settings")
    return {"<Down> still bound after rebinding cull to <c>": old_still_bound, "invalid binding": bad}


@scenario
def delete_mode_has_no_confirmation(app, tmp, pick):
    synthetic.make_set(tmp, 2)
    pick(tmp); app.open_directory()
    app.delete_on_cull.set(1)  # what ticking the Settings checkbox does
    res = call(app, "cull_image")
    return {"cull": res, "files": listing(tmp), "note": "no dialog was shown; file is permanently gone"}


def run(baseline_path, name):
    src = open(baseline_path, encoding="utf-8").read()
    picked = {"dir": ""}
    tkinter.filedialog.askdirectory = lambda **kw: picked["dir"]

    # Tag every CTkImage with its source file so we can tell what is on screen.
    import PIL.Image
    orig_open = PIL.Image.open

    def tagging_open(fp, *a, **kw):
        im = orig_open(fp, *a, **kw)
        im._probe_src = os.path.basename(str(fp))
        return im
    PIL.Image.open = tagging_open
    orig_ctkimage_init = ctk.CTkImage.__init__

    def ctkimage_init(self, light_image=None, *a, **kw):
        orig_ctkimage_init(self, light_image, *a, **kw)
        self._piccull_probe_src = getattr(light_image, "_probe_src", None)
    ctk.CTkImage.__init__ = ctkimage_init

    ns = {"__name__": "__main__", "__file__": baseline_path}
    result = {}

    def fake_mainloop(self, *a, **kw):
        app = ns["app"]
        tmp = tempfile.mkdtemp(prefix="piccull-probe-")
        try:
            self.update()
            result.update(SCENARIOS[name](app, tmp, lambda d: picked.__setitem__("dir", d)))
        except Exception:
            result["harness_error"] = traceback.format_exc()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            self.destroy()
    ctk.CTk.mainloop = fake_mainloop
    exec(compile(src, baseline_path, "exec"), ns)
    return result


if __name__ == "__main__":
    path = sys.argv[1]
    if len(sys.argv) > 2:
        print(json.dumps(run(path, sys.argv[2]), indent=2))
    else:
        for name in SCENARIOS:
            p = subprocess.run([sys.executable, __file__, path, name], capture_output=True, text=True, timeout=60)
            print(f"### {name}\n{p.stdout.strip() or p.stderr.strip()}\n")
