# Recovery inside unchecked chunks

When a sequential reader stops at a corrupt length, later messages in the same chunk may still be recoverable. The [isolation rules](../docs/recovery.md#isolating-damaged-messages) use duplicate positions, log times and channel IDs to resume. We tested this narrower question separately from [recovery after a whole damaged chunk](README.md).

## Scope and scoring

[All 400 runs](isolate.csv) · [Generator and runner](isolate.py) · [Additional controls](controls.py)

| Public source | Bytes | Messages | Plain chunks | Chunk CRC | Summary CRC |
| --- | ---: | ---: | ---: | --- | --- |
| [SO100 simulation](https://huggingface.co/datasets/hanminhyeong/so100-rosbag2-mcap-lerobot-v3-reference/tree/c9ba5e7965e51ffc6b74da357bb16b30cd3ab659/fixture/rosbag2_so100_sim) (`arm`) | 803,217 | 1,452 | 1 | absent | absent |
| [RoboRacer drive](https://github.com/TUM-AVS/RoboRacer-Dynamics/blob/d3745069ffa6704dbf827c14bb61d634589c92f0/DataAcquisition/bags/stanley_0.6/rosbag2_2025_05_16-11_18_23_0.mcap) (`lap`) | 23,212,554 | 63,001 | 29 | absent | present |

These are public recordings with known clean references. We verified each SHA-256, altered temporary copies and fed each copy to exactly five commands. The 40 cases per file include a clean control. We never use the clean recording as an input to a recovery command.

| CSV method | Command |
| --- | --- |
| `mcap` | `mcap recover --color never -o OUTPUT INPUT` |
| `pymcap` | `pymcap-cli recover INPUT OUTPUT` |
| `pymcap-decode` | `pymcap-cli recover INPUT OUTPUT --always-decode-chunk` |
| `include` | `mcap-salvage INPUT OUTPUT --include-unchecked --json` |
| `isolate` | `mcap-salvage INPUT OUTPUT --isolate-unchecked --json` |

The default MCAP Salvage policy withholds every message on these two sources, including on the clean controls. It has no source chunk checksums to validate. Both opt-in commands report partial recovery and exit 3 even on clean controls. Our runner also checks for a recovery warning on written outputs. All five commands reproduced all clean messages.

We reuse the [chunk benchmark scorer](README.md). Both streaming and indexed reads must agree after framing and checksum validation. An exact match includes topic, encoding, channel metadata, schema name, encoding and bytes, sequence, log and publish times, and all payload bytes. We compare multisets, so order and internal IDs can change. One altered message counts as one missing original and one extra. Surplus duplicates also contribute to `extra`. Blank scores indicate absent or invalid output. A zero means a readable file with no exact matches. Content scores, process status and output readability are independent. They say nothing about original sensor accuracy.

## Results

Cells show **exact matches + extras**. Every count covers the full recording. No real failure rate can be inferred from these deliberately chosen faults.

| Source and fault | Official | pymcap | Forced | Include | Isolate |
| --- | ---: | ---: | ---: | ---: | ---: |
| Arm, message length | 726 + 1 | invalid | 0 + 0 | absent | **1,451 + 0** |
| Arm, two lengths | 725 + 1 | invalid | 0 + 0 | absent | **1,450 + 0** |
| Arm, index time only | 1,452 + 0 | 1,452 + 0 | 1,452 + 0 | absent | 1,451 + 0 |
| Arm, 4 KiB zero fill | 720 + 1 | invalid | 0 + 0 | absent | 1,441 + 0 |
| Lap, message length | 32,046 + 1 | invalid | 30,880 + 0 | 60,669 + 0 | **63,000 + 0** |
| Lap, two lengths | 32,045 + 1 | invalid | 30,880 + 0 | 60,669 + 0 | **62,999 + 0** |
| Lap, index time only | 63,001 + 0 | 63,001 + 0 | 63,001 + 0 | 60,669 + 0 | 63,000 + 0 |
| Lap, 4 KiB zero fill | 32,039 + 1 | invalid | 30,880 + 0 | 60,669 + 0 | 62,990 + 0 |

### Uniformly sampled message bytes

One part of a synthetic check used eight fixed-size messages per uncompressed chunk. Mutations at 25%, 50% and 75% of the message region all struck record opcodes. Those three placements only exercised header damage. Other tests explicitly targeted payload bytes. They cannot support a claim about detecting arbitrary data corruption.

Here we sampled 24 distinct byte positions on each recording, uniformly over the concatenated Message records including headers. A longer record is proportionately more likely to be hit. Each trial flips the low bit of one byte on a fresh copy. The seed is `20261229` per file under Python 3.12. The sample excludes chunk framing, indexes and declarations. It is a sensitivity check, with no estimate of the distribution of disk failures.

* **47 of 48 positions fell in payloads. All five commands copied one changed message in every one of those 47 cases.** An unchecked message can still receive a fresh output CRC.
* The other position hit a length field at byte 6,332,848 on Lap. The official tool returned 16,602 exact and one extra, ordinary pymcap output failed validation and forced decoding returned 14,835 exact. Include returned 60,610 exact. Isolate returned 63,000 exact. The last three had zero extras.

### Targeted cases and tradeoffs

* Pick chunk `floor(chunk_count / 2)` and then message `floor(message_count / 2)` within it, both zero-based. Flip the low bit in the first byte of one field at a time. The seven fields are opcode, length, channel, sequence, log time, publish time and payload. For payload we use its midpoint. The targeted length bytes are at 394,421 and 11,906,084. With either source, all five commands copied the changed sequence, publish time and payload in those individual trials.
* Repeat the length mutation after cutting before DataEnd, leaving the complete Message Index records in the data section. Repeat separately on the intact file with both this and the preceding message length damaged. All exact offsets and truncations are in the CSV.
* Flip a bit only in the corresponding Message Index log time. The original messages are clean. Isolation sacrifices one good message per source because the index and header disagree. The official tool retained both recordings in full.
* Zero the aligned 4 KiB block containing the target record start. A first attempt preserved one changed payload per source from a message that began before the overwritten area. We added an adjacent fill check after seeing these failures. The 4 KiB results above therefore include tuning on those cases. A [regression test](../tests/test_isolation.py) shows that it can also discard a clean message ending in zero.
* Separately place an aligned 512-byte or 16 KiB block at one third (zeros) or two thirds (`0xff`) of the middle chunk's decoded range. All four 512-byte cases left the header and index tests satisfied and produced one changed message per tool. For the four 16 KiB cases isolation emitted zero extras and omitted between 34 and 59 messages.

### Additional boundary tests

The aligned 512-byte trials above landed inside payloads. To test overwrites crossing a boundary, [the unit tests](../tests/test_isolation.py) place a message start 1 through 10 bytes before the end of a 512-byte sector. The sector is then filled with zeros or `0xff`. An initial check requiring the entire following record prefix to be filled let a changed payload through in 9 of those 20 synthetic cases. We revised the check using those failures. All 20 now exclude both affected records. These cases are separate from the 400 command runs.

This is a heuristic. If a clean payload ends in nine zeros and only the next opcode becomes zero, the revised check discards the clean message too. If an overwrite changes just the preceding eight bytes and that opcode, one changed message can escape. Both outcomes have regression tests. See the [exact threshold](../docs/recovery.md#isolating-damaged-messages).

## Other controls

[Official filter](https://github.com/foxglove/mcap/tree/4b0a12b0e/rust/cli) can sometimes equal our whole-chunk result [using a known bad interval](README.md#extra-controls). For the two message length trials, we gave the filter the correct topic and timestamp. We tried the times before and after the damaged message, plus other topics during its one-nanosecond interval, with both preserved and log time ordering. All 12 calls exited 1. The before filters wrote 30,880 exact messages on Lap, the remaining files contained zero messages. This is one workflow, and an implementation that uses the index differently could also recover the remaining records.

If you only need embedded images, try a general recovery tool. [Recoverjpeg](https://github.com/samueltardieu/recoverjpeg) 2.6.3 with one-byte alignment recovered **240 of 240 exact JPEG byte sequences** with zero extras on both clean and length-damaged Arm copies. That mutation hit `/gripper/effort`, leaving every JPEG intact. The control counts standalone files. To preserve camera channel identity, MCAP timestamps, joint states and arm commands together, the container still matters.

[Scalpel3](https://arxiv.org/abs/2608.20363) separates raw file recovery from type-specific validation and reassembly. The [flight log recovery study](https://www.mdpi.com/2624-800X/6/6/204) motivates scoring completeness and fidelity separately. Neither paper benchmarks MCAP Salvage. We did not test fragmented storage, a damaged filesystem, adversarial input or recordings without surviving indexes in this comparison.

## Reproduce

Use the repository root, `curl`, `uv` and Python 3.12. The example installs [mcap 0.4.0](https://github.com/foxglove/mcap/releases/tag/releases%2Fmcap-cli%2Fv0.4.0) on Linux and [pymcap-cli 0.37.0](https://pypi.org/project/pymcap-cli/0.37.0/) in a separate environment. Recordings stay outside the repository.

```sh
work=$(mktemp -d)
curl -fLsS --retry 3 \
  'https://huggingface.co/datasets/hanminhyeong/so100-rosbag2-mcap-lerobot-v3-reference/resolve/c9ba5e7965e51ffc6b74da357bb16b30cd3ab659/fixture/rosbag2_so100_sim/rosbag2_so100_sim.mcap' \
  -o "$work/arm.mcap"
curl -fLsS --retry 3 \
  'https://raw.githubusercontent.com/TUM-AVS/RoboRacer-Dynamics/d3745069ffa6704dbf827c14bb61d634589c92f0/DataAcquisition/bags/stanley_0.6/rosbag2_2025_05_16-11_18_23_0.mcap' \
  -o "$work/lap.mcap"

case $(uname -m) in
  aarch64|arm64) asset=mcap-linux-arm64 ;;
  x86_64) asset=mcap-linux-amd64 ;;
  *) exit 1 ;;
esac
curl -fLsS --retry 3 \
  "https://github.com/foxglove/mcap/releases/download/releases/mcap-cli/v0.4.0/$asset" \
  -o "$work/mcap"
chmod +x "$work/mcap"

uv venv --python 3.12 "$work/venv"
uv pip install --python "$work/venv/bin/python" \
  mcap==1.7.0 lz4==4.4.5 zstandard==0.26.0
uv venv --python 3.12 "$work/cli"
uv pip install --python "$work/cli/bin/python" \
  pymcap-cli==0.37.0 small-mcap==0.18.0

"$work/venv/bin/python" bench/isolate.py "$work" \
  --mcap "$work/mcap" --pymcap "$work/cli/bin/pymcap-cli" > "$work/results.csv"
diff -u bench/isolate.csv "$work/results.csv"
"$work/venv/bin/python" bench/controls.py "$work" --mcap "$work/mcap"

# Optional if recoverjpeg 2.6.3 is installed
"$work/venv/bin/python" bench/controls.py "$work" \
  --mcap "$work/mcap" --recoverjpeg recoverjpeg
```

Use normal Python execution because the scripts rely on assertions. The runner launches the local source with `python -m mcap_salvage`. A validation failure's exception class can depend on dependency versions.
