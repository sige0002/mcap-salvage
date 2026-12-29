"""Additional controls on the same targeted length faults as isolate.py."""

import argparse
import hashlib
import re
import struct
import subprocess
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from isolate import SOURCES, cases, score
from mcap.reader import make_reader
from recover import checked_messages, layout


def images(arm):
    """Reference JPEG bytes from the pinned SO100 CDR fixture only."""
    expected = Counter()
    with arm.open("rb") as stream:
        for schema, _, m in make_reader(stream).iter_messages():
            if not schema.name.endswith("CompressedImage"):
                continue
            assert m.data[:2] == b"\0\1"
            p = 12  # CDR prefix and ROS time
            for _ in range(2):  # frame ID and image format
                n = struct.unpack_from("<I", m.data, p)[0]
                p = (p + 4 + n + 3) & ~3
            n = struct.unpack_from("<I", m.data, p)[0]
            jpeg = m.data[p + 4 : p + 4 + n]
            assert jpeg.startswith(b"\xff\xd8") and jpeg.endswith(b"\xff\xd9")
            expected[jpeg] += 1
    assert expected.total() == 240
    return expected


def jpeg_control(exe, root, arm, damaged):
    truth = images(arm)
    for label, source in (("clean", arm), ("length", damaged)):
        dest = root / label
        dest.mkdir()
        subprocess.run(
            [exe, "-q", "-b", "1", "-s", "1", "-o", dest, source],
            check=True,
            timeout=120,
        )
        recovered = Counter(p.read_bytes() for p in dest.iterdir())
        exact = (truth & recovered).total()
        print(
            "arm",
            label,
            "recoverjpeg",
            exact,
            "of",
            truth.total(),
            "extra",
            recovered.total() - exact,
        )


def main():
    p = argparse.ArgumentParser()
    p.add_argument("folder", type=Path)
    p.add_argument("--mcap", default="mcap")
    p.add_argument(
        "--recoverjpeg", help="Also compare standalone JPEG recovery with this binary"
    )
    args = p.parse_args()
    for label, digest in SOURCES.items():
        original = args.folder / f"{label}.mcap"
        data, outer, data_end = layout(original)
        assert hashlib.sha256(data).hexdigest() == digest
        expected, _ = checked_messages(original)
        (location,) = next(
            rows
            for name, field, rows, _ in cases(data, outer, data_end)
            if (name, field) == ("target", "length")
        )
        copy = bytearray(data)
        copy[location] ^= 1

        # Give the filter the true damaged topic and exact timestamp.
        channel, _, t = struct.unpack_from("<HIQ", data, location - 1 + 9)
        with original.open("rb") as stream:
            topic = make_reader(stream).get_summary().channels[channel].topic
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "damaged.mcap"
            source.write_bytes(copy)
            if label == "arm" and args.recoverjpeg:
                jpeg_control(args.recoverjpeg, root, original, source)
            windows = (
                ("before", ["-E", str(t)]),
                ("other", ["-S", str(t), "-E", str(t + 1), "-n", "^" + re.escape(topic) + "$"]),
                ("after", ["-S", str(t + 1)]),
            )
            for order in ("preserve", "log_time"):
                for window, opts in windows:
                    out = root / f"{order}-{window}.mcap"
                    cmd = [args.mcap, "filter", "--order", order, source, *opts, "-o", out]
                    result = subprocess.run(cmd, timeout=120, check=False, capture_output=True)
                    print(label, order, window, result.returncode, *score(out, expected))
            assert source.read_bytes() == copy
        assert hashlib.sha256(original.read_bytes()).hexdigest() == digest


if __name__ == "__main__":
    main()
