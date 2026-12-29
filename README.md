# MCAP Salvage

**A length field breaks halfway through a robot recording. Can you still get the next camera frame and arm command?** MCAP Salvage reads a closed file, reports gaps and writes a separate indexed MCAP. It can resume at a later chunk or use a surviving message index to skip individual records inside a damaged chunk.

[![CI](https://github.com/sige0002/mcap-salvage/actions/workflows/ci.yml/badge.svg)](https://github.com/sige0002/mcap-salvage/actions/workflows/ci.yml) · [Message benchmark](bench/isolation.md) · [Chunk benchmark](bench/) · [Recovery rules](docs/recovery.md) · [日本語](docs/ja.md)

## When this helps

One broken message length can stop a sequential reader. We flipped one bit in the middle message length of a middle chunk in two public recordings. Every method received the same damaged copy. Scores count messages matching the original topic, encoding, channel metadata, schema, sequence number, both timestamps and every payload byte.

| Source without chunk CRCs | Original | `mcap recover` | `pymcap-cli` forced decode | `--include-unchecked` | `--isolate-unchecked` |
| --- | ---: | ---: | ---: | ---: | ---: |
| SO100 arm simulation | 1,452 | 726 + 1 changed | 0 | no file | **1,451** |
| RoboRacer track run | 63,001 | 32,046 + 1 changed | 30,880 | 60,669 | **63,000** |

The new option skipped exactly one interval in each case. An MCAP [message index](https://mcap.dev/spec#message-index-op0x07) repeats the channel, log time and byte position outside the chunk. Those positions let us resume after a damaged message without scanning for patterns in the image or signal data. This requires a complete, **uncompressed, indexed chunk without a source chunk CRC**. The payload encoding can be anything. No ROS installation or message decoder required.

**A readable file can contain wrong measurements.** In a separate test we sampled 48 byte positions uniformly across message records. Forty-seven landed in payload data. **All five commands copied the changed data in all 47 cases**, including both unchecked modes here. If only the index was wrong, isolation dropped one good message on each recording while the official tool retained all messages. For a missing footer alone, try `mcap recover` first.

[See all 400 command runs](bench/isolate.csv) and [reproduce the tests](bench/isolation.md). All damage was injected. These numbers measure specific failure modes and give no estimate of the frequency of real failures.

## Try it

Python 3.10 or newer. Both demos work entirely in temporary directories.

```sh
pip install 'git+https://github.com/sige0002/mcap-salvage.git'
mcap-salvage --demo                      # nine checksummed chunks survive
mcap-salvage --demo --isolate-unchecked  # nine unchecked messages survive in one chunk
```

Use a stable local copy of a trusted, **closed** recording. Keep the original. Omit the destination for a read-only preview.

```sh
mcap-salvage recording.mcap
```

| What the preview shows | Which mode to use |
| --- | --- |
| Messages with matching source chunk CRCs | Default. Only copy those messages. |
| Withheld messages without a chunk CRC | `--include-unchecked` also takes structurally readable messages. |
| Candidate slots in a skipped chunk | `--isolate-unchecked` includes the previous mode and tries to keep records whose indexed boundaries, channel and log time agree. |

The [ROS 2 Jazzy MCAP plugin](https://github.com/ros2/rosbag2/blob/53c756042a0fac28d7f9547426fbccdc1b174821/rosbag2_storage_mcap/src/mcap_storage.cpp#L387-L400) disables chunk CRCs and compression by default. Presets can change these settings. Choose a mode based on the file.

```sh
# Choose one. Every MCAP destination must be new.
mcap-salvage recording.mcap checked.mcap
mcap-salvage recording.mcap review.mcap --include-unchecked
mcap-salvage recording.mcap isolated.mcap --isolate-unchecked --json > report.json
```

**Exit code 3 can accompany a useful file.** As of 0.2, any unchecked output triggers `partial=true` and exit 3, even for an undamaged recording. This code also covers gaps, warnings and no eligible messages. The demos return 0 on the expected demonstration result. Code 1 signals an operation failure and 2 a usage error. Shell redirection can replace an existing JSON report.

**Status covers messages only.** Input attachments and file-level metadata are always omitted, even with `partial=false` and exit 0. Check `omitted_metadata` and `omitted_attachments` separately before relying on calibrations or other supporting files.

Look at `written`, `warnings`, `topics` and `chunks[].excluded_slots`. Each excluded interval lists the original file byte range, index channel, index log time and reason. Save the report beside the output. Partial outputs carry a [recovery warning](docs/recovery.md#recovery-warnings) that the tool reports on a later scan, even if every new checksum matches. Compare measurements against independent evidence before training or analysis.

## When a whole chunk is unreadable

![Plant recording with one damaged LZ4 chunk, showing how many messages each recovery method retained](docs/suffix.svg)

On a public [ETH3D Plant recording](https://huggingface.co/datasets/gpdaniels/slam-datasets/tree/0aa4102e426c0f12c9dcefb772579199cc30c8e2/eth3d-slam), we flipped one bit in the LZ4 frame marker of chunk 8 of 17. The official CLI recovered the first 150 messages. MCAP Salvage also recovered all 4,867 after the damaged chunk and skipped the seven inside it. With advance knowledge of the topic and interval, three official filters and a merge matched that result.

The [chunk benchmark](bench/) covers 25 cases, interrupted writes and harder controls. Forced decoding in `pymcap-cli` tied us on all three decodable Plant payload mutations. The [Rust crate recovery example](https://docs.rs/crate/mcap/0.25.0/source/examples/recover.rs) tied us on an interrupted final uncompressed chunk. The [extra controls](bench/#extra-controls) include a damaged middle chunk length without a summary and an interrupted last index.

## Library

```python
from mcap_salvage import salvage

scan = salvage("recording.mcap")
print(scan.crc_messages, scan.withheld_messages, scan.candidate_slots)
for chunk in scan.chunks:
    for gap in chunk.get("excluded_slots", []):
        print(gap["start_byte"], gap["end_byte_exclusive"], gap["reason"])

# Explicit opt-in after review
report = salvage("recording.mcap", "review.mcap", isolate_unchecked=True)
print(report.written, report.partial, report.isolated_messages)
```

The general reader supports plain, Zstandard and LZ4 chunks. Output retains accepted messages with schema and channel definitions. Source file-level metadata and attachments are excluded. Unchunked `fastwrite` recordings, arbitrary video files and broken compression streams inside a chunk fall outside the recovery model. If you only need JPEGs, [a general image recovery tool matched all 240 images in our arm fixture](bench/isolation.md#other-controls). [Read the decision rules and limitations](docs/recovery.md).

## Develop

```sh
pip install -e '.[test]'
pytest -q
ruff check .
ruff format --check .
```

MIT · Original recordings retain their own terms.
