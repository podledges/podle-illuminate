# Hardware test 1: one static colour on the pump ring

**Goal:** prove that our encoder and transport can change one device's lighting. The test sends ice cyan
`#5CE1E6` at 50% (a 30-frame static loop, 13 bytes compressed, 20 USB packets) to **HS II S1** only.

**What's at risk:** only the pump ring's lighting, which L-Connect restores when it restarts. The code can only send
effect uploads (`0x12 0x20`) and the read-only master query (`0x11`). Every other command is refused in
`transport.check_effect_packet`.

## Before you start
- Keep the PC **idle**: no game or render running. While L-Connect is closed, **fan and pump curves stop**, and
  everything stays at its last speed (the pump was around 46%). That's fine at idle; just keep the test under ~5 minutes.
- Open an **Administrator** PowerShell for steps 2 and 6, because stopping services needs admin rights.
- In a normal PowerShell, go to the project folder: `cd C:\Users\ayden\Documents\projects\PodleIlluminate` and run `$env:PYTHONPATH = "src"`.

## Steps
1. **Dry run** (already done, and safe to repeat). Check that the device is `HS II S1`, channel 8, rx_type 1, 24 LEDs:
   ```powershell
   python -m podle.wireless.test_upload --device "HS II S1" --color 5CE1E6 --brightness 0.5
   ```
2. **Close L-Connect completely.** Right-click the tray icon and choose Exit. Then, in the **admin** shell:
   ```powershell
   Stop-Service LConnectServiceWatcher, LConnectService
   Get-Process "L-Connect*" -ErrorAction SilentlyContinue   # should print nothing
   ```
   Stop the watcher first, otherwise it restarts the service. Our code refuses to run if any L-Connect process is still running.
3. **Find the master dongle.** There are 3 sender dongles, and this sends one read-only query to each:
   ```powershell
   python -m podle.wireless.test_upload --find-master
   ```
   Note the index marked `<-- master` (it should be `d6:13:7e:72:ab:3c`). **If none is marked, stop and go to step 6.**
4. **Send the test effect.** Replace `N` with the index from step 3. The command checks the dongle's MAC again before
   sending anything, and asks you to type `send`:
   ```powershell
   python -m podle.wireless.test_upload --device "HS II S1" --color 5CE1E6 --brightness 0.5 --usb-index N --send
   ```
5. **Look at the case** and write down:
   - Does the pump ring turn solid ice cyan, at about half brightness? How long after the command?
   - Did *anything else* change (fans, strimers, the pump LCD, fan or pump noise)?
   - The `SENT in … ms` line.
6. **Restore** (always do this, even if something failed). In the admin shell:
   ```powershell
   Start-Service LConnectService, LConnectServiceWatcher
   ```
   Then start L-Connect 3 from the Start menu. It sees that the pump has a different effect index and re-uploads
   its own effect, so the pump ring should go back to your profile within a few seconds. If it doesn't, re-apply your
   profile in L-Connect. If L-Connect misbehaves, restore `backups/lconnect-2026-10-29/` into
   `C:\ProgramData\Lian-Li\L-Connect 3\`.

## Abort at any point
If anything other than the pump ring changes, or fans or the pump sound different: press Ctrl+C and go straight to step 6.

## What we learn
- Whether the packet format and the master/channel/rx_type values are right (the ring changes colour).
- The real upload time for a small loop, which tells us how fast audio-reactive updates can be.
- Whether the colour matches (it confirms RGB order and the brightness scale).
