"""One still for a HydroShift II LCD-S screen, framed the way L-Connect's `lcd207.WinUsbH2S` sends it.

From `lcd207.WinUsbH2S.PushImage` / `GetBaseCmdBuf` / `Encrypt`:

* a 500-byte header: command 101 (JPEG) at 0, zero at 1, magic `1a 6d`
  at 2..3, low 32 bits of a millisecond clock (little-endian) at 4..7, payload length (big-endian)
  at 8..11, 488 zero bytes after;
* the 500-byte header DES-CBC encrypted (key = IV = ``slv3tuzx``, PKCS#7 pads 500 bytes to 504 bytes,
  63 eight-byte blocks);
* six zero bytes at 504..509, then trailer `a1 1a` at 510..511;
* the raw 480x480 JPEG at byte 512, making an exact `512 + n` byte transfer with no padding.

`H2SFrameBuilder` owns one preallocated transfer buffer and writes every frame in place, returning a
slice `memoryview` of exact length `512 + n`. `check_h2s_frame` is the transport's last gate before
writing to USB and rejects every non-media command (including pump speed 97, params 250, fan sync 251,
RGB 252, PNG 102, video 121 and desktop switch 150) as well as TL frames and wrong-dimension payloads.
"""

from __future__ import annotations

from podle.screens.des import DesCbc
from podle.screens.frame import KEY, MAGIC

CMD_PUSH_JPG = 101
PLAIN_HEADER_LEN = 500
ENCRYPTED_HEADER_LEN = 504  # 63 DES blocks: 500 + 4 bytes PKCS#7 padding (\x04 * 4)
ENCRYPTED_BLOCKS = ENCRYPTED_HEADER_LEN // 8
RESERVED_TAIL_LEN = 6  # bytes 504..509 must be zero
TRAILER = b"\xa1\x1a"  # bytes 510..511
HEADER_BLOCK_LEN = 512
SIZE = 480  # HydroShift II LCD-S square panel: 480 x 480
MAX_JPEG = 512_000  # conservative cap matching H2SController's 512000-byte encoder target

_ZERO_RESERVED = bytes(RESERVED_TAIL_LEN)
_ZERO_HEADER = bytes(PLAIN_HEADER_LEN)
_ZERO_BODY = bytes(PLAIN_HEADER_LEN - 12)  # 488 zero bytes at plaintext offsets 12..499
_PKCS7_PAD = bytes([4, 4, 4, 4])
_HEADER_TAIL = _ZERO_BODY + _PKCS7_PAD
_ZEROS_PAYLOAD = memoryview(bytes(MAX_JPEG))
_CHECKER = DesCbc(KEY, KEY)

_SOF_MARKERS = frozenset({
    0xC0, 0xC1, 0xC2, 0xC3,
    0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB,
    0xCD, 0xCE, 0xCF,
})
_STANDALONE_MARKERS = frozenset({0x01, 0xD0, 0xD1, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7, 0xD8, 0xD9})


def _jpeg_dimensions(data: bytes | bytearray | memoryview) -> tuple[int, int] | None:
    """Return (width, height) from the first SOF marker of a JPEG, or None if invalid."""
    n = len(data)
    if n < 4 or data[0] != 0xFF or data[1] != 0xD8 or data[2] != 0xFF:
        return None
    i = 2
    while i < n:
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            return None
        marker = data[i]
        i += 1
        if marker == 0xD9 or marker == 0xDA:  # EOI or SOS before any SOF
            return None
        if marker in _STANDALONE_MARKERS:
            continue
        if i + 2 > n:
            return None
        seg_len = (data[i] << 8) | data[i + 1]
        if seg_len < 2 or i + seg_len > n:
            return None
        if marker in _SOF_MARKERS:
            if seg_len < 7:
                return None
            height = (data[i + 3] << 8) | data[i + 4]
            width = (data[i + 5] << 8) | data[i + 6]
            return width, height
        i += seg_len
    return None


def encrypt_h2s_header(plain_header: bytes | bytearray | memoryview, out: memoryview) -> None:
    """DES-CBC encrypt a 500-byte H2S plaintext header into the 512-byte envelope `out[:512]`."""
    if len(plain_header) != PLAIN_HEADER_LEN:
        raise ValueError(f"H2S plaintext header must be {PLAIN_HEADER_LEN} bytes, not {len(plain_header)}")
    written = _CHECKER.encrypt_into(plain_header, out[:ENCRYPTED_HEADER_LEN])
    if written != ENCRYPTED_HEADER_LEN:
        raise AssertionError(f"encrypted H2S header is {written} bytes, not {ENCRYPTED_HEADER_LEN}")
    out[ENCRYPTED_HEADER_LEN : ENCRYPTED_HEADER_LEN + RESERVED_TAIL_LEN] = _ZERO_RESERVED
    out[HEADER_BLOCK_LEN - 2 : HEADER_BLOCK_LEN] = TRAILER


class H2SFrameBuilder:
    """Builds H2S PushJpg (101) transfers into one reused buffer.

    Not thread-safe: one builder per screen worker.
    """

    def __init__(self) -> None:
        self.buffer = bytearray(HEADER_BLOCK_LEN + MAX_JPEG)
        self._header = bytearray(PLAIN_HEADER_LEN)
        self._payload_len = 0

    def build(self, jpeg: bytes | bytearray | memoryview, clock_ms: int) -> memoryview:
        """Frame `jpeg` (a 480x480 JPEG) as command 101; returns an exact `512 + len(jpeg)` view."""
        n = len(jpeg)
        if n == 0:
            raise ValueError("empty H2S media payload")
        if n > MAX_JPEG:
            raise ValueError(f"H2S payload is {n} bytes; limit is {MAX_JPEG}")
        dims = _jpeg_dimensions(jpeg)
        if dims is None:
            raise ValueError("not a valid JPEG payload")
        if dims != (SIZE, SIZE):
            raise ValueError(f"H2S JPEG must be {SIZE}x{SIZE}, got {dims[0]}x{dims[1]}")

        h = self._header
        h[:] = _ZERO_HEADER
        h[0] = CMD_PUSH_JPG
        h[2:4] = MAGIC
        h[4:8] = (clock_ms & 0xFFFFFFFF).to_bytes(4, "little")
        h[8:12] = n.to_bytes(4, "big")
        view = memoryview(self.buffer)
        encrypt_h2s_header(h, view)
        end = HEADER_BLOCK_LEN + n
        self.buffer[HEADER_BLOCK_LEN:end] = jpeg
        if self._payload_len > n:  # clear stale bytes from a larger previous frame
            self.buffer[end : HEADER_BLOCK_LEN + self._payload_len] = _ZEROS_PAYLOAD[: self._payload_len - n]
        self._payload_len = n
        return view[:end]

def check_h2s_frame(frame: bytes | bytearray | memoryview) -> None:
    """Raise unless `frame` is an exact, valid H2S media frame: the transport's last gate before USB.

    Rejects every command but 101 (97, 102, 121, 150, 250, 251, 252, ...), TL fan frames, bad
    trailers/padding/reserved bytes, trailing or truncated data, invalid signatures, and any image whose
    dimensions are not 480x480.
    """
    total = len(frame)
    if total <= HEADER_BLOCK_LEN or total > HEADER_BLOCK_LEN + MAX_JPEG:
        raise ValueError(f"H2S frame must be {HEADER_BLOCK_LEN + 1}..{HEADER_BLOCK_LEN + MAX_JPEG} bytes, not {total}")
    if bytes(frame[ENCRYPTED_HEADER_LEN : ENCRYPTED_HEADER_LEN + RESERVED_TAIL_LEN]) != _ZERO_RESERVED:
        raise PermissionError("refusing an H2S transfer with non-zero reserved envelope bytes")
    if bytes(frame[HEADER_BLOCK_LEN - 2 : HEADER_BLOCK_LEN]) != TRAILER:
        raise PermissionError("refusing an H2S transfer without the a1 1a trailer")

    head = _CHECKER.decrypt_prefix(frame, ENCRYPTED_BLOCKS)
    cmd = head[0]
    if cmd != CMD_PUSH_JPG or head[1] != 0 or head[2:4] != MAGIC or head[12:] != _HEADER_TAIL:
        raise PermissionError(f"refusing an H2S transfer whose header is not an allowed media command (cmd={cmd})")
    n = int.from_bytes(head[8:12], "big")
    if not 0 < n <= MAX_JPEG or total != HEADER_BLOCK_LEN + n:
        raise PermissionError("refusing an H2S transfer whose payload length does not match its header")

    payload = memoryview(frame)[HEADER_BLOCK_LEN:]
    dims = _jpeg_dimensions(payload)
    if dims is None:
        raise PermissionError("refusing an H2S PushJpg transfer that does not carry a valid JPEG")
    if dims != (SIZE, SIZE):
        raise PermissionError(f"refusing an H2S JPEG of size {dims[0]}x{dims[1]}; expected {SIZE}x{SIZE}")
