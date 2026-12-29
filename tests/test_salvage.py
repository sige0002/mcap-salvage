import json
import struct

import pytest
from mcap.reader import make_reader
from mcap.writer import CompressionType, Writer

from mcap_salvage import Damage, salvage
from mcap_salvage.cli import main
from mcap_salvage.records import envelope, prefix, summary


def fixture(path, codec=CompressionType.LZ4, crc=True, *, data_crc=False, aux=False):
    with path.open("wb") as f:
        w = Writer(
            f, compression=codec, chunk_size=300, enable_crcs=crc, enable_data_crcs=data_crc
        )
        w.start(profile="ros2")
        sid = w.register_schema("demo_msgs/msg/Array", "ros2msg", b"uint8[120] samples")
        a = w.register_channel("/rgb", "cdr", sid, {"site": "north"})
        b = w.register_channel("/depth", "cdr", sid)
        for i in range(60):
            w.add_message(a if i % 2 else b, i + 3, b"\0\1\0\0" + bytes([i]) * 120, i + 2, i)
        if aux:
            w.add_metadata("device", {"id": "1"})
            w.add_attachment(5, 4, "lens", "text/plain", b"exposure=100")
        w.finish()
    data = bytearray(path.read_bytes())
    s = summary(data, prefix(data, 8, len(data))[1])
    mid = sorted(s.offsets)[len(s.offsets) // 2]
    return data, mid, s


def records(path):
    with path.open("rb") as f:
        r = make_reader(f, validate_crcs=True)
        assert r.get_header().profile == "ros2"
        return [
            (
                c.topic,
                c.metadata,
                s.name,
                s.data,
                m.sequence,
                m.log_time,
                m.publish_time,
                bytes(m.data),
            )
            for s, c, m in r.iter_messages()
        ]


@pytest.mark.parametrize("codec", list(CompressionType))
@pytest.mark.parametrize("with_summary", [True, False])
def test_all_after_middle_damage(tmp_path, codec, with_summary):
    src, dst = tmp_path / "src", tmp_path / "out"
    data, pos, s = fixture(src, codec)
    expected = records(src)
    env = envelope(data, pos, len(data))
    data[env.start + (60 if codec == CompressionType.NONE else 0)] ^= 1
    src.write_bytes(data if with_summary else data[: s.end])
    report = salvage(src, dst)
    assert report.written and report.partial and report.skipped_chunks == 1
    assert records(dst) == [x for x in expected if not env.first <= x[5] <= env.last]
    assert report.crc_messages == len(records(dst))


@pytest.mark.parametrize("codec", list(CompressionType))
@pytest.mark.parametrize("crc", [True, False])
@pytest.mark.parametrize("tail", [True, False])
def test_bad_outer_length(tmp_path, codec, crc, tail):
    src, dst = tmp_path / "src", tmp_path / "out"
    data, pos, s = fixture(src, codec, crc)
    expected = records(src)
    data[pos + 4] ^= 1
    src.write_bytes(data if tail else data[: s.end])
    damaged = src.read_bytes()
    r = salvage(src, dst, include_unchecked=True)
    assert r.partial and not r.skipped_chunks and r.recovered == 60
    assert r.unchecked_messages == (0 if crc else 60)
    assert src.read_bytes() == damaged and records(dst) == expected


def test_no_crc_is_opt_in(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "out"
    fixture(src, CompressionType.NONE, False)
    r = salvage(src, dst)
    assert r.recovered == 0 and r.withheld_messages == 60 and not r.written and not dst.exists()
    r = salvage(src, dst, include_unchecked=True)
    assert r.recovered == 60 and r.unchecked_messages == 60 and r.crc_messages == 0
    assert records(src) == records(dst)


def test_unchecked_payload_bit_flip_not_invented_crc(tmp_path):
    src = tmp_path / "src"
    data, pos, _s = fixture(src, CompressionType.NONE, False, data_crc=True, aux=True)
    assert salvage(src).data_crc == "match"
    data[pos + 100] ^= 1
    src.write_bytes(data)
    r = salvage(src, include_unchecked=True)
    assert r.data_crc == "mismatch" and r.partial and r.unchecked_messages == 60
    assert r.omitted_metadata == r.omitted_attachments == 1


@pytest.mark.parametrize("op", [5, 6, 15])
def test_index_opcode_damage(tmp_path, op):
    src = tmp_path / "src"
    data, pos, s = fixture(src)
    data[s.offsets[pos]] = op
    src.write_bytes(data)
    r = salvage(src)
    assert r.recovered == 60 and r.partial


@pytest.mark.parametrize("field", [16, 25, 41])
def test_no_footer_invalid_middle_header(tmp_path, field):
    src = tmp_path / "src"
    data, pos, s = fixture(src)
    data[pos + field] ^= 128
    src.write_bytes(data[: s.end])
    r = salvage(src)
    assert 50 < r.recovered < 60 and r.partial and r.skipped_chunks == 1


def test_no_crc_metadata_conflict(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "out"
    data, _, _s = fixture(src, CompressionType.NONE, False)
    data[data.rindex(b"/rgb") + 1] ^= 1
    src.write_bytes(data)
    r = salvage(src, dst, include_unchecked=True)
    assert r.unknown_channel_messages == 30
    assert r.partial and all(x[0] == "/depth" for x in records(dst))


def test_partial_raw_tail_writes_only_whole_records(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "out"
    data, pos, _s = fixture(src, CompressionType.NONE, False)
    expected = records(src)
    env = envelope(data, pos, len(data))
    _, stop = prefix(data, env.start, len(data))
    src.write_bytes(data[: stop + 15])
    r = salvage(src, dst, include_unchecked=True)
    assert r.partial and records(dst) == [x for x in expected if x[5] <= env.first]
    assert r.chunks[-1]["status"] == "partial-unchecked"


def test_broken_summary(tmp_path):
    src = tmp_path / "src"
    data, _, s = fixture(src)
    data[s.end + 30] ^= 1
    src.write_bytes(data)
    r = salvage(src)
    assert r.summary == "invalid" and r.crc_messages == 60 and r.partial


def test_bad_crc_decodable_data_does_not_leak(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "out"
    data, pos, _s = fixture(src, CompressionType.NONE)
    expected = records(src)
    data[pos + 100] ^= 4
    src.write_bytes(data)
    r = salvage(src, dst, include_unchecked=True)
    assert 0 < r.recovered < 60 and r.skipped_chunks == 1
    assert all(x in expected for x in records(dst))


def test_broken_chunk_header_recovers_later_definition_from_summary(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "out"
    data, _, s = fixture(src)
    data[min(s.offsets)] = 0
    src.write_bytes(data)
    r = salvage(src, dst)
    assert r.skipped_chunks == 1 and len(records(dst)) > 50


@pytest.mark.parametrize("bad", [b"", b"bad", b"\x89MCAP0\r\n\x01" + b"\xff" * 8])
def test_invalid(tmp_path, bad):
    src, dst = tmp_path / "src", tmp_path / "out"
    src.write_bytes(bad)
    with pytest.raises(Damage):
        salvage(src, dst)
    assert not dst.exists()


def test_no_overwrite_and_no_partial_output(tmp_path, monkeypatch):
    src, dst = tmp_path / "src", tmp_path / "out"
    fixture(src)
    original = src.read_bytes()
    link = tmp_path / "link"
    link.symlink_to(src)
    for target in [src, link]:
        with pytest.raises(FileExistsError):
            salvage(src, target)

    def fault(*_):
        raise OSError("full")

    monkeypatch.setattr(Writer, "finish", fault)
    with pytest.raises(OSError):
        salvage(src, dst)
    assert src.read_bytes() == original and not dst.exists()


def test_cli_scan(tmp_path, capsys):
    src = tmp_path / "src"
    fixture(src)
    assert main([str(src), "--json"]) == 0
    r = json.loads(capsys.readouterr().out)
    assert not r["written"] and r["topics"] == {"/rgb": 30, "/depth": 30}
    assert main([str(src), str(src)]) == 1
    assert "overwrite" in capsys.readouterr().err
    assert main([str(src), "--max-chunk-mib", "0"]) == 1


def test_single_field_length_does_not_allocate_or_stop(tmp_path):
    src = tmp_path / "src"
    data, pos, _s = fixture(src)
    struct.pack_into("<Q", data, pos + 25, 2**64 - 1)
    src.write_bytes(data)
    r = salvage(src)
    assert r.skipped_chunks == 1 and r.crc_messages > 50


def test_demo(capsys):
    assert main(["--demo", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["crc_messages"] == 9 and data["skipped_chunks"] == 1
    assert data["chunks"][-1]["status"] == "crc"


@pytest.mark.parametrize("codec", list(CompressionType))
def test_any_interruption_in_final_index_preserves_complete_chunk(tmp_path, codec):
    src = tmp_path / "original"
    data, _, s = fixture(src, codec, crc=False)
    expected = records(src)
    offset = s.offsets[max(s.offsets)]
    assert data[offset] == 7
    for end in range(offset, s.end + 1):
        truncated, result = tmp_path / "cut", tmp_path / str(end)
        truncated.write_bytes(data[:end])
        scan = salvage(truncated)
        assert scan.withheld_messages == len(expected) and not scan.recovered
        report = salvage(truncated, result, include_unchecked=True)
        assert report.unchecked_messages == len(expected)
        assert not report.crc_messages and report.partial
        assert not report.skipped_chunks
        assert records(result) == expected


def test_index_tail_never_overrules_contradictory_evidence(tmp_path):
    src = tmp_path / "source"
    data, _, s = fixture(src, CompressionType.NONE, crc=False)
    pos = sorted(s.offsets)[-2]
    index = s.offsets[pos]
    assert data[index] == 7 and s.end > index + 31
    bad = bytearray(data[: index + 32])
    bad[index + 15] ^= 1
    src.write_bytes(bad)
    report = salvage(src, include_unchecked=True)
    assert "disagreement" in report.chunks[-1]["reason"]
    bad = bytearray(data[: index + 16])
    bad[pos + 1] ^= 1
    src.write_bytes(bad)
    report = salvage(src, include_unchecked=True)
    assert report.chunks[-1]["status"] == "skipped"
    assert report.skipped_chunks == 1


def test_external_uncorroborated_channel_does_not_inherit_chunk_crc(tmp_path, capsys):
    import zlib

    from mcap.data_stream import RecordBuilder
    from mcap.records import Channel, Chunk, DataEnd, Footer, Header, Message, Statistics

    def serialize(*records):
        builder = RecordBuilder()
        for record in records:
            record.write(builder)
        return bytes(builder.end())

    magic = b"\x89MCAP0\r\n"
    msg = serialize(Message(1, 100, b"{}", 100, 1))
    content = magic + serialize(
        Header("", "example"),
        Channel(1, "/cam0", "json", {}, 0),
        Chunk("", msg, 100, 100, zlib.crc32(msg), len(msg)),
        DataEnd(0),
    )
    stats = serialize(Statistics(0, 1, {}, 1, 1, 100, 100, 0, 0))
    footer = serialize(Footer(len(content), 0, 0))
    raw = (
        content
        + stats
        + footer[:-4]
        + zlib.crc32(stats + footer[:-4]).to_bytes(4, "little")
        + magic
    )
    src = tmp_path / "changed.mcap"
    src.write_bytes(raw.replace(b"/cam0", b"/cam1"))
    assert main([str(src), "--json"]) == 3
    r = json.loads(capsys.readouterr().out)
    assert r["crc_messages"] == r["unchecked_channel_messages"] == 1
    assert r["unchecked_schema_messages"] == 0
    assert r["partial"] and r["warnings"]


def test_partial_only_describes_message_recovery(tmp_path, capsys):
    source, output = tmp_path / "source.mcap", tmp_path / "output.mcap"
    fixture(source, aux=True)
    assert main([str(source), str(output), "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["omitted_metadata"] == doc["omitted_attachments"] == 1
    assert doc["written"] and not doc["partial"] and not doc["warning_written"]
    assert records(source) == records(output)
    with output.open("rb") as stream:
        reader = make_reader(stream, validate_crcs=True)
        assert not list(reader.iter_attachments()) and not list(reader.iter_metadata())
    assert main([str(source)]) == 0
    assert "Partial status concerns message recovery only" in capsys.readouterr().out
