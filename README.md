# MCAP Salvage

**Recover the sensor messages *after* a damaged chunk.** Inspect a closed recording, skip broken chunks and write a new indexed MCAP with a per-chunk report.

[![CI](https://github.com/sige0002/mcap-salvage/actions/workflows/ci.yml/badge.svg)](https://github.com/sige0002/mcap-salvage/actions/workflows/ci.yml) · [Reproduce the comparison](bench/) · [Recovery rules](docs/recovery.md) · [日本語](docs/ja.md)

![Plant recording with one damaged LZ4 chunk, showing how many messages each recovery method retained](docs/suffix.svg)

This example uses a public [ETH3D Plant recording](https://huggingface.co/datasets/gpdaniels/slam-datasets/tree/0aa4102e426c0f12c9dcefb772579199cc30c8e2/eth3d-slam). We flipped one bit in the LZ4 frame marker of chunk 8 of 17. The official CLI recovered the first 150 messages. MCAP Salvage also recovered all 4,867 messages after the damaged chunk. Seven messages in that chunk were excluded.

## Try it in a temporary directory

```sh
pip install 'git+https://github.com/sige0002/mcap-salvage.git'
mcap-salvage --demo
```

The demo generates ten messages and damages a temporary copy. Expect nine recovered messages, one skipped chunk and no files left behind. Python 3.10+. No ROS install or network service required.

## Recover a recording

Work on a local copy of a **closed** file. Never scan an active or changing recording. Keep the original.

```sh
# Omit the output to inspect only.
mcap-salvage recording.mcap

# Write a new file from chunks whose original CRC matches.
mcap-salvage recording.mcap recovered.mcap --json > report.json
```

**Exit code 3 can accompany a useful output.** It means partial recovery, a warning or no eligible messages. Check `written`, `warnings`, the per-topic counts and the chunk list. Code 1 is a failed operation, 2 a usage error, and 0 a run without reported gaps or warnings. Output MCAP paths must be new. Shell redirection replaces an existing JSON file.

### When the input has no chunk checksums

The [ROS 2 MCAP storage plugin](https://github.com/ros2/rosbag2/blob/rolling/rosbag2_storage_mcap/src/mcap_storage.cpp#L350-L366) disables chunk CRCs by default. The initial scan counts messages it would withhold. To include records that pass structural checks without a matching source checksum, opt in explicitly.

```sh
mcap-salvage recording.mcap review.mcap --include-unchecked --json > unchecked.json
```

**Payload changes may be invisible.** With this option, all four tested CLI methods copied a changed sensor payload in each of three unchecked bit-flip cases. Newly calculated output checksums cannot validate the measurements. Check the recovered file against other sensors and records before using it for training or analysis.

## Comparison

Two public ROS 2 recordings, 25 controlled cases, 101 command runs. Counts below require exact agreement with the original, including schema, channel metadata, sequence, both timestamps and every payload byte.

| Case | MCAP Salvage | `mcap recover` 0.4.0 | `pymcap-cli` 0.37.0 with forced decoding |
| --- | ---: | ---: | ---: |
| Plant, corrupted LZ4 marker | **5,017** | 150 | 150 |
| Plant, second marker location | **5,017** | 192 | 192 |
| Plant, bad outer length and missing tail | **5,024** | 150 | 150 |
| RoboRacer, bad outer length and missing tail¹ | **63,001** | 30,880 | 30,880 |
| RoboRacer, interrupted final chunk¹ | 62,916 | 62,825 | 62,825 |

¹ No source chunk CRC. The benchmark enabled `--include-unchecked`. The [Rust crate's recovery example](https://docs.rs/crate/mcap/0.25.0/source/examples/recover.rs) also recovered 62,916 messages from the interrupted write. Forced decoding in `pymcap-cli` tied us on the three decodable Plant payload mutations. For a missing footer alone the ordinary CLI is a good first choice.

See [all cases, changed messages and invalid outputs](bench/results.csv) and [commands](bench/). The damage is injected. This experiment measures fidelity to known originals. It cannot predict the recovery rate of a failing disk.

### An interrupted index and a stronger recovery control

For the [RoboRacer drive](https://github.com/TUM-AVS/RoboRacer-Dynamics/blob/d3745069ffa6704dbf827c14bb61d634589c92f0/DataAcquisition/bags/stanley_0.6/rosbag2_2025_05_16-11_18_23_0.mcap), cutting 16 bytes into the last index used to drop 176 messages. With `--include-unchecked`, the revised reader and both recovery controls retained **63,001 / 63,001**. When a middle chunk length byte was also damaged in a file ending after the last index, the two recovery controls stopped at 30,880 while MCAP Salvage retained all 63,001. These are exact content comparisons on deliberately damaged copies. This source has no chunk CRC.

On the Plant LZ4 example, an operator who knows the damaged topic, time and surviving index can use three official filters and a merge to get the same 5,017 messages. The table above compares automated recovery commands. [Repeat the stronger controls](bench/#extra-controls).

A payload CRC can leave the topic name unchecked. See [definition coverage and interrupted indexes](docs/recovery.md#interrupted-terminal-indexes) before treating an output as complete.

## Library

```python
from mcap_salvage import salvage

scan = salvage("recording.mcap")
print(scan.crc_messages, scan.withheld_messages, scan.skipped_chunks)
for chunk in scan.chunks:
    if chunk["status"] == "skipped":
        print(chunk["offset"], chunk["reason"])
```

Supports chunked MCAP with plain, Zstandard or LZ4 payloads. Output retains recovered messages with schema and channel definitions. File-level metadata and attachments are excluded. The tool cannot reconstruct a missing measurement, repair a decoder stream inside a compressed chunk, or recover unchunked fastwrite records. [Read the decision rules and limitations](docs/recovery.md).

## Develop

```sh
pip install -e '.[test]'
pytest -q
ruff check .
```

MIT · Original recordings retain their own terms.
