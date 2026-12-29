"""Corroborate individual record boundaries in an uncompressed, unchecked chunk."""

from __future__ import annotations

import struct

from .records import MESSAGE, PREFIX, Damage, definition, prefix

MIN_MESSAGE = PREFIX.size + MESSAGE.size
# With at most nine bytes on either side, a ten-byte run must cross the boundary.
_FILL_RUNS = (bytes(PREFIX.size + 1), b"\xff" * (PREFIX.size + 1))


def _slots(data, env, limit, summary):
    # The MessageIndex outside the chunk must describe a complete partition of
    # the message region. Never infer a boundary by scanning the payload.
    p = env.end
    end = summary.after_index.get(p)
    if end is not None:
        if end > limit or any(p <= pos < end for pos in summary.offsets):
            raise Damage("message indexes cross an independent boundary")
        limit = end
    elif summary.status in ("crc", "unchecked") and env.end in summary.index_tables:
        raise Damage("summary supplies no message index")

    entries = {}
    channels = {}
    while p < limit and data[p] == 7:
        _, nxt = prefix(data, p, limit)
        if nxt > limit or nxt - p < 31:
            raise Damage("short or empty message index")
        channel, size = struct.unpack_from("<HI", data, p + 9)
        if size % 16 or nxt != p + 15 + size or channel in channels:
            raise Damage("invalid or repeated message index")
        channels[channel] = p
        if len(entries) + size // 16 > env.size // MIN_MESSAGE:
            raise Damage("more index entries than possible messages")
        for i in range(p + 15, nxt, 16):
            log, offset = struct.unpack_from("<QQ", data, i)
            if offset + MIN_MESSAGE > env.size or offset in entries:
                raise Damage("out-of-range or repeated indexed offset")
            entries[offset] = channel, log
        p = nxt

    if len(entries) < 2:
        raise Damage("need at least two indexed slots")
    if end is not None:
        if p != end:
            raise Damage("message index boundary disagrees with summary")
        table, size = summary.index_tables[env.end]
        if len(channels) * 10 != size:
            raise Damage("summary channel count disagreement")
        for i in range(table, table + size, 10):
            channel, position = struct.unpack_from("<HQ", data, i)
            if channels.pop(channel, None) != position:
                raise Damage("summary message index offset disagreement")
    elif p < limit and data[p] not in (3, 4, 6, 9, 12, 15):
        raise Damage("unknown record following message indexes")

    times = [log for _, log in entries.values()]
    if (min(times), max(times)) != (env.first, env.last):
        raise Damage("indexed time range disagreement")
    return entries


def isolate(data, raw, env, limit, summary):
    """Accept exact index matches around gaps. Never synthesize message bytes."""
    entries = _slots(data, env, limit, summary)
    starts = sorted(entries)
    declarations = []
    p = 0
    while p < starts[0]:
        tag, end = prefix(raw, p, starts[0])
        if end > starts[0] or tag not in (3, 4):
            raise Damage("ambiguous prefix before indexed messages")
        declarations.append(definition(tag, raw, p + 9, end))
        p = end

    def gap(start, stop, why):
        channel, stamp = entries[start]
        return {
            "start_byte": env.start + start,
            "end_byte_exclusive": env.start + stop,
            "index_channel": channel,
            "index_log_ns": stamp,
            "reason": why,
        }

    accepted = []
    excluded = []
    for i, start in enumerate(starts):
        stop = starts[i + 1] if i + 1 < len(starts) else len(raw)
        if stop - start < MIN_MESSAGE:
            raise Damage("indexed slots overlap")
        ch, log = entries[start]
        tag, end = prefix(raw, start, stop)
        if tag != 5:
            reason = "opcode disagreement"
        elif end != stop:
            reason = "length or intervening record disagreement"
        else:
            actual, seq, stamp, publish = MESSAGE.unpack_from(raw, start + 9)
            if (actual, stamp) == (ch, log):
                accepted.append((start, stop, ch, seq, log, publish))
                continue
            reason = "channel or log time disagreement"
        # An overwrite can start in the preceding payload and end after only
        # the next opcode. A long run bridging both records is suspicious,
        # even when most of the invalid prefix is unchanged.
        if accepted and accepted[-1][1] == start:
            boundary = raw[start - PREFIX.size : start + PREFIX.size]
            if any(run in boundary for run in _FILL_RUNS):
                before = accepted.pop()[0]
                excluded.append(gap(before, start, "possible fill across the next boundary"))
        excluded.append(gap(start, stop, reason))
    if not accepted or not excluded:
        raise Damage("cannot separate matching and conflicting slots")
    return declarations, accepted, excluded
