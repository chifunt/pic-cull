"""Preview decoding: downscaling, orientation, damaged/unsupported/huge files."""

import gc
import os
import time
import warnings

import pytest

from piccull import PreviewError, load_preview
import synthetic

BOX = (800, 600)


def test_small_image_is_not_upscaled(tmp_path):
    path = synthetic.make_set(str(tmp_path), 1)[0]
    img, size = load_preview(path, BOX)
    assert size == (320, 240) and img.size == (320, 240) and img.mode == "RGB"


def test_large_jpeg_is_downscaled_quickly(tmp_path):
    path = str(tmp_path / "big.jpg")
    synthetic.draw_shape((40, 170, 80), "circle", size=(6000, 4000)).save(path, quality=90)
    start = time.perf_counter()
    img, size = load_preview(path, BOX)
    elapsed = time.perf_counter() - start
    assert size == (6000, 4000)
    assert img.size[0] <= 800 and img.size[1] <= 600
    assert elapsed < 2.0, f"preview took {elapsed:.2f}s"


def test_exif_orientation_is_applied(tmp_path):
    path = synthetic.write_rotated_jpeg(str(tmp_path / "rotated.jpg"), size=(320, 160))
    img, size = load_preview(path, BOX)
    assert size == (160, 320)
    assert img.size == (160, 320)


def test_palette_with_transparency_becomes_rgba(tmp_path):
    path = str(tmp_path / "pal.png")
    img = synthetic.draw_shape((200, 0, 0), "circle").convert("P")
    img.info["transparency"] = 0
    img.save(path, transparency=0)
    preview, _ = load_preview(path, BOX)
    assert preview.mode == "RGBA"


def test_grayscale_becomes_rgb(tmp_path):
    path = str(tmp_path / "gray.png")
    synthetic.draw_shape((90, 90, 90), "diamond").convert("L").save(path)
    assert load_preview(path, BOX)[0].mode == "RGB"


@pytest.mark.parametrize("writer, message", [
    (synthetic.write_not_an_image, "Not a readable image"),
    (synthetic.write_truncated_png, "Could not decode"),
    (synthetic.write_huge_header_png, "Too large to preview"),
])
def test_bad_files_raise_preview_error(tmp_path, writer, message):
    path = writer(str(tmp_path / "bad.png"))
    with pytest.raises(PreviewError, match=message):
        load_preview(path, BOX)


def test_missing_file(tmp_path):
    with pytest.raises(PreviewError, match="no longer exists"):
        load_preview(str(tmp_path / "gone.png"), BOX)


def test_file_handle_is_closed_after_preview(tmp_path):
    path = synthetic.make_set(str(tmp_path), 1, ext="jpg")[0]
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        img, _ = load_preview(path, BOX)
        os.rename(path, path + ".moved")  # would fail on Windows if still open
        del img
        gc.collect()
    assert not [w for w in caught if issubclass(w.category, ResourceWarning)]
