"""Create ten self-contained test chunks. The user never supplies an input path."""

import struct
from pathlib import Path
from tempfile import TemporaryDirectory

from mcap.writer import CompressionType, Writer

from .records import envelope, prefix, summary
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
