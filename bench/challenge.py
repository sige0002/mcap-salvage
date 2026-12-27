"""Usage: python -B bench/challenge.py . lap.mcap plant.mcap [mcap] [pymcap-cli]."""

import json
import os
import sys
from collections import Counter
from hashlib import sha256
from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory
from zlib import crc32

from mcap.data_stream import RecordBuilder
from mcap.reader import NonSeekingReader, make_reader
from mcap.records import Channel, Chunk, DataEnd, Footer, Header, Message, Statistics


def serialize(*records):
    builder = RecordBuilder()
    for record in records:
        record.write(builder)
    return bytes(builder.end())


def external_topic():
    magic = b"\x89MCAP0\r\n"
    msg = serialize(Message(1, 100, b"{}", 100, 1))
    content = magic + serialize(
        Header("", "review"),
        Channel(1, "/cam0", "json", {}, 0),
        Chunk("", msg, 100, 100, crc32(msg), len(msg)),
        DataEnd(0),
    )
    stats = serialize(Statistics(0, 1, {}, 1, 1, 100, 100, 0, 0))
    footer = serialize(Footer(len(content), 0, 0))
    return (
        content + stats + footer[:-4] + crc32(stats + footer[:-4]).to_bytes(4, "little") + magic
    )


def records(path, stream=False):
    with path.open("rb") as f:
        reader = (NonSeekingReader if stream else make_reader)(f, validate_crcs=True)
        return Counter(
            (
                None if s is None else (s.name, s.encoding, bytes(s.data)),
                c.topic,
                c.message_encoding,
                tuple(sorted(c.metadata.items())),
                m.sequence,
                m.log_time,
                m.publish_time,
                bytes(m.data),
            )
            for s, c, m in reader.iter_messages(log_time_order=False)
        )


def main(repo, lap, plant, mcap="mcap", pymcap="pymcap-cli"):
    raw = Path(lap).read_bytes()
    assert (
        sha256(raw).hexdigest()
        == "506e1bf0b7253549d14ae6228508090290e5807390a3090dc6d452c609b2de1f"
    )
    environment = dict(os.environ, PYTHONPATH=str(Path(repo).resolve() / "src"))
    with Path(lap).open("rb") as f:
        chunks = make_reader(f).get_summary().chunk_indexes
    last = chunks[-1]
    end = last.chunk_start_offset + last.chunk_length
    mid = chunks[len(chunks) // 2]
    no_tail = bytearray(raw[: end + last.message_index_length])
    no_tail[mid.chunk_start_offset + 4] ^= 1
    expected = records(Path(lap), True)
    assert expected.total() == 63001
    print("case command exit exact missing extra")
    with TemporaryDirectory() as temp:
        src, dst = [Path(temp) / (s + ".mcap") for s in ("src", "out")]
        for case, data in [
            ("end", raw[:end]),
            ("index16", raw[: end + 16]),
            ("length", no_tail),
            ("topic", external_topic()),
        ]:
            if case == "topic":
                src.write_bytes(data)
                run([mcap, "doctor", src], check=True)
                expected = records(src, True)
                data = data.replace(b"/cam0", b"/cam1")
            src.write_bytes(data)
            if case == "topic":
                run([mcap, "doctor", src], check=True)
            options = [] if case == "topic" else ["--include-unchecked"]
            for method, args in [
                (
                    "salvage",
                    [
                        sys.executable,
                        "-B",
                        "-m",
                        "mcap_salvage",
                        src,
                        dst,
                        "--json",
                        *options,
                    ],
                ),
                ("official", [mcap, "recover", src, "-o", dst]),
                ("forced", [pymcap, "recover", src, dst, "--always-decode-chunk"]),
            ]:
                dst.unlink(missing_ok=True)
                result = run(
                    args, check=False, capture_output=True, env=environment, timeout=120
                )
                assert dst.exists(), result.stderr
                output = records(dst)
                assert output == records(dst, True)
                print(
                    case,
                    method,
                    result.returncode,
                    (output & expected).total(),
                    (expected - output).total(),
                    (output - expected).total(),
                    flush=True,
                )
                if case == "topic" and method == "salvage":
                    print(json.loads(result.stdout))
                    run([mcap, "doctor", dst], check=True)

        plant = Path(plant)
        data = bytearray(plant.read_bytes())
        assert (
            sha256(data).hexdigest()
            == "9c6bef9887566acb09b9c108d5ad42a1e8fb1cf5e0911bfbbe1503c00d7c71fc"
        )
        expected = records(plant, True)
        data[37993411] ^= 1
        src.write_bytes(data)
        with src.open("rb") as file:
            summary = make_reader(file).get_summary()
            bad = summary.chunk_indexes[7]
            (channel,) = bad.message_index_offsets
            topic = summary.channels[channel].topic
            assert topic == "/sensor/depth_01"
            start, stop = str(bad.message_start_time), str(bad.message_end_time + 1)
        parts = []
        for opts in [
            ["-E", start],
            ["-S", start, "-E", stop, "-n", "^" + topic + "$"],
            ["-S", stop],
        ]:
            part = Path(temp) / f"{len(parts)}.mcap"
            run([mcap, "filter", src, *opts, "-o", part], check=True, timeout=120)
            parts.append(part)
        for method, args in [
            (
                "salvage",
                [sys.executable, "-B", "-m", "mcap_salvage", src, dst, "--json"],
            ),
            ("official", [mcap, "recover", src, "-o", dst]),
            ("forced", [pymcap, "recover", src, dst, "--always-decode-chunk"]),
            ("merge", [mcap, "merge", *parts, "-o", dst]),
        ]:
            dst.unlink(missing_ok=True)
            result = run(args, check=False, capture_output=True, env=environment, timeout=120)
            output = records(dst)
            assert output == records(dst, True)
            print(
                "plant",
                method,
                result.returncode,
                (output & expected).total(),
                (expected - output).total(),
                (output - expected).total(),
                flush=True,
            )
            if method == "salvage":
                baseline = output
            if method == "merge":
                assert baseline == output


if __name__ == "__main__":
    main(*sys.argv[1:])
