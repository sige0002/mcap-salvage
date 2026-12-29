# Recovery benchmark

For individual records inside a damaged plain chunk see the [0.2 isolation benchmark](isolation.md). This page and [results.csv](results.csv) retain the earlier whole-chunk experiment. Since 0.2 the CLI returns status 3 for every unchecked recovery and embeds a warning in written partial outputs. Expect differences in exit codes when rerunning the older experiment. Its exact content metric excludes file-level metadata.

`recover.py` compares four recovery commands on 25 cases based on two real ROS 2 recordings. It also runs the Rust `mcap` crate's recovery example on the case where a write stops inside the final uncompressed chunk. [Full results](results.csv)

| Fixture | Input bytes | Messages | Chunks | Chunk compression | Chunk CRC |
| --- | ---: | ---: | ---: | --- | --- |
| Plant | 56,196,799 | 5,024 | 17 | LZ4 | Present |
| RoboRacer | 23,212,554 | 63,001 | 29 | None | Absent |

The benchmark checks each download against a pinned SHA-256 and alters temporary copies. The clean controls still run through recovery. The missing-tail controls cut before `DataEnd`, removing the summary, footer, and final magic while keeping all complete chunks. At each quartile (`floor(chunk_count × q / 4)`), it flips the low bit of byte 4 in the chunk's outer record, increasing its declared length by 16 MiB. At the same positions it also tries separate payload mutations. For Plant it flips a bit in the first LZ4 frame magic byte or near the middle of the compressed payload. For RoboRacer it flips a bit inside a message's raw payload near the middle of the chunk. Additional cases combine missing tails with middle corruption, or truncate inside a message in the last RoboRacer chunk. The Plant headline chunk starts at byte 37,993,359. The additional LZ4 magic case was selected before running the comparison at byte 50,797,120.

The scorer checks the physical record boundaries and present summary and attachment CRCs. The Foxglove Python SDK checks present data-section and chunk CRCs in its streaming pass, and a separate indexed pass must return the same exact message multiset. The comparison to the original uses the topic, message encoding, channel metadata, schema name, schema encoding, schema bytes, sequence number, log time, publish time, and full payload bytes, ignoring assigned channel and schema IDs. `extra` counts output messages without an available exact counterpart in the original, including changed messages and surplus duplicates. A changed message counts once in `missing` and once in `extra`. `suffix_original` counts messages in intact chunks following the affected chunk. `suffix_correct` counts exact suffix matches, conservatively attributing identical duplicates to earlier chunks first.

Recovery exit status and output validity are recorded separately. Blank scores indicate that the tool wrote no file or that its output failed validation. A tool may rewrite a damaged payload with a fresh checksum, so a readable output can still contain changed messages. The unchecked RoboRacer payload cases specifically measure this limitation using the original as ground truth.

## Results

| Case | Original | `mcap-salvage` | `mcap recover` | `pymcap-cli recover` | `pymcap-cli recover --always-decode-chunk` | Rust example |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Plant headline LZ4 magic | 5,024 | 5,017 | 150 | 150 | 150 | |
| Plant additional LZ4 magic | 5,024 | 5,017 | 192 | 192 | 192 | |
| Plant missing tail and damaged length | 5,024 | 5,024 | 150 | 150 | 150 | |
| RoboRacer missing tail and damaged length | 63,001 | 63,001 | 30,880 | 30,880 | 30,880 | |
| RoboRacer partial final uncompressed chunk | 63,001 | 62,916 | 62,825 | 62,825 | 62,825 | 62,916 |

The table gives exact message matches. `mcap-salvage` produced readable files for all 25 cases and recovered every exact message after the affected chunk in all 20 middle-damage cases. In the Plant headline case, that included 4,867 messages after the damaged chunk. Each of the three CLI baselines recovered zero suffix messages. Cutting off the tail as well produced the same scores. All eight damaged-length cases across the two fixtures yielded every original message with `mcap-salvage`, including the two cases without a summary.

For the three Plant compressed-payload bit flips, `mcap-salvage` and `pymcap-cli --always-decode-chunk` returned all messages outside the affected chunk with zero extras. `mcap recover` returned one changed message in each case and exited with status `0` twice. All three default `pymcap-cli` outputs failed chunk CRC validation despite exit status `0`.

The three RoboRacer unchecked bit flips each produced 63,000 exact matches and one changed message for all four CLI commands. In the separate partial-write case, `mcap-salvage` and the Rust example recovered 91 additional complete messages from the final chunk, with zero extras.

## Reproduce

Run from the repository root with `curl`, `uv`, Python 3.12, and Cargo. This example installs the official Linux CLI for arm64 or amd64. For other platforms, use the matching release binary with `--mcap`. The benchmark used `mcap 0.4.0 (4b0a12b0e)`, `pymcap-cli 0.37.0`, its `small-mcap 0.18.0` dependency, and the Rust `mcap 0.25.0` example. [Official MCAP CLI release](https://github.com/foxglove/mcap/releases/tag/releases%2Fmcap-cli%2Fv0.4.0) · [pymcap-cli release](https://pypi.org/project/pymcap-cli/0.37.0/) · [Rust crate](https://crates.io/crates/mcap/0.25.0)

```sh
work=$(mktemp -d)

curl -fLsS --retry 3 \
  'https://huggingface.co/datasets/gpdaniels/slam-datasets/resolve/0aa4102e426c0f12c9dcefb772579199cc30c8e2/eth3d-slam/plant_1.mcap' \
  -o "$work/plant.mcap"
curl -fLsS --retry 3 \
  'https://raw.githubusercontent.com/TUM-AVS/RoboRacer-Dynamics/d3745069ffa6704dbf827c14bb61d634589c92f0/DataAcquisition/bags/stanley_0.6/rosbag2_2025_05_16-11_18_23_0.mcap' \
  -o "$work/roboracer.mcap"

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
  mcap==1.7.0 lz4==4.4.5 zstandard==0.26.0 \
  pymcap-cli==0.37.0 small-mcap==0.18.0

curl -fLsS --retry 3 \
  https://static.crates.io/crates/mcap/mcap-0.25.0.crate -o "$work/mcap.crate"
tar -xzf "$work/mcap.crate" -C "$work"
cargo build --locked --manifest-path "$work/mcap-0.25.0/Cargo.toml" --example recover

"$work/venv/bin/python" bench/recover.py \
  --plant "$work/plant.mcap" --roboracer "$work/roboracer.mcap" \
  --mcap "$work/mcap" --pymcap-cli "$work/venv/bin/pymcap-cli" \
  --rust-recover "$work/mcap-0.25.0/target/debug/examples/recover" \
  --logs "$work/logs" > "$work/results.csv"
```

`recover.py` calls `mcap recover`, `pymcap-cli recover`, `pymcap-cli recover --always-decode-chunk`, and `python -m mcap_salvage INPUT OUTPUT --include-unchecked --json` with the project source on `PYTHONPATH`. Pass `--method` more than once to select commands. Omitting `--rust-recover` skips that example. The CSV goes to stdout, run progress goes to stderr, and `--logs` retains each command's diagnostics.

## Extra controls

Reuse the two pinned recordings and CLI installations above. Compare an interruption at the last chunk boundary, the same cut with 16 index bytes left, a damaged middle length without a summary, a modified external channel, and the three-filter Plant recovery. These controls assume advance knowledge of the damaged Plant interval. Both sequential and indexed reads must agree. A status of 3 signals a partial or uncertain recovery even if the recovered content matches this known reference.

```sh
"$work/venv/bin/python" bench/challenge.py . "$work/roboracer.mcap" "$work/plant.mcap" \
  "$work/mcap" "$work/venv/bin/pymcap-cli"
```
