# Recovery rules

## Motivation

The [decompression failure report](https://github.com/foxglove/mcap/issues/1390) and [ROS 2 recording report](https://github.com/ros2/rosbag2/issues/2389) illustrate different ways readers lose access to a recording. We reproduced controlled damage on other, public recordings. The reports themselves were not benchmark inputs.

The official Rust CLI [stops on some chunk decoding errors and accepts decodable data with a failed CRC](https://github.com/foxglove/mcap/blob/4b0a12b0e/rust/cli/src/commands/recover.rs#L498-L542). That can preserve more candidate data. Our use case favors omitting questionable chunks while trying later records. [pymcap-cli](https://github.com/mrkbac/robotic-tools) already provides a stronger forced-decoding mode. The [benchmark](../bench/) includes it.

We use the separation between candidate boundaries, structural validation and payload checks described by [Garfinkel, §4.1](https://calhoun.nps.edu/server/api/core/bitstreams/22c52db8-a881-475e-9a66-7709b50176fb/content). A [study on recovered flight logs](https://www.mdpi.com/2624-800X/6/6/204) distinguishes completeness and fidelity. Accordingly, the experiment counts correct, missing and changed messages separately. Neither paper evaluates this software.

## Processing

1. Check the leading magic, header and [MCAP record layout](https://mcap.dev/spec). Read the optional summary. If its nonzero CRC fails, discard the summary. Its chunk indexes can otherwise give independent restart offsets. The report labels a summary without a CRC as unchecked.
2. Check both chunk length fields. Recover a broken outer length only with supporting evidence from the inner length and decoded CRC or matching message indexes. Without a usable summary, agreement of the two lengths can still locate the next record after a bad compressed chunk. An ambiguous boundary with no independent next anchor stops the scan.
3. Bound encoded and decoded chunk sizes, decompress, verify any supplied chunk CRC, parse nested records and check time bounds. Match available message index entries by channel, offset and log time. A bad index cannot override a matching chunk CRC. No guessed byte resynchronization is attempted.
4. Skip a chunk if its nonzero CRC fails. When a CRC is absent, hold back its messages unless the user passes `--include-unchecked` or `--isolate-unchecked`. The second option also attempts [message isolation](#isolating-damaged-messages) on a rejected plain chunk. With either opt-in, an interrupted, uncompressed final chunk with no CRC can contribute complete prefix messages. Incomplete compressed chunks are discarded.
5. Resolve channel and schema IDs. Conflicting unverified definitions are quarantined. A late conflict after use fails the operation. Counts of unresolved messages are separate. Checksummed message contents can still rely on external, unchecked channel declarations. Check topic assignments.
6. Emit original sequence, log time, publish time and data for each accepted message. The new file uses new internal IDs, compression, indexes and checksums. A temporary file beside the destination is installed via a hard link. Existing output paths are refused.

## Limits

The design targets accidental damage to trusted local recordings. The origin and meaning of a sensor value cannot be established from a file checksum. The summary count and channel declarations can themselves be damaged. A report with no warnings cannot prove completeness. Skipped chunks can lack trustworthy timestamps or counts.

Use a stable copy on a filesystem with hard links. The file is mapped read-only. Concurrent truncation can cause an OS-level failure. Allow free disk space for the new file. `--max-chunk-mib` defaults to 256 for each encoded or decoded chunk. Memory also includes the summary, decompression workspace, parsed per-message indexes and output writer. The parser caps definition size at 16 MiB and summary size at 128 MiB. Unknown nested record layouts are skipped conservatively.

An output may omit transforms, clock data or calibrations needed by other messages. A successful read alone does not justify replay on a robot. Inspect recovered timestamps, gaps, topics and TF coverage offline.

### Interrupted terminal indexes

A write can finish a complete chunk and stop inside its [Message Index](https://mcap.dev/spec#message-index-op0x07). If the source ends there without a summary boundary, both chunk length fields agree, the chunk decodes, and the available complete index entries agree with the messages, a truncated tail index no longer discards the whole chunk. An incomplete index cannot repair a length mismatch. The data still requires explicit unchecked recovery if the chunk lacks a CRC. Contradictory complete entries still disqualify that unchecked chunk.

`crc_messages` refers to the original chunk payload. Channel and schema declarations can be outside it. `unchecked_channel_messages` and `unchecked_schema_messages` count emitted messages using definitions without a matching chunk or summary CRC at emission. The counters can overlap each other and the payload totals. Using such a definition with a CRC-checked payload produces a warning, `partial=true` and CLI status 3. An absent schema (ID 0) does not count as an unchecked schema. Checksums on a recovered file describe that new file.

## Isolating damaged messages

A [Message Index](https://mcap.dev/spec#message-index-op0x07) physically follows its chunk. Each per-channel entry gives a record offset relative to the decoded chunk and a log time. This is redundant information about the message header. An index contains no copy of the data, payload checksum, sequence number or publish time. Even a valid [Chunk Index](https://mcap.dev/spec#chunk-index-op0x08) in a checksummed summary only confirms the location of the message indexes. The summary CRC does not cover the message indexes themselves.

After a normal chunk fails structural or index checks, the reader tries these steps.

1. Require a fully present, uncompressed chunk with no source chunk CRC and agreeing inner and outer lengths. A failed nonzero chunk CRC still rules out the whole chunk. A data-section CRC mismatch is reported separately.
2. Parse consecutive complete Message Index records. Require unique channel tables, distinct in-range offsets, at least two possible messages and matching minimum and maximum log times. Where available, compare the channel map, absolute positions and end against the summary's Chunk Index. Without that boundary, EOF or a recognized following record type ends the index scan. A missing summary reduces the available cross-checks.
3. Parse any initial Schema and Channel declarations. Sort all indexed offsets. Treat the next offset or chunk end as a strict upper boundary. Accept a candidate only if the Message opcode is present, its stored length ends exactly at that boundary and the channel and log time match its index. A conflicting interval is omitted. Ambiguous framing, overlapping slots, no matches or no conflicts cause the fallback to decline the chunk. No value is filled in from an index.
4. For a rejected record immediately after a matching candidate, inspect nine bytes on each side of their boundary. A run of ten zeros or ten `0xff` bytes within this window necessarily spans both records. If found, omit the preceding candidate too. This can catch an overwrite ending just one byte inside the next header. It can also discard a genuine message ending in nine zeros if only the next opcode was zeroed. Shorter runs can escape the check. Overwrites wholly inside a payload can pass unnoticed.
5. Resolve definitions and emit candidates only when `--isolate-unchecked` was explicit. As in other modes, a channel or nonzero schema ID without a usable definition prevents emission. A structurally valid declaration between two messages makes the first interval longer than the message. Isolation conservatively skips that interval and does not learn declarations from it. This can lose additional messages, especially early in a recording. Normal whole-chunk parsing accepts interleaved declarations.

All retained candidates remain unchecked. Several messages can be lost in one conflicting interval. A damaged index alone can cause a valid message to be omitted. The tool cannot tell which side of a disagreement was damaged. Multiple correlated errors can also agree. See the [test cases and limitations](../bench/isolation.md).

### Reading the report

| Field | Interpretation |
| --- | --- |
| `candidate_slots` | Potential matches inside skipped chunks before an isolation opt-in. Some may lack usable definitions. |
| `withheld_messages` | Readable messages withheld by the default CRC policy. Separate from candidates in skipped chunks. |
| `isolated_messages` | Messages selected from damaged chunks. Already included in `unchecked_messages`. |
| `omitted_index_slots` | Intervals rejected during applied isolation. Counts intervals, which need not equal the true count of lost messages. |
| `chunks[].excluded_slots` | Preview or applied exclusions with absolute half-open source byte ranges `[start_byte, end_byte_exclusive)`, `index_channel`, `index_log_ns` and a reason. Treat the indexed IDs and times as claims from the input. |
| `chunks[].isolation_refused` | Reason an attempted fallback declined the entire chunk. |
| `chunks[].index_matched` | False for isolated chunks because the complete index and contents disagree. |

A scan without a destination reports what would be selected. Check `written` to see whether a new file was installed.

## Recovery warnings

`partial` and recovery warnings concern messages. A clean, complete message recovery can have `partial=false`, exit 0 and positive `omitted_metadata` or `omitted_attachments` counts. Source file-level metadata and attachments are excluded regardless of the message result. Keep the original to retain items such as calibration and extrinsics files.

From 0.2 onward, accepting any message without a source chunk CRC sets `partial=true` and gives the regular CLI exit status 3. A scan or rewrite that encounters our prior recovery notice also gives status 3. The demos have their own success condition.

Every written partial output has a new MCAP Metadata record named `mcap-salvage/recovery-warning/v1`. It contains a short notice, counts from this pass and whether an earlier warning was found. It contains no paths. `warning_written` reports creation of this record. `source_recovery_warning` reports detection of an earlier notice. Source metadata and attachments are still omitted. Preserve the separate JSON report for full exclusion details.

```sh
mcap get metadata review.mcap --name mcap-salvage/recovery-warning/v1
```

Fresh output CRCs protect the new serialization. They cannot establish the integrity of the original measurements. During a later scan `crc_messages` can include every rewritten message while `source_recovery_warning` remains true. This marker is advisory. Other tools can ignore or remove it, an earlier version may have written no marker and anyone can insert one. Absence of a marker carries no guarantee.
