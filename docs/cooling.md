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
A bit-identical value can also count as frozen after a set time, off by default.

## Replay in the control site
`illuminate serve --cooling-replay demo` (or a path to a trace file) shows the policy replaying a trace in the site's Cooling panel and in the `cooling` block of `GET /api/state`, looping one row a second.
It is display only: the replay is never attached to the engine or an output, and there is no cooling endpoint that accepts a change.
Without the flag the block reads `{"source": "none", "state": "disabled"}`.
The trace format is in the docstring of `src/podle/cooling/replay.py`.
