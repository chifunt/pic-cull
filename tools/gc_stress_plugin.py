"""
pytest plugin for hang hunting: makes Python's cyclic garbage collector run
far more often, in whichever thread happens to allocate, to amplify
GC-timing-dependent stalls. Use: PYTHONPATH=tools pytest -p gc_stress_plugin
"""

import gc


def pytest_configure(config):
    gc.set_threshold(100, 2, 2)
