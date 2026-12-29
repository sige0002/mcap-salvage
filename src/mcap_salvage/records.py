"""Bounded reads of the original MCAP framing. No data deserialization."""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass, field
from typing import NamedTuple

import lz4.frame
import zstandard as zstd

MAGIC = b"\x89MCAP0\r\n"
MAX_METADATA = 16 << 20
PREFIX = struct.Struct("<BQ")
MESSAGE = struct.Struct("<HIQQ")


class Damage(ValueError):
    """An envelope, record, declaration or checksum did not validate."""


class IndexTail(Damage):
    """A MessageIndex ends at EOF with no contradictory complete entries."""


class Cursor:
    def __init__(self, data, start=0, end=None):
        self.data = data
        self.pos = start
        self.end = len(data) if end is None else end
        if not 0 <= start <= self.end <= len(data):
            raise Damage("out-of-range field")

    def advance(self, n):
        pos = self.pos
        if n < 0 or n > self.end - pos:
            raise Damage("short field")
        self.pos += n
        return pos

    def get(self, fmt):
        return struct.unpack_from(fmt, self.data, self.advance(struct.calcsize(fmt)))

    def blob(self):
        (size,) = self.get("<I")
        if size > MAX_METADATA:
            raise Damage("definition exceeds 16 MiB")
        start = self.advance(size)
        return self.data[start : self.pos]

    def text(self):
        try:
            return self.blob().decode()
        except UnicodeError as e:
            raise Damage("invalid UTF-8 in definition") from e

    def done(self):
        if self.pos != self.end:
            raise Damage("unexpected trailing fields")


def prefix(data, pos, limit):
    if pos + PREFIX.size > limit:
        raise Damage("short record header")
    tag, length = PREFIX.unpack_from(data, pos)
    return tag, pos + PREFIX.size + length


class Definition(NamedTuple):
    tag: int
    number: int
    args: tuple


def definition(tag, data, start, end):
    if end - start > MAX_METADATA:
        raise Damage("oversize definition")
    r = Cursor(data, start, end)
    if tag == 3:
        (number,) = r.get("<H")
        if not number:
            raise Damage("invalid schema ID")
        args = (r.text(), r.text(), r.blob())
    else:
        number, schema = r.get("<HH")
        topic, encoding = r.text(), r.text()
        metadata = {}
        entries = Cursor(r.blob())
        while entries.pos < entries.end:
            field_name = entries.text()
            if field_name in metadata:
                raise Damage("duplicate channel field")
            metadata[field_name] = entries.text()
        args = (topic, encoding, schema, metadata)
    r.done()
    return Definition(tag, number, args)


@dataclass
class Summary:
    end: int
    status: str = "absent"
    offsets: dict[int, int] = field(default_factory=dict)
    after_index: dict[int, int] = field(default_factory=dict)
    index_tables: dict[int, tuple[int, int]] = field(default_factory=dict)
    definitions: dict[tuple[int, int], tuple] = field(default_factory=dict)
    messages: int | None = None


def summary(data, header_end):
    """Use validated chunk offsets as anchors, never as evidence of payload integrity."""
    foot = len(data) - 37
    if foot < header_end or data[-8:] != MAGIC:
        return Summary(len(data))
    code, n, start, table, crc = struct.unpack_from("<BQQQI", data, foot)
    if (code, n) != (2, 20) or not start:
        return Summary(len(data))
    try:
        if not header_end + 13 <= start <= foot or foot - start > 128 << 20:
            raise Damage("summary bounds")
        if table and not start <= table <= foot:
            raise Damage("summary table")
        if crc and zlib.crc32(data[start : foot + 25]) != crc:
            raise Damage("summary CRC")
        if prefix(data, start - 13, start) != (15, start):
            raise Damage("missing DataEnd")
        s = Summary(start - 13, "crc" if crc else "unchecked")
        p = start
        while p < foot:
            tag, end = prefix(data, p, foot)
            if end > foot:
                raise Damage("invalid summary record")
            if tag in (3, 4):
                _, number, args = definition(tag, data, p + 9, end)
                if s.definitions.setdefault((tag, number), args) != args:
                    raise Damage("conflicting summary")
            if tag == 11 and end - p >= 17:
                s.messages = struct.unpack_from("<Q", data, p + 9)[0]
            if tag == 8:
                r = Cursor(data, p + 9, end)
                first, last, offset, length, table_size = r.get("<QQQQI")
                table_pos = r.advance(table_size)
                (index_length,) = r.get("<Q")
                codec = r.text()
                packed, _raw = r.get("<QQ")
                r.done()
                if (
                    table_size % 10
                    or first > last
                    or length != 49 + len(codec.encode()) + packed
                    or offset < header_end
                    or offset + length + index_length > s.end
                    or offset in s.offsets
                ):
                    raise Damage("invalid chunk index")
                s.offsets[offset] = offset + length
                s.index_tables[offset + length] = table_pos, table_size
                if index_length:
                    s.after_index[offset + length] = offset + length + index_length
            p = end
        previous = header_end
        for start, end in sorted(s.offsets.items()):
            if start < previous:
                raise Damage("overlapping chunk index")
            previous = end
        return s
    except Damage:
        return Summary(len(data), "invalid")


class Envelope(NamedTuple):
    start: int
    end: int
    codec: str
    size: int
    crc: int
    first: int
    last: int


def matching_ends(data, offset, outer, limit):
    # Locate the second length even if other header fields are unreadable.
    if offset + 41 > limit:
        return False
    size = struct.unpack_from("<I", data, offset + 37)[0]
    if size > 4 or offset + 49 + size > limit:
        return False
    length = struct.unpack_from("<Q", data, offset + 41 + size)[0]
    return offset + 49 + size + length == outer


def envelope(data, offset, limit):
    r = Cursor(data, offset + 9, limit)
    first, last, raw, crc, n = r.get("<QQQII")
    if n > 4 or first > last:
        raise Damage("invalid chunk header")
    where = r.advance(n)
    codec = {b"": "", b"lz4": "lz4", b"zstd": "zstd"}.get(bytes(data[where : r.pos]))
    if codec is None:
        raise Damage("unsupported compression")
    (packed,) = r.get("<Q")
    if not codec and packed != raw:
        raise Damage("inconsistent uncompressed length")
    return Envelope(r.pos, r.pos + packed, codec, raw, crc, first, last)


def decode(data, env, cap, limit, partial):
    if max(env.size, env.end - env.start) > cap:
        raise Damage("chunk over size limit")
    payload = data[env.start : min(env.end, limit)]
    if partial:
        return payload
    try:
        if env.codec == "lz4":
            decoder = lz4.frame.LZ4FrameDecompressor()
            payload = decoder.decompress(payload, max_length=env.size + 1)
            if not decoder.eof or decoder.unused_data:
                raise Damage("incomplete or trailing LZ4 frame")
        elif env.codec == "zstd":
            params = zstd.get_frame_parameters(payload)
            if params.window_size > cap or params.content_size not in (
                env.size,
                zstd.CONTENTSIZE_UNKNOWN,
            ):
                raise Damage("Zstandard frame size mismatch")
            payload = zstd.ZstdDecompressor().decompress(
                payload, max_output_size=max(1, env.size), allow_extra_data=False
            )
    except (RuntimeError, zstd.ZstdError) as exc:
        raise Damage(f"cannot decompress {env.codec}") from exc
    if len(payload) != env.size:
        raise Damage("decoded length mismatch")
    if env.crc and zlib.crc32(payload) != env.crc:
        raise Damage("chunk CRC mismatch")
    return payload


def unpack(raw, env, partial):
    """Parse the entire chunk transactionally before emitting a single message."""
    definitions = []
    messages = []
    p = 0
    while p < len(raw):
        if partial and len(raw) - p < 9:
            break
        tag, end = prefix(raw, p, len(raw))
        if end > len(raw):
            if partial:
                break
            raise Damage("short inner record")
        if tag in (3, 4):
            definitions.append(definition(tag, raw, p + 9, end))
        elif tag == 5 and end - p >= 9 + MESSAGE.size:
            channel, sequence, log, publish = MESSAGE.unpack_from(raw, p + 9)
            if not env.first <= log <= env.last:
                raise Damage("message outside chunk time range")
            messages.append((p, end, channel, sequence, log, publish))
        else:
            raise Damage("invalid or unsupported inner record")
        p = end
    if not partial and messages:
        bounds = (min(m[4] for m in messages), max(m[4] for m in messages))
        if bounds != (env.first, env.last):
            raise Damage("time range mismatch")
    if partial and not messages:
        raise Damage("no whole message before EOF")
    return definitions, messages


def check_index(data, start, limit, messages):
    """Check every available MessageIndex entry against decoded channel, time and offset."""
    if start >= limit or data[start] != 7:
        return False
    expected = {p: (ch, log) for p, _, ch, _, log, _ in messages}
    while start < limit and data[start] == 7:
        if start + PREFIX.size > limit:
            raise IndexTail("truncated message index header")
        _, end = prefix(data, start, limit)
        size = end - start - 15
        if size < 0 or size % 16 or size // 16 > len(expected):
            raise Damage("invalid message index size")
        if start + 15 > limit:
            raise IndexTail("truncated message index header")
        channel, n = struct.unpack_from("<HI", data, start + 9)
        if n % 16 or n != end - start - 15:
            raise Damage("invalid message index length")
        available = min(end, limit) - start - 15
        for p in range(start + 15, start + 15 + (available // 16) * 16, 16):
            time, offset = struct.unpack_from("<QQ", data, p)
            if expected.pop(offset, None) != (channel, time):
                raise Damage("message index disagreement")
        if end > limit:
            raise IndexTail("truncated message index entries")
        start = end
    if expected and start == limit:
        raise IndexTail("incomplete message index at EOF")
    if expected:
        raise Damage("incomplete message index")
    return True
