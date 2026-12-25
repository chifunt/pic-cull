"""
GUI behaviour of the real PicCull class on a real Tk root.

Dialogs are replaced by recorders (no system dialogs are shown) and all
input is delivered to PicCull's own window via method calls or
event_generate; nothing is sent to other applications.
"""

import gc
import os
import threading
import time
from tkinter import TclError

import customtkinter as ctk
import pytest

import piccull
from piccull import PicCull
from conftest import snapshot
import synthetic


class Harness:
    def __init__(self):
        self.root = ctk.CTk()
        self.root.geometry("900x700+40+40")
        self.confirmations = []
        self.confirm_answer = False
        self.dialog_answer = ""
        self.app = PicCull(self.root, confirm=self._confirm, ask_directory=lambda initial: self.dialog_answer)
        self.root.update()

    def _confirm(self, title, message):
        self.confirmations.append((title, message))
        return self.confirm_answer

    def open(self, folder):
        assert self.app.open_directory(str(folder))
        self.app.wait_for_preview()

    def shown(self):
        return os.path.basename(self.app.displayed_path) if self.app.displayed_path else None

    def current(self):
        cur = self.app.session.current if self.app.session else None
        return os.path.basename(cur) if cur else None

    def status(self):
        return self.app.status_label.cget("text")

    def key(self, sequence):
        self.root.focus_force()
        self.root.event_generate(sequence)
        self.app.wait_for_preview()

    def image_visible(self):
        return bool(self.app.img_label.winfo_manager())


def finish(harness):
    try:
        if harness.root.winfo_exists():
            harness.app.close()
    except TclError:
        pass  # already closed by the test
    # Finalize this window's Tk objects (fonts etc.) now, on the Tk thread.
    # Left as garbage, the cyclic GC may later run them in some other thread,
    # where tkinter waits ~1 s per object: that was the intermittent "hang".
    harness.app = harness.root = None
    gc.collect()


@pytest.fixture
def h():
    harness = Harness()
    yield harness
    finish(harness)


def test_opens_folder_and_shows_first_image(h, shapes):
    h.open(shapes)
    assert h.shown() == h.current() == "01_red_circle.png"
    assert h.image_visible()
    assert "1 / 4" in h.app.info_label.cget("text")
    assert h.app.btn_cull.cget("state") == "normal"
    assert h.app.btn_prev.cget("state") == "disabled"
    assert "shapes" in h.root.title()


def test_cancelled_dialog_changes_nothing_and_cull_hits_displayed_image(h, shapes):
    """Regression: baseline reset the index on Cancel and culled a different file."""
    h.open(shapes)
    h.app.next_image(); h.app.wait_for_preview()
    h.app.next_image(); h.app.wait_for_preview()
    assert h.shown() == "03_blue_triangle.png"
    h.dialog_answer = ""
    assert h.app.open_directory() is False
    assert "Nothing changed" in h.status()
    assert h.shown() == h.current() == "03_blue_triangle.png"
    h.app.cull_image()
    assert os.listdir(shapes / "pic-culled") == ["03_blue_triangle.png"]


def test_empty_folder_keeps_current_folder_and_cull_target(h, tmp_path, shapes):
    """Regression: baseline moved the old folder's image into the empty folder."""
    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "readme.txt").write_text("no images")
    h.open(shapes)
    assert h.app.open_directory(str(empty)) is False
    assert "No supported images" in h.status() and "still open" in h.status()
    h.app.cull_image()
    assert os.listdir(shapes / "pic-culled") == ["01_red_circle.png"]
    assert sorted(os.listdir(empty)) == ["readme.txt"]


def test_cull_last_image_shows_new_last_image(h, shapes):
    h.open(shapes)
    for _ in range(3):
        h.app.next_image(); h.app.wait_for_preview()
    h.app.cull_image(); h.app.wait_for_preview()
    assert h.shown() == h.current() == "03_blue_triangle.png"
    assert "3 / 3" in h.app.info_label.cget("text")
    assert h.app.btn_next.cget("state") == "disabled"
    assert h.app.btn_cull.cget("state") == "normal"


def test_cull_everything_shows_empty_state_then_undo_restores(h, shapes):
    before = snapshot(str(shapes))
    h.open(shapes)
    for _ in range(4):
        h.app.cull_image(); h.app.wait_for_preview()
    assert h.app.session.current is None
    assert not h.image_visible()
    assert "All images in this folder have been culled" in h.app.message_label.cget("text")
    assert h.app.btn_cull.cget("state") == "disabled"
    assert h.app.btn_undo.cget("state") == "normal"
    for _ in range(4):
        h.app.undo_cull(); h.app.wait_for_preview()
    assert snapshot(str(shapes)) == before
    assert h.shown() == "01_red_circle.png"
    assert h.app.btn_undo.cget("state") == "disabled"


def test_unreadable_file_replaces_preview_instead_of_keeping_old_one(h, tmp_path):
    """Regression: baseline kept showing the previous picture for a broken file."""
    folder = tmp_path / "mixed"
    synthetic.make_set(str(folder), 1)
    synthetic.write_not_an_image(str(folder / "02_broken.png"))
    h.open(folder)
    h.app.next_image(); h.app.wait_for_preview()
    assert h.shown() == h.current() == "02_broken.png"
    assert not h.image_visible()
    assert "02_broken.png" in h.app.message_label.cget("text")
    assert h.app.btn_cull.cget("state") == "normal"  # can still be culled
    h.app.cull_image()
    assert os.listdir(folder / "pic-culled") == ["02_broken.png"]


@pytest.mark.parametrize("writer", [synthetic.write_huge_header_png, synthetic.write_truncated_png])
def test_huge_or_truncated_images_show_message_not_crash(h, tmp_path, writer):
    folder = tmp_path / "odd"
    folder.mkdir()
    writer(str(folder / "01_odd.png"))
    h.open(folder)
    assert h.shown() == "01_odd.png"
    assert "⚠" in h.app.message_label.cget("text")


def test_cull_is_refused_until_the_image_is_on_screen(h, shapes):
    h.open(shapes)
    h.app._cache.clear()
    h.app.session.go(2)
    h.app.show_image()  # preview now loading in background
    assert h.shown() is None
    assert h.app.btn_cull.cget("state") == "disabled"
    before = snapshot(str(shapes))
    h.app.cull_image()
    assert snapshot(str(shapes)) == before
    assert "Wait until 03_blue_triangle.png is shown" in h.status()


def test_switching_to_delete_mode_requires_confirmation(h, shapes):
    h.open(shapes)
    h.confirm_answer = False
    error = h.app.apply_settings(delete_mode=True)
    assert error and "not enabled" in error
    assert h.app.delete_mode is False
    assert h.confirmations[-1][0] == "Enable permanent delete?"
    h.confirm_answer = True
    assert h.app.apply_settings(delete_mode=True) is None
    assert h.app.delete_mode is True
    assert h.app.btn_cull.cget("text").startswith("Delete")
    assert "permanently delete" in h.app.mode_label.cget("text")


def test_each_permanent_delete_is_confirmed(h, shapes):
    h.open(shapes)
    h.confirm_answer = True
    h.app.apply_settings(delete_mode=True)
    h.confirm_answer = False
    before = snapshot(str(shapes))
    h.app.cull_image()
    assert snapshot(str(shapes)) == before
    assert "Nothing was deleted" in h.status()
    assert "01_red_circle.png" in h.confirmations[-1][1]
    h.confirm_answer = True
    h.app.cull_image()
    assert not (shapes / "01_red_circle.png").exists()
    assert not (shapes / "pic-culled").exists()


def test_rebinding_replaces_old_key_and_updates_labels(h, shapes):
    """Regression: baseline left the old key bound after rebinding."""
    h.open(shapes)
    bindings = dict(h.app.keybindings, cull_image="<Key-c>")
    assert h.app.apply_settings(bindings) is None
    assert h.root.bind("<Key-Down>") == ""
    assert h.root.bind("<Key-c>")
    assert h.app.btn_cull.cget("text").endswith("C")
    h.key("<Key-Down>")
    assert not (shapes / "pic-culled").exists()
    h.key("<Key-c>")
    assert os.listdir(shapes / "pic-culled") == ["01_red_circle.png"]


def test_invalid_and_duplicate_shortcuts_are_rejected(h):
    original = dict(h.app.keybindings)
    dup = dict(original, next_image=original["prev_image"])
    assert "used for both" in h.app.apply_settings(dup)
    bad = dict(original, cull_image="<NotAKey>")
    assert "not a valid shortcut" in h.app.apply_settings(bad)
    clash = dict(original, undo_cull=piccull.OPEN_SHORTCUT)
    assert "Open folder" in h.app.apply_settings(clash)
    assert h.app.keybindings == original


def test_default_keyboard_flow(h, shapes):
    h.open(shapes)
    h.key("<Key-Right>")
    assert h.shown() == "02_green_square.png"
    h.key("<Key-Down>")
    assert os.listdir(shapes / "pic-culled") == ["02_green_square.png"]
    assert h.shown() == "03_blue_triangle.png"
    h.key(piccull.DEFAULT_KEYBINDINGS["undo_cull"])
    assert h.shown() == "02_green_square.png"
    assert os.listdir(shapes / "pic-culled") == []
    h.key("<Key-Left>")
    assert h.shown() == "01_red_circle.png"


def test_settings_window_captures_a_key(h, shapes):
    h.open(shapes)
    h.app.open_settings()
    win = h.app.settings_window
    h.root.update()
    buttons = [w for w in win.winfo_children() if isinstance(w, ctk.CTkButton)]
    cull_button = buttons[list(piccull.ACTIONS).index("cull_image")]
    cull_button.invoke()
    assert "Press a key" in cull_button.cget("text")
    win.event_generate("<KeyPress>", keysym="x")
    h.root.update()
    assert cull_button.cget("text") == "X"
    apply_button = [w for w in win.winfo_children() if isinstance(w, ctk.CTkFrame)][-1].winfo_children()[1]
    apply_button.invoke()
    h.root.update()
    assert h.app.settings_window is None
    assert h.app.keybindings["cull_image"] == "<Key-x>"


def test_undo_blocked_by_new_file_reports_and_keeps_both(h, shapes):
    h.open(shapes)
    h.app.cull_image(); h.app.wait_for_preview()
    synthetic.draw_shape((1, 1, 1), "square").save(shapes / "01_red_circle.png")
    before = snapshot(str(shapes))
    h.app.undo_cull()
    assert "Nothing was overwritten" in h.status()
    assert snapshot(str(shapes)) == before


def test_preview_resizes_with_window(h, tmp_path):
    folder = tmp_path / "big"
    synthetic.make_set(str(folder), 1, size=(1600, 1200))
    h.open(folder)
    h.root.update()
    first = h.app.preview_image.cget("size")
    h.root.geometry("640x520")
    h.root.update()
    h.app._apply_resize()
    h.root.update()
    second = h.app.preview_image.cget("size")
    assert second[0] < first[0]
    frame_w = h.app.preview_frame.winfo_width()
    assert second[0] <= frame_w


def test_ignored_files_are_reported(h, tmp_path):
    folder = tmp_path / "mixed"
    synthetic.make_set(str(folder), 2)
    (folder / "clip.mov").write_bytes(b"synthetic")
    (folder / "photo.heic").write_bytes(b"synthetic")
    h.open(folder)
    assert "Opened 2 image(s). 2 other file(s) ignored." in h.status()


def test_unexpected_preview_failure_does_not_stall_other_previews(h, shapes, monkeypatch):
    real = piccull.load_preview

    def flaky(path, max_size):
        if path.endswith("02_green_square.png"):
            raise RuntimeError("synthetic decoder bug")
        return real(path, max_size)
    monkeypatch.setattr(piccull, "load_preview", flaky)
    h.open(shapes)
    h.app.next_image(); h.app.wait_for_preview()
    assert h.shown() == "02_green_square.png"
    assert "Could not preview" in h.app.message_label.cget("text")
    h.app.next_image(); h.app.wait_for_preview()
    assert h.shown() == "03_blue_triangle.png" and h.image_visible()


def test_shortcut_labels():
    d = piccull.describe_sequence
    assert d("<Key-Down>") == "↓"
    assert d("<Key-x>") == "X"
    assert d("<Key-X>") == "Shift+X"
    assert d("<Control-Key-z>") == "Ctrl+Z"
    assert d("<Command-Key-z>") == "⌘Z"
    assert d("<Key-BackSpace>") == "Backspace"


def test_close_waits_for_running_decodes(h, shapes, monkeypatch):
    """No preview worker may still run Python code after the window is gone."""
    real = piccull.load_preview
    release = threading.Event()

    def slow(path, max_size):
        release.wait(0.5)
        return real(path, max_size)
    monkeypatch.setattr(piccull, "load_preview", slow)
    assert h.app.open_directory(str(shapes))
    futures = [future for _stamp, future in h.app._pending.values()]
    assert futures and not any(f.done() for f in futures)
    h.app.close()
    assert all(f.done() for f in futures)


def test_close_gives_up_waiting_after_the_bound(h, shapes, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(piccull, "load_preview", lambda path, max_size: release.wait(5))
    monkeypatch.setattr(PicCull, "CLOSE_WAIT_S", 0.3)
    h.app.open_directory(str(shapes))
    start = time.monotonic()
    h.app.close()
    assert time.monotonic() - start < 2
    release.set()


def test_cull_refuses_a_file_replaced_after_it_was_shown(h, shapes):
    h.open(shapes)
    assert h.shown() == "01_red_circle.png"
    replacement = shapes.parent / "replacement.png"
    synthetic.draw_shape((10, 10, 10), "square", size=(200, 300)).save(replacement)
    os.replace(replacement, shapes / "01_red_circle.png")  # another program saves over it
    before = snapshot(str(shapes))
    h.app.cull_image()
    assert "changed on disk after it was shown. Nothing was culled" in h.status()
    assert snapshot(str(shapes)) == before
    h.app.wait_for_preview()
    assert h.shown() == "01_red_circle.png" and "200×300" in h.app.info_label.cget("text")
    h.app.cull_image()  # now the version on screen is culled
    assert (shapes / "pic-culled" / "01_red_circle.png").exists()


def test_delete_refused_if_file_changes_while_confirmation_is_open(h, shapes):
    h.open(shapes)
    h.confirm_answer = True
    h.app.apply_settings(delete_mode=True)
    target = shapes / "01_red_circle.png"

    def confirm_while_file_is_replaced(title, message):
        h.confirmations.append((title, message))
        synthetic.draw_shape((10, 10, 10), "square").save(shapes / "new.tmp", "PNG")
        os.replace(shapes / "new.tmp", target)
        return True
    h.app.confirm = confirm_while_file_is_replaced
    others = {k: v for k, v in snapshot(str(shapes)).items() if k != target.name}
    h.app.cull_image()
    assert h.confirmations[-1][0] == "Delete permanently?"
    assert "Nothing was culled" in h.status()
    after = snapshot(str(shapes))
    assert target.name in after  # the unseen new version was not deleted
    assert {k: v for k, v in after.items() if k != target.name} == others


def test_closed_window_leaves_nothing_for_other_threads_to_finalize(shapes):
    """Regression for the intermittent suite stall (see finish() and PicCull.close)."""
    harness = Harness()
    harness.open(shapes)
    harness.app.open_settings()
    harness.root.update()
    finish(harness)
    took = []

    def collect_in_worker():
        start = time.monotonic()
        gc.collect()
        took.append(time.monotonic() - start)
    worker = threading.Thread(target=collect_in_worker)
    worker.start()
    worker.join(30)
    assert took and took[0] < 0.5, f"gc in a non-Tk thread took {took}"
