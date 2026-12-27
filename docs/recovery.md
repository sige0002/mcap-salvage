# Recovery rules

## Motivation

The [decompression failure report](https://github.com/foxglove/mcap/issues/1390) and [ROS 2 recording report](https://github.com/ros2/rosbag2/issues/2389) illustrate different ways readers lose access to a recording. We reproduced controlled damage on other, public recordings. The reports themselves were not benchmark inputs.

The official Rust CLI [stops on some chunk decoding errors and accepts decodable data with a failed CRC](https://github.com/foxglove/mcap/blob/4b0a12b0e/rust/cli/src/commands/recover.rs#L498-L542). That can preserve more candidate data. Our use case favors omitting questionable chunks while trying later records. [pymcap-cli](https://github.com/mrkbac/robotic-tools) already provides a stronger forced-decoding mode. The [benchmark](../bench/) includes it.

We use the separation between candidate boundaries, structural validation and payload checks described by [Garfinkel, §4.1](https://calhoun.nps.edu/server/api/core/bitstreams/22c52db8-a881-475e-9a66-7709b50176fb/content). A [study on recovered flight logs](https://www.mdpi.com/2624-800X/6/6/204) distinguishes completeness and fidelity. Accordingly, the experiment counts correct, missing and changed messages separately. Neither paper evaluates this software.

## Processing

1. Check the leading magic, header and [MCAP record layout](https://mcap.dev/spec). Read the optional summary. If its nonzero CRC fails, discard the summary. Its chunk indexes can otherwise give independent restart offsets. The report labels a summary without a CRC as unchecked.
2. Check both chunk length fields. Recover a broken outer length only with supporting evidence from the inner length and decoded CRC or matching message indexes. Without a usable summary, agreement of the two lengths can still locate the next record after a bad compressed chunk. An ambiguous boundary with no independent next anchor stops the scan.
3. Bound encoded and decoded chunk sizes, decompress, verify any supplied chunk CRC, parse nested records and check time bounds. Match available message index entries by channel, offset and log time. A bad index cannot override a matching chunk CRC. No guessed byte resynchronization is attempted.
4. Skip a chunk if its nonzero CRC fails. When a CRC is absent, hold back its messages unless the user passes `--include-unchecked`. Under that option an interrupted, uncompressed final chunk with no CRC can contribute complete prefix messages. Incomplete compressed chunks are discarded.
5. Resolve channel and schema IDs. Conflicting unverified definitions are quarantined. A late conflict after use fails the operation. Counts of unresolved messages are separate. Checksummed message contents can still rely on external, unchecked channel declarations. Check topic assignments.
6. Emit original sequence, log time, publish time and data for each accepted message. The new file uses new internal IDs, compression, indexes and checksums. A temporary file beside the destination is installed via a hard link. Existing output paths are refused.

## Limits

The design targets accidental damage to trusted local recordings. The origin and meaning of a sensor value cannot be established from a file checksum. The summary count and channel declarations can themselves be damaged. A report with no warnings cannot prove completeness. Skipped chunks can lack trustworthy timestamps or counts.

Use a stable copy on a filesystem with hard links. The file is mapped read-only. Concurrent truncation can cause an OS-level failure. Allow free disk space for the new file. `--max-chunk-mib` defaults to 256 for each encoded or decoded chunk. Memory also includes the summary, decompression workspace, parsed per-message indexes and output writer. The parser caps definition size at 16 MiB and summary size at 128 MiB. Unknown nested record layouts are skipped conservatively.

An output may omit transforms, clock data or calibrations needed by other messages. A successful read alone does not justify replay on a robot. Inspect recovered timestamps, gaps, topics and TF coverage offline.

### Interrupted terminal indexes

A write can finish a complete chunk and stop inside its [Message Index](https://mcap.dev/spec#message-index-op0x07). If the source ends there without a summary boundary, both chunk length fields agree, the chunk decodes, and the available complete index entries agree with the messages, a truncated tail index no longer discards the whole chunk. An incomplete index cannot repair a length mismatch. The data still requires `--include-unchecked` if the chunk lacks a CRC. Contradictory complete entries still disqualify that unchecked chunk.

`crc_messages` refers to the original chunk payload. Channel and schema declarations can be outside it. `unchecked_channel_messages` and `unchecked_schema_messages` count emitted messages using definitions without a matching chunk or summary CRC at emission. The counters can overlap each other and the payload totals. Using such a definition with a CRC-checked payload produces a warning, `partial=true` and CLI status 3. An absent schema (ID 0) does not count as an unchecked schema. Checksums on a recovered file describe that new file.
