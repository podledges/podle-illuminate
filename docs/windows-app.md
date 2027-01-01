# PodleIlluminate for Windows

Download the `podle-illuminate-windows-x64` artifact from the Actions run, extract it and double-click `podle-illuminate-setup.exe`.
Setup installs for the current user only, without admin or an automatic launch.
An upgrade replaces the app's own `src`, `runtime` and `scripts` folders; it never touches your data folder.
Use 64-bit Windows 11 with Microsoft Edge WebView2 Runtime and L-Connect 3 installed.
The app includes its own Python runtime and the existing control site.

## Switch over

1. If `lights.ps1` is running, press Ctrl+C in **that** window and wait for “L-Connect is back in charge.”
   For an optional sign-in run, use the [scheduled stop](startup.md#stop-remove-or-troubleshoot) instead.
2. Open **Start > PodleIlluminate** and choose **Yes** at the Windows prompt.
   Only the small L-Connect helper elevates, once per live launch.
   The window, launcher and server run as you, not as administrator.
3. Check **Active** on your last confirmed profile.
   Right-click the taskbar button and choose **Pin to taskbar** if you want it there permanently.

Closing the window leaves the lights running.
Launch again or choose **Open** from the tray icon to bring the controls forward.
Look under the hidden icons arrow if necessary.
Choose **Open log** for `%LOCALAPPDATA%/PodleIlluminate/desktop.log`.
Choose **Quit** to stop the server and wait for L-Connect to return.
If the window reports an unconfirmed return, check L-Connect 3 and its services immediately before relying on fan or pump speeds.
**L-Connect fan and pump curves are paused throughout a live run.**
See [cooling](cooling.md).

## Data and rollback

Setup remembers the existing `Documents/projects/PodleIlluminate` folder in `HKCU/Software/PodleIlluminate` (`DataHome`).
It reads the profiles, devices and state in place, including pictures and `state/launch.json`; it does not update the checkout or use its Python environment.
If setup cannot find that folder, it stops with a message and changes nothing.
The app resumes your last confirmed profile and never chooses one for you.
On a PC with no launch record yet, run `./scripts/lights.ps1 sakura` from the checkout once first.
The app uses the normal live registry and `127.0.0.1:8877` only, without the optional phone server.
It does not install or change [sign-in startup](startup.md).

To switch back, choose **Quit**, wait for the window to close without a warning, then launch `./scripts/lights.ps1` from the original checkout as before.
Remove the app through **Settings > Apps > Installed apps > PodleIlluminate > Uninstall**.
Profiles, pictures, settings and the data location survive removal.

## Build and verify

On Windows with Python 3.12 x64, the .NET 10 SDK and [development dependencies](setup.md), choose a new output directory:

```powershell
$build = Join-Path $env:TEMP ([guid]::NewGuid().ToString())
python desktop/build.py $build
$env:PODLE_TEST_BUILD = $build
python -m pytest -q tests/test_desktop.py
```

The native WPF window embeds WebView2, without an HTTP-to-native bridge.
It runs the same `scripts/lights.ps1` as manual and scheduled launches, with a private stop and readiness channel.
The bundled `illuminate.exe` is the windowless interpreter itself, not a shim with a second child PID.
It must join the window’s kill-on-close job before it can import the server.
The launcher and elevated helper remain outside this job, so even a killed window leaves the helper watching the actual server PID through restoration.
On sign-out or shutdown the window requests a graceful stop before normal-priority processes exit, closes the job if needed and waits for handback.
It registers a shutdown block reason while it waits, so Windows does not end an app hidden in the tray after five seconds.
Power loss or a forced Windows shutdown can interrupt restoration; check L-Connect on the next sign-in.

### Manual checklist

- Copy `devices.toml`, `apps.toml`, `profiles/` and `state/launch.json` to a new test folder and copy `tests/fixtures/lconnect-2026-12-15/` there as `fixture/`.
- Run `& "$build/app/PodleIlluminate.exe" --dry-run <test-folder>` as a normal user.
  This uses `127.0.0.1:18877`, the fixture registry and the local compression DLL, not the dongle, services or live profile state.
- Check the taskbar icon and window at 100% and 150%, close to tray, launch again and verify one window, then try **Open log** and **Quit**.
- In an isolated test folder, remove the fixture and repeat to check the failure view.
- Only with permission on the real PC: verify one UAC prompt, decline, then accept on a fresh launch and check the lights, saved profile and fan/pump return after Quit and sign-out.
