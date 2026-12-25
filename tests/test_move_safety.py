"""
Fault and race tests for move_no_clobber and the cull/undo paths that use it.

Races are produced two ways, both on synthetic images in temporary folders:
- deterministically, by hooking the exact step where another program could
  act (e.g. create the destination right after the name was chosen), and
- with a real competing thread that creates the destination concurrently.

The invariant everywhere: no file is ever overwritten or deleted except the
source that was actually moved; on failure everything is as it was.
"""

import errno
import io
import os
import shutil
import stat
import sys
import threading

import pytest

import piccull
from piccull import CullError, CullSession, FileChangedError, move_no_clobber
from conftest import sha256, snapshot
import synthetic


def png_bytes(color, shape="circle"):
    buffer = io.BytesIO()
    synthetic.draw_shape(color, shape).save(buffer, "PNG")
    return buffer.getvalue()


A = png_bytes((200, 30, 30), "circle")     # the image being culled
B = png_bytes((30, 30, 200), "square")     # someone else's file
C = png_bytes((30, 160, 30), "triangle")   # a replacement written by another program


def no_hardlinks(monkeypatch, code=errno.EXDEV):
    """Simulates FAT/exFAT, another drive or a share without hard links."""
    def link(*_args, **_kwargs):
        raise OSError(code, os.strerror(code))
    monkeypatch.setattr(os, "link", link)


@pytest.fixture(params=["hardlink", "copy"])
def mode(request, monkeypatch):
    if request.param == "copy":
        no_hardlinks(monkeypatch)
    return request.param


def files(directory):
    return {name: (directory / name).read_bytes() for name in sorted(os.listdir(directory))
            if (directory / name).is_file() and not (directory / name).is_symlink()}


# ---- destination appears concurrently ------------------------------------------

def test_destination_created_after_name_was_chosen_is_never_overwritten(tmp_path, monkeypatch, mode):
    """The 7f37937 gap: a file appearing between the existence check and the move."""
    src, dst = tmp_path / "a.png", tmp_path / "dst.png"
    src.write_bytes(A)
    real_link, real_open = os.link, os.open

    def competitor():
        if not dst.exists():
            dst.write_bytes(B)

    if mode == "hardlink":
        monkeypatch.setattr(os, "link", lambda *a, **k: (competitor(), real_link(*a, **k))[1])
    else:
        def hooked_open(path, flags, *args, **kwargs):
            if os.fspath(path) == str(dst) and flags & os.O_EXCL:
                competitor()
            return real_open(path, flags, *args, **kwargs)
        monkeypatch.setattr(os, "open", hooked_open)

    with pytest.raises(FileExistsError):
        move_no_clobber(str(src), str(dst))
    assert files(tmp_path) == {"a.png": A, "dst.png": B}


def test_cull_takes_next_free_name_when_its_name_is_taken_meanwhile(shapes, monkeypatch, mode):
    culled = shapes / "pic-culled"
    culled.mkdir()
    original = sha256(shapes / "01_red_circle.png")
    real_free_name = piccull.free_name

    def racing_free_name(directory, filename):
        path = real_free_name(directory, filename)
        if not os.path.exists(os.path.join(directory, "01_red_circle.png")):
            with open(os.path.join(directory, "01_red_circle.png"), "wb") as fh:
                fh.write(B)  # another PicCull / sync client got there first
        return path

    monkeypatch.setattr(piccull, "free_name", racing_free_name)
    session = CullSession(str(shapes))
    dest = session.cull()
    assert os.path.basename(dest) == "01_red_circle (1).png"
    assert (culled / "01_red_circle.png").read_bytes() == B
    assert sha256(dest) == original
    assert not (shapes / "01_red_circle.png").exists()


def test_cull_gives_up_cleanly_if_names_keep_being_taken(shapes, monkeypatch):
    monkeypatch.setattr(piccull, "move_no_clobber",
                        lambda *a: (_ for _ in ()).throw(FileExistsError(errno.EEXIST, "taken")))
    before = snapshot(str(shapes))
    session = CullSession(str(shapes))
    with pytest.raises(CullError, match="Nothing was changed"):
        session.cull()
    assert snapshot(str(shapes)) == before and len(session.paths) == 4 and not session.history


def test_real_concurrent_creator_never_loses_either_file(tmp_path, mode):
    """A second thread creates the destination (exclusively) at the same moment."""
    lost = []
    for i in range(120):
        src, dst = tmp_path / f"s{i}.png", tmp_path / f"d{i}.png"
        src.write_bytes(A)
        start = threading.Barrier(2, timeout=10)
        won = []

        def competitor():
            start.wait()
            try:
                fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
            except FileExistsError:
                return
            with os.fdopen(fd, "wb") as fh:
                fh.write(B)
            won.append(True)

        thread = threading.Thread(target=competitor)
        thread.start()
        start.wait()
        try:
            move_no_clobber(str(src), str(dst))
            moved = True
        except FileExistsError:
            moved = False
        thread.join(10)
        assert not thread.is_alive()
        assert moved != bool(won)  # exactly one of the two created dst
        if moved:
            ok = not src.exists() and dst.read_bytes() == A
        else:
            ok = src.read_bytes() == A and dst.read_bytes() == B
        if not ok:
            lost.append(i)
    assert lost == []


# ---- source changes or is replaced during the move -----------------------------

def test_source_written_to_during_copy_is_kept_and_copy_removed(tmp_path, monkeypatch):
    no_hardlinks(monkeypatch)
    src, dst = tmp_path / "a.png", tmp_path / "dst.png"
    src.write_bytes(A)
    real_copy = shutil.copyfileobj

    def copy_while_edited(fsrc, fdst, length=0):
        real_copy(fsrc, fdst, length)
        with open(src, "ab") as fh:  # an editor saves more data meanwhile
            fh.write(b"edited")

    monkeypatch.setattr(shutil, "copyfileobj", copy_while_edited)
    with pytest.raises(FileChangedError):
        move_no_clobber(str(src), str(dst))
    assert files(tmp_path) == {"a.png": A + b"edited"}


def test_source_replaced_before_hard_link_is_not_removed(tmp_path, monkeypatch):
    src, dst = tmp_path / "a.png", tmp_path / "dst.png"
    src.write_bytes(A)
    (tmp_path / "new.tmp").write_bytes(C)
    real_link = os.link

    def link_after_replace(*args, **kwargs):
        os.replace(tmp_path / "new.tmp", src)  # "save as" by another program
        return real_link(*args, **kwargs)

    monkeypatch.setattr(os, "link", link_after_replace)
    with pytest.raises(FileChangedError):
        move_no_clobber(str(src), str(dst))
    assert files(tmp_path) == {"a.png": C}


@pytest.mark.parametrize("swap_at", ["after_copy", "before_remove"])
def test_source_replaced_before_removal_is_kept(tmp_path, monkeypatch, mode, swap_at):
    if swap_at == "after_copy" and mode == "hardlink":
        pytest.skip("no copy step with hard links")
    src, dst = tmp_path / "a.png", tmp_path / "dst.png"
    src.write_bytes(A)
    (tmp_path / "new.tmp").write_bytes(C)

    def swap(*_args, **_kwargs):
        if (tmp_path / "new.tmp").exists():
            os.replace(tmp_path / "new.tmp", src)

    if swap_at == "after_copy":
        monkeypatch.setattr(piccull, "_fsync", lambda fd: (os.fsync(fd), swap()))
    else:
        monkeypatch.setattr(piccull, "_fsync_dir", swap)
    with pytest.raises(FileChangedError):
        move_no_clobber(str(src), str(dst))
    assert files(tmp_path) == {"a.png": C}  # replacement kept; our link/copy removed


def test_cull_reports_changed_source_and_changes_nothing(shapes, monkeypatch):
    replacement = shapes.parent / "replacement.png"
    replacement.write_bytes(C)
    monkeypatch.setattr(piccull, "_fsync_dir", lambda d: os.replace(replacement, shapes / "01_red_circle.png"))
    session = CullSession(str(shapes))
    with pytest.raises(CullError, match="changed or replaced by another program.*Nothing was changed"):
        session.cull()
    assert (shapes / "01_red_circle.png").read_bytes() == C
    assert os.listdir(shapes / "pic-culled") == []
    assert len(session.paths) == 4 and not session.history


def test_source_replaced_by_a_folder_is_refused(tmp_path):
    (tmp_path / "a.png").mkdir()
    with pytest.raises(OSError, match="not a regular file"):
        move_no_clobber(str(tmp_path / "a.png"), str(tmp_path / "dst.png"))
    assert sorted(os.listdir(tmp_path)) == ["a.png"]


# ---- failures part-way through -------------------------------------------------

@pytest.mark.parametrize("failure", [OSError(errno.ENOSPC, "No space left on device"), KeyboardInterrupt()])
def test_failure_during_copy_removes_partial_copy(tmp_path, monkeypatch, failure):
    no_hardlinks(monkeypatch)
    src, dst = tmp_path / "a.png", tmp_path / "dst.png"
    src.write_bytes(A)

    def partial_copy(fsrc, fdst, length=0):
        fdst.write(fsrc.read(100))
        raise failure

    monkeypatch.setattr(shutil, "copyfileobj", partial_copy)
    with pytest.raises(type(failure)):
        move_no_clobber(str(src), str(dst))
    assert files(tmp_path) == {"a.png": A}


def test_fsync_failure_removes_copy(tmp_path, monkeypatch):
    no_hardlinks(monkeypatch)
    (tmp_path / "a.png").write_bytes(A)
    monkeypatch.setattr(piccull, "_fsync", lambda fd: (_ for _ in ()).throw(OSError(errno.EIO, "I/O error")))
    with pytest.raises(OSError, match="I/O error"):
        move_no_clobber(str(tmp_path / "a.png"), str(tmp_path / "dst.png"))
    assert files(tmp_path) == {"a.png": A}


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="POSIX permissions")
def test_unremovable_source_keeps_source_and_removes_copy(shapes, mode):
    (shapes / "pic-culled").mkdir()
    before = snapshot(str(shapes))
    os.chmod(shapes, stat.S_IRUSR | stat.S_IXUSR)  # source folder read-only
    try:
        session = CullSession(str(shapes))
        with pytest.raises(CullError, match="Nothing was changed"):
            session.cull()
    finally:
        os.chmod(shapes, stat.S_IRWXU)
    assert snapshot(str(shapes)) == before


@pytest.mark.parametrize("code", [errno.EXDEV, errno.EPERM, errno.EMLINK, getattr(errno, "ENOTSUP", errno.EPERM)])
def test_copy_fallback_keeps_bytes_and_mtime(tmp_path, monkeypatch, code):
    no_hardlinks(monkeypatch, code)
    src, dst = tmp_path / "a.png", tmp_path / "sub" / "dst.png"
    dst.parent.mkdir()
    src.write_bytes(A)
    os.utime(src, ns=(1_600_000_000_000_000_000, 1_600_000_000_123_456_000))
    move_no_clobber(str(src), str(dst))
    assert not src.exists() and dst.read_bytes() == A
    assert os.stat(dst).st_mtime_ns == 1_600_000_000_123_456_000


# ---- symbolic links --------------------------------------------------------------

@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_symlink_is_moved_as_link_and_target_is_untouched(tmp_path, mode):
    library = tmp_path / "library"
    library.mkdir()
    (library / "real.png").write_bytes(A)
    folder = tmp_path / "folder"
    folder.mkdir()
    os.symlink(library / "real.png", folder / "01_link.png")
    synthetic.make_set(str(folder / "x"), 1)  # unrelated subfolder, ignored
    session = CullSession(str(folder))
    assert [os.path.basename(p) for p in session.paths] == ["01_link.png"]

    dest = session.cull()
    assert os.path.islink(dest) and os.readlink(dest) == str(library / "real.png")
    assert not os.path.lexists(folder / "01_link.png")
    assert (library / "real.png").read_bytes() == A
    assert session.undo() == str(folder / "01_link.png")
    assert os.readlink(folder / "01_link.png") == str(library / "real.png")
    assert os.listdir(folder / "pic-culled") == [] and (library / "real.png").read_bytes() == A


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_symlink_destination_taken_is_not_overwritten(tmp_path):
    (tmp_path / "real.png").write_bytes(A)
    os.symlink(tmp_path / "real.png", tmp_path / "link.png")
    (tmp_path / "dst.png").write_bytes(B)
    with pytest.raises(FileExistsError):
        move_no_clobber(str(tmp_path / "link.png"), str(tmp_path / "dst.png"))
    assert os.path.islink(tmp_path / "link.png")
    assert files(tmp_path) == {"dst.png": B, "real.png": A}


# ---- undo ------------------------------------------------------------------------

def test_undo_when_original_name_is_taken_at_the_last_moment(shapes, monkeypatch, mode):
    session = CullSession(str(shapes))
    dest = session.cull()
    real_move = piccull.move_no_clobber

    def racing_move(src, dst):
        with open(dst, "wb") as fh:  # appears after undo's own check
            fh.write(B)
        return real_move(src, dst)

    monkeypatch.setattr(piccull, "move_no_clobber", racing_move)
    with pytest.raises(CullError, match="Nothing was overwritten"):
        session.undo()
    assert (shapes / "01_red_circle.png").read_bytes() == B
    assert os.path.exists(dest) and session.history[-1][1] == dest


def test_undo_refuses_a_culled_file_that_was_replaced(shapes, mode):
    session = CullSession(str(shapes))
    dest = session.cull()
    os.remove(dest)
    with open(dest, "wb") as fh:  # a different file with the same name
        fh.write(B)
    before = snapshot(str(shapes))
    with pytest.raises(CullError, match="changed or replaced after it was culled.*Nothing was moved"):
        session.undo()
    assert snapshot(str(shapes)) == before
    assert session.history == []


def test_cull_undo_round_trip_without_hardlinks_is_byte_identical(shapes, monkeypatch):
    no_hardlinks(monkeypatch)
    before = snapshot(str(shapes))
    mtimes = {n: os.stat(shapes / n).st_mtime_ns for n in before}
    session = CullSession(str(shapes))
    while session.current:
        session.cull()
    while session.history:
        session.undo()
    assert snapshot(str(shapes)) == before
    assert {n: os.stat(shapes / n).st_mtime_ns for n in before} == mtimes
