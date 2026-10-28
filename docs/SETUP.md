# Setup and everyday commands

Everything runs in a normal (non-admin) PowerShell from the project folder:

```powershell
cd C:\Users\ayden\Documents\projects\PodleIlluminate
```

## One-time setup
```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"    # installs podle + audio libraries
.\.venv\Scripts\Activate.ps1                              # puts `illuminate` on PATH for this window
```
If `Activate.ps1` is blocked, run this once: `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`.

## See what the app hears
```powershell
illuminate monitor                 # system audio + per-app levels + focused app, live
illuminate monitor audio           # just the music analysis (level, bass, beat, bpm, ...)
illuminate monitor focus app_audio # find the .exe names for apps.toml
```
Play music to see `level`/`beat`/`bpm` move. The `app_audio` section shows a `playing:` line with every
app making sound, and `focus` shows the focused `.exe`. Copy the names you need into `apps.toml`.

## Try profiles in the browser preview
```powershell
illuminate list                                    # profiles, themes, signals, reactions
illuminate run sakura-music --open                 # Sakura Frost that dances to the music
illuminate run voice-calm --open                   # brightness swells only while Discord talks
illuminate run audio-pulse --open                  # full beat-reactive theme
```
Ctrl+C stops. These only drive the browser preview; the PC lights are untouched until the wireless output lands.

## Make your own
- **New profile:** copy `profiles/sakura-music.toml` and change the theme, palette, or reactions.
- **New reaction:** copy `src/podle/reactions/intensity.py`, rename it, and edit `apply`. Use it with `type = "<file name>"`.
- **New theme:** see `docs/THEMES.md`.
- **Reaction sources** (any signal key): `level bass mid treble beat onset band0..band7` (system audio),
  `app.<group>` (one app's volume), `focus.<group>` (1 while that app is in front).

## Run the tests
```powershell
python -m pytest -q
```
