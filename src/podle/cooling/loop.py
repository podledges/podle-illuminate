"""The cooling loop: one policy step a second, on its own thread, apart from lighting.

Each step reads the receiver's status, turns it into a ``Sample``, and hands the ``Decision`` to
``write`` (``WirelessOutput.write_cooling``). Only ``fixed-full`` runs here, and only as a dry run:
``simulated_receiver`` stands in for the RX dongle, which nothing can open yet, and a live run is
refused before it starts (``fan_reference.require_live``).

The heartbeat file is the safety net's input. It moves only after a step that found every target
verified and wrote to all that needed it, so silence means "this process no longer proves it is
cooling", whatever the reason: a hang, a lost dongle, a re-bound fan, a wake from sleep.
``scripts/lconnect-handoff.ps1`` then ends the process and starts L-Connect again.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path

from podle.wireless.fake_rx import FakeDevice, FakeRx
from podle.wireless.inventory import Snapshot
from podle.wireless.status import MAX_PAGES, Binding, Reading, StatusError, StatusMonitor, Topology, parse_reply

from .fan_reference import DryRunFanCommand, FanDuty, ReferenceMap, encode_dry_run, fan_groups
from .policy import CoolingConfig, CoolingPolicy, FanTarget, PumpTarget, Sample, Timestamped
from .replay import Frame

PWM_TOLERANCE = 5  # L-Connect rewrites a duty only when the device reports one further off than this
# Errors that say the devices are not bound as expected, rather than that one reply was damaged.
BINDING_ERRORS = ("missing", "wrong-master", "identity", "membership")

Write = Callable[[list[DryRunFanCommand], int | None], None]


class CoolingLoop:
    """``fixed-full`` for every bound fan group and the pump. An engine output only for its lifecycle:
    opened after the wireless output and closed before it, never driven by frames."""

    name = "cooling"

    def __init__(
        self,
        ref_map: ReferenceMap,
        snap: Snapshot,
        names: dict[str, str],  # MAC -> devices.toml name
        read_status: Callable[[int], bytes],
        write: Write,
        *,
        heartbeat: Path | None = None,
        sole_owner: Callable[[], bool] = lambda: True,
        clock: Callable[[], float] = time.monotonic,
    ):
        ref_map.check_current(snap)
        bound = [b for b in snap.bindings if b.bound]
        pumps = [b for b in bound if b.kind == "pump"]
        if len(pumps) != 1:
            raise ValueError(f"cooling needs exactly one bound pump, found {len(pumps)}")
        self._ref_map, self._snap = ref_map, snap
        self._macs = {names.get(mac, mac): mac for mac in (*fan_groups(snap), pumps[0].mac)}
        self._pump = names.get(pumps[0].mac, pumps[0].mac)
        fans = tuple(FanTarget(names.get(mac, mac), b.fans) for mac, b in fan_groups(snap).items())
        for f in fans:
            ref_map.group(self._macs[f.name])  # every group we would write must be proven
        self.policy = CoolingPolicy(CoolingConfig("fixed-full", fans, PumpTarget(self._pump)))
        self._monitor = StatusMonitor(Topology(
            pumps[0].master_mac, pumps[0].channel, {b.mac: Binding(b.rx_type, b.dev_type) for b in bound},
        ))
        self._pages = 1
        self._read_status, self._write = read_status, write
        self._heartbeat, self._beats = heartbeat, 0
        self._sole_owner, self._clock = sole_owner, clock
        self._readings: dict[str, Reading] = {}
        self._write_error: str | None = None
        self._frame: Frame | None = None  # None until every target has been verified once
        self._error: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- lifecycle (engine output) -------------------------------------------------------------
    def open(self) -> None:
        self._beat()  # starts the watchdog's count: a loop that never gets going is silence too
        self._thread = threading.Thread(target=self._run, name="podle-cooling", daemon=True)
        self._thread.start()

    def send(self, frames) -> None:
        pass

    def close(self) -> None:
        """Stop. The last write already asked for full speed, so there is nothing lower to undo."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None

    def _run(self) -> None:
        period = self.policy.config.limits.period_s
        while not self._stop.is_set():
            start = self._clock()
            try:
                self.step()
            except Exception as e:  # no beat for this step; try again on the next
                self._error = f"{type(e).__name__}: {e}"
            self._stop.wait(max(0.0, period - (self._clock() - start)))

    # -- one step --------------------------------------------------------------------------------
    def step(self) -> None:
        self._error = None
        verified, link = self._observe()
        now = self._clock()
        if self._frame is None and len(verified) < len(self._macs):
            return  # freshness takes a few reads to prove; until then nothing may be written
        sample = self._sample(now, verified, link)
        self._write_error = None
        decision = self.policy.step(sample)
        self._frame = Frame(sample, None, decision, self._pump)
        if not decision.writes:
            return
        commands = [
            encode_dry_run(self._ref_map, self._snap, self._macs[name], FanDuty(duty))
            for name, duty in decision.fans.items()
            if duty is not None and self._due(name, duty)
        ]
        try:
            self._write(commands, decision.pump)
        except Exception as e:
            self._write_error = self._error = f"{type(e).__name__}: {e}"
            return
        if decision.pump is not None and None not in decision.fans.values():
            self._beat()  # a target nobody may write to is not being cooled by us

    def _observe(self) -> tuple[frozenset[str], bool]:
        """(targets verified now, whether the link is up)."""
        try:
            page = parse_reply(self._read_status(self._pages), self._pages)
            if not page.complete:  # more devices in range than one page holds: ask for them all
                self._pages = min(page.pages_needed, MAX_PAGES)
                page = parse_reply(self._read_status(self._pages), self._pages)
            self._readings = self._monitor.observe(page, self._clock())
        except StatusError as e:
            self._error = str(e)
            if e.reason in BINDING_ERRORS:
                return frozenset(), True
            # One damaged reply proves nothing either way: the last readings stand, and go stale.
        except OSError as e:
            self._error = f"{type(e).__name__}: {e}"
            return frozenset(), False
        fresh = self._monitor.freshness(self._clock())
        return frozenset(n for n, mac in self._macs.items() if mac in self._readings and fresh[mac].fresh), True

    def _sample(self, now: float, verified: frozenset[str], link: bool) -> Sample:
        fresh = self._monitor.freshness(now)
        tach, water = {}, None
        for name, mac in self._macs.items():
            r = self._readings.get(mac)
            if r is None:
                continue
            at = now - fresh[mac].age_s
            if name == self._pump:
                tach[name] = (Timestamped(float(r.status.pump_rpm), at),)
                water = Timestamped(float(r.status.coolant_c), at)
            else:
                tach[name] = tuple(Timestamped(float(v), at) for v in r.status.tach[: r.status.fans])
        # A sleep needs no flag of its own: on Windows this clock counts it, so it is a missed deadline.
        return Sample(at=now, water=water, tach=tach, verified=verified, owner=self._sole_owner(),
                      transport=link, write_error=self._write_error)

    def _due(self, name: str, duty: int) -> bool:
        """L-Connect's rule: the fan command also carries the binding, so don't repeat it for nothing."""
        return any(abs(v - duty) > PWM_TOLERANCE for v in self._readings[self._macs[name]].status.pwm)

    def _beat(self) -> None:
        if self._heartbeat is not None:
            self._beats += 1
            self._heartbeat.write_text(str(self._beats), encoding="ascii")

    # -- for the control site ----------------------------------------------------------------------
    def as_dict(self) -> dict:
        frame = self._frame
        body = {"state": "starting", "faults": [], "water": None, "targets": []} if frame is None else frame.as_dict()
        return {**body, "source": "dry-run", "mode": self.policy.config.mode, "cpu": None, "error": self._error}


def simulated_receiver(snap: Snapshot, clock: Callable[[], float] = time.monotonic) -> Callable[[int], bytes]:
    """Status replies for a dry run: the inventory's bindings, spinning steadily. Made-up readings."""
    devices = [
        FakeDevice(b.mac, rx_type=b.rx_type, dev_type=b.dev_type, fans=b.fans, master_mac=b.master_mac,
                   channel=b.channel,
                   tach=(0, 0, 0, 3200) if b.kind == "pump" else (1900,) * b.fans + (0,) * (4 - b.fans),
                   fans_type=(0, 0, 0, 30) if b.kind == "pump" else (0, 0, 0, 0))
        for b in snap.bindings if b.bound
    ]
    rx = FakeRx(devices, now=clock())

    def read(pages: int) -> bytes:
        rx.now = clock()
        return rx.read_status(pages)

    return read
