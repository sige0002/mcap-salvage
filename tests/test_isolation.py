"""All damaged inputs are separate copies with controlled, local changes."""

import json
from io import BytesIO

import pytest
from mcap.reader import make_reader
from mcap.writer import CompressionType, IndexType, Writer

from mcap_salvage import salvage
from mcap_salvage.cli import main
from mcap_salvage.records import envelope, prefix, summary, unpack
from mcap_salvage.salvage import _scan


def raw_fixture(root, *, crc=False, index=True, first=None):
    source = root / "original.mcap"
    with source.open("xb") as dest:
        w = Writer(
            dest,
            compression=CompressionType.NONE,
            enable_crcs=crc,
            index_types=IndexType.ALL if index else IndexType.CHUNK,
        )
        w.start(profile="custom")
        a = w.register_channel("/camera", "raw", 0)
        b = w.register_channel("/binary", "other", 0)
        for i in range(11):
            # Include duplicate log times and payloads containing apparent headers.
            payload = b"\x05" + bytes(8) + bytes([i]) * (50 + i * i)
            if i == 0 and first is not None:
                payload = first
            w.add_message(a if i % 2 else b, 1000 + i // 2, payload, 900 + i, i)
        w.finish()
    data = source.read_bytes()
    s = summary(data, prefix(data, 8, len(data))[1])
    assert len(s.offsets) == 1
    pos = next(iter(s.offsets))
    env = envelope(data, pos, len(data))
    _, rows = unpack(data[env.start : env.end], env, False)
    return data, env, rows, s


def changed(root, data, *offsets, end=None):
    damaged = root / "damaged.mcap"
    body = bytearray(data[:end])
    for offset in offsets:
        body[offset] ^= 1
    with damaged.open("xb") as dest:
        dest.write(body)
    return damaged


def read(path):
    with path.open("rb") as stream:
        return [
            (ch.topic, ch.message_encoding, m.sequence, m.log_time, m.publish_time, m.data)
            for _, ch, m in make_reader(stream, validate_crcs=True).iter_messages(
                log_time_order=False
            )
        ]


@pytest.mark.parametrize("position", [0, 5, 10])
@pytest.mark.parametrize("field", [0, 1, 9, 15])
@pytest.mark.parametrize("footer", [False, True])
def test_isolate_one_physical_interval(tmp_path, position, field, footer):
    clean, env, records, s = raw_fixture(tmp_path)
    row = records[position]
    offset = env.start + row[0]
    source = changed(tmp_path, clean, offset + field, end=None if footer else s.end)
    broken = source.read_bytes()
    output = tmp_path / "new.mcap"
    for flags in ({}, {"include_unchecked": True}):
        scan = salvage(source, output, **flags)
        assert not output.exists()
        assert scan.candidate_slots == 10 and scan.skipped_chunks == 1
        assert scan.recovered == 0 and scan.isolated_messages == 0

    report = salvage(source, output, isolate_unchecked=True)
    assert report.omitted_index_slots == 1
    assert report.unchecked_messages == report.isolated_messages == report.recovered == 10
    assert report.crc_messages == report.skipped_chunks == 0
    assert report.written and report.partial and report.warning_written
    chunk = report.chunks[0]
    assert chunk["status"] == "isolated-unchecked" and not chunk["index_matched"]
    (excluded,) = chunk["excluded_slots"]
    assert excluded["start_byte"] == offset
    assert excluded["end_byte_exclusive"] == env.start + row[1]
    assert excluded["index_channel"] == row[2] and excluded["index_log_ns"] == row[4]
    expected = read(tmp_path / "original.mcap")
    assert read(output) == expected[:position] + expected[position + 1 :]
    assert (tmp_path / "original.mcap").read_bytes() == clean
    assert source.read_bytes() == broken


@pytest.mark.parametrize("field", [11, 23, 31, 40])
def test_no_index_protection_for_uncovered_fields(tmp_path, field):
    clean, env, records, _ = raw_fixture(tmp_path)
    source = changed(tmp_path, clean, env.start + records[5][0] + field)
    output = tmp_path / "new.mcap"
    report = salvage(source, output, isolate_unchecked=True)
    assert report.partial and report.recovered == 11
    assert report.isolated_messages == report.crc_messages == 0
    assert report.unchecked_messages == 11 and report.warning_written
    changed_rows = [
        i
        for i, (a, b) in enumerate(zip(read(tmp_path / "original.mcap"), read(output)))
        if a != b
    ]
    assert changed_rows == [5]


@pytest.mark.parametrize(
    "case", ["short-index", "empty", "summary-map", "outer", "crc", "prefix", "shifted"]
)
def test_ambiguous_evidence_cannot_upgrade_a_skipped_chunk(tmp_path, case):
    data, env, rows, s = raw_fixture(tmp_path, crc=case == "crc", index=case != "empty")
    flip = [env.start + rows[3][0] + 1]
    end = None
    if case == "short-index":
        end = s.after_index[env.end] - 1
    if case == "summary-map":
        flip.append(s.index_tables[env.end][0] + 2)
    if case == "outer":
        flip.append(next(iter(s.offsets)) + 1)
    if case == "prefix":
        flip.append(env.start)
    if case == "shifted":
        flip.append(env.end + 15 + 8)
    source = changed(tmp_path, data, *flip, end=end)
    dest = tmp_path / "new.mcap"
    report = salvage(source, dest, isolate_unchecked=True)
    assert report.skipped_chunks == 1 and report.partial
    assert not dest.exists() and not report.recovered
    assert not report.isolated_messages and not report.warning_written


def test_bad_index_alone_is_still_ambiguous(tmp_path):
    data, env, _, _ = raw_fixture(tmp_path)
    source = changed(tmp_path, data, env.end + 15 + 16)
    dst = tmp_path / "new.mcap"
    r = salvage(source, dst, isolate_unchecked=True)
    assert r.omitted_index_slots == 1 and r.unchecked_messages == 10
    assert set(read(dst)) < set(read(tmp_path / "original.mcap"))


def test_recovery_warning_is_not_cleared_by_output_crcs(tmp_path, capsys):
    raw_fixture(tmp_path)
    source = tmp_path / "original.mcap"
    dest = tmp_path / "new.mcap"
    assert main([str(source), str(dest), "--include-unchecked", "--json"]) == 3
    doc = json.loads(capsys.readouterr().out)
    assert doc["written"] and doc["partial"] and doc["warning_written"]
    assert doc["unchecked_messages"] == 11 and not doc["source_recovery_warning"]
    with dest.open("rb") as stream:
        (metadata,) = make_reader(stream, validate_crcs=True).iter_metadata()
    assert metadata.name == "mcap-salvage/recovery-warning/v1"
    assert metadata.metadata["unchecked_messages"] == "11"
    copy = tmp_path / "copy.mcap"
    result = salvage(dest, copy)
    assert result.source_recovery_warning and result.partial and result.warning_written
    assert result.crc_messages == 11 and read(copy) == read(source)
    assert main([str(copy)]) == 3
    assert "previous recovery warning" in capsys.readouterr().out


def test_clean_crc_has_no_generated_warning(tmp_path):
    raw_fixture(tmp_path, crc=True)
    dest = tmp_path / "new.mcap"
    r = salvage(tmp_path / "original.mcap", dest, isolate_unchecked=True)
    assert not r.warning_written and not r.partial
    assert not salvage(dest).source_recovery_warning


def test_cli_preview_is_explicit_and_refuses_overwrite(tmp_path, capsys):
    data, env, rows, _ = raw_fixture(tmp_path)
    src = changed(tmp_path, data, env.start + rows[1][0] + 1)
    assert main([str(src)]) == 3
    assert "10 candidate slots" in capsys.readouterr().out
    assert main([str(src), str(src), "--isolate-unchecked"]) == 1
    assert "overwrite" in capsys.readouterr().err
    assert main(["--demo", "--isolate-unchecked"]) == 0
    demo = capsys.readouterr().out
    assert "9 unchecked messages from damaged chunks" in demo
    assert "Index shows channel 1 at 5 ns" in demo
    with pytest.raises(TypeError):
        salvage(src, isolate_unchecked="false")


@pytest.mark.parametrize("bad", [(1, 2), (0, 3, 8, 10), (5, 7)])
def test_multiple_conflicts_never_exclude_a_matching_slot(tmp_path, bad):
    data, env, records, _ = raw_fixture(tmp_path)
    offsets = [env.start + records[i][0] + 1 for i in bad]
    source = changed(tmp_path, data, *offsets)
    dest = tmp_path / "new.mcap"
    result = salvage(source, dest, isolate_unchecked=True)
    assert result.omitted_index_slots == len(bad)
    assert result.isolated_messages == result.unchecked_messages == 11 - len(bad)
    assert [m[2] for m in read(dest)] == [i for i in range(11) if i not in bad]


def test_no_matching_slot_means_no_output(tmp_path):
    data, env, records, _ = raw_fixture(tmp_path)
    source = changed(tmp_path, data, *(env.start + r[0] for r in records))
    dst = tmp_path / "new.mcap"
    report = salvage(source, dst, isolate_unchecked=True)
    assert report.skipped_chunks == 1 and not dst.exists()


@pytest.mark.parametrize("fill", [0, 255])
def test_fill_can_reach_into_previous_payload(tmp_path, fill):
    data, env, records, _ = raw_fixture(tmp_path)
    a = env.start + records[4][0]
    b = env.start + records[6][0] + 16
    damaged = tmp_path / "filled.mcap"
    damaged.write_bytes(data[: a - 7] + bytes([fill]) * (b - a + 7) + data[b:])
    result = salvage(damaged, tmp_path / "out.mcap", isolate_unchecked=True)
    assert result.omitted_index_slots == 4
    gaps = result.chunks[0]["excluded_slots"]
    assert gaps[0]["reason"] == "possible fill across the next boundary"
    kept = read(tmp_path / "out.mcap")
    assert [m[2] for m in kept] == [0, 1, 2, 7, 8, 9, 10]
    assert set(kept) < set(read(tmp_path / "original.mcap"))


def test_fill_guard_can_discard_a_clean_trailing_zero(tmp_path):
    data, env, records, _ = raw_fixture(tmp_path)
    # The first payload already ends in zeros. Only the second header changes.
    a = env.start + records[1][0]
    damaged = tmp_path / "filled.mcap"
    damaged.write_bytes(data[:a] + bytes(9) + data[a + 9 :])
    result = salvage(damaged, tmp_path / "out.mcap", isolate_unchecked=True)
    assert result.omitted_index_slots == 2
    assert [m[2] for m in read(tmp_path / "out.mcap")] == list(range(2, 11))


def test_late_declaration_does_not_become_message_payload(tmp_path):
    original = tmp_path / "original.mcap"
    with original.open("xb") as dest:
        writer = Writer(dest, compression=CompressionType.NONE, enable_crcs=False)
        writer.start(profile="example")
        a = writer.register_channel("/camera", "raw", 0)
        for i in range(7):
            if i == 3:
                b = writer.register_channel("/new", "other", 0)
            writer.add_message(b if i == 3 else a, i + 100, bytes([i + 10]) * 3, 120, i)
        writer.finish()
    data = original.read_bytes()
    s = summary(data, prefix(data, 8, len(data))[1])
    env = envelope(data, next(iter(s.offsets)), len(data))
    _, rows = unpack(data[env.start : env.end], env, False)
    assert rows[2][1] < rows[3][0]
    # Whole-chunk handling supports this valid layout. Isolation is stricter.
    assert salvage(original, isolate_unchecked=True).recovered == 7
    src = changed(tmp_path, data, env.start + rows[4][0] + 1)
    dst = tmp_path / "new.mcap"
    r = salvage(src, dst, isolate_unchecked=True)
    assert r.omitted_index_slots == 2 and r.unknown_channel_messages == 1
    assert [m[2] for m in read(dst)] == [0, 1, 5, 6]
    assert set(read(dst)) < set(read(original))


def test_structural_conflict_does_not_protect_other_payloads(tmp_path):
    data, env, rows, _ = raw_fixture(tmp_path)
    a, b = (env.start + rows[i][0] for i in (1, 4))
    source = changed(tmp_path, data, a + 1, b + 33)
    dst = tmp_path / "new.mcap"
    r = salvage(source, dst, isolate_unchecked=True)
    assert r.isolated_messages == 10 and r.omitted_index_slots == 1
    assert r.unchecked_messages == 10 and r.partial and r.warning_written
    extras = set(read(dst)) - set(read(tmp_path / "original.mcap"))
    assert len(extras) == 1 and extras.pop()[2] == 4


def test_shifted_headers_and_index_bytes_do_not_fabricate_messages(tmp_path):
    data, env, rows, s = raw_fixture(tmp_path)
    truth = read(tmp_path / "original.mcap")

    def mutate(pos, mask):
        copy = data[:pos] + bytes([data[pos] ^ mask]) + data[pos + 1 :]
        dest = BytesIO()
        report = _scan(copy, dest, True, 1 << 20, isolate_unchecked=True)
        assert report.partial
        if not report.recovered:
            return []
        dest.seek(0)
        return [
            (ch.topic, ch.message_encoding, m.sequence, m.log_time, m.publish_time, m.data)
            for _, ch, m in make_reader(dest, validate_crcs=True).iter_messages(
                log_time_order=False
            )
        ]

    # The independent index corroborates the opcode/length interval, channel
    # and log time. Change both the high and low bits of each covered byte.
    for i, row in enumerate(rows):
        for field in (*range(11), *range(15, 23)):
            for mask in (1, 128):
                assert mutate(env.start + row[0] + field, mask) == truth[:i] + truth[i + 1 :]

    # Damage each index byte alone. Losing good records is possible, emitting
    # a changed one would indicate that a bad offset reinterpreted a payload.
    for offset in range(env.end, s.after_index[env.end]):
        kept = mutate(offset, 1)
        assert len(kept) == len(set(kept)) and set(kept) <= set(truth)


@pytest.mark.parametrize("fill", [0, 255])
@pytest.mark.parametrize("overlap", range(1, 11))
def test_sector_fill_ending_within_next_header(tmp_path, fill, overlap):
    # Place the second record start just before the end of a 512-byte sector.
    _, env, rows, _ = raw_fixture(tmp_path, first=b"a" * 800)
    size = 800 + 1024 - (env.start + rows[1][0]) - overlap
    root = tmp_path / "aligned"
    root.mkdir()
    data, env, rows, _ = raw_fixture(root, first=b"a" * size)
    assert env.start + rows[0][0] + 31 < 512
    assert env.start + rows[1][0] == 1024 - overlap
    src = root / "damaged.mcap"
    src.write_bytes(data[:512] + bytes([fill]) * 512 + data[1024:])
    dst = root / "new.mcap"
    report = salvage(src, dst, isolate_unchecked=True)
    assert report.omitted_index_slots == 2 and report.isolated_messages == 9
    assert read(dst) == read(root / "original.mcap")[2:]


@pytest.mark.parametrize("fill", [0, 255])
@pytest.mark.parametrize("trailing", [8, 9])
def test_opcode_only_fill_can_exclude_clean_neighbor(tmp_path, fill, trailing):
    # The first message genuinely ends in a run. Only the next opcode is damaged.
    payload = b"a" * 20 + bytes([fill]) * trailing
    data, env, rows, _ = raw_fixture(tmp_path, first=payload)
    start = env.start + rows[1][0]
    assert data[start + 1] != fill
    src = tmp_path / "damaged.mcap"
    src.write_bytes(data[:start] + bytes([fill]) + data[start + 1 :])
    dst = tmp_path / "new.mcap"
    report = salvage(src, dst, isolate_unchecked=True)
    clean = read(tmp_path / "original.mcap")
    assert report.omitted_index_slots == (2 if trailing == 9 else 1)
    assert read(dst) == (clean[2:] if trailing == 9 else clean[:1] + clean[2:])


def test_short_fill_can_leave_an_altered_payload(tmp_path):
    data, env, rows, _ = raw_fixture(tmp_path, first=b"a" * 40)
    start = env.start + rows[1][0]
    src = tmp_path / "damaged.mcap"
    src.write_bytes(data[: start - 8] + bytes(9) + data[start + 1 :])
    dst = tmp_path / "new.mcap"
    report = salvage(src, dst, isolate_unchecked=True)
    assert report.omitted_index_slots == 1 and report.partial
    clean = read(tmp_path / "original.mcap")
    assert read(dst)[0] != clean[0]
    assert read(dst)[1:] == clean[2:]
