"""Who gets the sender dongle, and in what order. Threads only: nothing here opens USB."""

import threading
import time

import pytest

from podle.wireless.dongle_lock import DongleLock


def waiting(lock, n=1):
    end = time.monotonic() + 5
    while lock._urgent < n:
        assert time.monotonic() < end, "the urgent caller never queued"
        time.sleep(0.001)


def run(fn):
    t = threading.Thread(target=fn, daemon=True)
    t.start()
    return t


def urgent(lock, order, name="cooling"):
    def go():
        with lock.urgent():
            order.append(name)
    return go


def test_an_upload_steps_aside_for_cooling_and_nobody_else():
    lock, order = DongleLock(), []

    def other():
        with lock:
            order.append("other upload")

    with lock:
        order.append("device 1")
        threads = [run(other), run(urgent(lock, order))]
        waiting(lock)
        lock.yield_to_urgent()
        order.append("device 2")
    for t in threads:
        t.join(5)
    assert order == ["device 1", "cooling", "device 2", "other upload"]


def test_stepping_aside_with_nobody_waiting_keeps_the_dongle():
    lock, order = DongleLock(), []
    with lock:
        lock.yield_to_urgent()
        t = run(urgent(lock, order))
        waiting(lock)
        time.sleep(0.05)
        assert order == []
    t.join(5)
    assert order == ["cooling"]


def test_an_error_releases_it():
    lock = DongleLock()
    for how in (lambda: lock, lock.urgent):
        with pytest.raises(OSError), how():
            raise OSError("write failed")
    with lock:
        pass


def test_an_interrupt_while_stepped_aside_does_not_wedge_it(monkeypatch):
    """Ctrl+C during the first upload: closing must still get the dongle, once cooling lets go."""
    lock, release, order = DongleLock(), threading.Event(), []

    def cooling():
        with lock.urgent():
            order.append("cooling")
            release.wait(5)

    def interrupted(predicate):
        while not order:
            lock._cond.wait(0.01)
        raise KeyboardInterrupt

    def close():
        with lock:
            order.append("close")

    with pytest.raises(KeyboardInterrupt), lock:
        c = run(cooling)
        waiting(lock)
        with monkeypatch.context() as m:
            m.setattr(lock._cond, "wait_for", interrupted)
            lock.yield_to_urgent()
    closer = run(close)
    time.sleep(0.05)
    assert order == ["cooling"], "closed while cooling was still writing"
    release.set()
    for t in (c, closer):
        t.join(5)
    assert order == ["cooling", "close"]
