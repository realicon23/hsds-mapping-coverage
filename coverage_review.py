"""Review declared CSV source-column usage in HSDS Transformer mappings."""

from __future__ import annotations

import csv
import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from io import StringIO
from typing import Mapping, Sequence

MAX_CSV_RECORDS = 25_000
MAX_CSV_FIELDS = 250_000
MAX_FIELDS_PER_RECORD = 256
MAX_MAPPING_REFERENCES = 100_000
MAX_REFERENCES_PER_INSTRUCTION = 256
MAX_DESTINATION_COMPONENTS = 256
MAX_TOTAL_DESTINATION_COMPONENTS = 100_000


class ParseBudget:
    def __init__(self) -> None:
        self.records = 0
        self.fields = 0
        self.references = 0
        self.destination_components = 0

    def count(self, row: list[str]) -> None:
        if len(row) > MAX_FIELDS_PER_RECORD:
            raise ValueError("CSV record exceeds the limit of 256 fields")
        self.records += 1
        self.fields += len(row)
        if self.records > MAX_CSV_RECORDS:
            raise ValueError("CSV inputs exceed the limit of 25,000 records")
        if self.fields > MAX_CSV_FIELDS:
            raise ValueError("CSV inputs exceed the limit of 250,000 fields")

    def count_references(self, field: str) -> None:
        count = field.count(";") + 1
        if count > MAX_REFERENCES_PER_INSTRUCTION:
            raise ValueError("Mapping instruction exceeds the limit of 256 input references")
        self.references += count
        if self.references > MAX_MAPPING_REFERENCES:
            raise ValueError("Mappings exceed the limit of 100,000 input references")

    def count_destination(self, destination: str) -> None:
        count = destination.count(".") + 1
        if count > MAX_DESTINATION_COMPONENTS:
            raise ValueError("Mapping destination exceeds the limit of 256 path components")
        self.destination_components += count
        if self.destination_components > MAX_TOTAL_DESTINATION_COMPONENTS:
            raise ValueError("Mappings exceed the limit of 100,000 destination path components")


def bounded_csv_lines(text: str):
    state = "start"
    fields = 1
    for line in StringIO(text, newline=""):
        for character in line:
            if state == "quoted":
                if character == '"':
                    state = "after_quote"
            elif state == "after_quote" and character == '"':
                state = "quoted"
            elif state == "invalid":
                continue
            elif character == ",":
                fields += 1
                if fields > MAX_FIELDS_PER_RECORD:
                    raise ValueError("CSV record exceeds the limit of 256 fields")
                state = "start"
            elif character in "\r\n":
                fields = 1
                state = "start"
            elif state == "after_quote":
                state = "invalid"
            elif state == "start" and character == '"':
                state = "quoted"
            else:
                state = "unquoted"
        yield line


@dataclass(frozen=True)
class Source:
    name: str
    columns: tuple[str, ...]
    rows: tuple[Mapping[str, str], ...]
    original_text: str


@dataclass(frozen=True)
class Instruction:
    destination: str
    inputs: tuple[str, ...]
    custom_transform: str = ""


@dataclass(frozen=True)
class MappingFile:
    name: str
    source: str
    instructions: tuple[Instruction, ...]
    filter_column: str = ""
    filter_value: str = ""
    incomplete_rows: tuple[tuple[int, str], ...] = ()
    original_text: str = ""


@dataclass(frozen=True)
class Exclusion:
    reason: str
    input_snapshot: str


def read_source(name: str, text: str, budget: ParseBudget | None = None) -> Source:
    budget = budget if budget is not None else ParseBudget()
    reader = csv.reader(bounded_csv_lines(text), strict=True)
    try:
        header = next(reader)
    except StopIteration as exc:
        raise ValueError("Source has no header") from exc
    budget.count(header)
    columns = tuple(header)
    if not columns or any(not name or name != name.strip() for name in columns):
        raise ValueError("Source headers must be non-empty and have no surrounding whitespace")
    if len(columns) != len(set(columns)):
        raise ValueError("Source headers must be unique")
    rows = []
    for row in reader:
        budget.count(row)
        if len(row) != len(columns):
            raise ValueError("Source row has a different number of fields from its header")
        rows.append(dict(zip(columns, row)))
    return Source(name, columns, tuple(rows), text)


def read_mapping(name: str, source: str, text: str, budget: ParseBudget | None = None) -> MappingFile:
    budget = budget if budget is not None else ParseBudget()
    match = re.fullmatch(r"(.+)_([A-Za-z0-9]+)_mapping\.csv", name)
    if not match or source != match.group(1) + ".csv":
        raise ValueError("Mapping filename must identify the source CSV")
    rows = []
    for row in csv.reader(bounded_csv_lines(text), strict=True):
        budget.count(row)
        rows.append(row)
    if len(rows) < 2:
        raise ValueError("Mapping requires a header and a filter row")
    if len(rows[0]) < 2 or rows[0][:2] != ["path", "input_files_field"]:
        raise ValueError("Mapping header must begin with path,input_files_field")
    filter_row = rows[1] + [""] * max(0, 2 - len(rows[1]))
    filter_column, filter_value = (value.strip() for value in filter_row[:2])
    if bool(filter_column) != bool(filter_value):
        raise ValueError("Filter needs both a column and a value")
    instructions = []
    incomplete_rows = []
    for row_number, row in enumerate(rows[2:], start=3):
        if not row or not any(value.strip() for value in row):
            continue
        row = row + [""] * max(0, 5 - len(row))
        destination, input_fields = row[0].strip(), row[1].strip()
        options = any(value.strip() for value in row[2:4]) or (
            len(rows[0]) > 4 and rows[0][4].strip() == "transform" and bool(row[4].strip())
        )
        if not input_fields and not options:
            continue
        if not destination or not input_fields:
            incomplete_rows.append((row_number, "missing_destination" if not destination else "missing_input"))
            continue
        budget.count_destination(destination)
        budget.count_references(input_fields)
        inputs = tuple(field.strip() for field in input_fields.split(";") if field.strip())
        if inputs:
            instructions.append(Instruction(destination, inputs, row[4].strip()))
        else:
            incomplete_rows.append((row_number, "missing_input"))
    return MappingFile(name=name, source=source, instructions=tuple(instructions),
                       filter_column=filter_column, filter_value=filter_value,
                       incomplete_rows=tuple(incomplete_rows), original_text=text)


def input_snapshot(sources: Sequence[Source], mappings: Sequence[MappingFile], key: bytes) -> str:
    if not isinstance(key, bytes) or len(key) != 32:
        raise ValueError("Snapshot key must contain exactly 32 bytes")
    payload = {
        "sources": [{"name": item.name, "columns": item.columns, "rows": item.rows,
                     "original_text": item.original_text}
                    for item in sorted(sources, key=lambda item: item.name)],
        "mappings": [{"name": item.name, "source": item.source,
                      "instructions": [{"destination": instruction.destination, "inputs": instruction.inputs,
                                        "custom_transform": instruction.custom_transform}
                                       for instruction in item.instructions],
                      "filter_column": item.filter_column, "filter_value": item.filter_value,
                      "incomplete_rows": item.incomplete_rows, "original_text": item.original_text}
                     for item in sorted(mappings, key=lambda item: item.name)],
    }
    encoder = json.JSONEncoder(sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    digest = hmac.new(key, digestmod=hashlib.sha256)
    for chunk in encoder.iterencode(payload):
        digest.update(chunk.encode("utf-8"))
    return digest.hexdigest()


def conflicting_destinations(instructions: Sequence[Instruction]) -> list[str]:
    tree = {}
    conflicts = []
    for instruction in instructions:
        node = tree
        parts = instruction.destination.split(".")
        for index, part in enumerate(parts):
            is_array = part.endswith("[]")
            name = part[:-2] if is_array else part
            if not name:
                conflicts.append(instruction.destination)
                break
            is_last = index == len(parts) - 1
            if name in node:
                previous = node[name]
                if is_last or previous["kind"] != ("array" if is_array else "object") or previous["leaf"]:
                    conflicts.append(instruction.destination)
                    break
            else:
                node[name] = {"kind": "array" if is_array else "object", "leaf": is_last, "children": {}}
            node = node[name]["children"]
    return conflicts


def review(
    sources: Sequence[Source],
    mappings: Sequence[MappingFile],
    exclusions: Mapping[tuple[str, str], Exclusion] | None = None,
    *,
    snapshot_key: bytes,
) -> dict:
    exclusions = exclusions or {}
    by_name = {source.name: source for source in sources}
    if len(by_name) != len(sources):
        raise ValueError("Source names must be unique")
    if len({item.name for item in mappings}) != len(mappings):
        raise ValueError("Mapping names must be unique")
    snapshot = input_snapshot(sources, mappings, snapshot_key)
    for key, exclusion in exclusions.items():
        if not isinstance(exclusion, Exclusion) or not isinstance(exclusion.reason, str) or not exclusion.reason.strip():
            raise ValueError("Every exclusion requires a reason")
        if key[0] not in by_name or key[1] not in by_name[key[0]].columns:
            raise ValueError("An exclusion refers to an unknown source column")

    uses = {(source.name, column): [] for source in sources for column in source.columns}
    issues = [{"kind": "no_mapping_supplied", "source": source.name}
              for source in sources if not any(item.source == source.name for item in mappings)]
    issues.extend({"kind": "source_has_no_rows", "source": source.name}
                  for source in sources if not source.rows)
    uncertain = set()
    mapping_checks = []
    for mapping in mappings:
        match = re.fullmatch(r"(.+)_([A-Za-z0-9]+)_mapping\.csv", mapping.name)
        if not match or mapping.source != match.group(1) + ".csv":
            raise ValueError("Mapping filename must identify the source CSV")
        for row_number, problem in mapping.incomplete_rows:
            issues.append({"kind": "incomplete_mapping_row", "mapping": mapping.name,
                           "csv_record_number": row_number, "problem": problem})
        if not mapping.instructions:
            issues.append({"kind": "no_instructions_supplied", "mapping": mapping.name})
        if mapping.source not in by_name:
            issues.append({"kind": "missing_source", "mapping": mapping.name, "source": mapping.source})
            mapping_checks.append({"mapping": mapping.name, "source_supplied": False,
                                   "destination_conflicts": "not_checked", "source_columns": "not_checked",
                                   "filter_column": "not_checked", "source_paths": "not_checked",
                                   "filter_match": "not_checked", "incomplete_rows": len(mapping.incomplete_rows),
                                   "hsds_schema": "not_checked", "custom_transform_execution": "not_checked",
                                   "transformation_execution": "not_checked"})
            continue
        source = by_name[mapping.source]
        conflicts = conflicting_destinations(mapping.instructions)
        special_source = any(char in mapping.source[:-4] for char in ".*") and bool(mapping.instructions or mapping.filter_column)
        special_output_columns = {
            column for instruction in mapping.instructions for column in instruction.inputs
            if any(char in column for char in ".*")
        }
        special_filter = bool(mapping.filter_column and any(char in mapping.filter_column for char in ".*"))
        if special_source:
            issues.append({"kind": "source_path_requires_review", "mapping": mapping.name,
                           "source": mapping.source, "use": "source_file"})
        for column in sorted(special_output_columns):
            issues.append({"kind": "source_path_requires_review", "mapping": mapping.name,
                           "column": column, "use": "output"})
        if special_filter:
            issues.append({"kind": "source_path_requires_review", "mapping": mapping.name,
                           "column": mapping.filter_column, "use": "filter"})
        source_columns_present = all(
            column in source.columns
            for instruction in mapping.instructions for column in instruction.inputs
        )
        filter_column_present = not mapping.filter_column or mapping.filter_column in source.columns
        declared_checks_passed = (bool(mapping.instructions) and not conflicts and not mapping.incomplete_rows
                                  and source_columns_present and filter_column_present
                                  and not special_source and not special_output_columns and not special_filter)
        if not mapping.filter_column:
            filter_match = "not_applicable"
        elif not filter_column_present or special_filter or special_source:
            filter_match = "not_checked"
        elif any(row[mapping.filter_column].strip() == mapping.filter_value for row in source.rows):
            filter_match = "match_found"
        else:
            filter_match = "no_match_found"
        mapping_checks.append({"mapping": mapping.name, "source_supplied": True,
                               "destination_conflicts": "not_applicable" if not mapping.instructions else
                               ("found" if conflicts else "none_found"),
                               "source_columns": "not_applicable" if not mapping.instructions else
                               ("present" if source_columns_present else "missing"),
                               "filter_column": "not_applicable" if not mapping.filter_column else
                               ("present" if filter_column_present else "missing"),
                               "source_paths": "requires_review" if special_source or special_output_columns or special_filter else
                               ("not_applicable" if not mapping.instructions and not mapping.filter_column else "no_full_stops_or_asterisks_found"),
                               "filter_match": filter_match,
                               "incomplete_rows": len(mapping.incomplete_rows), "hsds_schema": "not_checked",
                               "custom_transform_execution": "not_checked", "transformation_execution": "not_checked"})
        for path in conflicts:
            issues.append({"kind": "conflicting_destination", "mapping": mapping.name, "destination": path})
        if mapping.filter_column:
            key = (source.name, mapping.filter_column)
            if key not in uses:
                issues.append({"kind": "missing_filter_column", "mapping": mapping.name, "column": mapping.filter_column})
            else:
                uses[key].append({"kind": "filter", "mapping": mapping.name, "declared_checks_passed": declared_checks_passed})
                if filter_match == "no_match_found":
                    issues.append({"kind": "filter_matches_no_rows", "mapping": mapping.name})
        for instruction in mapping.instructions:
            if instruction.custom_transform:
                uncertain.add(source.name)
            for column in instruction.inputs:
                key = (source.name, column)
                if key not in uses:
                    issues.append({"kind": "missing_mapping_column", "mapping": mapping.name, "column": column, "destination": instruction.destination})
                else:
                    uses[key].append({"kind": "output", "mapping": mapping.name, "destination": instruction.destination, "declared_checks_passed": declared_checks_passed})

    columns = []
    for source in sources:
        for column in source.columns:
            key = (source.name, column)
            references = uses[key]
            exclusion = exclusions.get(key)
            stale = exclusion is not None and exclusion.input_snapshot != snapshot
            if stale:
                issues.append({"kind": "stale_exclusion", "source": source.name, "column": column})
            if exclusion and references:
                status = "conflicting_decisions"
            elif stale:
                status = "needs_review"
            elif exclusion:
                status = "exclusion_recorded"
            elif any(ref["kind"] == "output" and ref["declared_checks_passed"] for ref in references):
                status = "referenced"
            elif any(ref["kind"] == "filter" and ref["declared_checks_passed"] for ref in references):
                status = "used_for_filtering"
            else:
                status = "needs_review"
            result = {"source": source.name, "column": column, "status": status, "references": references}
            if exclusion:
                result["exclusion_reason"] = exclusion.reason
            columns.append(result)
    return {"columns": columns, "issues": issues, "mapping_checks": mapping_checks,
            "additional_custom_dependencies_unknown": sorted(uncertain),
            "supplied_sources": sorted(by_name), "supplied_mappings": sorted(item.name for item in mappings),
            "scope": "listed source and mapping files", "input_snapshot": snapshot,
            "snapshot_purpose": "input change detection"}
