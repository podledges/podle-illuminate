# Reactivity: off, music or voice

Any profile can react to nothing, to music, or to the voice agents.
Pick it under **React to** in the control site, with `--react` on `illuminate run`, `serve` and `illuminate-leddmx run`, or with `POST /api/react {"mode": "music"}`.
The control site starts in Off before starting any signals, unless launched with an explicit `--react` override.
A mode you pick stays when you change profile but is not saved for next launch.
The standalone `run` commands still use the profile default unless overridden.

| Mode | What the lights do |
|---|---|
| Off | The profile alone. Sound changes nothing. |
| Music | They follow the sound output selected in Windows: loudness, and the beat at the song's tempo. |
| Voice | They stay calm, and turn brighter and swell while Podoodle or Liann speaks. |

## How fast it reacts

The browser preview reacts at once.
The real lights cannot: they play a loop we upload.
Compressing one takes up to about a second, and sending it to all six devices was measured at 796 ms.
So the beat and the swell of a voice are drawn into the loop, and a new loop goes out only when something meaningful changed, or to keep the beat aligned.
They do not follow single words, and the beat is the song's tempo rather than each drum hit.

| Change | Shows on the PC after about |
|---|---|
| Louder or quieter music | 2 to 5 seconds |
| A new song's beat | up to 10 seconds, most of it hearing enough of the song |
| She starts speaking | 2 to 4 seconds |
| She stops speaking | 3 to 5 seconds; a pause under 1.5 seconds does not count as stopping |

These follow from the limits in `src/podle/outputs/wireless.py`; they have not been timed on the case yet.
Automatic uploads are at least 2 seconds apart and keep the dongle busy at most half the time.
The pump LCD block, which also carries the pump speed, goes out between two devices of an upload instead of waiting for all of it.

## Which sound is heard

The lights follow the output device selected in Windows, also when you change it while they run.
THX Spatial is a virtual device: the sound comes out of the output selected inside THX, and that one is listened to, shown as `THX Spatial -> WH-1000XM6`.
THX keeps that choice in the registry (`HKLM\Software\Razer\THX Spatial\Settings\HP`, `HPVirtAudDeviceId`); we read it twice a second and never write it.
For any other virtual device, or when the THX value is missing or out of date, the device whose volume meter moves with the selected one is used.
A device whose meter does not match is never used: the lights stay quiet, and the terminal running them says why, once per search.
Sound is analysed in memory and never stored.

On the PC itself, the site says what is going on: which device is heard, that it is quiet, that its sound can't be found, or why Windows refused.
`illuminate monitor audio` shows the same in a terminal.

## Podoodle and Liann

The `voice` signal connects to the podoodles daemon on this PC (`ws://127.0.0.1:8770`) as an observer.
It is told who is active and how loud she is, about 20 times a second while she can be heard, and never receives audio or words.
When the daemon is not running the lights stay calm, and it keeps trying to connect.
It only connects while Voice is picked.
A podoodles from before observers would take the lights for a robot, so they disconnect from one and the site asks you to update it.

## In a profile

```toml
react = "off"          # the mode it starts in; without it: music if the profile listens to sound, else off

[[reaction]]           # used with music; without any, a gentle default follows loudness and beat (unless the theme listens itself)
type = "intensity"
source = "level"

[[voice]]              # used with voice; without any, the default `speak`
type = "speak"
idle = 0.55            # brightness while nobody speaks
low = 0.95             # while speaking, at the quietest
high = 1.6             # while speaking, at the loudest
```

A profile whose `[wireless]` loop is long needs a shorter one to follow anything, since compressing it is the slow part.
`[wireless.music]` and `[wireless.voice]` override `beats` and `frames_per_beat` for that mode; stay under about 150 frames (`profiles/pink-nebula.toml`).

The reaction types and their options are at the top of each file in `src/podle/reactions/`.
To follow one app instead of everything, for example Discord calls, use its volume meter:

```toml
signals = ["clock", "app_audio"]

[[reaction]]
type = "intensity"
source = "app.discord"   # a group from apps.toml
floor = 0.3
```
