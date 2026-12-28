"""Off, music or voice: what makes the lights react, on any profile.

- `off`: the theme alone. Sound changes nothing.
- `music`: the profile's `[[reaction]]` blocks, or `MUSIC` when it has none and its theme does not
  listen to sound itself.
- `voice`: the profile's `[[voice]]` blocks, or `VOICE`: calm until Podoodle or Liann speaks.

The wireless devices play uploaded loops, so nothing live reaches them between uploads.
`beat_shape` and `speech_shape` are what a loop plays instead: a beat at the song's tempo and a
speech-like swell, both repeating exactly once the loop does. How often a loop may be replaced, and
so how late a change shows, is decided in `podle.outputs.wireless`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from types import ModuleType
from typing import Callable

from podle.config import REACT_MODES as MODES
from podle.config import Device, Profile
from podle.reactions import compose, make_reaction
from podle.signals.analysis import KEYS as AUDIO_KEYS

# Brightness only, so they keep the colours of whatever profile they land on.
MUSIC = (
    {"type": "intensity", "source": "level", "floor": 0.6, "ceiling": 1.15, "smooth": 0.1},
    {"type": "intensity", "source": "beat", "floor": 1.0, "ceiling": 1.45},
)
VOICE = ({"type": "speak"},)

SOUND_SIGNALS = ("audio", "fake_audio", "app_audio", "voice")
# Never worth a new loop by themselves: a loop plays its own beat and swell instead of a snapshot of these.
DRAWN = ("beat", "onset", "voice")

# What to expect on the real lights, said the same way in the site and docs/reactivity.md.
DELAY = {
    "off": "",
    "music": "On the PC, louder or quieter shows after 2 to 5 seconds, and a new song's beat after up to 10.",
    "voice": "On the PC, the lights brighten 2 to 4 seconds after she starts and calm down 3 to 5 after she stops.",
}


@dataclass(frozen=True)
class Reactivity:
    """One profile in one mode: the signals it needs, and how to draw it."""

    mode: str
    signals: tuple[str, ...]
    watch: tuple[str, ...]  # signals whose change is worth a new wireless loop
    still: dict | None  # fed to the theme instead of the live signals, or None in music mode
    reactions: tuple[dict, ...]
    theme: ModuleType
    wireless: dict  # the profile's [wireless] settings, with [wireless.<mode>] on top

    def render(self, devices: list[Device], loop: bool = False) -> Callable:
        """A render function with reaction state of its own: the live view and the loops each need one.

        A `loop` is not smoothed: its shapes are smooth already, and smoothing would carry the end of
        one loop into the start of the next, a flash that then repeats every time round.
        """
        draw, still = self.theme.render, self.still
        if still is not None:

            def draw(t, signals, params, out, theme=self.theme.render):
                theme(t, still, params, out)

        extra = {"smooth": 0.0} if loop else {}
        reactions = [make_reaction({**r, **extra}, devices) for r in self.reactions]
        for r in reactions:
            needs = _publishers(r.source)
            if needs and not set(needs) & set(self.signals):
                raise ValueError(
                    f"reaction source {r.source!r} needs the {needs[0]} signal, which {self.mode} mode does not run "
                    "here (docs/setup.md says which block each source works in)"
                )
        return compose(draw, reactions)


def plan(profile: Profile, theme: ModuleType, mode: str | None = None) -> Reactivity:
    """`profile` in `mode`, or in the mode it starts in when none is given."""
    mode = check(profile.react if mode is None else mode)
    rest = getattr(theme, "REST", None)  # defined by a theme that listens to sound itself
    signals = [s for s in profile.signals if s not in SOUND_SIGNALS]
    if mode == "music":
        sound = [s for s in profile.signals if s in SOUND_SIGNALS and s != "voice"]
        signals += sound or ["audio"]
        reactions = profile.reactions or (() if rest is not None else MUSIC)
        watch = ["level", *(r.get("source", "level") for r in reactions if r.get("type") != "pulse" or "source" in r)]
    elif mode == "voice":
        signals.append("voice")
        reactions = profile.voice or VOICE
        watch = ["voice.speaking", *(r["source"] for r in reactions if "source" in r)]
    else:
        reactions, watch = (), []
    return Reactivity(
        mode=mode,
        signals=tuple(dict.fromkeys(signals)),
        watch=tuple(k for k in dict.fromkeys(watch) if k not in DRAWN),
        still=None if mode == "music" else dict(rest or {}),
        reactions=tuple(reactions),
        theme=theme,
        wireless={k: v for k, v in {**profile.wireless, **profile.wireless.get(mode, {})}.items() if k not in MODES},
    )


def _publishers(source: str) -> tuple[str, ...]:
    """The signals that publish `source`, or () for a key none of ours is known to."""
    if source in ("voice", "voice.speaking"):
        return ("voice",)
    if source.startswith("app."):
        return ("app_audio",)
    if source.startswith("focus."):
        return ("focus",)
    if source in ("t", "dt"):
        return ("clock",)
    return ("audio", "fake_audio") if source in AUDIO_KEYS else ()


def check(mode) -> str:
    if mode not in MODES:
        raise ValueError(f"unknown reactivity {mode!r}; known: {', '.join(MODES)}")
    return mode


def _turns(t: float, hz: float, period: float) -> float:
    """The angle at `t` of about `hz`, rounded so a loop of `period` seconds holds whole turns."""
    return 2.0 * math.pi * max(1, round(hz * period)) * t / period


def beat_shape(t: float, bpm: float, period: float, live: dict, out: dict) -> None:
    """Write into `out` the sound a loop plays at `t`: a 4/4 beat, as loud as the music in `live` is."""
    beats = t * bpm / 60.0 + 1e-6  # a frame meant for a beat must not land just before it
    accent = 1.0 if int(beats) % 4 == 0 else 0.7
    hit = accent * math.exp(-7.0 * (beats % 1.0))
    level = live.get("level", 0.0)
    out["beat"] = out["onset"] = hit * (0.4 + 0.6 * level)
    out["level"] = min(level * (0.8 + 0.6 * hit), 1.0)
    out["bass"] = min(live.get("bass", 0.0) * (0.6 + 1.2 * hit), 1.0)
    out["mid"] = min(live.get("mid", 0.0) * (1.0 + 0.4 * math.sin(_turns(t, 0.7, period))), 1.0)
    out["treble"] = min(live.get("treble", 0.0) * (1.0 + 0.4 * math.sin(_turns(t, 1.1, period))), 1.0)


def speech_shape(t: float, period: float) -> float:
    """A voice-like swell, 0..1: phrases that rise and fall, with syllables on top."""
    phrase = 0.5 + 0.5 * math.sin(_turns(t, 0.45, period))
    syllables = 0.6 * math.sin(_turns(t, 1.3, period)) + 0.4 * math.sin(_turns(t, 2.1, period) + 1.0)
    return min(max(0.25 + 0.45 * phrase + 0.3 * syllables, 0.0), 1.0)
