import hashlib
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import synthetic  # noqa: E402


def sha256(path):
    with open(path, 'rb') as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def snapshot(directory):
    """{relative path: sha256} for every file under directory."""
    out = {}
    for root, _dirs, files in os.walk(directory):
        for name in files:
            full = os.path.join(root, name)
            out[os.path.relpath(full, directory)] = sha256(full)
    return out


@pytest.fixture
def shapes(tmp_path):
    """A temporary folder with four synthetic shape images."""
    folder = tmp_path / "shapes"
    synthetic.make_set(str(folder), 4)
    return folder
