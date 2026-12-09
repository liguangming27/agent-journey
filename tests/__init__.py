"""Test package marker.

Marks ``tests`` as a regular package so subprocess helpers can do
``from tests.test_dialectic import _TestSigner`` when the repository root is on
PYTHONPATH. It is *not* the mechanism that forces ``src`` onto the path:
``python3 -m unittest discover -s tests -q`` treats ``tests/`` itself as the
top-level directory and imports each module as a bare top-level module, so this
``__init__`` is never executed during discovery. Every test module therefore
inserts the repository ``src/`` directory onto ``sys.path`` itself, and the
subprocess helpers point ``PYTHONPATH`` at the same ``src`` so the CLI never
falls back to an ambient install.
"""
