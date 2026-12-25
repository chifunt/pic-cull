"""
This module implements the PicCull application, a simple GUI tool for image culling.

The PicCull application allows users to navigate through a directory of images
and either move the image to a separate 'pic-culled' folder (undoable) or, if
explicitly enabled and confirmed, delete it permanently. The user can also
apply custom keybindings for certain actions and modify some settings.

The application uses the tkinter/customtkinter libraries for the graphical user
interface and the PIL (Pillow) library for image handling.

The module is split into a small filesystem core (list_images, move_no_clobber,
CullSession), a preview loader (load_preview) and the GUI (PicCull). Only the
GUI touches Tk, so the core can be tested on its own.
"""

import argparse
import bisect
import errno
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import time
import warnings
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
from tkinter import filedialog, messagebox, TclError
import tkinter as tk

import customtkinter as ctk
from PIL import Image, ImageOps

IMAGE_EXTENSIONS = ('.png', '.jpg', '.jpeg', '.jpe', '.jfif', '.tif', '.tiff', '.bmp', '.gif', '.webp')
CULLED_DIR_NAME = 'pic-culled'
IS_MAC = platform.system() == 'Darwin'
ACCEL = 'Command' if IS_MAC else 'Control'

# Rebindable actions, in the order they are shown in Settings.
ACTIONS = {
    'prev_image': 'Previous image',
    'next_image': 'Next image',
    'cull_image': 'Cull image',
    'undo_cull': 'Undo last cull',
}
DEFAULT_KEYBINDINGS = {
    'prev_image': '<Key-Left>',
    'next_image': '<Key-Right>',
    'cull_image': '<Key-Down>',
    'undo_cull': f'<{ACCEL}-Key-z>',
}
OPEN_SHORTCUT = f'<{ACCEL}-Key-o>'


# --------------------------------------------------------------------------
# Filesystem core
# --------------------------------------------------------------------------

class CullError(Exception):
    """A cull or undo could not be completed. The message is user-facing."""


def natural_key(path):
    """Sort key so that 'img2' comes before 'img10', case-insensitively."""
    name = os.path.basename(path).lower()
    return [int(part) if part.isdigit() else part for part in re.split(r'(\d+)', name)]


def list_images(directory):
    """
    Lists the supported image files directly inside a directory.

    Hidden files (including macOS '._' sidecar files) and folders are skipped.

    :param directory: The directory to scan.
    :return: (naturally sorted list of image paths, number of other files ignored)
    """
    images, ignored = [], 0
    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.name.startswith('.'):
                continue
            try:
                if not entry.is_file():
                    continue
            except OSError:
                continue
            if entry.name.lower().endswith(IMAGE_EXTENSIONS):
                images.append(entry.path)
            else:
                ignored += 1
    images.sort(key=natural_key)
    return images, ignored


def free_name(directory, filename):
    """
    Returns a path in directory for filename that does not exist yet,
    adding ' (1)', ' (2)', ... before the extension when needed.
    """
    stem, ext = os.path.splitext(filename)
    candidate, number = filename, 1
    while os.path.lexists(os.path.join(directory, candidate)):
        candidate = f"{stem} ({number}){ext}"
        number += 1
    return os.path.join(directory, candidate)


class FileChangedError(OSError):
    """The source file was changed or replaced by something else during a move."""

    def __init__(self, path):
        super().__init__(errno.EAGAIN, "it was changed or replaced by another program meanwhile", path)


def _same_file(a, b):
    """True if two stat results are the same file, unmodified (size and mtime)."""
    return (a.st_dev, a.st_ino, a.st_size, a.st_mtime_ns) == (b.st_dev, b.st_ino, b.st_size, b.st_mtime_ns)


def _fsync(fd):
    """fsync, using F_FULLFSYNC on macOS so the data reaches the drive itself."""
    if fcntl is not None and hasattr(fcntl, 'F_FULLFSYNC'):
        try:
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
            return
        except OSError:
            pass  # not supported by this filesystem; plain fsync below
    os.fsync(fd)


def _fsync_dir(directory):
    """Best-effort flush of a folder entry (not possible on Windows)."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _remove_if_ours(path, ours):
    """Removes path only if it is still the file (dev, inode) we created."""
    try:
        now = os.lstat(path)
        if (now.st_dev, now.st_ino) == (ours.st_dev, ours.st_ino):
            os.unlink(path)
    except OSError:
        pass


def _copy_exclusive(src, dst, before):
    """
    Copies the regular file src to a newly created dst (O_EXCL: fails if dst
    exists), with its modification time, and flushes it to disk. On failure
    the partial copy is removed again.
    """
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    src_fd = os.open(src, flags)
    try:
        if not _same_file(os.fstat(src_fd), before):
            raise FileChangedError(src)
        dst_fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o666)
        created = None
        try:
            try:
                with open(dst_fd, 'wb', closefd=False) as out:
                    with open(src_fd, 'rb', closefd=False) as inp:
                        shutil.copyfileobj(inp, out, 1024 * 1024)
                _fsync(dst_fd)
            finally:
                # Identity only after writing: on exFAT/FAT an empty file has
                # a placeholder inode number until data is allocated.
                created = os.fstat(dst_fd)
                os.close(dst_fd)
            if not _same_file(os.fstat(src_fd), before):
                raise FileChangedError(src)  # written to while it was being copied
            os.utime(dst, ns=(before.st_atime_ns, before.st_mtime_ns))
        except BaseException:
            if created is not None:
                _remove_if_ours(dst, created)
            raise
    finally:
        os.close(src_fd)


def file_identity(path):
    """(device, inode, size, mtime) of path itself (links are not followed), or None."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def move_no_clobber(src, dst):
    """
    Moves src to dst. Never replaces anything at dst and never removes
    anything but the file that was moved.

    - Regular files are hard-linked to dst where possible (same drive,
      filesystem with hard links); otherwise (FAT/exFAT memory cards, other
      drives, some network shares) they are copied into a dst created with
      O_EXCL and flushed to disk. Both ways of creating dst fail atomically
      if dst exists, so a file that appears there concurrently is never
      overwritten.
    - Symbolic links are moved as links (same target text); the file they
      point to is never touched.
    - src is only removed after checking that it is still the same,
      unmodified file that was linked or copied. If that check or any step
      fails, whatever was created at dst is removed and src is left as it was.

    Remaining limit: portable file APIs have no atomic "remove if still this
    file", so a different file renamed onto src in the moment between that
    final check and the removal would be removed instead.

    :raises FileExistsError: if dst exists; nothing was changed.
    :raises OSError: (including FileChangedError) on failure; nothing was changed.
    """
    before = os.lstat(src)
    linked = False
    if stat.S_ISLNK(before.st_mode):
        os.symlink(os.readlink(src), dst)
    elif not stat.S_ISREG(before.st_mode):
        raise OSError(errno.EINVAL, "it is not a regular file", src)
    else:
        try:
            os.link(src, dst)
            linked = True
        except (FileExistsError, FileNotFoundError):
            raise
        except OSError:  # no hard links here, or another drive: copy instead
            _copy_exclusive(src, dst, before)
    created = None
    try:
        created = os.lstat(dst)
        _fsync_dir(os.path.dirname(os.path.abspath(dst)))
        # Last check right before removing src, to keep the window above tiny.
        if not _same_file(os.lstat(src), before) or (
                linked and (created.st_dev, created.st_ino) != (before.st_dev, before.st_ino)):
            raise FileChangedError(src)
        os.unlink(src)
    except BaseException:
        if created is not None:
            _remove_if_ours(dst, created)
        raise
    if not linked and not stat.S_ISLNK(before.st_mode):
        try:
            os.chmod(dst, stat.S_IMODE(before.st_mode))
        except OSError:
            pass  # permissions are cosmetic here; the move itself succeeded


class CullSession:
    """
    The images of one folder, the current position and the undo history.

    Moved images go to '<folder>/pic-culled'. Every move is recorded as an
    (original path, culled path, culled file identity) entry, so undo only
    moves the file back, never needs a copy of the image data and can tell
    if the culled file was changed or replaced in the meantime.
    """

    NAME_ATTEMPTS = 5

    def __init__(self, directory):
        """
        :param directory: The folder to cull.
        :raises OSError: if the folder cannot be read.
        """
        self.directory = os.path.abspath(directory)
        self.culled_dir = os.path.join(self.directory, CULLED_DIR_NAME)
        self.paths, self.ignored = list_images(self.directory)
        self.index = 0
        self.history = []

    @property
    def current(self):
        """The path of the current image, or None when no images are left."""
        return self.paths[self.index] if self.paths else None

    def go(self, index):
        """
        Moves to an index, clamped to the valid range.

        :return: True if the position changed.
        """
        index = max(0, min(index, len(self.paths) - 1))
        changed = bool(self.paths) and index != self.index
        self.index = max(index, 0)
        return changed

    def cull(self, delete=False):
        """
        Culls the current image and moves on to the image that takes its
        place (or the previous one, if the last image was culled).

        :param delete: Permanently delete instead of moving to pic-culled.
        :return: The path the image was moved to, or None if it was deleted.
        :raises CullError: if nothing was changed on disk.
        """
        path = self.current
        if path is None:
            raise CullError("There is no image to cull.")
        name = os.path.basename(path)
        if not os.path.lexists(path):
            self.drop_current()
            raise CullError(f"{name} no longer exists, so it was removed from the list.")
        try:
            if delete:
                os.remove(path)
                destination = None
            else:
                self._ensure_culled_dir()
                destination = self._move_to_free_name(path, name)
                self.history.append((path, destination, file_identity(destination)))
        except OSError as error:
            verb = "delete" if delete else "move"
            raise CullError(f"Could not {verb} {name}: {error.strerror or error}. Nothing was changed.") from error
        self.drop_current()
        return destination

    def _move_to_free_name(self, path, name):
        for _attempt in range(self.NAME_ATTEMPTS):
            destination = free_name(self.culled_dir, name)
            try:
                move_no_clobber(path, destination)
                return destination
            except FileExistsError:
                continue  # that name was taken by someone else meanwhile; pick the next free one
        raise FileExistsError(errno.EEXIST, f"no free name in {CULLED_DIR_NAME} (names keep being taken)")

    def _ensure_culled_dir(self):
        if os.path.lexists(self.culled_dir) and not os.path.isdir(self.culled_dir):
            raise CullError(f"'{CULLED_DIR_NAME}' exists but is not a folder. Nothing was moved.")
        os.makedirs(self.culled_dir, exist_ok=True)

    def drop_current(self):
        """Removes the current path from the list (the file is not touched)."""
        del self.paths[self.index]
        self.index = max(0, min(self.index, len(self.paths) - 1))

    def undo(self):
        """
        Moves the most recently culled image back to where it was.

        Deleted images cannot be restored and are not part of the history.

        :return: The restored path.
        :raises CullError: if nothing was changed on disk.
        """
        if not self.history:
            raise CullError("Nothing to undo.")
        original, culled, identity = self.history[-1]
        name = os.path.basename(original)
        culled_name = f"{CULLED_DIR_NAME}/{os.path.basename(culled)}"
        if not os.path.lexists(culled):
            self.history.pop()
            raise CullError(f"Cannot undo: {os.path.basename(culled)} is no longer in {CULLED_DIR_NAME}.")
        if file_identity(culled) != identity:
            self.history.pop()
            raise CullError(f"Cannot undo: {culled_name} was changed or replaced after it was culled, "
                            "so it was left where it is. Nothing was moved.")
        conflict = CullError(f"Cannot undo: a file named {name} is already in the folder. "
                             "Nothing was overwritten; rename or move it, then undo again.")
        if os.path.lexists(original):
            raise conflict
        try:
            move_no_clobber(culled, original)
        except FileExistsError as error:  # it appeared just now
            raise conflict from error
        except OSError as error:
            raise CullError(f"Could not restore {name}: {error.strerror or error}. Nothing was changed.") from error
        self.history.pop()
        position = bisect.bisect([natural_key(p) for p in self.paths], natural_key(original))
        self.paths.insert(position, original)
        self.index = position
        return original


# --------------------------------------------------------------------------
# Preview loading
# --------------------------------------------------------------------------

class PreviewError(Exception):
    """An image could not be previewed. The message is user-facing."""


def load_preview(path, max_size):
    """
    Decodes an image into an RGB/RGBA copy no larger than max_size,
    honouring EXIF orientation. Safe to call from a worker thread.

    The file is closed before returning, so it can be moved or deleted.

    :param path: The image file.
    :param max_size: (width, height) bound for the returned image.
    :return: (preview image, (width, height) of the full-size oriented image)
    :raises PreviewError: if the file is missing, unreadable or too large.
    """
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', Image.DecompressionBombWarning)
            with Image.open(path) as img:
                width, height = img.size
                if img.getexif().get(0x0112) in (5, 6, 7, 8):
                    width, height = height, width
                img.draft('RGB', max_size)
                preview = ImageOps.exif_transpose(img)
            preview.thumbnail(max_size)
            if preview.mode not in ('RGB', 'RGBA'):
                has_alpha = preview.mode in ('LA', 'PA') or 'transparency' in preview.info
                preview = preview.convert('RGBA' if has_alpha else 'RGB')
            preview.load()
            return preview, (width, height)
    except Image.DecompressionBombError as error:
        raise PreviewError("Too large to preview safely (over "
                           f"{2 * Image.MAX_IMAGE_PIXELS:,} pixels).") from error
    except FileNotFoundError as error:
        raise PreviewError("The file no longer exists.") from error
    except Image.UnidentifiedImageError as error:
        raise PreviewError("Not a readable image (unsupported format or damaged file).") from error
    except MemoryError as error:
        raise PreviewError("Not enough memory to preview this image.") from error
    except (OSError, ValueError, SyntaxError, EOFError) as error:
        raise PreviewError(f"Could not decode image: {error}") from error


# --------------------------------------------------------------------------
# Keyboard shortcut helpers
# --------------------------------------------------------------------------

MODIFIER_KEYSYMS = {
    'Shift_L', 'Shift_R', 'Control_L', 'Control_R', 'Alt_L', 'Alt_R', 'Meta_L', 'Meta_R',
    'Super_L', 'Super_R', 'Caps_Lock', 'Option_L', 'Option_R', 'Command', 'Mode_switch', '??',
}
KEY_SYMBOLS = {
    'Left': '←', 'Right': '→', 'Up': '↑', 'Down': '↓', 'space': 'Space', 'Return': 'Enter',
    'BackSpace': 'Backspace', 'Delete': 'Del', 'Prior': 'Page Up', 'Next': 'Page Down',
    'Escape': 'Esc', 'Tab': 'Tab',
}
MODIFIER_SYMBOLS = {'Command': '⌘', 'Control': 'Ctrl+', 'Option': '⌥', 'Alt': 'Alt+', 'Shift': 'Shift+'}
MODIFIER_ORDER = ['Control', 'Option', 'Alt', 'Shift', 'Command']


def parse_sequence(sequence):
    """Splits '<Command-Key-z>' into (['Command'], 'z')."""
    parts = sequence.strip('<>').split('-')
    keysym = parts[-1]
    modifiers = [p for p in parts[:-1] if p not in ('Key', 'KeyPress')]
    return modifiers, keysym


def make_sequence(modifiers, keysym):
    """Builds a canonical Tk key sequence such as '<Control-Key-z>'."""
    ordered = sorted(set(modifiers), key=MODIFIER_ORDER.index)
    return '<' + '-'.join(ordered + ['Key', keysym]) + '>'


def event_to_sequence(event):
    """
    Converts a KeyPress event into a key sequence, or None for a bare
    modifier key.
    """
    if not event.keysym or event.keysym in MODIFIER_KEYSYMS:
        return None
    modifiers = []
    if event.state & 0x4:
        modifiers.append('Control')
    if IS_MAC:
        if event.state & 0x8:
            modifiers.append('Command')
        if event.state & 0x10:
            modifiers.append('Option')
    elif event.state & (0x8 | 0x20000):
        modifiers.append('Alt')
    if event.state & 0x1 and len(event.keysym) > 1:
        modifiers.append('Shift')
    return make_sequence(modifiers, event.keysym)


def describe_sequence(sequence):
    """A short human-readable label for a key sequence, e.g. '⌘Z' or '↓'."""
    modifiers, keysym = parse_sequence(sequence)
    if len(keysym) == 1 and keysym.isupper():
        modifiers = modifiers + ['Shift']
    key = KEY_SYMBOLS.get(keysym, keysym.upper() if len(keysym) == 1 else keysym)
    return ''.join(MODIFIER_SYMBOLS.get(m, m + '+') for m in modifiers) + key


def short_path(path, limit=42):
    """Abbreviates the home folder to '~' and elides the start of long paths."""
    home = os.path.expanduser('~')
    if path == home or path.startswith(home + os.sep):
        path = '~' + path[len(home):]
    return path if len(path) <= limit else '…' + path[-(limit - 1):]


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------

class PicCull:
    """
    The PicCull class encapsulates the behavior of the PicCull application.

    This class is responsible for creating and managing the graphical user interface of the application,
    including the image preview, navigation buttons, utility buttons, and status bar. It shows one image
    at a time from a CullSession and makes sure the file that gets culled is always the one on screen.

    Attributes:
        master: The root window for the application.
        session: The CullSession for the open folder, or None.
        delete_mode: True if culling permanently deletes instead of moving to pic-culled.
        keybindings: A dictionary mapping action names to Tk key sequences.
        displayed_path: The path whose preview (or error message) is currently on screen.
        displayed_stamp: Identity and version of that file when it was shown; culling
            refuses if the file on disk no longer matches it.
        confirm: Callable(title, message) -> bool used for destructive confirmations.
        ask_directory: Callable(initial_dir) -> path or '' used to pick a folder.
    """

    CACHE_SIZE = 8
    POLL_MS = 20

    def __init__(self, master, confirm=None, ask_directory=None):
        """
        Initializes an instance of the PicCull application.

        :param master: The root window for the application.
        :param confirm: Optional replacement for the confirmation dialog.
        :param ask_directory: Optional replacement for the folder dialog.
        """
        self.master = master
        self.session = None
        self.delete_mode = False
        self.keybindings = dict(DEFAULT_KEYBINDINGS)
        self.confirm = confirm or self._ask_confirmation
        self.ask_directory = ask_directory or self._ask_directory
        self.last_directory = os.path.expanduser('~')
        self.displayed_path = None
        self.displayed_stamp = None
        self.preview_image = None
        self.preview_size = None
        self.settings_window = None

        # Import all Pillow format plugins here, on the Tk thread, so a preview
        # worker never holds an import lock that the Tk thread then waits for.
        Image.init()
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='piccull-preview')
        self._cache = OrderedDict()
        self._pending = {}
        self._poll_job = None
        self._resize_job = None
        self._max_preview = (max(master.winfo_screenwidth(), 800), max(master.winfo_screenheight(), 600))

        self.init_master()
        self.create_widgets()
        self.bind_keys()
        self.update_controls()
        self.set_status("Open a folder of images to start culling.")

    # ---- window construction ----------------------------------------------

    def init_master(self):
        """
        Initialize the main application window with certain attributes and configurations.
        """
        self.master.title('PicCull')
        self.master.geometry('900x700')
        self.master.minsize(680, 500)
        self.master.grid_columnconfigure(0, weight=1)
        self.master.grid_rowconfigure(1, weight=1)
        self.master.protocol('WM_DELETE_WINDOW', self.close)

    def create_widgets(self):
        """
        Creates the toolbar, preview area, navigation buttons and status bar.
        """
        toolbar = ctk.CTkFrame(self.master, corner_radius=0)
        toolbar.grid(row=0, column=0, sticky='ew')
        toolbar.grid_columnconfigure(3, weight=1)
        self.btn_open = self.create_button(toolbar, f"Open Folder…  {describe_sequence(OPEN_SHORTCUT)}",
                                           lambda: self.open_directory(), 0)
        self.btn_open_culled = self.create_button(toolbar, "Show Culled Folder", self.open_culled_folder, 1,
                                                  state='disabled')
        self.create_button(toolbar, "Settings", self.open_settings, 2)
        self.folder_label = ctk.CTkLabel(toolbar, text="", anchor='e', text_color=('gray30', 'gray70'))
        self.folder_label.grid(row=0, column=3, sticky='ew', padx=12)

        self.preview_frame = ctk.CTkFrame(self.master, fg_color=('gray86', 'gray14'), corner_radius=8)
        self.preview_frame.grid(row=1, column=0, sticky='nsew', padx=12, pady=(12, 6))
        self.preview_frame.bind('<Configure>', self._on_preview_resize)
        self.img_label = ctk.CTkLabel(self.preview_frame, text="")
        self.message_label = ctk.CTkLabel(self.preview_frame, text="", wraplength=480, justify='center',
                                          font=ctk.CTkFont(size=16))
        self.message_label.place(relx=0.5, rely=0.5, anchor='center')

        self.info_label = ctk.CTkLabel(self.master, text="", font=ctk.CTkFont(size=14, weight='bold'))
        self.info_label.grid(row=2, column=0, sticky='ew', padx=12)

        controls = ctk.CTkFrame(self.master, fg_color='transparent')
        controls.grid(row=3, column=0, pady=(4, 10))
        self.btn_prev = self.create_button(controls, "", self.prev_image, 0, state='disabled')
        self.btn_cull = self.create_button(controls, "", self.cull_image, 1, state='disabled')
        self.btn_next = self.create_button(controls, "", self.next_image, 2, state='disabled')
        self.btn_undo = self.create_button(controls, "", self.undo_cull, 3, state='disabled',
                                           fg_color='transparent', text_color=('gray10', 'gray90'))

        status = ctk.CTkFrame(self.master, corner_radius=0, height=30)
        status.grid(row=4, column=0, sticky='ew')
        status.grid_columnconfigure(0, weight=1)
        self.status_label = ctk.CTkLabel(status, text="", anchor='w')
        self.status_label.grid(row=0, column=0, sticky='ew', padx=12)
        self.mode_label = ctk.CTkLabel(status, text="", anchor='e')
        self.mode_label.grid(row=0, column=1, sticky='e', padx=12)

    def create_button(self, master, text, command, column, state='normal', **kwargs):
        """
        Creates a new button in the application.

        :param master: The parent widget.
        :param text: Text to display on the button.
        :param command: Function to execute when the button is clicked.
        :param column: The column where to place the button in the grid.
        :param state: The initial state of the button. Default is 'normal'.
        :param kwargs: Additional parameters for the button.
        :return: The newly created button.
        """
        button = ctk.CTkButton(master, text=text, command=command, border_width=2, state=state, **kwargs)
        button.grid(row=0, column=column, padx=8, pady=8)
        return button

    def bind_keys(self):
        """
        Binds the configurable shortcuts and the fixed Open Folder shortcut.
        """
        for action, sequence in self.keybindings.items():
            self.master.bind(sequence, lambda e, action=action: self._run_shortcut(action))
        self.master.bind(OPEN_SHORTCUT, lambda e: self._run_shortcut('open_directory'))

    def unbind_keys(self):
        """
        Removes the configurable shortcuts.
        """
        for sequence in self.keybindings.values():
            self.master.unbind(sequence)

    def _run_shortcut(self, action):
        getattr(self, action)()
        return 'break'

    # ---- status and controls ---------------------------------------------

    def set_status(self, message, error=False):
        """
        Shows a message in the status bar.
        """
        self.status_label.configure(text=message,
                                    text_color=('#B00020', '#FF6B6B') if error else ('gray10', 'gray90'))

    def update_controls(self):
        """
        Updates button states, labels and the mode indicator to match the
        current session.
        """
        session = self.session
        has_images = bool(session and session.paths)
        shown = has_images and self.displayed_path == session.current
        keys = {action: describe_sequence(seq) for action, seq in self.keybindings.items()}

        self._set_button(self.btn_prev, f"◀  Prev   {keys['prev_image']}",
                         has_images and session.index > 0)
        self._set_button(self.btn_next, f"Next  ▶   {keys['next_image']}",
                         has_images and session.index < len(session.paths) - 1)
        if self.delete_mode:
            self._set_button(self.btn_cull, f"Delete   {keys['cull_image']}", shown, color=('#C62828', '#8E0000'))
            self.mode_label.configure(text="⚠ Cull mode: permanently delete (no undo)",
                                      text_color=('#B00020', '#FF6B6B'))
        else:
            self._set_button(self.btn_cull, f"Cull   {keys['cull_image']}", shown, color=('#D84315', '#A52714'))
            self.mode_label.configure(text=f"Cull mode: move to {CULLED_DIR_NAME}/ (undoable)",
                                      text_color=('gray30', 'gray70'))
        undo_count = len(session.history) if session else 0
        self.btn_undo.configure(text=f"↶ Undo ({undo_count})   {keys['undo_cull']}",
                                state='normal' if undo_count else 'disabled')
        self.btn_open_culled.configure(state='normal' if session and os.path.isdir(session.culled_dir)
                                       else 'disabled')

    @staticmethod
    def _set_button(button, text, enabled, color=None):
        """Sets a button's label and state; disabled buttons are greyed out."""
        theme = ctk.ThemeManager.theme['CTkButton']
        normal, hover = color or (theme['fg_color'], theme['hover_color'])
        button.configure(text=text, state='normal' if enabled else 'disabled',
                         fg_color=normal if enabled else ('gray75', 'gray30'), hover_color=hover)

    # ---- opening folders ---------------------------------------------------

    def _ask_directory(self, initial_dir):
        return filedialog.askdirectory(parent=self.master, initialdir=initial_dir,
                                       title="Choose a folder of images", mustexist=True)

    def _ask_confirmation(self, title, message):
        return messagebox.askyesno(title, message, icon='warning', default='no', parent=self.master)

    def open_directory(self, directory=None):
        """
        Opens a folder and shows its first image. If the folder cannot be
        used (dialog cancelled, unreadable, no images) the current folder
        stays open, unchanged.

        :param directory: The folder to open; asks with a dialog if omitted.
        :return: True if the folder was opened.
        """
        if directory is None:
            directory = self.ask_directory(self.last_directory)
            if not directory:
                self.set_status("No folder selected. Nothing changed.")
                return False
        keep = " The current folder is still open." if self.session else ""
        try:
            session = CullSession(directory)
        except OSError as error:
            self.set_status(f"Could not read {directory}: {error.strerror or error}.{keep}", error=True)
            return False
        if not session.paths:
            self.set_status(f"No supported images in {directory}.{keep}", error=True)
            return False

        previous = self.session
        self.session = session
        self.last_directory = session.directory
        self._reset_previews()
        self.master.title(f"PicCull — {os.path.basename(session.directory) or session.directory}")
        self.folder_label.configure(text=short_path(session.directory))
        message = f"Opened {len(session.paths)} image(s)."
        if session.ignored:
            message += f" {session.ignored} other file(s) ignored."
        if previous and previous.history:
            message += f" Earlier culls stay in {os.path.join(previous.directory, CULLED_DIR_NAME)}."
        self.set_status(message)
        self.show_image()
        return True

    def open_culled_folder(self):
        """
        Opens the folder containing the culled images in the system file manager.
        """
        if not (self.session and os.path.isdir(self.session.culled_dir)):
            self.set_status("No culled folder exists yet.")
            return
        path = self.session.culled_dir
        if platform.system() == 'Windows':
            os.startfile(path)  # pylint: disable=no-member
        elif IS_MAC:
            subprocess.Popen(['open', path])
        else:
            subprocess.Popen(['xdg-open', path])

    # ---- preview display -----------------------------------------------------

    def show_image(self):
        """
        Displays the current image. If its preview is not ready yet, a
        loading message naming the file is shown and Cull stays disabled
        until the preview (or an error message for it) is on screen.
        """
        self.displayed_path = None
        path = self.session.current if self.session else None
        if path is None:
            self._show_message(self._empty_message())
            self.info_label.configure(text="")
        else:
            entry = self._cached(path)
            if entry is None:
                self._show_message(f"Loading {os.path.basename(path)}…")
                self.info_label.configure(text=self._info_text(path))
                self._request(path)
            else:
                self._display(path, entry)
                self.displayed_stamp = self._cache[path][0]
            self._prefetch()
        self.update_controls()

    def _empty_message(self):
        if not self.session:
            return (f"No folder open.\n\nChoose “Open Folder…” ({describe_sequence(OPEN_SHORTCUT)}) "
                    "to start culling.")
        text = "All images in this folder have been culled."
        if self.session.history:
            text += f"\n\nPress {describe_sequence(self.keybindings['undo_cull'])} to undo the last cull."
        return text + "\n\nOpen another folder to continue."

    def _info_text(self, path, size=None):
        dims = f"   ·   {size[0]}×{size[1]}" if size else ""
        return (f"{os.path.basename(path)}{dims}   ·   "
                f"{self.session.index + 1} / {len(self.session.paths)}")

    def _show_message(self, text, error=False):
        self.img_label.place_forget()
        self.preview_image = None
        self.message_label.configure(text=text, text_color=('#B00020', '#FF6B6B') if error
                                     else ('gray20', 'gray80'))
        self.message_label.place(relx=0.5, rely=0.5, anchor='center')

    def _display(self, path, entry):
        image, size, error = entry
        if error:
            self._show_message(f"⚠  {os.path.basename(path)}\n\n{error}\n\n"
                               "It can still be culled or skipped.", error=True)
            self.info_label.configure(text=self._info_text(path))
        else:
            self.message_label.place_forget()
            self.preview_size = size
            self.preview_image = ctk.CTkImage(light_image=image, dark_image=image, size=self._fit(size))
            self.img_label.configure(image=self.preview_image, text="")
            self.img_label.place(relx=0.5, rely=0.5, anchor='center')
            self.info_label.configure(text=self._info_text(path, size))
        self.displayed_path = path

    def _fit(self, size):
        """Largest size that fits the preview area without upscaling."""
        avail_w = self.preview_frame.winfo_width() - 24
        avail_h = self.preview_frame.winfo_height() - 24
        if avail_w < 50 or avail_h < 50:
            avail_w, avail_h = 860, 520
        scale = min(avail_w / size[0], avail_h / size[1], 1.0)
        return max(1, int(size[0] * scale)), max(1, int(size[1] * scale))

    def _on_preview_resize(self, _event):
        if self._resize_job:
            self.master.after_cancel(self._resize_job)
        self._resize_job = self.master.after(60, self._apply_resize)

    def _apply_resize(self):
        self._resize_job = None
        if self.preview_image is not None and self.preview_size:
            self.preview_image.configure(size=self._fit(self.preview_size))
        self.message_label.configure(wraplength=max(200, self.preview_frame.winfo_width() - 60))

    # ---- background preview loading ----------------------------------------

    @staticmethod
    def _stamp(path):
        """Identifies the file (and version) a preview was made from."""
        try:
            info = os.stat(path)
            return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size
        except OSError:
            return None

    def _cached(self, path):
        entry = self._cache.get(path)
        if entry is None:
            return None
        stamp, image, size, error = entry
        if stamp != self._stamp(path):
            del self._cache[path]
            return None
        self._cache.move_to_end(path)
        return image, size, error

    def _request(self, path):
        if path in self._pending:
            return
        self._pending[path] = (self._stamp(path), self._executor.submit(load_preview, path, self._max_preview))
        if self._poll_job is None:
            self._poll_job = self.master.after(self.POLL_MS, self._poll)

    def _prefetch(self):
        session = self.session
        for index in (session.index + 1, session.index - 1):
            if 0 <= index < len(session.paths) and session.paths[index] not in self._cache:
                self._request(session.paths[index])

    def _poll(self):
        self._poll_job = None
        for path, (stamp, future) in list(self._pending.items()):
            if not future.done():
                continue
            del self._pending[path]
            try:
                image, size = future.result()
                self._cache[path] = (stamp, image, size, None)
            except PreviewError as error:
                self._cache[path] = (stamp, None, None, str(error))
            except Exception as error:  # pylint: disable=broad-except
                # Never let one bad file stop previews for the rest.
                self._cache[path] = (stamp, None, None, f"Could not preview: {error!r}")
            while len(self._cache) > self.CACHE_SIZE:
                self._cache.popitem(last=False)
            if self.session and path == self.session.current and self.displayed_path != path:
                self.show_image()
        if self._pending:
            self._poll_job = self.master.after(self.POLL_MS, self._poll)

    def _reset_previews(self):
        for _stamp, future in self._pending.values():
            future.cancel()
        self._pending.clear()
        self._cache.clear()
        self.displayed_path = None

    def wait_for_preview(self, timeout=10.0):
        """
        Processes Tk events until no preview is loading (used by tests and
        scripted demos).
        """
        deadline = time.monotonic() + timeout
        while self._pending and time.monotonic() < deadline:
            self.master.update()
            time.sleep(0.005)
        self.master.update()

    # ---- actions -----------------------------------------------------------

    def prev_image(self):
        """
        Displays the previous image in the application.
        """
        if self.session and self.session.go(self.session.index - 1):
            self.show_image()

    def next_image(self):
        """
        Displays the next image in the application.
        """
        if self.session and self.session.go(self.session.index + 1):
            self.show_image()

    def cull_image(self):
        """
        Culls the image on screen: moves it to 'pic-culled' (undoable) or, in
        delete mode and after confirmation, deletes it permanently.
        """
        session = self.session
        if not session or session.current is None:
            return
        path = session.current
        name = os.path.basename(path)
        if self.displayed_path != path:
            self.set_status(f"Wait until {name} is shown before culling it.")
            return
        if self._changed_since_shown(path):
            return
        if self.delete_mode and not self.confirm(
                "Delete permanently?",
                f"Permanently delete “{name}”?\n\nThis cannot be undone. "
                f"(Switch Settings to “Move to {CULLED_DIR_NAME}” for undoable culls.)"):
            self.set_status(f"Kept {name}. Nothing was deleted.")
            return
        if self._changed_since_shown(path):  # e.g. while the confirmation was open
            return
        try:
            destination = session.cull(delete=self.delete_mode)
        except CullError as error:
            self.set_status(str(error), error=True)
        else:
            if destination is None:
                self.set_status(f"Permanently deleted {name}.")
            else:
                self.set_status(f"Moved {name} to {CULLED_DIR_NAME}/{os.path.basename(destination)}. "
                                f"Undo with {describe_sequence(self.keybindings['undo_cull'])}.")
        self._cache.pop(path, None)
        self.show_image()

    def _changed_since_shown(self, path):
        """
        If the file on disk is no longer the one whose preview is shown
        (edited or replaced by another program), shows the current version
        instead and returns True, so nothing unseen is culled.
        """
        stamp = self._stamp(path)
        if stamp is None or stamp == self.displayed_stamp:
            return False  # unchanged, or gone (cull reports that itself)
        self._cache.pop(path, None)
        self.set_status(f"{os.path.basename(path)} was changed on disk after it was shown. "
                        "Nothing was culled; showing the current version.", error=True)
        self.show_image()
        return True

    def undo_cull(self):
        """
        Moves the most recently culled image back and shows it.
        """
        if not self.session:
            return
        try:
            restored = self.session.undo()
        except CullError as error:
            self.set_status(str(error), error=True)
            self.update_controls()
            return
        self.set_status(f"Restored {os.path.basename(restored)}.")
        self.show_image()

    # ---- settings ------------------------------------------------------------

    def validate_keybindings(self, bindings):
        """
        Checks that every action has a valid, unique shortcut.

        :return: An error message, or None if the bindings are usable.
        """
        seen = {OPEN_SHORTCUT: "Open folder"}
        probe = tk.Frame(self.master)
        try:
            for action in ACTIONS:
                sequence = bindings.get(action)
                if not sequence:
                    return f"“{ACTIONS[action]}” has no shortcut."
                try:
                    probe.bind(sequence, lambda e: None)
                except TclError:
                    return f"“{sequence}” is not a valid shortcut."
                if sequence in seen:
                    return (f"{describe_sequence(sequence)} is used for both “{seen[sequence]}” "
                            f"and “{ACTIONS[action]}”.")
                seen[sequence] = ACTIONS[action]
        finally:
            probe.destroy()
        return None

    def apply_settings(self, bindings=None, delete_mode=None):
        """
        Applies new shortcuts and cull mode. Switching to permanent delete
        asks for confirmation first; if declined, nothing is applied.

        :return: None on success, otherwise an error message.
        """
        bindings = dict(self.keybindings if bindings is None else bindings)
        delete_mode = self.delete_mode if delete_mode is None else delete_mode
        error = self.validate_keybindings(bindings)
        if error:
            return error
        if delete_mode and not self.delete_mode and not self.confirm(
                "Enable permanent delete?",
                "Culled images will be permanently deleted instead of moved to "
                f"“{CULLED_DIR_NAME}”.\n\nDeleted images cannot be restored with Undo. "
                "You will still be asked before each deletion.\n\nEnable permanent delete?"):
            return "Permanent delete was not enabled. Settings were not changed."
        self.unbind_keys()
        self.keybindings = bindings
        self.bind_keys()
        if delete_mode != self.delete_mode:
            self.set_status("Permanent delete enabled. You will be asked before each deletion." if delete_mode
                            else f"Culled images will be moved to {CULLED_DIR_NAME}/ (undoable).")
        else:
            self.set_status("Settings applied.")
        self.delete_mode = delete_mode
        self.update_controls()
        if self.session and self.session.current is None:
            self.show_image()
        return None

    def open_settings(self):
        """
        Opens the settings window: click a shortcut button, then press the new
        key. Changes take effect only after Apply.
        """
        if self.settings_window is not None and self.settings_window.winfo_exists():
            self.settings_window.focus()
            return
        window = ctk.CTkToplevel(self.master)
        self.settings_window = window
        window.title("PicCull Settings")
        window.transient(self.master)
        window.resizable(False, False)
        pending = dict(self.keybindings)
        capture = {'action': None}
        key_buttons = {}

        ctk.CTkLabel(window, text="Keyboard shortcuts", font=ctk.CTkFont(size=15, weight='bold')).grid(
            row=0, column=0, columnspan=2, sticky='w', padx=16, pady=(16, 4))
        ctk.CTkLabel(window, text="Click a shortcut, then press the new key.",
                     text_color=('gray30', 'gray70')).grid(row=1, column=0, columnspan=2, sticky='w', padx=16)

        def start_capture(action):
            if capture['action']:
                key_buttons[capture['action']].configure(text=describe_sequence(pending[capture['action']]))
            capture['action'] = action
            key_buttons[action].configure(text="Press a key…  (Esc cancels)")
            window.focus_force()

        def on_key(event):
            action = capture['action']
            if action is None:
                return None
            if event.keysym == 'Escape':
                capture['action'] = None
                key_buttons[action].configure(text=describe_sequence(pending[action]))
                return 'break'
            sequence = event_to_sequence(event)
            if sequence is None:
                return 'break'
            pending[action] = sequence
            capture['action'] = None
            key_buttons[action].configure(text=describe_sequence(sequence))
            error_label.configure(text="")
            return 'break'

        window.bind('<KeyPress>', on_key)
        row = 2
        for action, title in ACTIONS.items():
            ctk.CTkLabel(window, text=title).grid(row=row, column=0, sticky='w', padx=16, pady=4)
            key_buttons[action] = ctk.CTkButton(window, text=describe_sequence(pending[action]), width=200,
                                                fg_color='transparent', border_width=2,
                                                text_color=('gray10', 'gray90'),
                                                command=lambda a=action: start_capture(a))
            key_buttons[action].grid(row=row, column=1, sticky='e', padx=16, pady=4)
            row += 1
        ctk.CTkLabel(window, text=f"Open folder: {describe_sequence(OPEN_SHORTCUT)} (fixed)",
                     text_color=('gray30', 'gray70')).grid(row=row, column=0, columnspan=2, sticky='w', padx=16)
        row += 1

        ctk.CTkLabel(window, text="When culling", font=ctk.CTkFont(size=15, weight='bold')).grid(
            row=row, column=0, columnspan=2, sticky='w', padx=16, pady=(16, 4))
        row += 1
        mode = tk.StringVar(window, value='delete' if self.delete_mode else 'move')
        ctk.CTkRadioButton(window, text=f"Move to “{CULLED_DIR_NAME}” folder (recommended, undoable)",
                           variable=mode, value='move').grid(row=row, column=0, columnspan=2, sticky='w',
                                                              padx=16, pady=4)
        row += 1
        ctk.CTkRadioButton(window, text="Delete permanently (asks every time, cannot be undone)",
                           variable=mode, value='delete', text_color=('#B00020', '#FF6B6B')).grid(
            row=row, column=0, columnspan=2, sticky='w', padx=16, pady=4)
        row += 1

        error_label = ctk.CTkLabel(window, text="", text_color=('#B00020', '#FF6B6B'), wraplength=420)
        error_label.grid(row=row, column=0, columnspan=2, sticky='w', padx=16)
        row += 1

        def close():
            self.settings_window = None
            window.grab_release()
            window.destroy()

        def apply():
            error = self.apply_settings(pending, mode.get() == 'delete')
            if error:
                error_label.configure(text=error)
                mode.set('delete' if self.delete_mode else 'move')
            else:
                close()

        buttons = ctk.CTkFrame(window, fg_color='transparent')
        buttons.grid(row=row, column=0, columnspan=2, sticky='e', padx=8, pady=(8, 16))
        ctk.CTkButton(buttons, text="Cancel", fg_color='transparent', border_width=2,
                      text_color=('gray10', 'gray90'), command=close).grid(row=0, column=0, padx=8)
        ctk.CTkButton(buttons, text="Apply", command=apply).grid(row=0, column=1, padx=8)
        window.protocol('WM_DELETE_WINDOW', close)
        window.after(100, lambda: window.winfo_exists() and window.grab_set())

    # ---- shutdown ----------------------------------------------------------

    CLOSE_WAIT_S = 5.0

    def close(self):
        """
        Stops background preview work and closes the window.

        Queued previews are cancelled; ones already decoding are waited for
        (up to CLOSE_WAIT_S, while still handling Tk events) before the window
        is destroyed. A worker that outlived the Tk main loop could otherwise
        end up finalizing Tk objects (fonts of destroyed widgets) when Python's
        garbage collector runs in that thread; tkinter then waits ~1 s per
        object for a main loop that is gone. That stalled the test suite for
        minutes and could likewise delay quitting.
        """
        self._executor.shutdown(wait=False, cancel_futures=True)
        running = [future for _stamp, future in self._pending.values() if not future.done()]
        deadline = time.monotonic() + self.CLOSE_WAIT_S
        while any(not future.done() for future in running) and time.monotonic() < deadline:
            try:
                self.master.update()
            except TclError:
                break
            time.sleep(0.005)
        self._pending.clear()
        self.master.destroy()


def main(argv=None):
    """
    Starts PicCull. An optional folder argument is opened at startup.
    """
    parser = argparse.ArgumentParser(prog='piccull',
                                     description="Review a folder of images one by one and cull the rejects.")
    parser.add_argument('directory', nargs='?', help="folder of images to open at startup")
    args = parser.parse_args(argv)
    if args.directory and not os.path.isdir(args.directory):
        parser.error(f"not a folder: {args.directory}")

    root = ctk.CTk()
    app = PicCull(root)
    if args.directory:
        app.open_directory(args.directory)
    root.mainloop()
    return 0


if __name__ == '__main__':
    sys.exit(main())
