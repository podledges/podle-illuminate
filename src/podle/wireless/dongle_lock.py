"""Who may use the sender dongle now: one holder at a time, with cooling first in the queue.

A lighting upload holds the dongle for every device it writes, which can take longer than cooling's
one-second beat. So an upload calls ``yield_to_urgent`` between devices, where stopping is safe, and
an ``urgent`` holder waits for one device at most. Nobody else gets in during that hand-over: the
upload finds the dongle as it left it.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager


class DongleLock:
    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._held = False
        self._urgent = 0  # urgent callers waiting
        self._lent = False  # a holder has stepped aside and will be back

    def __enter__(self) -> "DongleLock":
        with self._cond:
            self._cond.wait_for(lambda: not (self._held or self._urgent or self._lent))
            self._held = True
        return self

    def __exit__(self, *exc) -> None:
        with self._cond:
            if self._lent:  # interrupted while stepped aside: what is held now is not ours to release
                self._lent = False
            else:
                self._held = False
            self._cond.notify_all()

    @contextmanager
    def urgent(self):
        with self._cond:
            self._urgent += 1
            try:
                self._cond.wait_for(lambda: not self._held)
                self._held = True
            finally:
                self._urgent -= 1
        try:
            yield
        finally:
            with self._cond:
                self._held = False
                self._cond.notify_all()

    def yield_to_urgent(self) -> None:
        """Called by the holder where it can safely pause: let every waiting urgent caller go first."""
        with self._cond:
            if not self._urgent:
                return
            self._held, self._lent = False, True
            self._cond.notify_all()
            self._cond.wait_for(lambda: not (self._held or self._urgent))
            self._held, self._lent = True, False
