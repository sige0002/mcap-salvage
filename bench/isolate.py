"""Score independent-index recovery. Run from a checkout with Python 3.12."""

import argparse
import csv
import hashlib
import itertools
import json
import os
import random
import struct
import subprocess
import sys
from bisect import bisect_right
from pathlib import Path
from tempfile import TemporaryDirectory

from mcap.opcode import Opcode
from recover import (
    FIXTURES,
    ROOT,
    checked_messages,
    chunk_payload,
    layout,
    records,
)

SOURCES = {
    "arm": "ab404dab9a529fbe9b5b144b4cdb453f66cae0794bb05574667400bc1dbb80f9",
    "lap": FIXTURES["roboracer"],
}
METHODS = ("mcap", "pymcap", "pymcap-decode", "include", "isolate")
FILLS = {
    "zero-sector": (0, 4096),
    "zero-512": (0, 512),
    "ff-512": (255, 512),
    "zero-16384": (0, 16384),
    "ff-16384": (255, 16384),
}
FIELDS = ("opcode", "length", "channel", "sequence", "log", "publish", "payload")


def field(offset):
    return FIELDS[bisect_right([1, 9, 11, 15, 23, 31], offset)]


def cases(data, outer, data_end):
    chunks = [r for r in outer if r.opcode == Opcode.CHUNK]
    messages = []
    middle = chunks[len(chunks) // 2]
    for chunk in chunks:
        start = chunk_payload(data, chunk, b"", False)
        rows = [r for r in records(data, start, chunk.end) if r.opcode == Opcode.MESSAGE]
        if chunk == middle:
            middle_start = start
            target = rows[len(rows) // 2]
            previous = rows[len(rows) // 2 - 1]
            relative = target.offset - start
        messages.extend(rows)

    # Designed cases: disclose exactly which field and byte was changed.
    yield "clean", "none", [], None
    for offset in (0, 1, 9, 11, 15, 23, (target.end - target.offset + 31) // 2):
        assert target.offset + offset < target.end
        yield "target", field(offset), [target.offset + offset], None
    yield "tail_missing", "length", [target.offset + 1], data_end
    yield "two", "length", [previous.offset + 1, target.offset + 1], None
    for label, (value, size) in FILLS.items():
        if label == "zero-sector":
            pos = target.offset
        else:
            part = 2 if value else 1
            pos = middle_start + (middle.end - middle_start) * part // 3
        yield label, "fill", [pos // size * size], None
    found_index = False
    for index in outer:
        if index.offset < middle.end:
            continue
        if index.opcode != Opcode.MESSAGE_INDEX:
            break
        for i in range(index.body + 6, index.end, 16):
            if struct.unpack_from("<Q", data, i + 8)[0] == relative:
                found_index = True
                yield "index", "index_log", [i], None
                break
        else:
            continue
        break
    assert found_index

    # Draw uniformly over all bytes of all messages, including the record header.
    # Longer records receive proportionately more chances, as on disk.
    ends = list(itertools.accumulate(m.end - m.offset for m in messages))
    rng = random.Random(20261229)
    for k, location in enumerate(rng.sample(range(ends[-1]), 24), 1):
        pos = bisect_right(ends, location)
        record = messages[pos]
        offset = record.end - (ends[pos] - location)
        assert record.offset <= offset < record.end
        yield f"uniform-{k:02d}", field(offset - record.offset), [offset], None


def run(args, method, source, output):
    if method == "mcap":
        cmd = [args.mcap, "recover", "--color", "never", "-o", output, source]
    elif method.startswith("pymcap"):
        cmd = [args.pymcap, "recover", source, output]
        if method == "pymcap-decode":
            cmd += ["--always-decode-chunk"]
    else:
        cmd = [
            sys.executable,
            "-B",
            "-m",
            "mcap_salvage",
            source,
            output,
            f"--{method}-unchecked",
            "--json",
        ]
    env = dict(os.environ)
    if method in ("include", "isolate"):
        env["PYTHONPATH"] = str(ROOT / "src")
    result = subprocess.run(cmd, env=env, capture_output=True, check=False, timeout=120)
    if method in ("include", "isolate"):
        doc = json.loads(result.stdout)
        assert result.returncode == 3 and doc["partial"]
        assert doc["written"] == output.is_file()
        assert not doc["written"] or doc["warning_written"]
    return result.returncode


def score(path, expected):
    if not path.is_file():
        return "absent", "", "", ""
    try:
        output, _ = checked_messages(path)
    except Exception as exc:  # noqa: BLE001 - classify all reader failures separately
        return f"invalid-{type(exc).__name__}", "", "", ""
    correct = (expected & output).total()
    return "readable", correct, expected.total() - correct, output.total() - correct


def main():
    p = argparse.ArgumentParser()
    p.add_argument("folder", type=Path)
    p.add_argument("--mcap", default="mcap")
    p.add_argument("--pymcap", default="pymcap-cli")
    args = p.parse_args()
    out = csv.writer(sys.stdout, lineterminator="\n")
    out.writerow(
        (
            "fixture",
            "case",
            "field",
            "damage_offsets",
            "truncate_at",
            "method",
            "exit",
            "output",
            "original",
            "exact",
            "missing",
            "extra",
        )
    )
    for label, digest in SOURCES.items():
        original = args.folder / f"{label}.mcap"
        data, outer, data_end = layout(original)
        assert hashlib.sha256(data).hexdigest() == digest
        expected, _ = checked_messages(original)
        for name, part, offsets, tail in cases(data, outer, data_end):
            print(label, name, part, file=sys.stderr, flush=True)
            copy = bytearray(data[:tail])
            if name in FILLS:
                value, size = FILLS[name]
                start = offsets[0]
                copy[start : start + size] = bytes([value]) * size
            else:
                for offset in offsets:
                    copy[offset] ^= 1
            with TemporaryDirectory() as tmp:
                damaged = Path(tmp) / "input.mcap"
                damaged.write_bytes(copy)
                for method in METHODS:
                    output = Path(tmp) / f"{method}.mcap"
                    status = run(args, method, damaged, output)
                    kind, exact, missing, extra = score(output, expected)
                    out.writerow(
                        (
                            label,
                            name,
                            part,
                            "|".join(map(str, offsets)),
                            tail,
                            method,
                            status,
                            kind,
                            expected.total(),
                            exact,
                            missing,
                            extra,
                        )
                    )
                    sys.stdout.flush()
                assert damaged.read_bytes() == copy
        assert hashlib.sha256(original.read_bytes()).hexdigest() == digest


if __name__ == "__main__":
    main()
