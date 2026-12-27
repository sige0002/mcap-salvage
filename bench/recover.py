"""Run the pinned MCAP recovery cases and write exact message scores."""

import argparse
import csv
import os
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from struct import Struct, unpack_from
from tempfile import TemporaryDirectory
from zlib import crc32

from mcap.opcode import Opcode
from mcap.reader import NonSeekingReader, make_reader

MAGIC = b"\x89MCAP0\r\n"
PREFIX = Struct("<BQ")
FOOTER = Struct("<QQI")
MESSAGE_HEADER_SIZE = Struct("<HIQQ").size
ROOT = Path(__file__).resolve().parents[1]
FIXTURES = {
    "plant": "9c6bef9887566acb09b9c108d5ad42a1e8fb1cf5e0911bfbbe1503c00d7c71fc",
    "roboracer": "506e1bf0b7253549d14ae6228508090290e5807390a3090dc6d452c609b2de1f",
}
METHODS = ("mcap", "pymcap", "pymcap-decode", "salvage", "rust-example")
FIELDS = (
    "fixture",
    "case",
    "chunk_index",
    "damage_offset",
    "truncate_at",
    "method",
    "exit_code",
    "output",
    "original",
    "correct",
    "missing",
    "extra",
    "suffix_original",
    "suffix_correct",
    "validation_error",
)


@dataclass(frozen=True)
class Record:
    opcode: int
    offset: int
    end: int

    @property
    def body(self):
        return self.offset + PREFIX.size


@dataclass(frozen=True)
class Case:
    name: str
    chunk_index: int | None = None
    flip_at: int | None = None
    truncate_at: int | None = None


def records(data, start, end):
    while start < end:
        if end - start < PREFIX.size:
            raise ValueError(f"incomplete record prefix at byte {start}")
        opcode, size = PREFIX.unpack_from(data, start)
        stop = start + PREFIX.size + size
        if stop > end:
            raise ValueError(f"record at byte {start} extends past section end")
        yield Record(opcode, start, stop)
        start = stop


def layout(path):
    with path.open("rb") as stream:
        data = memoryview(stream.read())
    if bytes(data[: len(MAGIC)]) != MAGIC or bytes(data[-len(MAGIC) :]) != MAGIC:
        raise ValueError("missing initial or final MCAP magic")

    outer = list(records(data, len(MAGIC), len(data) - len(MAGIC)))
    if not outer or outer[0].opcode != Opcode.HEADER or outer[-1].opcode != Opcode.FOOTER:
        raise ValueError("missing Header or terminal Footer")

    footer = outer[-1]
    if footer.end - footer.body != FOOTER.size:
        raise ValueError("invalid Footer size")
    summary, offsets, checksum = FOOTER.unpack_from(data, footer.body)
    data_ends = [record for record in outer if record.opcode == Opcode.DATA_END]
    if len(data_ends) != 1 or data_ends[0].end != (summary or footer.offset):
        raise ValueError("DataEnd does not precede the Summary or Footer")
    if offsets and offsets not in {record.offset for record in outer}:
        raise ValueError("Summary Offset start does not point to a record boundary")
    if checksum and crc32(data[summary or footer.offset : footer.end - 4]) != checksum:
        raise ValueError("summary CRC mismatch")

    for record in outer:
        if record.opcode == Opcode.ATTACHMENT:
            (checksum,) = unpack_from("<I", data, record.end - 4)
            if checksum and crc32(data[record.body : record.end - 4]) != checksum:
                raise ValueError(f"attachment CRC mismatch at byte {record.offset}")
    return data, outer, data_ends[0].offset


def message_key(schema, channel, message):
    schema_key = (schema.name, schema.encoding, schema.data) if schema else None
    return (
        channel.topic,
        channel.message_encoding,
        tuple(sorted(channel.metadata.items())),
        schema_key,
        message.sequence,
        message.log_time,
        message.publish_time,
        message.data,
    )


def checked_messages(path, *, keep_locations=False):
    # Physical framing and summary/attachment CRCs, plus SDK data/chunk CRCs.
    layout(path)
    sequential = Counter()
    by_end = defaultdict(Counter)
    with path.open("rb") as stream:
        reader = NonSeekingReader(stream, validate_crcs=True)
        for message in reader.iter_messages(log_time_order=False):
            key = message_key(*message)
            sequential[key] += 1
            if keep_locations:
                by_end[stream.tell()][key] += 1

    # The second pass also catches indexes that hide messages from a seeking reader.
    with path.open("rb") as stream:
        reader = make_reader(stream, validate_crcs=True)
        reader.get_header()
        indexed = Counter(message_key(*m) for m in reader.iter_messages(log_time_order=False))
    if indexed != sequential:
        raise ValueError("sequential and indexed readers disagree on message contents")
    return sequential, by_end


def chunk_payload(data, chunk, compression, checksummed):
    expanded, checksum, name_length = unpack_from("<QII", data, chunk.body + 16)
    name_start = chunk.body + 32
    name_end = name_start + name_length
    if bytes(data[name_start:name_end]) != compression or bool(checksum) != checksummed:
        raise ValueError("unexpected source chunk codec or checksum configuration")
    (length,) = unpack_from("<Q", data, name_end)
    start = name_end + 8
    if start + length != chunk.end or (not compression and expanded != length):
        raise ValueError("inconsistent source chunk length")
    return start


def message_payload_near_middle(data, start, end):
    midpoint = (start + end) // 2
    candidates = (
        (record.body + MESSAGE_HEADER_SIZE + record.end) // 2
        for record in records(data, start, end)
        if record.opcode == Opcode.MESSAGE and record.end - record.body > MESSAGE_HEADER_SIZE
    )
    return min(candidates, key=lambda offset: abs(offset - midpoint))


def cases_for(fixture, data, chunks, data_end):
    is_plant = fixture == "plant"
    payloads = [
        chunk_payload(data, chunk, b"lz4" if is_plant else b"", is_plant) for chunk in chunks
    ]
    if is_plant and any(
        bytes(data[start : start + 4]) != b"\x04\x22\x4d\x18" for start in payloads
    ):
        raise ValueError("expected an LZ4 frame at the start of each Plant chunk")

    yield Case("clean")
    yield Case("tail-missing", truncate_at=data_end)
    for quarter in (1, 2, 3):
        index = len(chunks) * quarter // 4
        chunk, payload = chunks[index], payloads[index]
        yield Case(f"length-q{quarter}", index, chunk.offset + 4)
        if is_plant:
            yield Case(f"lz4-magic-q{quarter}", index, payload)
            yield Case(f"compressed-bit-q{quarter}", index, (payload + chunk.end) // 2)
        else:
            midpoint = message_payload_near_middle(data, payload, chunk.end)
            yield Case(f"unchecked-payload-bit-q{quarter}", index, midpoint)

    if is_plant:
        headline, withheld = 7, 13
        if [chunks[i].offset for i in (headline, withheld)] != [37993359, 50797120]:
            raise ValueError("specified Plant chunks have moved")
        yield Case("headline-lz4-magic", headline, payloads[headline])
        yield Case("withheld-lz4-magic", withheld, payloads[withheld])
        yield Case("tail-missing-and-lz4-magic", headline, payloads[headline], data_end)
        yield Case("tail-missing-and-length", headline, chunks[headline].offset + 4, data_end)
    else:
        middle = len(chunks) // 2
        yield Case("tail-missing-and-length", middle, chunks[middle].offset + 4, data_end)
        midpoint = message_payload_near_middle(data, payloads[-1], chunks[-1].end)
        yield Case("partial-final-uncompressed", len(chunks) - 1, truncate_at=midpoint)


def mutate(original, damaged, case):
    shutil.copyfile(original, damaged)
    with damaged.open("r+b") as stream:
        if case.flip_at is not None:
            stream.seek(case.flip_at)
            old = stream.read(1)[0]
            stream.seek(case.flip_at)
            stream.write(bytes([old ^ 1]))
        if case.truncate_at is not None:
            stream.truncate(case.truncate_at)


def command(args, method, damaged, output):
    if method == "mcap":
        return [args.mcap, "recover", "--color", "never", "-o", output, damaged]
    if method in ("pymcap", "pymcap-decode"):
        options = ["--always-decode-chunk"] if method == "pymcap-decode" else []
        return [args.pymcap_cli, "recover", damaged, output, *options]
    if method == "rust-example":
        return [args.rust_recover, "--color", "never", "-o", output, damaged]
    return [
        sys.executable,
        "-B",
        "-m",
        "mcap_salvage",
        damaged,
        output,
        "--include-unchecked",
        "--json",
    ]


def recover(args, method, damaged, output, log):
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src")) if method == "salvage" else None
    with log.open("wb") as stream:
        try:
            completed = subprocess.run(
                command(args, method, damaged, output),
                env=env,
                stdout=stream,
                stderr=subprocess.STDOUT,
                timeout=args.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return "timeout"
    return completed.returncode


def score(path, original, suffix):
    row = {"original": original.total(), "suffix_original": suffix.total()}
    if not path.exists():
        return dict(row, output="absent")
    try:
        actual, _ = checked_messages(path)
    except Exception as error:  # noqa: BLE001 - decoder and reader errors invalidate this output
        explanation = " ".join(str(error).split())
        return dict(
            row, output="invalid", validation_error=f"{type(error).__name__}: {explanation}"
        )
    return dict(
        row,
        output="valid",
        correct=(original & actual).total(),
        missing=(original - actual).total(),
        extra=(actual - original).total(),
        suffix_correct=(suffix & (actual - (original - suffix))).total(),
    )


def run_fixture(args, writer, scratch, fixture, original_path):
    data, outer, data_end = layout(original_path)
    if sha256(data).hexdigest() != FIXTURES[fixture]:
        raise ValueError(f"{fixture} does not match the pinned SHA-256")
    chunks = [record for record in outer if record.opcode == Opcode.CHUNK]
    cases = list(cases_for(fixture, data, chunks, data_end))
    del data
    original, by_end = checked_messages(original_path, keep_locations=True)
    if set(by_end) != {chunk.end for chunk in chunks}:
        raise ValueError("expected every source message to be inside a chunk")

    for case in cases:
        damaged = scratch / "damaged.mcap"
        mutate(original_path, damaged, case)
        suffix = Counter()
        if case.chunk_index is not None:
            for chunk in chunks[case.chunk_index + 1 :]:
                suffix.update(by_end[chunk.end])
        for method in args.method:
            if method == "rust-example" and case.name != "partial-final-uncompressed":
                continue
            output = scratch / "recovered.mcap"
            output.unlink(missing_ok=True)
            log = (args.logs or scratch) / f"{fixture}-{case.name}-{method}.log"
            exit_code = recover(args, method, damaged, output, log)
            result = score(output, original, suffix)
            writer.writerow(
                dict(
                    fixture=fixture,
                    case=case.name,
                    chunk_index=case.chunk_index,
                    damage_offset=case.flip_at,
                    truncate_at=case.truncate_at,
                    method=method,
                    exit_code=exit_code,
                    **result,
                )
            )
            sys.stdout.flush()
            print(
                f"{fixture}/{case.name}/{method} => {exit_code}, {result['output']}",
                file=sys.stderr,
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plant", type=Path, required=True)
    parser.add_argument("--roboracer", type=Path, required=True)
    parser.add_argument("--mcap", default="mcap")
    parser.add_argument("--pymcap-cli", default="pymcap-cli")
    parser.add_argument("--rust-recover", help="path to the Rust mcap crate's recover example")
    parser.add_argument(
        "--method", action="append", choices=METHODS, help="repeat to limit methods"
    )
    parser.add_argument(
        "--timeout", type=float, default=120, help="seconds per recovery command"
    )
    parser.add_argument("--logs", type=Path, help="directory for per-command diagnostics")
    args = parser.parse_args()
    if args.method is None:
        args.method = METHODS if args.rust_recover else METHODS[:-1]
    if "rust-example" in args.method and not args.rust_recover:
        parser.error("--method rust-example requires --rust-recover")
    if args.logs:
        args.logs.mkdir(parents=True, exist_ok=True)

    writer = csv.DictWriter(sys.stdout, fieldnames=FIELDS, lineterminator="\n")
    writer.writeheader()
    with TemporaryDirectory(prefix="mcap-recovery-bench-") as work:
        for fixture in FIXTURES:
            run_fixture(args, writer, Path(work), fixture, getattr(args, fixture))


if __name__ == "__main__":
    main()
