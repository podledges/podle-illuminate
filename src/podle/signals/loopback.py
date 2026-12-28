"""Windows output devices as `audio.py` needs them: which one is selected, how loud each is, and its loopback.

Everything here only reads. Nothing changes the selected device, a volume, or what is playing, and no
audio is ever kept: a block is handed to the analyser and dropped.

One instance belongs to one thread (COM), from `WindowsLoopback()` to `close()`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import numpy as np

FRAMES_PER_BUFFER = 1024
FRIENDLY_NAME = ("{a45c254e-df1c-4efd-8020-67d146a850e0}", 14)  # PKEY_Device_FriendlyName
HARDWARE_ID = ("{a8b865dd-2e3d-4094-ad97-e593a70c75d6}", 8)  # the driver's own id, whatever the device is called
RENDER, CONSOLE, ACTIVE, CLSCTX_ALL = 0, 0, 1, 23
# THX Spatial (Razer) plays through the output picked inside its own app and keeps that device's
# Windows id here. A normal user can read it; we never write it.
THX_HARDWARE_ID = "ROOT\\RZTHXSPATIAL"
THX_SETTINGS = (r"Software\Razer\THX Spatial\Settings\HP", "HPVirtAudDeviceId")
_GENERIC = re.compile(r"^(?:Speakers?|Headphones?|Headset|Headset Earphone|Digital Audio)\s*\((.+)\)$")


@dataclass(frozen=True)
class Endpoint:
    """One active output device. `id` is Windows' own id, which stays the same across restarts."""

    id: str
    name: str

    @property
    def label(self) -> str:
        """The part of Windows' name that tells devices apart: 'Headphones (WH-1000XM6)' -> 'WH-1000XM6'."""
        m = _GENERIC.match(self.name)
        return m.group(1) if m else self.name


def thx_output() -> str:
    """The id of the output selected inside THX Spatial, or "" when THX has not stored one."""
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, THX_SETTINGS[0], 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY
        ) as key:
            value, kind = winreg.QueryValueEx(key, THX_SETTINGS[1])
    except OSError:
        return ""
    return value if kind == winreg.REG_SZ else ""


def _property(device, key: tuple[str, int]) -> str:
    from comtypes import GUID
    from pycaw.api.mmdeviceapi import PROPERTYKEY

    k = PROPERTYKEY()
    k.fmtid, k.pid = GUID(key[0]), key[1]
    value = device.OpenPropertyStore(0).GetValue(k).GetValue()
    return value if isinstance(value, str) else ""


class LoopbackStream:
    """What one output device is playing, as mono float blocks."""

    def __init__(self, pa, info: dict):
        import pyaudiowpatch as pyaudio

        self.rate, self._channels = int(info["defaultSampleRate"]), int(info["maxInputChannels"])
        self._stream = pa.open(
            format=pyaudio.paFloat32, channels=self._channels, rate=self.rate, input=True,
            input_device_index=info["index"], frames_per_buffer=FRAMES_PER_BUFFER,
        )

    def available(self) -> int:
        return self._stream.get_read_available()

    def read(self, out: np.ndarray) -> None:
        """Fill `out` with the next `out.size` mono samples. Only call it with that many available."""
        raw = self._stream.read(out.size, exception_on_overflow=False)
        np.mean(np.frombuffer(raw, np.float32).reshape(-1, self._channels), axis=1, out=out)

    def close(self) -> None:
        self._stream.close()


class WindowsLoopback:
    def __init__(self) -> None:
        import comtypes
        import pyaudiowpatch as pyaudio
        from pycaw.pycaw import AudioUtilities

        comtypes.CoInitialize()
        self._pa = None
        self._devices: dict[str, object] = {}
        self._meters: dict[str, object] = {}
        self._managers: dict[str, object] = {}
        self._enumerator = None
        try:
            self._enumerator = AudioUtilities.GetDeviceEnumerator()
            self._pa = pyaudio.PyAudio()  # lists the devices once; a changed list needs a new instance
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        import comtypes

        pa, self._pa = self._pa, None
        if pa is not None:
            pa.terminate()
        # Every COM pointer has to go before CoUninitialize does.
        self._meters.clear()
        self._managers.clear()
        self._devices.clear()
        self._enumerator = None
        comtypes.CoUninitialize()

    # -- which devices there are --------------------------------------------------------
    def selected(self) -> str:
        """The id of the output device picked in Windows right now, or "" when there is none."""
        import comtypes

        try:
            return self._enumerator.GetDefaultAudioEndpoint(RENDER, CONSOLE).GetId()
        except comtypes.COMError:
            return ""

    def endpoints(self) -> list[Endpoint]:
        """Every active output device, in Windows' order."""
        found = self._enumerator.EnumAudioEndpoints(RENDER, ACTIVE)
        out, devices = [], {}
        for i in range(found.GetCount()):
            device = found.Item(i)
            devices[device.GetId()] = device
            out.append(Endpoint(device.GetId(), _property(device, FRIENDLY_NAME)))
        self._devices = devices
        return out

    def plays_through(self, endpoint_id: str) -> str:
        """The id of the real output a virtual device says it plays through, or "" when it doesn't say.

        Only THX Spatial is known to say. It is recognised by its driver's hardware id.
        """
        device = self._devices.get(endpoint_id)
        if device is None or _property(device, HARDWARE_ID).upper() != THX_HARDWARE_ID:
            return ""
        return thx_output()

    # -- how loud they are --------------------------------------------------------------
    def peak(self, endpoint_id: str) -> float:
        """The device's own volume-mixer meter, 0..1."""
        from pycaw.pycaw import IAudioMeterInformation

        meter = self._meters.get(endpoint_id)
        if meter is None:
            meter = self._activate(endpoint_id, IAudioMeterInformation)
            self._meters[endpoint_id] = meter
        return float(meter.GetPeakValue())

    def session_peak(self, endpoint_id: str) -> float:
        """The loudest app playing to the device, 0..1: what goes in, whatever its driver does with it."""
        from pycaw.pycaw import IAudioMeterInformation, IAudioSessionManager2

        manager = self._managers.get(endpoint_id)
        if manager is None:
            manager = self._activate(endpoint_id, IAudioSessionManager2)
            self._managers[endpoint_id] = manager
        sessions = manager.GetSessionEnumerator()
        loudest = 0.0
        for i in range(sessions.GetCount()):
            loudest = max(loudest, sessions.GetSession(i).QueryInterface(IAudioMeterInformation).GetPeakValue())
        return float(loudest)

    def _activate(self, endpoint_id: str, interface):
        return self._devices[endpoint_id].Activate(interface._iid_, CLSCTX_ALL, None).QueryInterface(interface)

    # -- what they play -----------------------------------------------------------------
    def open(self, endpoint: Endpoint, endpoints: list[Endpoint]) -> LoopbackStream:
        """Listen to what `endpoint` plays.

        PortAudio knows devices by name only, so two devices of the same name (two identical
        monitors) are told apart by their order, which is Windows' order in both lists.
        """
        nth = [e.id for e in endpoints if e.name == endpoint.name].index(endpoint.id)
        twins = [
            info for info in self._pa.get_loopback_device_info_generator()
            if info["name"].removesuffix(" [Loopback]") == endpoint.name
        ]
        if nth >= len(twins):
            raise OSError(f"no loopback for {endpoint.name}")
        return LoopbackStream(self._pa, twins[nth])
