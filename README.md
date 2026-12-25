# 🥒 PicCull 🥒

PicCull is a user-friendly desktop application designed to streamline your image management process. It provides an intuitive, easy-to-navigate interface that enables users to quickly and efficiently view and cull images in a directory.

## Features
- Navigate through a folder of images (sorted by name, `img2` before `img10`)
- Cull an image by moving it to a `pic-culled` folder inside the same folder — **undoable**
- Optional permanent delete mode, with a confirmation when enabling it and before every deletion
- Never overwrites a file: name clashes in `pic-culled` get `name (1).jpg`, and undo refuses to replace a new file
- Fast, responsive previews: decoded in the background at screen size, prefetched, and refitted when the window resizes
- Camera photos are shown upright (EXIF orientation)
- Damaged, unsupported or enormous files show a clear message instead of an old picture or a crash
- Custom keyboard shortcuts — click a shortcut in Settings and press the new key

## Prerequisites
- Python 3.9+ with tkinter
- customtkinter
- PIL (Pillow)

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## How to Run

1. Clone the repository to your local machine:

```bash
git clone https://github.com/Chifunt/pic-cull
```

2. Navigate into the cloned repository:

```bash
cd pic-cull
```

3. Run the application (optionally with a folder to open right away):

```bash
python piccull.py
python piccull.py ~/Pictures/shoot-2026-12
```

## Usage

| Action | Button | Default shortcut |
| --- | --- | --- |
| Open a folder | Open Folder… | ⌘O (macOS) / Ctrl+O |
| Previous / next image | ◀ Prev / Next ▶ | ← / → |
| Cull the image on screen | Cull | ↓ |
| Undo the last cull | ↶ Undo | ⌘Z (macOS) / Ctrl+Z |

- Culled images are moved to `<folder>/pic-culled/`. Undo moves them back; nothing is copied, so undo costs no disk space. The Undo button shows how many culls can be undone for the current folder.
- After culling, the next image slides into place; culling the last image shows the new last image. When everything is culled you can still undo.
- Cull only acts on the image that is actually on screen; while a preview is still loading, Cull waits.
- "Show Culled Folder" opens `pic-culled` in your file manager.
- In **Settings** you can change shortcuts and choose what culling does. Permanent delete has to be confirmed when you switch to it and again for every image, and it cannot be undone. The status bar always shows the current cull mode.
- Supported formats: PNG, JPEG, TIFF, BMP, GIF, WebP (WebP depends on your Pillow build). Other files are ignored and counted when a folder opens.

## Development

Tests only use synthetic, generated shape images in temporary folders:

```bash
.venv/bin/pip install pytest
.venv/bin/python -m pytest
```

The GUI tests open PicCull's own window briefly and drive it via its own methods and Tk events.

## License

This project is licensed under the MIT License. See the LICENSE file for more details.
