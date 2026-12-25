"""
Genuine window-only screenshots of PicCull (baseline and current) on
synthetic shape images, plus a frame sequence for a short silent video.

Safety:
  * Only windows owned by THIS process (matched by PID) are captured, using
    macOS `screencapture -l <window id>`; nothing else on screen is recorded.
  * The app is driven by calling its own methods / event_generate on its own
    widgets. No OS-level mouse or keyboard input is synthesized.
  * Images are generated into a fresh temporary folder and deleted afterwards.

Requires macOS and pyobjc-framework-Quartz (installed in the project venv).

Usage:
  python tools/capture_screens.py after  OUTDIR
  python tools/capture_screens.py before OUTDIR BASELINE_PICCULL_PY
"""

import os
import shutil
import subprocess
import sys
import tempfile
import time

import Quartz

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "tests"))
sys.path.insert(0, os.path.join(HERE, ".."))
import synthetic  # noqa: E402


def own_window_id(title_prefix):
    pid = os.getpid()
    for info in Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionAll, Quartz.kCGNullWindowID):
        if (info.get("kCGWindowOwnerPID") == pid and info.get("kCGWindowLayer") == 0
                and (info.get("kCGWindowName") or "").startswith(title_prefix)):
            return info["kCGWindowNumber"]
    return None


def capture(root, title_prefix, path):
    for _ in range(5):
        root.update()
        time.sleep(0.05)
    wid = own_window_id(title_prefix)
    if wid is None:
        raise RuntimeError(f"no window of this process titled {title_prefix!r}")
    subprocess.run(["screencapture", "-x", "-o", f"-l{wid}", path], check=True)
    print("captured", path)


def make_demo_folder():
    folder = os.path.join(tempfile.mkdtemp(prefix="piccull-demo-"), "demo-shapes")
    os.makedirs(folder)
    specs = [("01_red_circle.jpg", (220, 50, 50), "circle", (1600, 1200)),
             ("02_green_square.jpg", (40, 170, 80), "square", (1600, 1200)),
             ("03_blue_triangle.png", (50, 90, 210), "triangle", (1000, 1500)),
             ("04_orange_diamond.jpg", (240, 150, 30), "diamond", (1600, 1000))]
    for name, color, shape, size in specs:
        synthetic.draw_shape(color, shape, size).save(os.path.join(folder, name))
    synthetic.write_not_an_image(os.path.join(folder, "05_damaged.png"))
    synthetic.write_huge_header_png(os.path.join(folder, "06_enormous.png"))
    return folder


# --------------------------------------------------------------------------

def run_after(outdir):
    import customtkinter as ctk
    import piccull

    folder = make_demo_folder()
    frames = os.path.join(outdir, "frames")
    os.makedirs(frames, exist_ok=True)
    frame_no = [0]
    root = ctk.CTk()
    root.geometry("900x700+60+60")
    app = piccull.PicCull(root, confirm=lambda t, m: True, ask_directory=lambda d: "")
    shot = lambda name: capture(root, "PicCull", os.path.join(outdir, name))

    def frame(hold=1):
        root.update()
        p = os.path.join(frames, f"f{frame_no[0]:03d}.png")
        capture(root, "PicCull", p)
        for _ in range(hold - 1):
            frame_no[0] += 1
            shutil.copy(p, os.path.join(frames, f"f{frame_no[0]:03d}.png"))
        frame_no[0] += 1

    def step(action=None, hold=2):
        if action:
            action()
        app.wait_for_preview()
        frame(hold)

    try:
        root.update()
        shot("after_00_no_folder.png"); step(None, 2)
        app.open_directory(folder); app.wait_for_preview()
        shot("after_01_opened.png"); frame(3)
        step(app.next_image)
        step(app.cull_image, 3)
        shot("after_02_culled_moved.png")
        step(app.next_image)
        step(app.next_image, 3)
        shot("after_03_damaged_file.png")
        step(app.next_image, 3)
        shot("after_04_huge_file.png")
        step(app.cull_image)          # cull last image -> lands on new last
        shot("after_05_cull_last.png")
        step(app.undo_cull, 3)
        shot("after_06_undo.png")
        while app.session.current:
            step(app.cull_image, 1)
        frame(2)
        shot("after_07_all_culled.png")
        for _ in range(len(app.session.history)):
            step(app.undo_cull, 1)
        app.open_directory()          # dialog "cancelled": nothing changes
        app.wait_for_preview()
        frame(3)
        shot("after_08_cancel_open.png")
        app.apply_settings(delete_mode=True)
        app.wait_for_preview()
        frame(3)
        shot("after_09_delete_mode.png")
        app.apply_settings(delete_mode=False)
        app.open_settings()
        root.update()
        time.sleep(0.4)
        capture(root, "PicCull Settings", os.path.join(outdir, "after_10_settings.png"))
        app.settings_window.destroy()
        app.settings_window = None
        root.geometry("600x520")
        root.update(); time.sleep(0.2); app._apply_resize()
        step(None, 3)
        shot("after_11_small_window.png")
    finally:
        app.close()
        shutil.rmtree(os.path.dirname(folder), ignore_errors=True)


def run_before(outdir, baseline):
    import tkinter.filedialog
    import customtkinter as ctk

    folder = make_demo_folder()
    answer = {"dir": folder}
    tkinter.filedialog.askdirectory = lambda **kw: answer["dir"]
    ns = {"__name__": "__main__"}

    def scripted_mainloop(root, *a, **k):
        app = ns["app"]
        shot = lambda name: capture(root, "PicCull", os.path.join(outdir, name))
        try:
            root.geometry("600x800+60+60")
            shot("before_00_no_folder.png")
            app.open_directory()
            app.image_paths.sort(); app.index = 0; app.show_image()  # deterministic order for the shot
            shot("before_01_opened.png")
            for _ in range(4):
                app.next_image()
            shot("before_03_damaged_file_keeps_old_preview.png")
            try:
                app.next_image()
            except Exception as exc:  # baseline crashes here; keep its screen
                print("baseline next_image raised:", type(exc).__name__)
            shot("before_04_huge_file.png")
            answer["dir"] = ""
            app.open_directory()      # Cancel: index resets, preview does not
            shot("before_08_cancel_open.png")
            app.open_settings()
            root.update(); time.sleep(0.4)
            capture(root, "Piccull Settings", os.path.join(outdir, "before_10_settings.png"))
        finally:
            root.destroy()
            shutil.rmtree(os.path.dirname(folder), ignore_errors=True)

    ctk.CTk.mainloop = scripted_mainloop
    with open(baseline, encoding="utf-8") as fh:
        exec(compile(fh.read(), baseline, "exec"), ns)


if __name__ == "__main__":
    mode, out = sys.argv[1], os.path.abspath(sys.argv[2])
    os.makedirs(out, exist_ok=True)
    if mode == "after":
        run_after(out)
    else:
        run_before(out, sys.argv[3])
