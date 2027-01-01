# Start Illuminate at Windows sign-in

Use a normal PowerShell in the installed Windows copy, `C:/Users/ayden/Documents/projects/PodleIlluminate`, not a disposable worktree.
Update that copy and install the venv as described in [setup](setup.md).
If this is your first real launch after upgrading, choose an installed theme once (`neon-runner` is an example, not a startup default):

```powershell
./scripts/lights.ps1 -Name neon-runner
```

After the control site comes up, stop it with Ctrl+C and wait for the launcher to confirm L-Connect is back.
The installer requires a saved profile and bindings in the registry the task will use, but never sets either itself.

```powershell
./scripts/install-startup.ps1 -WhatIf
./scripts/install-startup.ps1
```

This installs one `PodleIlluminate Startup` task scoped to your interactive, unelevated Windows sign-in.
It waits 60 seconds and then starts the same launcher without a console or browser, resuming the confirmed profile, starting with React Off and restoring screen choices.
It does not start or wait for Home Assistant, Razer, or other apps, and the delay does not guarantee those apps have finished.
The independent task may wait for UAC consent for the L-Connect helper only; Windows may still take desktop focus for that prompt.
Declining ends this run without touching L-Connect or retrying.

**L-Connect fan and pump curves are paused for the duration of a real session.**
Illuminate does not replace them: it holds the pump at about 3000 rpm and leaves the fan speeds alone; see [cooling](cooling.md).

## Optional Home Assistant access

By default the control site binds only to `127.0.0.1:8877`, uses the live registry, and does not start the phone page.
Use `-BindAddress 0.0.0.0` only if you intentionally want the ordinary unauthenticated controls on the LAN.
Use `-Screens` on the installer only to explicitly enable screens and the Tailscale phone editor together; saved local media can resume without it.
The Home Assistant media API still requires the separate key described in [Home Assistant setup](home-assistant.md).
Use `-Registry snapshot` only if you intentionally use the [imported registry](inventory.md).
Rerun the installer with all desired options when changing or moving the stable installation.

## Stop, remove or troubleshoot

```powershell
./scripts/startup.ps1 -Stop
./scripts/install-startup.ps1 -Remove
```

Stop asks only the current scheduled server from this checkout to exit cleanly and waits for the launcher; inspect `%LOCALAPPDATA%/PodleIlluminate/startup.log` for confirmed L-Connect restoration.
The log records lifecycle outcomes, not credentials, phone links or media, and retains one rotated copy.
If there is no confirmation, check L-Connect and its services before restarting or relying on the fan and pump curves.
Remove prevents future logon starts and does not safely end a session already running.
Do not stop the running task or its process tree to hand control back; use the stop command instead.
Keep `state/screen-images/` when removing the task or rolling back to preserve uploads and crops.
