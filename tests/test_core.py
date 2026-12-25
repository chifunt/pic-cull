"""Filesystem core: listing, no-clobber moves, cull/undo session logic."""

import os
import stat
import sys

import pytest

import piccull
from piccull import CullError, CullSession, free_name, list_images, move_no_clobber
from conftest import sha256, snapshot
import synthetic


def names(paths):
    return [os.path.basename(p) for p in paths]


def test_list_images_sorts_naturally_and_skips_non_images(tmp_path):
    for name in ["img10.png", "img2.png", "IMG1.JPG", "notes.txt", ".hidden.png", "._img3.jpg"]:
        synthetic.draw_shape((10, 10, 10), "square").save(tmp_path / "tmp.png")
        os.replace(tmp_path / "tmp.png", tmp_path / name)
    (tmp_path / "folder.png").mkdir()
    (tmp_path / piccull.CULLED_DIR_NAME).mkdir()
    synthetic.draw_shape((1, 2, 3), "circle").save(tmp_path / piccull.CULLED_DIR_NAME / "old.png")

    paths, ignored = list_images(str(tmp_path))
    assert names(paths) == ["IMG1.JPG", "img2.png", "img10.png"]
    assert ignored == 1  # notes.txt; hidden files and folders are not counted


def test_free_name_never_returns_existing_path(tmp_path):
    (tmp_path / "a.png").write_bytes(b"x")
    (tmp_path / "a (1).png").write_bytes(b"x")
    assert free_name(str(tmp_path), "b.png") == str(tmp_path / "b.png")
    assert free_name(str(tmp_path), "a.png") == str(tmp_path / "a (2).png")


def test_move_no_clobber_refuses_existing_destination(tmp_path):
    src = synthetic.make_set(str(tmp_path / "src"), 1)[0]
    dst = tmp_path / "dst.png"
    synthetic.draw_shape((0, 0, 0), "square").save(dst)
    before = snapshot(str(tmp_path))
    with pytest.raises(FileExistsError):
        move_no_clobber(src, str(dst))
    assert snapshot(str(tmp_path)) == before


@pytest.mark.parametrize("hardlinks", [True, False])
def test_move_no_clobber_moves_bytes_intact(tmp_path, monkeypatch, hardlinks):
    if not hardlinks:  # simulate FAT/exFAT/SMB without hard-link support
        monkeypatch.setattr(os, "link", lambda *a, **k: (_ for _ in ()).throw(PermissionError(1, "no links")))
    src = synthetic.make_set(str(tmp_path), 1)[0]
    digest = sha256(src)
    dst = str(tmp_path / "moved.png")
    move_no_clobber(src, dst)
    assert not os.path.exists(src)
    assert sha256(dst) == digest


def test_cull_moves_to_culled_folder_and_advances(shapes):
    session = CullSession(str(shapes))
    session.go(1)
    target = session.current
    digest = sha256(target)
    dest = session.cull()
    assert dest == str(shapes / "pic-culled" / os.path.basename(target))
    assert sha256(dest) == digest and not os.path.exists(target)
    assert names([session.current]) == ["03_blue_triangle.png"]  # next image slides into place
    assert [entry[:2] for entry in session.history] == [(target, dest)]


def test_cull_last_image_lands_on_new_last_image(shapes):
    session = CullSession(str(shapes))
    session.go(3)
    session.cull()
    assert session.index == 2
    assert names([session.current]) == ["03_blue_triangle.png"]


def test_cull_everything_then_undo_everything_restores_identical_files(shapes):
    before = snapshot(str(shapes))
    session = CullSession(str(shapes))
    while session.current:
        session.cull()
    assert session.current is None and session.paths == []
    assert sorted(os.listdir(shapes / "pic-culled")) == sorted(before)
    while session.history:
        session.undo()
    assert snapshot(str(shapes)) == before  # same names, same bytes, nothing left behind
    assert os.listdir(shapes / "pic-culled") == []
    assert names(session.paths) == sorted(before)  # original order restored
    assert names([session.current]) == ["01_red_circle.png"]


def test_name_collision_in_culled_folder_gets_new_name(shapes):
    culled = shapes / "pic-culled"
    culled.mkdir()
    synthetic.draw_shape((0, 0, 0), "square").save(culled / "01_red_circle.png")
    existing = sha256(culled / "01_red_circle.png")
    original = sha256(shapes / "01_red_circle.png")

    dest = CullSession(str(shapes)).cull()
    assert os.path.basename(dest) == "01_red_circle (1).png"
    assert sha256(culled / "01_red_circle.png") == existing  # untouched
    assert sha256(dest) == original


def test_undo_refuses_to_overwrite_a_new_file_with_same_name(shapes):
    session = CullSession(str(shapes))
    dest = session.cull()
    synthetic.draw_shape((9, 9, 9), "circle").save(shapes / "01_red_circle.png")  # user made a new one
    before = snapshot(str(shapes))
    with pytest.raises(CullError, match="Nothing was overwritten"):
        session.undo()
    assert snapshot(str(shapes)) == before
    assert session.history and session.history[-1][1] == dest  # can retry later


def test_undo_when_culled_file_was_removed_externally(shapes):
    session = CullSession(str(shapes))
    dest = session.cull()
    os.remove(dest)
    with pytest.raises(CullError, match="no longer in"):
        session.undo()
    assert session.history == []


def test_delete_mode_removes_file_and_is_not_undoable(shapes):
    session = CullSession(str(shapes))
    target = session.current
    assert session.cull(delete=True) is None
    assert not os.path.exists(target)
    assert not os.path.exists(shapes / "pic-culled")
    assert session.history == []
    with pytest.raises(CullError, match="Nothing to undo"):
        session.undo()


def test_cull_of_file_removed_externally_drops_it_without_side_effects(shapes):
    session = CullSession(str(shapes))
    os.remove(session.current)
    before = snapshot(str(shapes))
    with pytest.raises(CullError, match="no longer exists"):
        session.cull()
    assert snapshot(str(shapes)) == before
    assert names([session.current]) == ["02_green_square.png"]


def test_culled_name_taken_by_a_file_is_reported(shapes):
    (shapes / "pic-culled").write_text("not a folder")
    before = snapshot(str(shapes))
    session = CullSession(str(shapes))
    with pytest.raises(CullError, match="not a folder"):
        session.cull()
    assert snapshot(str(shapes)) == before
    assert len(session.paths) == 4


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="POSIX permissions")
def test_permission_error_is_reported_and_nothing_changes(shapes):
    (shapes / "pic-culled").mkdir()
    os.chmod(shapes, stat.S_IRUSR | stat.S_IXUSR)
    try:
        session = CullSession(str(shapes))
        with pytest.raises(CullError, match="Nothing was changed"):
            session.cull()
        assert len(session.paths) == 4
    finally:
        os.chmod(shapes, stat.S_IRWXU)
    assert len(list_images(str(shapes))[0]) == 4


def test_go_clamps_and_reports_change(shapes):
    session = CullSession(str(shapes))
    assert session.go(-5) is False and session.index == 0
    assert session.go(99) is True and session.index == 3
    assert session.go(3) is False


def test_unreadable_folder_raises_oserror(tmp_path):
    with pytest.raises(OSError):
        CullSession(str(tmp_path / "missing"))
