# Cooling policy (offline)

What PodleIlluminate would do with fan and pump speeds, built and tested without touching them.
L-Connect still owns the real fans and pump: nothing here sends a packet, opens a device, or installs anything.
Live control waits until it is proven safe on this PC: nothing yet shows what keeps it cool when no program commands the fans and pump.
Protocol facts and limits: `data/lcd-pictures-cooling/report.md`.

## Pieces
- Tachs and coolant will come from the RF receiver's status reply; the policy only takes already-parsed, timestamped values.
- `src/podle/cooling/policy.py`: the pure decision. One `Sample` a second in, one `Decision` out.
- `src/podle/cooling/sensors.py`: the CPU Tctl/Tdie adapter, and `FakeCpuFeed` to drive it.
- `src/podle/cooling/replay.py`: runs a JSON trace through both and serves the result to the control site.

## Modes
- `disabled` (the default): decides nothing and writes nothing.
- `fixed-full`: every fan group at duty 255 and the pump at code 0 (3200 rpm), whatever the temperatures.
  This is the first mode a supervised live trial would use.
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
a missing, non-finite, out-of-range, future or stale CPU, coolant or tach reading;
a zero tach; a tach under its calibrated band for 5 s; a missed deadline or time going backwards;
a resume from sleep; a failed write; a CPU reading the sensor adapter withheld.

Full speed is asked only of targets still verified.
A target whose identity was lost gets no write at all, and a competing RF owner or lost transport inhibits every write.
The state is then `unverified`, since guessing a slot over an uncertain link could rebind a device.

A latch holds until `reset` with a clean sample (every target verified, sole owner, link up, all inputs fresh).
A reset lowers nothing by itself: warm-up and the 15 s hold start again.

## CPU temperature
The policy accepts only `AMD Ryzen 7 9800X3D` / `CPU (Tctl/Tdie)` in C, the reading L-Connect uses on this PC.
Windows gives a standard user no such value, so a real feed needs a separately approved, read-only collector; none is installed or provisioned here.
The adapter withholds a reading for another chip, sensor or unit, an invalid or non-finite value, a producer restart, a sequence that stops advancing (stale), and new sequence numbers over an unchanged sample time (frozen).

## Replay in the control site
`illuminate serve --cooling-replay demo` (or a path to a trace file) shows the policy replaying a trace in the site's Cooling panel and in the `cooling` block of `GET /api/state`, looping one row a second.
It is display only: the replay is never attached to the engine or an output, and there is no cooling endpoint that accepts a change.
Without the flag the block reads `{"source": "none", "state": "disabled"}`.
The trace format is in the docstring of `src/podle/cooling/replay.py`.

## The pump command block
The HydroShift's LCD block (`0x12 0x21`) also carries the pump speed, so it is a pump command, not just a screen update.
`AioComposer` in `src/podle/wireless/aio.py` is its single owner: every path that sends it (startup, profile switch, refresh, the periodic update) hands it the display intent, and it composes the block only when it is written, so the latest pump request always wins.
The pump speed comes from exactly one source:
- `profile` (today's default): the `pump_code` in a profile's `[lcd]` table, or 90 (3000 rpm) when it names none.
- `managed`: one named owner, which may ask only for codes 0, 45 or 90 (3200, 3100, 3000 rpm) and starts at 0.
  A managed pump gets its block even without `[lcd]`, on the default display (design 0, white, 100 brightness, 2 s).
- `--no-lcd`: no block at all, so the pump speed really is left alone.
Refused, so nothing can quietly fight over the pump: a second owner, in the same output or another one; an `[lcd]` `pump_code` while the pump is managed, or managing while the profile sets one; `[lcd]` settings or a managed pump under `--no-lcd`; a retarget that stops sending a managed pump's block; and any code above `MAX_SAFE_PUMP_CODE` (330), checked by the settings, the builder and again by the transport.
Nothing calls the managed path yet: it is built and tested offline only.

## Fan reference and dry-run encoder
L-Connect sets fan speed with `0x12 0x10`, which is also its binding command: target MAC, master, rx, channel, a one-based slot (0 unbinds) and four duties.
The slot is a counter over L-Connect's whole device list, non-fans included, so no saved index proves it (`docs/inventory.md`).
`src/podle/cooling/fan_reference.py` therefore takes its envelopes only from L-Connect's own packets.
- `compare(captures, snapshot)` re-frames each passive capture of the sender's USB writes and refuses a missing, reordered, repeated or spliced fragment, or another command inside a payload.
  Per bound fan group it requires every byte but the four duties, plus the USB route, to be identical in every write; four equal duties that are neither 0 nor 6; a nonzero slot no other group uses; the inventory's route; and at least two captures with two different duties.
  The resulting map is tied to a fingerprint of every binding in saved order, so any re-binding or reorder makes it stale.
- `encode_dry_run(map, snapshot, group, FanDuty(counts))` fills a proven envelope's duties and validates the result byte for byte against it.
  It is dry run only: the module imports no transport, nothing in the product imports it, there is no CLI flag for it, and the transport guard still refuses every `0x12 0x10`.
Capture file format: the docstring of `load_captures`.
`tests/fixtures/fan-reference/synthetic.json` is synthetic, built from the inventory fixture with the plan's candidate slots 2/3/5; it tests the comparator and proves nothing about the real fans.
No real capture exists yet; taking one is a separate, supervised step with L-Connect alone on the sender.
