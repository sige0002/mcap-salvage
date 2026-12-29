import argparse
import json
import sys
from dataclasses import asdict

from .example import example, slot_example
from .salvage import salvage


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Recover messages from a closed MCAP. Unchecked output returns status 3.",
        epilog=(
            "Partial status concerns message recovery. Source metadata and attachments "
            "are always omitted, even on status 0."
        ),
        prog="mcap-salvage",
    )
    parser.add_argument("source", nargs="?", metavar="INPUT")
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Run a ten-message example entirely inside a temporary directory",
    )
    parser.add_argument(
        "output", nargs="?", metavar="OUTPUT", help="New MCAP path. Omit for a read-only scan"
    )
    parser.add_argument(
        "--include-unchecked",
        action="store_true",
        help="Include structurally readable records without source chunk CRCs",
    )
    parser.add_argument(
        "--isolate-unchecked",
        action="store_true",
        help="Include unchecked records and try to isolate conflicting records in a plain indexed chunk without a CRC",
    )
    parser.add_argument(
        "--max-chunk-mib",
        type=int,
        default=256,
        help="Input and decoded limit per chunk, default 256",
    )
    parser.add_argument("--json", action="store_true", help="Print per-chunk results as JSON")
    args = vars(parser.parse_args(argv))
    machine = args.pop("json")
    demo = args.pop("demo")
    if demo and args["source"] is not None or not demo and args["source"] is None:
        parser.error("Choose an INPUT file or --demo")
    try:
        if demo:
            report = slot_example() if args["isolate_unchecked"] else example()
        else:
            report = salvage(**args)
    except Exception as e:  # noqa: BLE001 - a CLI must also handle codec and filesystem errors
        print(
            json.dumps({"error": str(e)}) if machine else f"mcap-salvage: {e}", file=sys.stderr
        )
        return 1
    if machine:
        result = asdict(report)
        result.update(
            recovered=report.recovered, partial=report.partial, topics=dict(report.topics)
        )
        print(json.dumps(result, sort_keys=True))
    else:
        if demo and args["isolate_unchecked"]:
            print(
                "Demo. One of ten message lengths changed in an unchecked chunk. Temporary files only."
            )
        elif demo:
            print("Demo. Ten messages, one damaged LZ4 chunk, all files temporary.")
        elif report.written:
            print("Wrote", args["output"])
        else:
            print("No file written." if args["output"] else "Scan only. No file written.")
        print(
            f"{report.recovered:,} messages · {report.crc_messages:,} with matching chunk CRC · {report.unchecked_messages:,} without a chunk CRC"
        )
        print(
            f"{report.skipped_chunks:,} skipped chunks · {report.unknown_channel_messages:,} unresolved messages · {report.withheld_messages:,} withheld"
        )
        if report.unchecked_channel_messages or report.unchecked_schema_messages:
            print(
                f"Unverified definitions · {report.unchecked_channel_messages:,} messages "
                f"with an unchecked channel · {report.unchecked_schema_messages:,} "
                "with an unchecked schema"
            )
        if report.original_messages is not None:
            print(f"Original summary reports {report.original_messages:,} messages")
        if report.omitted_attachments or report.omitted_metadata:
            print(
                f"Omitted {report.omitted_attachments} attachments and "
                f"{report.omitted_metadata} metadata records. "
                "Partial status concerns message recovery only."
            )
        if report.warning_written and not demo:
            print("The new file carries a recovery warning. Keep the JSON report with it.")
        if report.withheld_messages:
            print(
                "Review the input. Use --include-unchecked to accept records without a chunk CRC."
            )
        if report.candidate_slots:
            print(
                f"{report.candidate_slots:,} candidate slots in skipped chunks. "
                "Use --isolate-unchecked to attempt recovery without payload checksums."
            )
        if report.omitted_index_slots:
            print(f"{report.isolated_messages:,} unchecked messages from damaged chunks")
            for chunk in report.chunks:
                for gap in chunk.get("excluded_slots", ()):
                    print(
                        f"Excluded bytes [{gap['start_byte']}, {gap['end_byte_exclusive']}) "
                        f"({gap['reason']}). Index shows channel {gap['index_channel']} "
                        f"at {gap['index_log_ns']} ns"
                    )
        for item in report.chunks:
            if item["status"] == "skipped":
                print(f"Skipped at byte {item['offset']} ({item['reason']})")
                if "isolation_refused" in item:
                    print(f"Cannot isolate individual messages ({item['isolation_refused']})")
        for warning in report.warnings:
            print(warning)
    return 3 if not demo and (report.partial or not report.recovered) else 0
