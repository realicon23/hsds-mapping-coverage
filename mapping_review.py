"""Command-line entry point for reviewing HSDS CSV mappings."""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import stat
import sys
from pathlib import Path

from coverage_review import Exclusion, ParseBudget, read_mapping, read_source, review


MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_TOTAL_BYTES = 20 * 1024 * 1024
MAX_INPUT_FILES = 32
MAX_JSON_NESTING = 32
MAX_JSON_STRUCTURAL_TOKENS = 100_000
MAX_REPORT_BYTES = 20 * 1024 * 1024
MAPPING_NAME = re.compile(r"(.+)_([A-Za-z0-9]+)_mapping\.csv")


class InputBudget:
    def __init__(self) -> None:
        self.remaining = MAX_TOTAL_BYTES


def read_text(path: str, budget: InputBudget) -> str:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("Inputs must be regular files")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            data = stream.read(min(MAX_FILE_BYTES, budget.remaining) + 1)
    finally:
        os.close(descriptor)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("Input exceeds the 10 MiB per-file limit")
    if len(data) > budget.remaining:
        raise ValueError("Inputs exceed the 20 MiB total limit")
    budget.remaining -= len(data)
    return data.decode("utf-8")


def read_snapshot_key(path: str) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    try:
        file_stat = os.fstat(descriptor)
        if not stat.S_ISREG(file_stat.st_mode):
            raise ValueError("Snapshot key must be a regular file")
        if os.name == "posix" and file_stat.st_mode & 0o077:
            raise ValueError("Snapshot key must not be accessible to group or other users")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            key = stream.read(33)
    finally:
        os.close(descriptor)
    if len(key) != 32:
        raise ValueError("Snapshot key must contain exactly 32 bytes")
    return key


def unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Exclusions JSON contains a duplicate key")
        result[key] = value
    return result


def check_json_nesting(text: str) -> None:
    depth = 0
    structural_tokens = 0
    quoted = False
    escaped = False
    for character in text:
        if quoted:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                quoted = False
        elif character == '"':
            quoted = True
        elif character in "[]{}:,":
            structural_tokens += 1
            if structural_tokens > MAX_JSON_STRUCTURAL_TOKENS:
                raise ValueError("Exclusions JSON exceeds the limit of 100,000 structural tokens")
            if character in "[{":
                depth += 1
                if depth > MAX_JSON_NESTING:
                    raise ValueError("Exclusions JSON nesting exceeds the supported limit")
            elif character in "]}":
                depth -= 1


def reject_json_number(value: str) -> None:
    raise ValueError("Exclusions JSON does not accept numbers")


def read_exclusions(path: str, budget: InputBudget) -> dict[tuple[str, str], Exclusion]:
    text = read_text(path, budget)
    check_json_nesting(text)
    try:
        value = json.loads(text, object_pairs_hook=unique_object, parse_int=reject_json_number,
                           parse_float=reject_json_number, parse_constant=reject_json_number)
    except RecursionError:
        raise ValueError("Exclusions JSON nesting exceeds the supported limit") from None
    if not isinstance(value, dict) or set(value) != {"exclusions"} or not isinstance(value["exclusions"], list):
        raise ValueError("Exclusions must be an object containing an exclusions list")
    result = {}
    for entry in value["exclusions"]:
        if not isinstance(entry, dict) or set(entry) != {"source", "column", "reason", "input_snapshot"}:
            raise ValueError("Each exclusion needs source, column, reason and input_snapshot")
        if any(not isinstance(entry[key], str) or not entry[key].strip() for key in entry):
            raise ValueError("Exclusion fields must be non-empty strings")
        if not re.fullmatch(r"[0-9a-f]{64}", entry["input_snapshot"]):
            raise ValueError("Exclusion input_snapshot must be a lowercase SHA-256 value")
        key = (entry["source"], entry["column"])
        if key in result:
            raise ValueError("Duplicate exclusion for a source column")
        result[key] = Exclusion(entry["reason"], entry["input_snapshot"])
    return result


class StoreOnce(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            parser.error(f"{option_string} may be supplied only once")
        setattr(namespace, self.dest, values)


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Review source-column references in HSDS CSV mappings.",
        epilog="Limits: 10 MiB per file, 20 MiB total, 32 files including exclusions, 32 JSON nesting levels, "
               "100,000 JSON structural tokens, "
               "25,000 CSV records, 250,000 CSV fields, 256 fields per record, 100,000 mapping input "
               "references, 256 references per instruction, 256 components per destination path, "
               "100,000 destination path components in total, and a 20 MiB report.",
    )
    parser.add_argument("--source", action="append", required=True, metavar="CSV", help="Source CSV; repeat for multiple sources")
    parser.add_argument("--mapping", action="append", required=True, metavar="CSV", help="Mapping CSV; repeat for multiple mappings")
    parser.add_argument("--exclusions", action=StoreOnce, metavar="JSON", help="Optional exclusion decisions for this input snapshot")
    parser.add_argument("--snapshot-key-file", action=StoreOnce, required=True, metavar="FILE",
                        help="Private 32-byte key; create with python -m snapshot_key FILE")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = make_parser().parse_args(argv)
    try:
        if len(args.source) + len(args.mapping) + int(args.exclusions is not None) > MAX_INPUT_FILES:
            raise ValueError("Inputs exceed the limit of 32 files")
        budget = InputBudget()
        parse_budget = ParseBudget()
        snapshot_key = read_snapshot_key(args.snapshot_key_file)
        sources = [read_source(Path(path).name, read_text(path, budget), parse_budget) for path in args.source]
        mappings = []
        for path in args.mapping:
            name = Path(path).name
            match = MAPPING_NAME.fullmatch(name)
            if not match:
                raise ValueError("Mapping filenames must follow source_entity_mapping.csv")
            mappings.append(read_mapping(name, match.group(1) + ".csv", read_text(path, budget), parse_budget))
        exclusions = read_exclusions(args.exclusions, budget) if args.exclusions is not None else {}
        report = review(sources, mappings, exclusions, snapshot_key=snapshot_key)
        encoder = json.JSONEncoder(ensure_ascii=True, indent=2)
        report_size = 1
        for chunk in encoder.iterencode(report):
            report_size += len(chunk)
            if report_size > MAX_REPORT_BYTES:
                raise ValueError("Report exceeds the 20 MiB limit")
    except (OSError, UnicodeError, ValueError, csv.Error) as exc:
        print(f"mapping_review: {exc}", file=sys.stderr)
        return 2
    for chunk in encoder.iterencode(report):
        sys.stdout.write(chunk)
    sys.stdout.write("\n")
    sys.stdout.flush()
    requires_review = bool(report["issues"] or report["additional_custom_dependencies_unknown"])
    requires_review |= any(item["status"] in {"needs_review", "conflicting_decisions"} for item in report["columns"])
    return 1 if requires_review else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        descriptor = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(descriptor, sys.stdout.fileno())
        finally:
            os.close(descriptor)
        raise SystemExit(1)
