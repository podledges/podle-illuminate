"""One still for a TL Wireless fan screen, framed the way L-Connect sends it (`PushJpg`, command 101).

From `slv3.WinUsb.Send(CmdType.PushJpg, jpeg, IsImg: true)` and `GetBaseCmdBuf` / `Encrypt`:

* a 504-byte header: command at 0, magic `1a 6d` at 2..3, the low 32 bits of a millisecond
  clock (little-endian) at 4..7, the JPEG length (big-endian) at 8..11, zeros after;
* the header DES-CBC encrypted (key = IV = ``slv3tuzx``, PKCS#7), which pads it to exactly 512 bytes;
* the JPEG at byte 512 of a 102400-byte transfer, zero-filled after it.

So a JPEG can be at most 102400 - 512 = 101888 bytes. The whole 102400-byte buffer goes out in one
bulk write on endpoint 0x01. L-Connect then drains a reply without looking at it, so a successful
write is *not* an acknowledgement that the screen showed anything.

`FrameBuilder` owns one preallocated transfer buffer and writes every frame into it in place.
"""

from __future__ import annotations

from podle.screens.des import DesCbc

CMD_PUSH_JPG = 101
MAGIC = b"\x1a\x6d"
HEADER_LEN = 504
ENCRYPTED_HEADER_LEN = 512
TRANSFER_LEN = 102400
MAX_JPEG = TRANSFER_LEN - ENCRYPTED_HEADER_LEN  # 101888
KEY = b"slv3tuzx"
SIZE = 400  # the screens are 400 x 400


class FrameBuilder:
    """Builds PushJpg transfers into one reused buffer. Not thread-safe: one builder per screen worker."""

    def __init__(self) -> None:
        self.buffer = bytearray(TRANSFER_LEN)
        self._header = bytearray(HEADER_LEN)
        self._des = DesCbc(KEY, KEY)
        self._jpeg_len = 0

    def build(self, jpeg: bytes | bytearray | memoryview, clock_ms: int) -> memoryview:
        """Frame `jpeg` (a 400x400 JPEG) into the buffer; returns a view of the whole transfer."""
        n = len(jpeg)
        if n == 0:
            raise ValueError("empty JPEG")
        if n > MAX_JPEG:
            raise ValueError(f"JPEG is {n} bytes; a screen frame holds at most {MAX_JPEG}")
        if bytes(jpeg[:3]) != b"\xff\xd8\xff":
            raise ValueError("not a JPEG (no SOI marker)")
        h = self._header
        h[:] = bytes(HEADER_LEN)
        h[0] = CMD_PUSH_JPG
        h[2:4] = MAGIC
        h[4:8] = (clock_ms & 0xFFFFFFFF).to_bytes(4, "little")
        h[8:12] = n.to_bytes(4, "big")
        written = self._des.encrypt_into(h, memoryview(self.buffer)[:ENCRYPTED_HEADER_LEN])
        if written != ENCRYPTED_HEADER_LEN:
            raise AssertionError(f"encrypted header is {written} bytes, not {ENCRYPTED_HEADER_LEN}")
        end = ENCRYPTED_HEADER_LEN + n
        self.buffer[ENCRYPTED_HEADER_LEN:end] = jpeg
        if self._jpeg_len > n:  # clear what a larger previous frame left behind
            self.buffer[end:ENCRYPTED_HEADER_LEN + self._jpeg_len] = bytes(self._jpeg_len - n)
        self._jpeg_len = n
        return memoryview(self.buffer)


_ZEROS = memoryview(bytes(TRANSFER_LEN))
_CHECKER = DesCbc(KEY, KEY)
_HEADER_TAIL = bytes(HEADER_LEN - 12) + bytes([ENCRYPTED_HEADER_LEN - HEADER_LEN]) * (ENCRYPTED_HEADER_LEN - HEADER_LEN)


def check_frame(frame: bytes | bytearray | memoryview) -> None:
    """Raise unless `frame` is exactly a PushJpg transfer: the transport's last check before writing.

    The encrypted header is decrypted and must be command 101, the magic, a JPEG length that
    matches the JPEG at byte 512 and nothing else, so no other screen command can go out.
    """
    if len(frame) != TRANSFER_LEN:
        raise ValueError(f"a screen frame is {TRANSFER_LEN} bytes, not {len(frame)}")
    if bytes(frame[ENCRYPTED_HEADER_LEN:ENCRYPTED_HEADER_LEN + 3]) != b"\xff\xd8\xff":
        raise PermissionError("refusing a screen transfer that does not carry a JPEG at byte 512")
    head = _CHECKER.decrypt_prefix(frame, ENCRYPTED_HEADER_LEN // 8)
    n = int.from_bytes(head[8:12], "big")
    if head[0] != CMD_PUSH_JPG or head[1] != 0 or head[2:4] != MAGIC or head[12:] != _HEADER_TAIL or not 0 < n <= MAX_JPEG:
        raise PermissionError("refusing a screen transfer whose header is not a PushJpg command")
    if memoryview(frame)[ENCRYPTED_HEADER_LEN + n:] != _ZEROS[:TRANSFER_LEN - ENCRYPTED_HEADER_LEN - n]:
        raise PermissionError("refusing a screen transfer whose JPEG length does not match its header")
