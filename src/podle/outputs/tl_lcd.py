"""Output for the TL Wireless fan screens (USB ``1cbe:0006``): a serial-pinned transport and one worker per screen.

The screens are their own USB devices, independent of the RF dongle: no RF, no hub control, no
vendor DLL initialisation, and they don't care whether L-Connect is running (it keeps the fans and
pump). The only thing the transport can write is a complete PushJpg frame (`frame.check_frame`):
no firmware, boot image, file, reset, frame-rate or any other command exists here.

They run apart from the lighting engine. Each `ScreenWorker` holds a latest-only job slot: a newer
card replaces one not yet sent, so a slow or missing screen holds at most one frame, never queues
work, and never touches the engine or the other screens. A failed write closes that screen's
transport and is retried after a back-off.

`ScreenManager` owns the workers, renders the identify and stats cards (`podle.screens.render`),
and refreshes stats at most once a second. Nothing sends unless it was built with `send=True`;
otherwise frames go to `DryRunScreenTransport`. Format and commands: `docs/screens.md`.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol

from podle.config import SCREEN_SPECS, ScreenSpec
from podle.screens import Refused, clips
from podle.screens.frame import FrameBuilder, check_frame
from podle.screens.h2s_frame import H2SFrameBuilder
from podle.screens.placement import DEFAULT, Placement

VID, PID = 0x1CBE, 0x0006
EP_OUT, EP_IN = 0x01, 0x81
WRITE_TIMEOUT_MS = 1000  # one 100 KB frame; L-Connect allows 2000
DRAIN_TIMEOUT_MS = 20


class ScreenTransport(Protocol):
    serial: str

    def open(self) -> None: ...
    def write(self, frame) -> None: ...
    def close(self) -> None: ...


@dataclass
class DryRunScreenTransport:
    """Checks and records frames (the last 8). Never touches USB."""

    serial: str
    frames: deque = field(default_factory=lambda: deque(maxlen=8))
    count: int = 0
    is_open: bool = False

    def open(self) -> None:
        self.is_open = True

    def write(self, frame) -> None:
        if not self.is_open:
            raise RuntimeError("transport not open")
        check_frame(frame)
        self.frames.append(bytes(frame))
        self.count += 1

    def close(self) -> None:
        self.is_open = False


def _backend(dll: Path | None):
    from podle.wireless.transport import (  # the same libusb, a different device
        LIBUSB_DLL,
        UsbTransport,
    )

    return UsbTransport._backend(dll or LIBUSB_DLL)


def _serial(dev) -> str | None:
    try:
        return (dev.serial_number or "").strip().upper() or None
    except (ValueError, NotImplementedError, OSError):
        return None
    except Exception as e:  # usb.core.USBError: busy or no access; read but never claimed
        if type(e).__name__ == "USBError":
            return None
        raise


def _dispose(dev) -> None:
    import usb.util

    try:
        usb.util.dispose_resources(dev)
    except Exception:
        pass


def list_screens(libusb_dll: Path | None = None) -> list[tuple[str | None, object]]:
    """Every attached TL screen as (serial or None if unreadable, device). Claims nothing, writes nothing."""
    import usb.core

    devs = usb.core.find(find_all=True, idVendor=VID, idProduct=PID, backend=_backend(libusb_dll)) or []
    return [(_serial(d), d) for d in devs]


class UsbScreenTransport:
    """Real writes to the one screen whose USB serial is `serial`."""

    def __init__(self, serial: str, libusb_dll: Path | None = None):
        self.serial = serial.upper()
        self.libusb_dll = libusb_dll
        self._dev = None

    def open(self) -> None:
        import usb.util

        found = list_screens(self.libusb_dll)
        matches = [d for s, d in found if s == self.serial]
        if not matches:
            unread = sum(1 for s, _ in found if s is None)
            why = f"; {unread} attached screen(s) would not give their serial (busy, perhaps held by L-Connect)" if unread else ""
            for _, d in found:
                _dispose(d)
            raise RuntimeError(f"screen {self.serial} is not attached{why}")
        if len(matches) > 1:
            for _, d in found:
                _dispose(d)
            raise RuntimeError(f"two screens report serial {self.serial}; refusing to guess")
        for s, d in found:
            if d is not matches[0]:
                _dispose(d)
        dev = matches[0]
        try:
            usb.util.claim_interface(dev, 0)
        except Exception as e:
            usb.util.dispose_resources(dev)
            raise RuntimeError(f"screen {self.serial} is busy or not accessible: {e}") from e
        self._dev = dev

    def write(self, frame) -> None:
        if self._dev is None:
            raise RuntimeError("transport not open")
        check_frame(frame)
        n = self._dev.write(EP_OUT, frame, timeout=WRITE_TIMEOUT_MS)
        if n != len(frame):
            raise OSError(f"short write to screen {self.serial}: {n}/{len(frame)}")
        self._drain()

    def _drain(self) -> None:
        """Read and discard the screen's reply, as L-Connect does: it is not an acknowledgement."""
        try:
            self._dev.read(EP_IN, 512, timeout=DRAIN_TIMEOUT_MS)
        except Exception:
            pass

    def close(self) -> None:
        if self._dev is not None:
            import usb.util

            try:
                usb.util.release_interface(self._dev, 0)
            except Exception:
                pass
            finally:
                usb.util.dispose_resources(self._dev)
                self._dev = None


MODES = ("off", "photo", "identify", "stats")
MIN_STATS_INTERVAL = 1.0
RETRY_S = 5.0
DECODED = 4  # decoded pictures kept in memory: the ones on screen plus a few browsed in the site


@dataclass
class ScreenStatus:
    serial: str
    label: str
    index: int
    mode: str = "off"
    frames: int = 0
    last_ms: float = 0.0
    last_sent_at: float | None = None
    error: str | None = None
    kind: str = "tl"
    shape: str = "circle"
    size: int = 400
    modes: tuple[str, ...] = MODES
    available: bool = True
    unavailable_reason: str | None = None
    sending: bool = False
    queued: bool = False

    @property
    def availability(self) -> str:
        if not self.available:
            return "usb_setup_needed"
        if not self.sending:
            return "dry_run"
        if self.error:
            return "error"
        if self.queued:
            return "queued"
        return "ready"

    def as_dict(self, now: float) -> dict:
        return {
            "serial": self.serial,
            "label": self.label,
            "index": self.index,
            "kind": self.kind,
            "shape": self.shape,
            "size": self.size,
            "modes": list(self.modes),
            "available": self.available,
            "unavailable_reason": self.unavailable_reason,
            "availability": self.availability,
            "sending": self.sending,
            "mode": self.mode,
            "frames": self.frames,
            "last_ms": round(self.last_ms),
            "age_s": None if self.last_sent_at is None else round(now - self.last_sent_at, 1),
            "error": self.error,
        }


class _RefusingTransport:
    """Guard transport for an unavailable target: never opens USB."""

    def __init__(self, serial: str, reason: str = "screen is not available for live writes"):
        self.serial = serial
        self._reason = reason

    def open(self) -> None:
        raise Refused(self._reason)

    def write(self, frame) -> None:
        raise Refused(self._reason)

    def close(self) -> None:
        pass


class ScreenWorker:
    """Sends one screen's frames from its own thread. `submit` never blocks."""

    def __init__(
        self,
        status: ScreenStatus,
        transport_factory: Callable,
        clock: Callable[[], float] = time.monotonic,
        *,
        builder_factory: Callable | None = None,
        transport_serial: str | None = None,
        retry_on_error: bool = True,
        close_on_cancel: bool = False,
    ):
        self.status = status
        self._factory = transport_factory
        self._transport_serial = transport_serial or status.serial
        self._clock = clock
        self._builder = (builder_factory or FrameBuilder)()
        self._retry_on_error = retry_on_error
        self._close_on_cancel = close_on_cancel
        self._lock = threading.Lock()
        self._job: bytes | None = None
        self._loop: clips.Loop = ()
        self._next = 0
        self._due = 0.0
        self._gen = 0  # bumped by every submit and cancel: a frame held across one of them is stale
        self._close_requested = False
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        self._transport = None
        self._retry_at = 0.0
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name=f"podle-screen-{self.status.serial[-4:]}", daemon=True)
            self._thread.start()

    def submit(self, jpeg: bytes) -> int:
        """Replace the pending card and any playback with this JPEG. Returns its generation."""
        with self._lock:
            self._loop = ()
            self._next = 0
            self._job = jpeg
            self._close_requested = False
            self._gen += 1
            gen = self._gen
            self.status.queued = True
            self._idle.clear()
        self._wake.set()
        return gen

    def current(self, gen: int) -> bool:
        with self._lock:
            return self._gen == gen

    def adopt(self, gen: int, loop: clips.Loop, error: str | None = None) -> None:
        """Play `loop` behind the frame submitted as `gen`, or show `error`, unless something newer has arrived."""
        with self._lock:
            if self._gen != gen:
                return
            if error is not None:
                self.status.error = error
                return
            self._loop = loop
            self._next = 0
            self._due = 0.0
        self._wake.set()

    def cancel(self) -> None:
        """Drop whatever this screen has waiting, including a frame held for a retry."""
        with self._lock:
            self._job = None
            self._loop = ()
            self._gen += 1
            self.status.error = None
            self.status.queued = False
            if self._close_on_cancel:
                self._close_requested = True
            self._idle.set()
        if self._close_on_cancel:
            self._wake.set()

    def wait_idle(self, timeout: float) -> bool:
        return self._idle.wait(timeout)

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout)
            if not self._thread.is_alive():
                self._thread = None
        self._close()

    def _close(self) -> None:
        t, self._transport = self._transport, None
        if t is not None:
            try:
                t.close()
            except Exception:
                pass

    def _fail(self, message: str, gen: int) -> None:
        with self._lock:
            if self._gen == gen:  # a failure after an Off or a newer frame is not this screen's to show
                self.status.error = message
                if not self._retry_on_error:
                    self._job = None
                    self._loop = ()
                    self._gen += 1
                    self.status.queued = False
        self._close()
        if self._retry_on_error:
            self._retry_at = self._clock() + RETRY_S

    def _run(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                close_now = self._close_requested and self._job is None
                if close_now:
                    self._close_requested = False
                wait = None
                if not close_now and self._loop and self._job is None:
                    wait = max(0.0, self._due - self._clock())
            if close_now:
                self._close()
                continue
            self._wake.wait(wait if wait is not None else 0.5)
            self._wake.clear()
            if self._stop.is_set():
                break
            with self._lock:
                if self._close_requested and self._job is None:
                    self._close_requested = False
                    should_close = True
                else:
                    should_close = False
                jpeg, self._job = self._job, None
                if jpeg is None and not should_close and self._loop and self._clock() >= self._due:
                    jpeg = self._loop[self._next][0]
                    self._idle.clear()
                gen = self._gen
                if jpeg is None:
                    self.status.queued = False
                    self._idle.set()
            if should_close:
                self._close()
                continue
            if jpeg is None:
                continue
            wait = self._retry_at - self._clock()
            if wait > 0:
                with self._lock:  # keep it, unless a newer frame or an off has arrived meanwhile
                    if self._gen == gen:
                        self._job = jpeg
                self._stop.wait(min(wait, 0.5))
                self._wake.set()
                continue
            started = self._clock()
            ok = self._send(jpeg, gen)
            close_after = False
            with self._lock:
                if self._close_requested and self._job is None:
                    self._close_requested = False
                    close_after = True
                if not ok and self._retry_on_error and self._gen == gen:
                    # Retried after the back-off, unless replaced or cancelled.
                    self._job = jpeg
                    self._wake.set()
                elif ok and self._loop and self._gen == gen:
                    # Never catch up in bursts after slow USB or a retry.
                    self._due = started + self._loop[self._next][1] / clips.FPS
                    self._next = (self._next + 1) % len(self._loop)
                    self._wake.set()
                if self._job is None or (not ok and self._gen == gen):  # a held retry is not work in flight
                    self.status.queued = False
                    self._idle.set()
            if close_after:
                self._close()

    def _send(self, jpeg: bytes, gen: int) -> bool:
        start = time.perf_counter()
        try:
            if self._transport is None:
                t = self._factory(self._transport_serial)
                try:
                    t.open()
                except BaseException:
                    t.close()
                    raise
                self._transport = t
            frame = self._builder.build(jpeg, int(self._clock() * 1000))
            self._transport.write(frame)
        except Exception as e:
            self._fail(f"{type(e).__name__}: {e}", gen)
            return False
        with self._lock:
            if self._gen != gen:  # Stop or a newer play arrived during the USB transfer
                return False
            self.status.frames += 1
            self.status.last_ms = (time.perf_counter() - start) * 1000
            self.status.last_sent_at = self._clock()
            self.status.error = None
        return True


class ScreenManager:
    """The configured screens (TL fans + optional H2S cooler), driven independently of the lights."""

    def __init__(
        self,
        screens: list,  # podle.config.Screen
        *,
        send: bool = False,
        pump_media: bool = False,
        h2s_clips: bool = False,
        sensors=None,
        stats_interval: float = MIN_STATS_INTERVAL,
        transport_factory: Callable | None = None,
        h2s_transport_factory: Callable | None = None,
        card_factory: Callable | None = None,
        photo_loader: Callable | None = None,
        library=None,  # podle.screens.library.ScreenLibrary: the site's pictures and each screen's pick
        clock: Callable[[], float] = time.monotonic,
    ):
        if stats_interval < MIN_STATS_INTERVAL:
            raise ValueError(f"stats refresh is at most once every {MIN_STATS_INTERVAL:g} s")
        self.send_for_real = send
        self.pump_media = bool(pump_media)
        self.h2s_clips = bool(h2s_clips)
        self.sensors = sensors
        self.stats_interval = stats_interval
        self._clock = clock
        if transport_factory is None:
            if send:
                transport_factory = UsbScreenTransport
            else:
                transport_factory = DryRunScreenTransport
        self._custom_card_factory = card_factory is not None
        if card_factory is None:
            from podle.screens.render import Card

            card_factory = Card
        if photo_loader is None:
            from podle.screens.render import load_photo

            photo_loader = load_photo
        self._card_factory = card_factory
        self._photo_loader = photo_loader
        self.library = library
        self._photos: OrderedDict = OrderedDict()  # path -> decoded image, shared by every screen showing it
        self._images = {s.serial: s.image for s in screens}
        self._image_ids = {s.serial: s.image_id for s in screens}  # library picture, or None for a file
        self._placements = {s.serial: s.placement for s in screens}
        self._specs: dict[str, ScreenSpec] = {
            s.serial: getattr(s, "spec", SCREEN_SPECS["tl"]) for s in screens
        }
        self._cards: dict[str, object] = {}
        self._preview_cards: dict[str, object] = {}
        self.workers: dict[str, ScreenWorker] = {}
        for i, s in enumerate(screens):
            spec = self._specs[s.serial]
            if spec.kind == "h2s":
                from podle.outputs.h2s_lcd import DryRunH2STransport, H2SUsbTransport

                usb_pin = getattr(s, "usb_serial", None)
                if not send:
                    available, reason, target_sending = True, None, False
                    w_factory = h2s_transport_factory or DryRunH2STransport
                    w_serial = usb_pin or s.serial
                elif not self.pump_media:
                    available = False
                    reason = "Connect the cooler USB 2.0 cable and enable --pump-media after supervised testing"
                    target_sending = False
                    w_factory = lambda ser, r=reason: _RefusingTransport(ser, r)
                    w_serial = s.serial
                elif h2s_transport_factory is not None:
                    available, reason, target_sending = True, None, True
                    w_factory = h2s_transport_factory
                    w_serial = usb_pin or s.serial
                elif not usb_pin:
                    available = False
                    reason = "Connect the cooler USB 2.0 cable and pin [h2s] serial in state/screens.toml"
                    target_sending = False
                    w_factory = lambda ser, r=reason: _RefusingTransport(ser, r)
                    w_serial = s.serial
                else:
                    available, reason, target_sending = True, None, True
                    w_factory = H2SUsbTransport
                    w_serial = usb_pin
                status = ScreenStatus(
                    serial=s.serial,
                    label=s.label,
                    index=s.index or i + 1,
                    kind=spec.kind,
                    shape=spec.shape,
                    size=spec.size,
                    modes=spec.modes,
                    available=available,
                    unavailable_reason=reason,
                    sending=target_sending,
                )
                self.workers[s.serial] = ScreenWorker(
                    status,
                    w_factory,
                    clock,
                    builder_factory=H2SFrameBuilder,
                    transport_serial=w_serial,
                    retry_on_error=False,
                    close_on_cancel=True,
                )
            else:
                status = ScreenStatus(
                    serial=s.serial,
                    label=s.label,
                    index=s.index or i + 1,
                    kind=spec.kind,
                    shape=spec.shape,
                    size=spec.size,
                    modes=spec.modes,
                    available=True,
                    unavailable_reason=None,
                    sending=bool(send),
                )
                self.workers[s.serial] = ScreenWorker(status, transport_factory, clock)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _new_card(self, spec: ScreenSpec):
        if self._custom_card_factory:
            try:
                return self._card_factory(size=spec.size, max_jpeg=spec.max_jpeg)
            except TypeError:
                return self._card_factory()
        return self._card_factory(size=spec.size, max_jpeg=spec.max_jpeg)

    def _validate_target(self, w: ScreenWorker, mode: str, *, has_clip: bool = False) -> None:
        """Check per-target mode support, availability, and live clip qualification before mutating state."""
        if mode == "off":
            return
        if mode not in w.status.modes:
            raise Refused(f"{w.status.label} does not support {mode} mode")
        if not w.status.available:
            raise Refused(w.status.unavailable_reason or f"{w.status.label} is not available")
        if has_clip and w.status.kind == "h2s" and self.send_for_real and not self.h2s_clips:
            raise Refused("animated clips on the CPU cooler are not qualified yet; choose a still picture")

    # -- lifecycle -------------------------------------------------------------------
    def start(self) -> None:
        for w in self.workers.values():
            w.start()
        if self.sensors is not None:
            self.sensors.start()
        if self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="podle-screens", daemon=True)
            self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
        for w in self.workers.values():
            w.stop()
        if self.sensors is not None:
            self.sensors.stop()

    # -- control ---------------------------------------------------------------------
    def set_mode(self, mode: str, serials: list[str] | None = None) -> None:
        """Show `mode` on the named screens (all when None). `off` (an empty list is all screens) drops what is waiting, clears the shown error and stops sending; the screen keeps its last picture.

        A real send names exactly one screen, so nothing is written to a screen that was not picked.
        """
        if mode not in MODES:
            raise ValueError(f"screen mode must be one of {', '.join(MODES)}")
        if mode == "off":
            serials = serials or None
        elif self.send_for_real and (serials is None or len(serials) != 1):
            raise ValueError("a live screen write names exactly one screen (serials: [one serial])")
        elif serials is not None and not serials:
            raise ValueError("name at least one screen, or none for all")
        if serials is None and mode != "off":
            # Never implicitly write to the H2S cooler via an all-screen mode call.
            targets = [w for w in self.workers.values() if w.status.kind != "h2s"]
            if not targets:
                raise ValueError("name the screen to write to")
        else:
            targets = self._pick(serials)
        for w in targets:
            self._validate_target(w, mode)
        with self._lock:  # one renderer at a time: the stats thread draws on the same canvases
            readings = self._readings() if mode == "stats" else None
            if mode == "photo":
                missing = [w.status.label for w in targets if self._images.get(w.status.serial) is None]
                if missing:
                    raise ValueError(
                        f"no image set for {', '.join(missing)}: pick one in the control site, pass --image, "
                        "or set image in state/screens.toml"
                    )
                for w in targets:
                    serial = w.status.serial
                    path = self._images[serial]
                    has_clip = bool(self._image_ids[serial] and path is not None and path.with_suffix(".zip").is_file())
                    self._validate_target(w, mode, has_clip=has_clip)
                # Decode every picture before changing anything, so a bad file changes no screen.
                pictures = {w.status.serial: self._photo(self._images[w.status.serial]) for w in targets}
            frames = {}
            clips_to_play = {}
            if mode == "photo":
                for w in targets:
                    serial = w.status.serial
                    frames[serial], clips_to_play[serial] = self._placed(
                        w, pictures[serial], self._images[serial], self._image_ids[serial], self._placements[serial]
                    )
            elif mode == "identify":
                frames = {w.status.serial: self._card(w).identify(w.status.label, w.status.serial, w.status.index) for w in targets}
            elif mode == "stats":
                frames = {w.status.serial: self._card(w).stats(readings) for w in targets}
            for w in targets:
                w.status.mode = mode
                if mode == "off":
                    w.cancel()
                else:
                    gen = w.submit(frames[w.status.serial])
                    if clips_to_play.get(w.status.serial):
                        self._play(w, gen, clips_to_play[w.status.serial], self._placements[w.status.serial])

    def set_pick(self, serial: str, image_id: str | None = None, placement: Placement | None = None, *,
                 keep_image: bool = False, show: bool = False) -> None:
        """Choose the library picture `image_id` and its `placement` for one screen, and save that choice.

        `keep_image` keeps the picture the screen has (a file from --image or state/screens.toml too)
        and changes only where it sits. A screen showing Photo gets the new frame at once, through the
        same latest-only slot as any other card; any other screen just keeps the choice for its next Photo.
        `show` also selects Photo on this one serial, in the same operation as the pick.
        Nothing changes, on screen or on disk, if the picture cannot be read or the choice cannot be saved.
        """
        if self.library is None:
            raise ValueError("this run keeps no picture library; pick pictures from `illuminate serve --screens`")
        (w,) = self._pick([serial])
        placement = placement or DEFAULT
        with self._lock:
            if keep_image:
                image_id, path = self._image_ids[serial], self._images[serial]
                if path is None:
                    raise ValueError(f"no picture chosen for {w.status.label} yet: pick one from the library")
            else:
                if image_id is None:
                    raise ValueError("name a library picture (image), or keep the screen's own")
                path = self.library.path(image_id)
            playing = show or w.status.mode == "photo"
            if playing:
                has_clip = bool(image_id and path.with_suffix(".zip").is_file())
                self._validate_target(w, "photo", has_clip=has_clip)
            picture = self._photo(path)
            if playing:
                frame, clip = self._placed(w, picture, path, image_id, placement)
            self.library.save_pick(serial, image_id, placement)
            self._images[serial], self._image_ids[serial], self._placements[serial] = path, image_id, placement
            if playing:
                w.status.mode = "photo"
                gen = w.submit(frame)
                if clip:
                    self._play(w, gen, clip, placement)

    def play(self, serial: str, image_id: str) -> None:
        """Show a library picture on one screen. The one it already has keeps its crop; another starts at the default fit."""
        self._pick([serial])
        kept = self._placements[serial] if self._image_ids[serial] == image_id else None
        self.set_pick(serial, image_id, kept, show=True)

    def _placed(self, worker, picture, path, image_id, placement):
        """The frame to show now, and the clip file to loop behind it (None for a still)."""
        clip = path.with_suffix(".zip")
        return self._card(worker).photo(picture, placement), clip if image_id and clip.is_file() else None

    def _play(self, worker, gen: int, clip, placement) -> None:
        """Render the whole loop off the caller's thread and manager lock, then start it behind the shown frame."""
        threading.Thread(
            target=self._render_loop, args=(worker, gen, clip, placement),
            name=f"podle-clip-{worker.status.serial[-4:]}", daemon=True,
        ).start()

    def _render_loop(self, worker, gen: int, clip, placement) -> None:
        try:
            spec = self._specs[worker.status.serial]
            loop = clips.render(
                clip, self._new_card(spec), placement,
                alive=lambda: not self._stop.is_set() and worker.current(gen),
            )
        except Exception as e:
            worker.adopt(gen, (), error=f"clip: {type(e).__name__}: {e}")
            return
        if loop:
            worker.adopt(gen, loop)

    def preview(self, serial: str, image_id: str | None = None, placement: Placement | None = None) -> bytes:
        """The JPEG `serial` would get in Photo mode with this picture and placement. Sends nothing.

        It is drawn by the same `Card.photo` that draws the frames sent, from the same decoded picture.
        With no `image_id`, the screen's own picture; with no `placement`, the screen's own placement.
        """
        (w,) = self._pick([serial])
        with self._lock:
            if image_id is not None:
                if self.library is None:
                    raise ValueError("this run keeps no picture library")
                path = self.library.path(image_id)
            else:
                path = self._images[serial]
                if path is None:
                    raise ValueError(f"no picture chosen for {w.status.label} yet")
            picture = self._photo(path)
            spec = self._specs[serial]
            card = self._preview_cards.get(spec.kind)
            if card is None:
                card = self._preview_cards[spec.kind] = self._new_card(spec)
            placement = placement or self._placements[serial]
            return card.photo(picture, placement)

    def _photo(self, path):
        image = self._photos.get(path)
        if image is None:
            image = self._photo_loader(path)
            self._photos[path] = image
            while len(self._photos) > DECODED:
                self._photos.popitem(last=False)
        else:
            self._photos.move_to_end(path)
        return image

    def _pick(self, serials: list[str] | None) -> list[ScreenWorker]:
        if serials is None:
            return list(self.workers.values())
        unknown = [s for s in serials if s not in self.workers]
        if unknown:
            raise ValueError(f"no screen with serial {', '.join(unknown)} in devices.toml")
        return [self.workers[s] for s in serials]

    def _card(self, w: ScreenWorker):
        # Rendering happens under self._lock on the caller or the stats thread, never on a worker.
        c = self._cards.get(w.status.serial)
        if c is None:
            c = self._cards[w.status.serial] = self._new_card(self._specs[w.status.serial])
        return c

    def _readings(self) -> dict:
        return self.sensors.read() if self.sensors is not None else {}

    def tick(self) -> None:
        """Push a fresh stats card to every screen in stats mode."""
        stats = [w for w in self.workers.values() if w.status.mode == "stats"]
        if not stats:
            return
        readings = self._readings()
        for w in stats:
            w.submit(self._card(w).stats(readings))

    def _run(self) -> None:
        while not self._stop.wait(self.stats_interval):
            with self._lock:
                try:
                    self.tick()
                except Exception as e:  # a renderer bug must not take the stats loop down silently
                    for w in self.workers.values():
                        if w.status.mode == "stats":
                            w.status.error = f"stats: {type(e).__name__}: {e}"

    def state(self) -> dict:
        now = self._clock()
        screens = []
        for w in self.workers.values():
            serial = w.status.serial
            pid = self._image_ids.get(serial)
            screens.append({
                **w.status.as_dict(now),
                # Which picture Photo shows: a library id, or "file" for --image / state/screens.toml.
                "image": pid,
                "picture": None if self._images.get(serial) is None else ("library" if pid else "file"),
                "placement": self._placements[serial].as_dict(),
            })
        return {
            "sending": bool(self.send_for_real),
            "library": self.library is not None,  # the site can pick pictures and placements
            "screens": screens,
            "readings": self._readings(),
            "notes": list(getattr(self.sensors, "notes", [])),
        }
