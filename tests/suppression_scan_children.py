"""Scan processes that misbehave, for tests/test_suppression_answer.py. A module of its own, so a scan
process imports only this."""
from __future__ import annotations

import os
import time


def slow(send, *args) -> None:
    """A scan that never ends on its own."""
    time.sleep(60)


def dies(send, *args) -> None:
    """A scan process that dies, as one the system kills for its memory does."""
    os._exit(3)
