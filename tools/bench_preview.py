"""
Measure how long showing an image blocks the Tk main thread, baseline vs
current, on synthetic 24-megapixel JPEGs in a temporary folder.

Usage:
  python tools/bench_preview.py after
  python tools/bench_preview.py before BASELINE_PICCULL_PY
"""

import json
import os
import shutil
import statistics
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "tests"))
sys.path.insert(0, os.path.join(HERE, ".."))
import synthetic  # noqa: E402

COUNT = 5
SIZE = (6000, 4000)


def make_folder():
    folder = tempfile.mkdtemp(prefix="piccull-bench-")
    for i in range(COUNT):
        name, color, shape = synthetic.SHAPES[i]
        synthetic.draw_shape(color, shape, SIZE).save(os.path.join(folder, f"{i:02d}_{name}.jpg"), quality=90)
    return folder


def summarize(samples):
    return {"median_ms": round(statistics.median(samples) * 1000, 1),
            "max_ms": round(max(samples) * 1000, 1), "n": len(samples)}


def run_after():
    import customtkinter as ctk
    import piccull
    folder = make_folder()
    root = ctk.CTk()
    root.geometry("900x700+60+60")
    app = piccull.PicCull(root)
    blocked, visible = [], []
    try:
        app.open_directory(folder)
        app.wait_for_preview()
        for _ in range(COUNT - 1):
            app._cache.clear()           # force a cold decode every time
            for _stamp, fut in app._pending.values():
                fut.result()
            app._pending.clear()
            start = time.perf_counter()
            app.next_image()             # what a key press runs on the UI thread
            blocked.append(time.perf_counter() - start)
            app.wait_for_preview()
            visible.append(time.perf_counter() - start)
        nav = []
        for _ in range(COUNT - 1):       # warm: neighbours prefetched while the user looks
            app.wait_for_preview()       # (stands in for the pause while the user looks)
            start = time.perf_counter()
            app.prev_image()
            nav.append(time.perf_counter() - start)
            assert app.displayed_path == app.session.current, "prefetched image not shown immediately"
        return {"ui_thread_blocked_cold": summarize(blocked), "time_to_preview_cold": summarize(visible),
                "ui_thread_blocked_prefetched_nav": summarize(nav)}
    finally:
        app.close()
        shutil.rmtree(folder, ignore_errors=True)


def run_before(baseline):
    import tkinter.filedialog
    import customtkinter as ctk
    folder = make_folder()
    tkinter.filedialog.askdirectory = lambda **kw: folder
    ns = {"__name__": "__main__"}
    result = {}

    def scripted_mainloop(root, *a, **k):
        app = ns["app"]
        try:
            app.open_directory()
            root.update()
            blocked = []
            for _ in range(COUNT - 1):
                start = time.perf_counter()
                app.next_image()
                root.update()            # baseline renders synchronously
                blocked.append(time.perf_counter() - start)
            result["ui_thread_blocked_per_image"] = summarize(blocked)
        finally:
            root.destroy()
            shutil.rmtree(folder, ignore_errors=True)

    ctk.CTk.mainloop = scripted_mainloop
    with open(baseline, encoding="utf-8") as fh:
        exec(compile(fh.read(), baseline, "exec"), ns)
    return result


if __name__ == "__main__":
    out = run_after() if sys.argv[1] == "after" else run_before(sys.argv[2])
    print(json.dumps({"image": f"{SIZE[0]}x{SIZE[1]} JPEG", **out}, indent=2))
