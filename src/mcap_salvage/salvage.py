"""Recover across damaged MCAP chunks using independent framing information."""

from __future__ import annotations

import bisect
import mmap
import os
import struct
import tempfile
import zlib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from mcap.writer import Writer

from .records import (
    MAGIC,
    MESSAGE,
    Cursor,
    Damage,
    IndexTail,
    check_index,
    decode,
    definition,
    envelope,
    matching_ends,
    prefix,
    summary,
    unpack,
)


@dataclass
class Report:
    profile: str
    summary: str
    original_messages: int | None
    data_crc: str = "absent"
    omitted_metadata: int = 0
    omitted_attachments: int = 0
    crc_messages: int = 0
    unchecked_messages: int = 0
    unchecked_channel_messages: int = 0
    unchecked_schema_messages: int = 0
    withheld_messages: int = 0
    unknown_channel_messages: int = 0
    skipped_chunks: int = 0
    topics: Counter = field(default_factory=Counter)
    chunks: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    written: bool = False

    @property
    def recovered(self):
        return self.crc_messages + self.unchecked_messages

    @property
    def partial(self):
        return bool(
            self.warnings
            or self.withheld_messages
            or self.skipped_chunks
            or self.unknown_channel_messages
            or self.original_messages not in (None, self.recovered)
        )


class _Sink:
    def __init__(self, summary, output, report):
        self.reference = summary.definitions
        self.definitions = self.reference.copy() if summary.status == "crc" else {}
        self.verified = set(self.definitions)
        self.ambiguous = set()
        self.used = set()
        self.warned_definition = False
        self.ids = {}
        self.report = report
        self.writer = None
        if output:
            self.writer = Writer(output, enable_data_crcs=True)
            self.writer.start(profile=report.profile)

    def declare(self, defs, verified=False):
        for tag, key, args in defs:
            k = tag, key
            previous = self.definitions.get(k, self.reference.get(k))
            if previous is not None and previous != args:
                if k in self.used:
                    raise ValueError(f"Conflicting definition after use for {tag}/{key}")
                self.report.warnings.append(f"Conflicting definition for {tag}/{key}")
                if k in self.verified and not verified:
                    continue
                if (k in self.verified) == verified:
                    self.ambiguous.add(k)
                    self.definitions.pop(k, None)
                    continue
            if k in self.ambiguous:
                continue
            if verified:
                self.verified.add(k)
            self.definitions[k] = args

    def channel(self, channel):
        c = self.definitions.get((4, channel))
        if c is None:
            return None
        topic, encoding, sid, metadata = c
        if sid and (3, sid) not in self.definitions:
            return None
        self.used.add((4, channel))
        if sid:
            self.used.add((3, sid))
        if self.writer and (4, channel) not in self.ids:
            if sid and (3, sid) not in self.ids:
                self.ids[3, sid] = self.writer.register_schema(*self.definitions[3, sid])
            self.ids[4, channel] = self.writer.register_channel(
                topic, encoding, self.ids.get((3, sid), 0), metadata
            )
        return topic

    def emit(self, raw, messages, verified, include):
        n = 0
        for start, end, ch, seq, log, publish in messages:
            if not verified and not include:
                self.report.withheld_messages += 1
                continue
            topic = self.channel(ch)
            if topic is None:
                self.report.unknown_channel_messages += 1
                continue
            sid = self.definitions[4, ch][2]
            unchecked_channel = (4, ch) not in self.verified
            unchecked_schema = bool(sid) and (3, sid) not in self.verified
            self.report.unchecked_channel_messages += int(unchecked_channel)
            self.report.unchecked_schema_messages += int(unchecked_schema)
            if (
                verified
                and (unchecked_channel or unchecked_schema)
                and not self.warned_definition
            ):
                self.report.warnings.append(
                    "Some CRC-checked payloads use channel or schema records without "
                    "a matching chunk or summary CRC. Check topic names and types separately"
                )
                self.warned_definition = True
            if self.writer:
                self.writer.add_message(
                    self.ids[4, ch], log, raw[start + 9 + MESSAGE.size : end], publish, seq
                )
            n += 1
            self.report.topics[topic] += 1
        if verified:
            self.report.crc_messages += n
        else:
            self.report.unchecked_messages += n
        return n


def _chunk(data, pos, outer, summary_end, limit, cap, sink, include):
    report = sink.report
    item = {"offset": pos, "emitted": 0}
    report.chunks.append(item)
    env = None
    try:
        env = envelope(data, pos, limit)
        item.update(codec=env.codec or "none", start_ns=env.first, end_ns=env.last)
        if summary_end is not None and summary_end != env.end:
            raise Damage("chunk boundary disagrees with summary")
        partial = env.end > limit
        if partial and (env.codec or env.crc or env.end != outer or limit != len(data)):
            raise Damage("truncated chunk")
        raw = decode(data, env, cap, limit, partial)
        declarations, messages = unpack(raw, env, partial)
        item["records"] = len(messages)
        indexed = False
        if not partial:
            try:
                indexed = check_index(data, env.end, limit, messages)
            except Damage as exc:
                if env.crc:
                    report.warnings.append(f"{pos}: {exc}. Used chunk CRC")
                elif (
                    isinstance(exc, IndexTail)
                    and limit == len(data)
                    and summary_end is None
                    and outer == env.end
                ):
                    # A partial terminal index provides no boundary evidence.
                    # Both chunk lengths already agree and the payload decoded.
                    item["index_tail"] = True
                    report.warnings.append(f"{pos}: {exc}. Chunk remains unchecked")
                else:
                    raise
        if outer != env.end:
            if not (env.crc or indexed):
                raise Damage("ambiguous outer length")
            report.warnings.append(
                f"{pos}: corrected outer length using inner length and {'CRC' if env.crc else 'index'}"
            )
        item["index_matched"] = indexed
        if partial:
            report.warnings.append(
                f"{pos}: complete records from a truncated uncompressed tail only"
            )
        sink.declare(declarations, verified=bool(env.crc))
        item["status"] = "crc" if env.crc else ("partial-unchecked" if partial else "unchecked")
        item["emitted"] = sink.emit(raw, messages, bool(env.crc), include)
        return min(limit, env.end)
    except Damage as e:
        item.update(status="skipped", reason=str(e))
        report.skipped_chunks += 1
        # A failed decompressor cannot decide where to resume. Use either a
        # separate chunk index, or agreement of both original length fields.
        if summary_end is not None:
            return summary_end
        if matching_ends(data, pos, outer, limit):
            return min(limit, outer)
        return None


def _check_data_crc(data, offset, report):
    value = struct.unpack_from("<I", data, offset + 9)[0]
    if value:
        with memoryview(data) as view:
            equal = zlib.crc32(view[:offset]) == value
        report.data_crc = "match" if equal else "mismatch"
        if not equal:
            report.warnings.append(
                "Data section CRC mismatch. Individual chunk checks shown separately"
            )


def _scan(data, output, include, cap):
    if data[:8] != MAGIC:
        raise Damage("missing MCAP magic at byte zero")
    code, pos = prefix(data, 8, len(data))
    if code != 1:
        raise Damage("missing header")
    head = Cursor(data, 17, pos)
    profile = head.text()
    head.text()
    head.done()
    s = summary(data, pos)
    report = Report(profile, s.status, s.messages)
    if s.status not in ("crc", "unchecked"):
        report.warnings.append(f"Summary {s.status}. Following data-section boundaries only")
    sink = _Sink(s, output, report)
    if s.end < len(data):
        _check_data_crc(data, s.end, report)
    offsets = sorted(s.offsets)
    while pos < s.end:
        index = bisect.bisect_right(offsets, pos)
        anchor = offsets[index] if index < len(offsets) else s.end
        try:
            tag, end = prefix(data, pos, s.end)
            if pos in s.after_index:
                next_pos = s.after_index[pos]
                if next_pos > anchor or not pos < next_pos:
                    raise Damage("invalid message index boundary")
                if tag != 7:
                    report.warnings.append(f"{pos}: damaged message index")
                pos = next_pos
                continue
            if pos in s.offsets and tag != 6:
                raise Damage("missing indexed chunk header")
            if tag == 6:
                end = _chunk(data, pos, end, s.offsets.get(pos), s.end, cap, sink, include)
                if end is None:
                    raise Damage("cannot establish next boundary")
            elif tag == 15:
                if s.end != len(data) or end != pos + 13 or end > s.end:
                    raise Damage("premature DataEnd")
                _check_data_crc(data, pos, report)
                break
            elif end > anchor:
                raise Damage("invalid record boundary")
            elif tag in (3, 4):
                sink.declare([definition(tag, data, pos + 9, end)])
            elif tag == 9:
                report.omitted_attachments += 1
            elif tag == 12:
                report.omitted_metadata += 1
            elif tag == 5:
                raise ValueError("Unchunked MCAP messages are unsupported. Use mcap recover")
            elif tag != 7:
                raise Damage(f"unsupported outer opcode {tag}")
            if end > anchor:
                raise Damage("would step across indexed chunk")
            pos = end
        except Damage as e:
            report.warnings.append(
                f"{pos}: {e}. " + (f"Resuming at {anchor}" if anchor < s.end else "Stopped")
            )
            if pos in s.offsets and data[pos] != 6:
                report.skipped_chunks += 1
                report.chunks.append(
                    {"offset": pos, "status": "skipped", "reason": str(e), "emitted": 0}
                )
            pos = anchor
    if not report.chunks:
        raise Damage("No chunk boundaries were found. Need a chunked MCAP file")
    if sink.writer and report.recovered:
        sink.writer.finish()
    return report


def _version(fd):
    stat = os.fstat(fd)
    return stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def salvage(source, output=None, *, include_unchecked=False, max_chunk_mib=256) -> Report:
    """Inspect a closed MCAP or write a new, indexed file. Never overwrite any path."""
    if type(max_chunk_mib) is not int or not 1 <= max_chunk_mib <= 4096:
        raise ValueError("max_chunk_mib must be between 1 and 4096")
    path = Path(output) if output is not None else None
    if path is not None and os.path.lexists(path):
        raise FileExistsError(f"Refusing to overwrite {path}")
    with open(source, "rb") as stream:
        before = _version(stream.fileno())
        if not before[0]:
            raise Damage("Empty input")
        with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
            if path is None:
                return _scan(data, None, include_unchecked, max_chunk_mib << 20)
            with tempfile.TemporaryDirectory(prefix=".mcap-salvage-", dir=path.parent) as temp:
                stage = Path(temp) / "candidate.mcap"
                with stage.open("xb") as dest:
                    report = _scan(data, dest, include_unchecked, max_chunk_mib << 20)
                if before != _version(stream.fileno()):
                    raise Damage("Input changed during recovery")
                if report.recovered:
                    os.link(stage, path)
                    report.written = True
                return report
