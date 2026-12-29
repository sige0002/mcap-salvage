"""Demonstrate recovery in a temporary directory."""

import struct
from pathlib import Path
from tempfile import TemporaryDirectory

from mcap.writer import CompressionType, Writer

from .records import envelope, prefix, summary, unpack
from .salvage import salvage


def example():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        source = root / "test.mcap"
        with source.open("xb") as f:
            w = Writer(f, chunk_size=1, compression=CompressionType.LZ4)
            w.start()
            ch = w.register_channel("/example/angle", "float64-le", 0)
            for seq in range(10):
                w.add_message(ch, seq + 1, struct.pack("<d", seq / 10), seq + 1, seq)
            w.finish()
        buf = source.read_bytes()
        chunks = summary(buf, prefix(buf, 8, len(buf))[1]).offsets
        p = envelope(buf, sorted(chunks)[3], len(buf)).start
        # Damage a temporary copy at the LZ4 frame marker.
        damaged = root / "broken.mcap"
        damaged.write_bytes(buf[:p] + bytes([buf[p] ^ 1]) + buf[p + 1 :])
        result = salvage(damaged, root / "recovered.mcap")
        if result.crc_messages != 9 or result.skipped_chunks != 1:
            raise RuntimeError("Unexpected demo result")
        return result


def slot_example():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        source = root / "original.mcap"
        with source.open("xb") as f:
            writer = Writer(f, compression=CompressionType.NONE, enable_crcs=False)
            writer.start()
            ch = writer.register_channel("/example", "raw", 0)
            for i in range(10):
                writer.add_message(ch, i + 1, bytes([i]) * (100 + i), i + 1, i)
            writer.finish()
        data = source.read_bytes()
        start = min(summary(data, prefix(data, 8, len(data))[1]).offsets)
        env = envelope(data, start, len(data))
        _, messages = unpack(data[env.start : env.end], env, False)
        offset = env.start + messages[4][0] + 1
        damaged = root / "broken.mcap"
        damaged.write_bytes(data[:offset] + bytes([data[offset] ^ 1]) + data[offset + 1 :])
        result = salvage(damaged, root / "recovered.mcap", isolate_unchecked=True)
        if result.isolated_messages != 9 or result.omitted_index_slots != 1:
            raise RuntimeError("Unexpected index demo result")
        return result
