# Cooling (not live yet)

What PodleIlluminate would do with fan and pump speeds, built and tested without touching them.
This is preparation for stage 1 of the handover, not live stage 1: a real cooling run is refused, and only a dry run works.
Outside it, one thing does set a real speed: running a profile that drives the pump holds the pump at about 3000 rpm, because the pump's screen and speed share one command ([below](#the-pump-command-block)).
Fan speeds are never written.
Live control waits until it is proven safe on this PC: nothing yet shows what keeps it cool when no program commands the fans and pump.
Protocol facts and limits: `data/lcd-pictures-cooling/report.md`.

## Pieces
- Tachs and coolant will come from the RF receiver's status reply; the policy only takes already-parsed, timestamped values.
- `src/podle/cooling/policy.py`: the pure decision. One `Sample` a second in, one `Decision` out.
- `src/podle/cooling/sensors.py`: the CPU Tctl/Tdie adapter, and `FakeCpuFeed` to drive it.
- `src/podle/cooling/replay.py`: runs a JSON trace through both and serves the result to the control site.
- `src/podle/cooling/loop.py`: runs the policy once a second in a dry run of `fixed-full` (below).

## Modes
- `disabled` (the default): decides nothing and writes nothing.
- `fixed-full`: every fan group at duty 255 and the pump at code 0 (3200 rpm), whatever the temperatures.
  This is the first mode a supervised live trial would use.
  It needs no CPU temperature, so a missing one is not a fault in this mode.
- `curve`: the candidate CPU curve, never below each group's floor.
  Floors start at 255, so until a floor is qualified under load the curve changes nothing.

## Limits
Every limit is a frozen dataclass field that can only be set more conservatively than the plan's value.

| Rule | Value |
|---|---|
| Fan curve | CPU <= 50 C 80%, 65 C 90%, >= 75 C 100%, linear between, rounded up to counts (204, 230, 255) |
| Fan floor | Per group, 204..255; 255 until qualified |
| Forbidden duties | 0 (stop) and 6 (motherboard-sync sentinel) can never be produced |
| Pump | Code 0 (3200 rpm) unless the optional pump curve is on |
| Pump curve | Code 90 (3000), code 45 (3100) at CPU >= 60 C or water >= 33 C, code 0 at CPU >= 65 C or water >= 34 C; faster wins |
| Increase | Immediate |
| Decrease | Needs 3 C of hysteresis held for 15 s, then at most 5 counts a second (pump: one level per 15 s hold) |
| Warm-up | Three consecutive valid samples before anything may drop |
| Stale input | Older than 3 s |
| Missed deadline | More than 2 s between samples |

## Faults
Any of these latches a fault, cancels every queued decrease and asks for full speed:
a missing, non-finite, out-of-range, future or stale CPU (`curve` only), coolant or tach reading;
a zero tach; a tach under its calibrated band for 5 s; a missed deadline or time going backwards;
a resume from sleep; a failed write; a CPU reading the sensor adapter withheld (`curve` only).

Full speed is asked only of targets still verified.
A target whose identity was lost gets no write at all, and a competing RF owner or lost transport inhibits every write.
The state is then `unverified`, since guessing a slot over an uncertain link could rebind a device.

A latch holds until `reset` with a clean sample (every target verified, sole owner, link up, all inputs fresh).
A reset lowers nothing by itself: warm-up and the 15 s hold start again.

## Dry run of `fixed-full`
```bash
illuminate serve --dry-run --cooling fixed-full --fan-reference captures.json
```
`CoolingLoop` steps on its own thread: it reads the receiver's status, asks the policy, then writes the fan commands and the pump block into the dry-run transport.
The status comes from a simulated receiver, because nothing opens the real one yet, so the readings on the site are made up.
`--cooling` is `disabled` by default, exists only on `serve`, and no request to the site can change it.
It refuses `--no-lcd`, `--preview-only`, `--cooling-replay`, and a profile whose `[lcd]` sets a `pump_code`.

- A fan command is written only when the group reports a duty more than 5 counts off, as L-Connect does; the pump block goes out on every step where the policy may write to the pump.
- Cooling is the only sender of the pump block: startup, a profile switch, a refresh and the periodic screen update send none.
  When the policy writes nothing to the pump, nothing is written, and a new profile reaches the pump screen with cooling's next block.
- Cooling goes ahead of lighting: an upload steps aside between devices (`src/podle/wireless/dongle_lock.py`), so cooling waits for one device at most.
  Whether that fits the 2 s deadline on the real dongle is still to be measured.
- A paused or failed lighting run doesn't stop cooling.
- Nothing in a dry run resets the policy, so a latched fault clears only with a restart.

### When the bindings change
The site's Refresh re-reads the whole inventory from the run's registry source and re-checks the fan map against it, before any new route is used.
With `--registry snapshot`, L-Connect's saved list is checked too when it is there, at startup and on Refresh, so a pure reorder counts.
At startup, captures taken under another saved order or other bindings are refused before anything opens.
- Nothing moved: cooling carries on, with no lost beat and no new warm-up.
- A re-bind or reorder, including one that moves L-Connect away from the snapshot: the map is stale until a restart with a new capture.
  No fan is written, the state is `unverified` with the reason on the site, the heartbeat stops, and the pump stays at full speed while its own binding holds.
- The pump's own binding (bound, master, channel, rx, device type) differs, or the pump is gone, in any inventory read: the pump is not written either, until a restart, even if the old binding comes back.
  When the inventory can't be parsed or isn't consistent, L-Connect's saved list is still read for this, and if that list is there but can't be read or parsed, the pump counts as moved.
- An inventory that is there but can't be parsed, or isn't consistent (mid-rebind, for one), also makes the map stale, and Refresh reports the error.
  The site then says that the inventory could not be read as one consistent list, gives the error, and asks for a restart once L-Connect's list is intact.
  Once a read inventory shows that the bindings changed, the site says that instead, and a later unreadable list doesn't replace it.
  So a saved list that can't be parsed, a half-written one included, stops the fans and the pump until a restart.
- An inventory read that fails on a missing or inaccessible file changes nothing, and Refresh reports it.

### What keeps a real run locked
Each of these refuses on its own:
- `fan_reference.require_live` passes only a map whose digest is in `APPROVED_MAPS`, which is empty.
  The digest covers the captured packets and their recorded topology, so the synthetic fixture can't pass for a real capture.
- `UsbTransport.write_fan` always refuses, and its `write` still refuses `0x12 0x10`, including a payload's later packets sent without an accepted first one.

### The safety net
The run's owner must be able to die, hang or lose the link without leaving the PC on an old fan speed.
The loop writes a heartbeat file (`--cooling-heartbeat`) once as it starts, then moves it once a second, but only after a step that verified every target and wrote what was due.
`scripts/lconnect-handoff.ps1 -HeartbeatPath` watches it: after about 10 s without a beat, or without the file ever appearing, it ends the server, waits until every process of it is gone, and starts L-Connect again.
It starts L-Connect rather than writing full speed itself, because it can't: WinUSB gives the dongle to [one application at a time](https://learn.microsoft.com/en-us/windows-hardware/drivers/usbcon/winusb-considerations), so a hung server keeps everyone else out, and once it is gone L-Connect can take over directly.
Until L-Connect is back, the devices are expected to hold the last speed written, which in this mode is full; that hold has not been measured.
After a sleep the targets are no longer verified, so the beats stop and L-Connect takes over.
There is no protection while the helper itself is dead; L-Connect's services start again at the next boot.
`scripts/lights.ps1` doesn't pass a heartbeat yet: that belongs to the change that unlocks real runs.

### Before it can go live
A supervised capture from this PC, its digest in `APPROVED_MAPS`, a transport for the RX dongle, a real `write_fan`, and the `lights.ps1` flag.
The supervised capture must record each capture's `topology`: read the inventory before and after the capture, and discard the capture if the two differ.
Also a real check that this process is the only RF owner: the loop does not check ownership today.
A real receiver can't detect a pure slot reorder, because the slot is not in its status reply; only re-reading L-Connect's saved list can.

## CPU temperature
The policy accepts only `AMD Ryzen 7 9800X3D` / `CPU (Tctl/Tdie)` in C, the reading L-Connect uses on this PC.
Windows gives a standard user no such value, so a real feed needs a separately approved, read-only collector; none is installed or provisioned here.
The adapter withholds a reading for another chip, sensor or unit, an invalid or non-finite value, a producer restart, a sequence that stops advancing (stale), and new sequence numbers over an unchanged sample time (frozen).

## Replay in the control site
`illuminate serve --cooling-replay demo` (or a path to a trace file) shows the policy replaying a trace in the site's Cooling panel and in the `cooling` block of `GET /api/state`, looping one row a second.
It is display only: the replay is never attached to the engine or an output, and there is no cooling endpoint that accepts a change.
With neither this flag nor `--cooling fixed-full`, the block reads `{"source": "none", "state": "disabled"}`.
The trace format is in the docstring of `src/podle/cooling/replay.py`.

## The pump command block
The HydroShift's LCD block (`0x12 0x21`) also carries the pump speed, so it is a pump command, not just a screen update.
`AioComposer` in `src/podle/wireless/aio.py` is its single owner: every sender hands it the display intent, and it composes the block only when it is written, so the latest pump request always wins.
While the profile decides the speed, the senders are the lighting paths (startup, profile switch, refresh, the periodic update).
While the pump is managed, the only sender is `WirelessOutput.write_cooling`.
The pump speed comes from exactly one source:
- `profile` (today's default): the `pump_code` in a profile's `[lcd]` table, or 90 (3000 rpm) when it names none or there is no `[lcd]` table.
  Every real run of a profile that drives the pump therefore holds it at about 3000 rpm: the block goes out once a second, with the cooler screen's live readings (`docs/screens.md`).
- `managed`: one named owner, which may ask only for codes 0, 45 or 90 (3200, 3100, 3000 rpm) and starts at 0.
  A managed pump's block carries the same screen, default or `[lcd]`.
- `--no-lcd`: no block at all, so the pump speed really is left alone.
Refused, so nothing can quietly fight over the pump: a second owner, in the same output or another one; an `[lcd]` `pump_code` while the pump is managed, or managing while the profile sets one; `[lcd]` settings or a managed pump under `--no-lcd`; a retarget that stops targeting a managed pump; and any code above `MAX_SAFE_PUMP_CODE` (330), checked by the settings, the builder and again by the transport.
Only a `--cooling` dry run uses the managed path.

## Fan reference and dry-run encoder
L-Connect sets fan speed with `0x12 0x10`, which is also its binding command: target MAC, master, rx, channel, a one-based slot (0 unbinds) and four duties.
The slot is a counter over L-Connect's whole device list, non-fans included, so no saved index proves it (`docs/inventory.md`).
`src/podle/cooling/fan_reference.py` therefore takes its envelopes only from L-Connect's own packets.
- `compare(captures, snapshot)` re-frames each passive capture of the sender's USB writes and refuses a missing, reordered, repeated or spliced fragment, or another command inside a payload.
  Per bound fan group it requires every byte but the four duties, plus the USB route, to be identical in every write; four equal duties that are neither 0 nor 6; a nonzero slot no other group uses; the inventory's route; and at least two captures with two different duties.
  Each capture records `topology`, a fingerprint of every binding (saved order, routes and slot evidence) as the inventory was when it was taken.
  A capture whose fingerprint isn't the current inventory's is refused, and one without it (an older file) has to be taken again.
  The resulting map is tied to that recorded fingerprint, so any re-binding or reorder makes it stale, across restarts too.
- `encode_dry_run(map, snapshot, group, FanDuty(counts))` fills a proven envelope's duties and validates the result byte for byte against it.
  The module imports no transport; only the dry-run transport records its commands, after checking them against the proven envelopes again.
Capture file format: the docstring of `load_captures`.
`tests/fixtures/fan-reference/synthetic.json` is synthetic, built from the inventory fixture with the plan's candidate slots 2/3/5; it tests the comparator and proves nothing about the real fans.
Those slots are already out of date: by 2026-12-28 L-Connect had saved the pump first, which would make its counter 3/4/6.
No real capture exists yet; taking one is a separate, supervised step with L-Connect alone on the sender.
