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
