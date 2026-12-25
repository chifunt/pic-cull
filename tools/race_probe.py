"""
Runs the same race scenarios against move_no_clobber from a given piccull.py
(e.g. the 7f37937 version and the current one) and reports whether any file
was overwritten or deleted that should not have been.

Usage: python tools/race_probe.py PATH/TO/piccull.py
Only synthetic shape images in fresh temporary folders are used.
"""

import errno
import importlib.util
import io
import os
import sys
import tempfile
import threading

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'tests'))
import synthetic  # noqa: E402


def png(color, shape):
    buffer = io.BytesIO()
    synthetic.draw_shape(color, shape).save(buffer, 'PNG')
    return buffer.getvalue()


A = png((200, 30, 30), 'circle')    # image being culled
B = png((30, 30, 200), 'square')    # another program's file
C = png((30, 160, 30), 'triangle')  # replacement saved by another program


def load(path):
    spec = importlib.util.spec_from_file_location('piccull_under_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read(path):
    try:
        with open(path, 'rb') as fh:
            return fh.read()
    except OSError:
        return None


class Patch:
    """Temporarily replaces attributes (restored on exit)."""

    def __init__(self, *triples):
        self.triples, self.saved = triples, []

    def __enter__(self):
        for obj, name, value in self.triples:
            self.saved.append((obj, name, getattr(obj, name)))
            setattr(obj, name, value)

    def __exit__(self, *exc):
        for obj, name, value in reversed(self.saved):
            setattr(obj, name, value)


def outcome(fn):
    try:
        fn()
        return 'moved'
    except OSError as error:
        return f'refused ({type(error).__name__})'


def scenario_dst_appears_no_hardlinks(mod, tmp):
    """No hard links (FAT/exFAT/other drive); dst created right after the existence check."""
    src, dst = os.path.join(tmp, 'a.png'), os.path.join(tmp, 'dst.png')
    open(src, 'wb').write(A)

    def link(*_a, **_k):
        open(dst, 'wb').write(B)  # appears now
        raise OSError(errno.EXDEV, 'Cross-device link')

    with Patch((os, 'link', link)):
        result = outcome(lambda: mod.move_no_clobber(src, dst))
    lost = [n for n, data, want in (('other file B', read(dst), B), ('culled A', read(src), A))
            if want not in (read(dst), read(src))]
    return result, lost


def scenario_symlink_dst_appears(mod, tmp):
    """Source is a symlink; dst created right before the move."""
    target = os.path.join(tmp, 'real.png')
    open(target, 'wb').write(A)
    src, dst = os.path.join(tmp, 'link.png'), os.path.join(tmp, 'dst.png')
    os.symlink(target, src)
    real_islink, real_readlink = os.path.islink, os.readlink

    def create_b():
        if not os.path.lexists(dst):
            open(dst, 'wb').write(B)

    def islink(path):
        result = real_islink(path)
        create_b()
        return result

    def readlink(path, *a, **k):
        result = real_readlink(path, *a, **k)
        create_b()
        return result

    with Patch((os.path, 'islink', islink), (os, 'readlink', readlink)):
        result = outcome(lambda: mod.move_no_clobber(src, dst))
    lost = []
    if not (os.path.isfile(dst) and not os.path.islink(dst) and read(dst) == B):
        lost.append('other file B (replaced by the symlink)')
    if read(target) != A:
        lost.append('link target A')
    return result, lost


def scenario_source_replaced_after_link(mod, tmp):
    """Another program saves a new version over src just after it was hard-linked."""
    src, dst = os.path.join(tmp, 'a.png'), os.path.join(tmp, 'dst.png')
    open(src, 'wb').write(A)
    newer = os.path.join(tmp, 'newer.tmp')
    open(newer, 'wb').write(C)
    real_link = os.link

    def link(*a, **k):
        real_link(*a, **k)
        os.replace(newer, src)

    with Patch((os, 'link', link)):
        result = outcome(lambda: mod.move_no_clobber(src, dst))
    lost = [] if C in (read(src), read(dst)) else ['newer version C (never shown to the user)']
    return result, lost


def scenario_threaded(mod, tmp, rounds=300):
    """No hard links; a real second thread creates dst exclusively at the same moment."""
    losses = 0
    with Patch((os, 'link', lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EXDEV, 'x')))):
        for i in range(rounds):
            src, dst = os.path.join(tmp, f's{i}.png'), os.path.join(tmp, f'd{i}.png')
            open(src, 'wb').write(A)
            barrier = threading.Barrier(2)
            won = []

            def competitor():
                barrier.wait()
                try:
                    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
                except FileExistsError:
                    return
                won.append(True)
                with os.fdopen(fd, 'wb') as fh:
                    fh.write(B)

            thread = threading.Thread(target=competitor)
            thread.start()
            barrier.wait()
            try:
                mod.move_no_clobber(src, dst)
            except OSError:
                pass
            thread.join()
            if A not in (read(src), read(dst)) or (won and read(dst) != B):
                losses += 1
    return f'{rounds} rounds', [f'{losses} round(s) lost a file'] if losses else []


def main():
    mod = load(sys.argv[1])
    print(f'move_no_clobber from {sys.argv[1]}')
    for scenario in (scenario_dst_appears_no_hardlinks, scenario_symlink_dst_appears,
                     scenario_source_replaced_after_link, scenario_threaded):
        with tempfile.TemporaryDirectory(prefix='piccull-race-') as tmp:
            result, lost = scenario(mod, tmp)
        verdict = 'DATA LOST: ' + ', '.join(lost) if lost else 'no data lost'
        print(f'- {scenario.__doc__.strip()}\n    -> {result}; {verdict}')


if __name__ == '__main__':
    main()
