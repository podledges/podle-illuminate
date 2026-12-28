# Device inventory and `illuminate doctor`

Which wireless devices are bound, on which master, channel and rx, is decided in L-Connect: we never pair or re-bind anything.
PodleIlluminate reads that answer from one of two sources, picked per run with `--registry`:

| Source | What it reads | Use |
|---|---|---|
| `lconnect` (default) | L-Connect's live `C:/ProgramData/Lian-Li/L-Connect 3/slv3/config/savedDevices.config` | everyday runs while L-Connect stays installed |
| `snapshot` | our own `state/inventory.json`, written by `illuminate inventory import` | runs that stand alone when L-Connect's registry is absent; refused whenever L-Connect's bindings drift from it |

`illuminate run` and `illuminate serve` read the selected source at startup, and the control site's Refresh re-reads that same source, never the other one.
The one exception is a `--cooling` dry run on `snapshot`, which also checks L-Connect's saved list against its fan map (`docs/cooling.md`).
A selected source that can't be read stops the run with the reason; nothing silently falls back.

## When L-Connect's registry file is gone

L-Connect writes `savedDevices.config` only while its **Lock bound devices** option is on (L-Connect > L-Wireless, the binding page), and deletes the file the moment the lock goes off.
It can turn the lock off on its own: its service drops the lock when, after the dongle re-enumerates, none of the saved devices match the master any more (`MasterDevice` in its `slv3.dll`).
On this PC that happened at 2026-12-22T07:10:58Z, and every `lconnect` run since stops with "no L-Connect registry" (`data/ha-control-cyberpunk-2026-12-25/report.md`).
The bindings themselves are untouched when that happens: L-Connect keeps driving every device, and only the file is gone.

Two ways back, either one enough:
- Tick **Lock bound devices** again in L-Connect; it rewrites the file at once, and the default `--registry lconnect` works again.
- Drive from our own snapshot: `illuminate inventory import` while the file exists, or `illuminate inventory import --from <folder>` from a copy of L-Connect's data folder that still has it (`backups/`, or `tests/fixtures/lconnect-2026-12-15` while the bindings are the ones recorded there), then `--registry snapshot` on `serve` (or `.\scripts\lights.ps1 -Registry snapshot`).
  With no live file to compare against, the snapshot stands on its own, so check which fan answers to which label after any re-bind.
Code: `src/podle/wireless/registry.py` (sources) and `src/podle/wireless/inventory.py` (import and snapshot).

## Commands

```bash
illuminate doctor                         # read-only health check, safe while L-Connect is running
illuminate inventory import --dry-run     # show what an import would change, write nothing
illuminate inventory import               # write state/inventory.json
illuminate serve --registry snapshot      # drive what the snapshot says is bound
```

`inventory import --from <folder>` reads a copied L-Connect data folder (for example a backup) instead of the live one; `--to <file>` writes elsewhere.
`PODLE_LCONNECT_DATA` and `PODLE_INVENTORY` override the two default locations.

Neither command opens a USB device or writes to L-Connect's folder: they read files and, for `doctor` on Windows, the process list and `sc query`.

## The import

It reads `slv3/config/savedDevices.config`, `BindingSet.Config`, `LcdInfo.Config`, and the wireless controller's `Fan` and `Pump` settings under `device/*/*.0` (gzip JSON).
It refuses, leaving any existing snapshot untouched, when:
- a MAC is listed twice, malformed, or disagrees with its base64 `mac_addr` / `master_mac_addr` copy;
- a bound device is mid-rebind (current master, channel or rx differs from its target);
- bound devices span more than one master or channel, or two of them share an rx;
- two controller `Fan` or `Pump` settings files exist, so the current one can't be told apart;
- any file is larger than 1 MB, or a settings file inflates past 4 MB.

The snapshot is written to a temporary file in the same folder, flushed, then renamed over the old one, so a crash leaves either the old snapshot or the new one.
It refuses to write inside L-Connect's data folder.

## The snapshot (`schema` 1)

Bindings are kept in L-Connect's saved order, the order its own service loads them in.
Per binding: MAC, master, channel, rx, their target values, `dev_type` and the `kind` it maps to (0 fans, 2 and 3 Strimer, 11 pump), group name, LED count, bound state, fan count, and per-fan type code, screen flag and reverse flag.
Strimers and the pump have no fans, even though L-Connect pads every row's per-fan arrays to four entries.

`slot` keeps every index L-Connect has for the binding, side by side: its saved position, `salveIndex`, `SortIndex`, and its position and `iSort` in `BindingSet.Config`.
In the 2026-12-15 list they disagreed (fan groups: saved order 2/3/5, `salveIndex` 0/0/5, `SortIndex` and `BindingSet` order 2/3/6), and L-Connect's fan-speed command treats slot 0 as unbind.
The saved order has moved since (`data/wireless-protocol/report.md`, 2026-12-28).
So the snapshot records the evidence and picks none of it; no fan slot is usable until one is proven on the hardware.

`max_rpm` is the limit in L-Connect's settings for that device (rear and side 1900, bottom 2300, pump 3200 on this PC).
`saved_pwm` and `saved_rpm` are the last readings L-Connect saved: evidence only, neither live nor a safe minimum, and ignored when deciding whether the snapshot is current.

`sources` holds the path, size and SHA-256 of every file read, and `digest` is a SHA-256 over the rest of the snapshot.
A snapshot whose digest doesn't match, or with another `schema`, is refused: import again.

## Staying current

Every time the `snapshot` source is read, it is also compared with L-Connect's live registry when that file exists.
Any binding change there (a device added, removed or re-bound, a different LED count, rx, fan count, or screen or reverse flag) is refused, naming what moved: import again, then check which fan answers to which label before trusting them.
L-Connect re-saving its fan readings, or a fan curve or speed limit edited there, is not a change.
With no L-Connect registry on the PC at all, the snapshot stands on its own.

## What `doctor` reports

- **registry**: how many devices L-Connect has bound, and on which master and channel.
- **slots**: every slot index per device, and a warning naming the fan groups whose indices disagree.
- **limits**: each fan group's and the pump's speed limit from L-Connect's settings.
- **devices**: drift between `devices.toml` and L-Connect (unknown MAC, unbound, LED count, kind).
- **snapshot**: whether `state/inventory.json` exists, verifies, and still matches L-Connect.
- **lcd**: whether L-Connect's `LcdInfo.Config` is empty; when it is (64 NUL bytes here), L-Connect's TL screen controller expects a serial-to-group map there and fails to parse it (its log shows the fan screens failing to open). Doctor only reports it; nothing edits that file.
- **dll**: whether `yuz.dll` and `libusb-1.0.dll`, which the wireless output loads from L-Connect's install, are present.
- **owner**: on Windows, which L-Connect processes are running and the state of its two services; with none running, nothing of L-Connect's is commanding the fans or pump.

It exits 1 when any line is `FAIL` (registry unreadable, a DLL missing, a broken snapshot), else 0.
