"""
macOS only: checks the copy fallback of move_no_clobber on a real FAT
filesystem (no hard links, like most camera memory cards).

A 32 MB exFAT (or MS-DOS FAT) disk image is created in a temporary folder, attached hidden
from Finder (-nobrowse) at a private mount point, filled with synthetic
shape images, culled and un-culled with CullSession (including a name race
and a changed source), then detached and deleted.

Usage: python tools/fat_volume_probe.py PATH/TO/piccull.py [ExFAT|MS-DOS]
"""

import errno
import hashlib
import importlib.util
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'tests'))
import synthetic  # noqa: E402


def digest(path):
    with open(path, 'rb') as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def tree(folder):
    return {os.path.relpath(os.path.join(root, name), folder): digest(os.path.join(root, name))
            for root, _dirs, names in os.walk(folder) for name in names if not name.startswith('.')}


def main():
    spec = importlib.util.spec_from_file_location('piccull_under_test', sys.argv[1])
    pc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pc)

    with tempfile.TemporaryDirectory(prefix='piccull-fat-') as tmp:
        image, mount = os.path.join(tmp, 'fat.dmg'), os.path.join(tmp, 'mnt')
        os.mkdir(mount)
        fs_type = sys.argv[2] if len(sys.argv) > 2 else 'ExFAT'
        subprocess.run(['hdiutil', 'create', '-size', '32m', '-fs', fs_type, '-volname', 'PICCULL',
                        image], check=True, capture_output=True)
        subprocess.run(['hdiutil', 'attach', '-nobrowse', '-noverify', '-mountpoint', mount, image],
                        check=True, capture_output=True)
        try:
            mounts = subprocess.run(['mount'], capture_output=True, text=True).stdout.splitlines()
            print('mounted:', next((line.split(' on ')[1] for line in mounts if f' on {mount} ' in line
                                    or line.split(' on ')[-1].startswith(os.path.realpath(mount) + ' ')), '?'))
            folder = os.path.join(mount, 'shoot')
            synthetic.make_set(folder, 4)
            probe = os.path.join(folder, 'link-probe')
            try:
                os.link(os.path.join(folder, os.listdir(folder)[0]), probe)
                print('hard link: SUPPORTED (fallback not exercised!)')
                os.unlink(probe)
            except OSError as error:
                print(f'hard link: refused ({errno.errorcode.get(error.errno, error.errno)}) -> copy fallback is used')

            before = tree(folder)
            session = pc.CullSession(folder)
            while session.current:
                session.cull()
            assert sorted(os.listdir(os.path.join(folder, 'pic-culled'))) == sorted(before)
            while session.history:
                session.undo()
            print('cull all + undo all byte-identical:', tree(folder) == before)

            # Name taken between choosing it and creating it (another program).
            real_free_name = pc.free_name

            other = os.path.join(folder, 'pic-culled', '01_red_circle.png')

            def racing_free_name(directory, filename):
                path = real_free_name(directory, filename)
                if not os.path.exists(other):  # taken once, right after it was chosen
                    synthetic.draw_shape((0, 0, 0), 'square').save(other, 'PNG')
                return path
            pc.free_name = racing_free_name
            session = pc.CullSession(folder)
            kept = digest(os.path.join(folder, '01_red_circle.png'))
            dest = session.cull()
            pc.free_name = real_free_name
            print('name race: other file kept:', os.path.exists(other), '| culled as', os.path.basename(dest),
                  '| bytes intact:', digest(dest) == kept)

            # Source rewritten by another program while it is being copied.
            target = session.current
            real_fsync = pc._fsync

            def fsync_then_edit(fd):
                real_fsync(fd)
                with open(target, 'ab') as fh:
                    fh.write(b'edited')
            pc._fsync = fsync_then_edit
            state = tree(folder)
            try:
                session.cull()
                print('changed source: MOVED (unexpected)')
            except pc.CullError as error:
                after = tree(folder)
                print('changed source:', error)
                print('  edited original kept, no partial copy left:',
                      after == {**state, os.path.relpath(target, folder): digest(target)})
            finally:
                pc._fsync = real_fsync
        finally:
            subprocess.run(['hdiutil', 'detach', mount], check=True, capture_output=True)
    print('disk image detached and deleted')


if __name__ == '__main__':
    main()
