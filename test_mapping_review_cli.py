import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import mapping_review
from coverage_review import read_mapping, read_source


ROOT = Path(__file__).resolve().parent


class CommandLineTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.key = self.root / "snapshot.key"
        self.key.write_bytes(bytes(range(32)))
        self.key.chmod(0o600)
        self.source = self.write("services.csv", "id,access\n1,Appointment required\n")
        self.mapping = self.write(
            "services_service_mapping.csv",
            "path,input_files_field,split,strip,transform\n,\nid,id\napplication_process,access\n",
        )

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def command(self, *extra, source=None, mapping=None):
        return subprocess.run(
            [sys.executable, "-B", "-m", "mapping_review", "--source", str(source or self.source),
             "--mapping", str(mapping or self.mapping), "--snapshot-key-file", str(self.key), *map(str, extra)],
            cwd=ROOT, capture_output=True, text=True, timeout=15,
        )

    def report(self, process, expected):
        self.assertEqual(process.returncode, expected, process.stderr)
        self.assertEqual(process.stderr, "")
        return json.loads(process.stdout)

    def test_success_emits_json_without_source_values_or_writes(self):
        before = [hashlib.sha256(path.read_bytes()).hexdigest() for path in (self.source, self.mapping)]
        process = self.command()
        report = self.report(process, 0)
        self.assertNotIn("Appointment required", process.stdout)
        self.assertEqual(report["supplied_sources"], ["services.csv"])
        self.assertEqual(before, [hashlib.sha256(path.read_bytes()).hexdigest() for path in (self.source, self.mapping)])

    def test_unreferenced_column_exits_one(self):
        mapping = self.write("services_service_mapping.csv", "path,input_files_field\n,\nid,id\n")
        report = self.report(self.command(mapping=mapping), 1)
        self.assertEqual(next(row for row in report["columns"] if row["column"] == "access")["status"], "needs_review")

    def test_readme_example(self):
        source = ROOT / "examples" / "services.csv"
        mapping = ROOT / "examples" / "services_service_mapping.csv"
        report = self.report(self.command(source=source, mapping=mapping), 1)
        statuses = {column["column"]: column["status"] for column in report["columns"]}
        self.assertEqual(statuses, {"id": "referenced", "name": "referenced", "eligibility": "needs_review"})

    def test_readme_example_with_exclusion(self):
        source = ROOT / "examples" / "services.csv"
        mapping = ROOT / "examples" / "services_service_mapping.csv"
        first = self.report(self.command(source=source, mapping=mapping), 1)
        entry = {"source": "services.csv", "column": "eligibility", "reason": "Not required for this export",
                 "input_snapshot": first["input_snapshot"]}
        exclusions = self.write("exclusions.json", json.dumps({"exclusions": [entry]}))
        report = self.report(self.command("--exclusions", exclusions, source=source, mapping=mapping), 0)
        result = next(column for column in report["columns"] if column["column"] == "eligibility")
        self.assertEqual(result["status"], "exclusion_recorded")

    def test_fictional_exclusion_and_stale_snapshot(self):
        mapping = self.write("services_service_mapping.csv", "path,input_files_field\n,\nid,id\n")
        first = self.report(self.command(mapping=mapping), 1)
        exclusion = {"exclusions": [{"source": "services.csv", "column": "access", "reason": "Not required",
                                     "input_snapshot": first["input_snapshot"]}]}
        path = self.write("exclusions.json", json.dumps(exclusion))
        result = self.report(self.command("--exclusions", path, mapping=mapping), 0)
        self.assertEqual(next(row for row in result["columns"] if row["column"] == "access")["status"], "exclusion_recorded")
        self.write("services.csv", "id,access\n1,Changed condition\n")
        stale = self.report(self.command("--exclusions", path, mapping=mapping), 1)
        self.assertIn("stale_exclusion", [item["kind"] for item in stale["issues"]])

    def test_changed_key_and_old_unkeyed_snapshot_require_review(self):
        mapping = self.write("services_service_mapping.csv", "path,input_files_field\n,\nid,id\n")
        first = self.report(self.command(mapping=mapping), 1)
        entry = {"source": "services.csv", "column": "access", "reason": "Not required",
                 "input_snapshot": first["input_snapshot"]}
        path = self.write("exclusions.json", json.dumps({"exclusions": [entry]}))
        self.report(self.command("--exclusions", path, mapping=mapping), 0)
        self.key.write_bytes(bytes(reversed(range(32))))
        changed = self.report(self.command("--exclusions", path, mapping=mapping), 1)
        self.assertIn("stale_exclusion", [issue["kind"] for issue in changed["issues"]])
        source = read_source("services.csv", self.source.read_text(encoding="utf-8"))
        item = read_mapping(mapping.name, "services.csv", mapping.read_text(encoding="utf-8"))
        payload = {"sources": [asdict(source)], "mappings": [asdict(item)]}
        previous = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        entry["input_snapshot"] = hashlib.sha256(previous.encode("utf-8")).hexdigest()
        self.write("exclusions.json", json.dumps({"exclusions": [entry]}))
        result = self.report(self.command("--exclusions", path, mapping=mapping), 1)
        self.assertIn("stale_exclusion", [issue["kind"] for issue in result["issues"]])

    def test_key_file_validation_and_no_key_disclosure(self):
        result = self.command()
        self.report(result, 0)
        self.assertNotIn(bytes(range(32)).hex(), result.stdout + result.stderr)
        for data in (b"", b"x" * 31, b"x" * 33):
            self.key.write_bytes(data)
            process = self.command()
            with self.subTest(size=len(data)):
                self.assertEqual(process.returncode, 2)
                self.assertEqual(process.stdout, "")
                self.assertIn("32 bytes", process.stderr)
        self.key.unlink()
        process = self.command()
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")

    def test_printable_key_is_not_in_cli_output(self):
        key = b"synthetic-key-" + b"x" * 18
        self.assertEqual(len(key), 32)
        self.key.write_bytes(key)
        process = self.command()
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertNotIn(key.decode("ascii"), process.stdout)
        self.assertNotIn(key.decode("ascii"), process.stderr)
        process = self.command("--source", self.root / "missing.csv")
        self.assertEqual(process.returncode, 2)
        self.assertNotIn(key.decode("ascii"), process.stdout)
        self.assertNotIn(key.decode("ascii"), process.stderr)

    @unittest.skipUnless(os.name == "posix", "POSIX permissions unavailable")
    def test_insecure_key_permissions_are_rejected(self):
        for mode in (0o640, 0o602, 0o601):
            self.key.chmod(mode)
            with self.subTest(mode=oct(mode)):
                process = self.command()
                self.assertEqual(process.returncode, 2)
                self.assertEqual(process.stdout, "")
                self.assertIn("group or other", process.stderr)

    def test_repeated_key_option_is_rejected(self):
        process = self.command("--snapshot-key-file", self.key)
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")
        self.assertIn("--snapshot-key-file", process.stderr)

    def test_missing_key_option_is_rejected(self):
        process = subprocess.run(
            [sys.executable, "-B", "-m", "mapping_review", "--source", str(self.source), "--mapping", str(self.mapping)],
            cwd=ROOT, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")
        self.assertIn("--snapshot-key-file", process.stderr)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "named pipes unavailable")
    def test_named_pipe_key_is_rejected_without_waiting(self):
        self.key.unlink()
        os.mkfifo(self.key)
        process = self.command()
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")
        self.assertIn("regular file", process.stderr)

    def test_closed_output_pipe_has_no_traceback(self):
        process = subprocess.Popen(
            [sys.executable, "-B", "-m", "mapping_review", "--source", str(self.source),
             "--mapping", str(self.mapping), "--snapshot-key-file", str(self.key)],
            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        process.stdout.close()
        process.stdout = None
        try:
            _, stderr = process.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            self.fail("CLI did not exit after its output pipe closed")
        self.assertEqual(process.returncode, 1)
        self.assertEqual(stderr, "")

    def test_multiple_mappings_and_sources(self):
        self.write("services.csv", "id,access,phone\n1,Appointment required,123\n")
        second = self.write("services_organization_mapping.csv", "path,input_files_field\n,\nphone,phone\n")
        other = self.write("locations.csv", "id,city\n2,Hull\n")
        other_mapping = self.write("locations_location_mapping.csv", "path,input_files_field\n,\nid,id\ncity,city\n")
        report = self.report(self.command("--mapping", second, "--source", other, "--mapping", other_mapping), 0)
        self.assertEqual(report["supplied_sources"], ["locations.csv", "services.csv"])
        self.assertEqual(len(report["supplied_mappings"]), 3)

    def test_wildcard_and_unknown_transform_require_review(self):
        source = self.write("services.csv", "id,*\n1,active\n")
        mapping = self.write("services_service_mapping.csv", "path,input_files_field,split,strip,transform\n*,active\nname,id\n")
        report = self.report(self.command(source=source, mapping=mapping), 1)
        self.assertEqual(report["mapping_checks"][0]["filter_match"], "not_checked")
        mapping = self.write("services_service_mapping.csv", "path,input_files_field,split,strip,transform\n,\nid,id\nname,*, , ,custom\n")
        report = self.report(self.command(source=source, mapping=mapping), 1)
        self.assertEqual(report["additional_custom_dependencies_unknown"], ["services.csv"])

    def test_incomplete_mapping_and_missing_source_are_review_findings(self):
        mapping = self.write("services_service_mapping.csv", "path,input_files_field\n,\nid,id\n,access\n")
        result = self.report(self.command(mapping=mapping), 1)
        self.assertIn("incomplete_mapping_row", [issue["kind"] for issue in result["issues"]])
        other_mapping = self.write("other_service_mapping.csv", "path,input_files_field\n,\nid,id\n")
        result = self.report(self.command(mapping=other_mapping), 1)
        self.assertIn("missing_source", [issue["kind"] for issue in result["issues"]])

    def test_invalid_inputs_exit_two_without_partial_json(self):
        cases = [
            self.command("--source", self.root / "missing.csv"),
            self.command(mapping=self.write("bad.csv", "path,input_files_field\n,\nid,id\n")),
            self.command(source=self.write("services.csv", "id,id\n1,2\n")),
        ]
        for process in cases:
            with self.subTest(error=process.stderr):
                self.assertEqual(process.returncode, 2)
                self.assertEqual(process.stdout, "")
                self.assertTrue(process.stderr)

    def test_missing_arguments_and_help(self):
        for arguments, code in (([], 2), (["--help"], 0)):
            process = subprocess.run([sys.executable, "-B", "-m", "mapping_review", *arguments],
                                     cwd=ROOT, capture_output=True, text=True, timeout=15)
            self.assertEqual(process.returncode, code)
            if arguments:
                self.assertIn("20 MiB total", process.stdout)
                self.assertIn("32 files", process.stdout)

    def test_exclusion_validation(self):
        initial = self.report(self.command(), 0)
        valid = {"source": "services.csv", "column": "access", "reason": "Reason",
                 "input_snapshot": initial["input_snapshot"]}
        inputs = ["not json", '{"exclusions": [], "exclusions": []}', json.dumps({"exclusions": [valid, valid]}),
                  json.dumps({"exclusions": [{**valid, "input_snapshot": "bad"}]}),
                  json.dumps({"exclusions": [{**valid, "reason": " "}]}), json.dumps({"exclusions": [valid], "extra": 1})]
        for text in inputs:
            path = self.write("exclusions.json", text)
            process = self.command("--exclusions", path)
            with self.subTest(text=text):
                self.assertEqual(process.returncode, 2)
                self.assertEqual(process.stdout, "")

    def test_repeated_exclusions_are_rejected_before_reading_files(self):
        valid = self.write("exclusions.json", '{"exclusions": []}')
        for first, second in ((valid, valid), (self.root / "missing.json", valid)):
            with self.subTest(first=first):
                process = self.command("--exclusions", first, "--exclusions", second)
                self.assertEqual(process.returncode, 2)
                self.assertEqual(process.stdout, "")
                self.assertIn("only once", process.stderr)
                self.assertNotIn("Traceback", process.stderr)

    def test_empty_exclusions_path_is_rejected(self):
        process = self.command("--exclusions", "")
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")
        self.assertTrue(process.stderr)

    def test_csv_record_limit_is_shared_by_source_and_mapping(self):
        self.write("services.csv", "id,access\n" + "1,x\n" * 24_995)
        self.report(self.command(), 0)
        self.write("services.csv", "id,access\n" + "1,x\n" * 24_996)
        process = self.command()
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")
        self.assertIn("25,000 records", process.stderr)

    def test_csv_field_and_record_width_limits(self):
        headers = ",".join("c" + str(number) for number in range(256))
        row = ",".join("x" for _ in range(256))
        self.write("services.csv", headers + "\n" + (row + "\n") * 976)
        process = self.command()
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")
        self.assertIn("250,000 fields", process.stderr)
        self.write("services.csv", headers + ",extra\n")
        process = self.command()
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")
        self.assertIn("256 fields", process.stderr)

    def test_excessive_mapping_references_are_rejected(self):
        self.write("services_service_mapping.csv", "path,input_files_field\n,\nid," + ";".join(["id"] * 257) + "\n")
        process = self.command()
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")
        self.assertIn("256 input references", process.stderr)

    def test_total_destination_component_limit_rejects_without_report(self):
        lines = ("p" + str(number) + "." + "x." * 254 + "x,id\n" for number in range(391))
        self.write("services_service_mapping.csv", "path,input_files_field\n,\n" + "".join(lines))
        process = self.command()
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")
        self.assertIn("100,000 destination path components", process.stderr)

    def test_very_wide_record_exits_without_partial_report(self):
        self.write("services.csv", "," * 2_000_000 + "\n")
        process = self.command()
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")
        self.assertIn("256 fields", process.stderr)

    def test_report_limit_rejects_output_without_partial_json(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(mapping_review, "MAX_REPORT_BYTES", 10), redirect_stdout(stdout), redirect_stderr(stderr):
            result = mapping_review.main(["--source", str(self.source), "--mapping", str(self.mapping), "--snapshot-key-file", str(self.key)])
        self.assertEqual(result, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("Report exceeds", stderr.getvalue())

    def test_report_limit_counts_final_newline(self):
        process = self.command()
        self.assertEqual(process.returncode, 0)
        size = len(process.stdout.encode("ascii"))
        for limit, expected in ((size, 0), (size - 1, 2)):
            stdout, stderr = io.StringIO(), io.StringIO()
            with self.subTest(limit=limit), patch.object(mapping_review, "MAX_REPORT_BYTES", limit), redirect_stdout(stdout), redirect_stderr(stderr):
                result = mapping_review.main(["--source", str(self.source), "--mapping", str(self.mapping), "--snapshot-key-file", str(self.key)])
            self.assertEqual(result, expected)
            self.assertEqual(stdout.getvalue(), process.stdout if expected == 0 else "")

    def test_deeply_nested_exclusions_are_input_errors(self):
        path = self.write("exclusions.json", "[" * 3000 + "]" * 3000)
        process = self.command("--exclusions", path)
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")
        self.assertIn("nesting", process.stderr)
        self.assertNotIn("Traceback", process.stderr)

    def test_json_nesting_limit_and_quoted_braces(self):
        mapping_review.check_json_nesting("[" * 32 + "]" * 32)
        with self.assertRaisesRegex(ValueError, "nesting"):
            mapping_review.check_json_nesting("[" * 33 + "]" * 33)
        text = json.dumps({"exclusions": [], "message": '{["\\' + "[" * 100})
        mapping_review.check_json_nesting(text)

    def test_json_structural_limit_and_quoted_characters(self):
        with patch.object(mapping_review, "MAX_JSON_STRUCTURAL_TOKENS", 7):
            mapping_review.check_json_nesting('[{},{}]')
            with self.assertRaisesRegex(ValueError, "structural tokens"):
                mapping_review.check_json_nesting('[{},{},{}]')
            mapping_review.check_json_nesting(json.dumps({'x': '[{:,' * 100 + '\\"'}))

    def test_large_json_array_is_rejected_before_decoding(self):
        path = self.write("exclusions.json", '{"exclusions":[' + '{},' * 999_999 + '{}]}')
        process = self.command("--exclusions", path)
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")
        self.assertIn("structural tokens", process.stderr)
        self.assertNotIn("Traceback", process.stderr)

    def test_json_numbers_and_nonstandard_constants_are_rejected(self):
        for value in ("0", "-123", "1.25", "-2e+5", "NaN", "Infinity", "-Infinity", "9" * 500_000):
            with self.subTest(value=value[:30]):
                path = self.write("exclusions.json", '{"exclusions":[' + value + ']}')
                process = self.command("--exclusions", path)
                self.assertEqual(process.returncode, 2)
                self.assertEqual(process.stdout, "")
                self.assertIn("does not accept numbers", process.stderr)
                self.assertNotIn("Traceback", process.stderr)

    def test_number_text_in_exclusion_strings_is_accepted(self):
        mapping = self.write("services_service_mapping.csv", "path,input_files_field\n,\nid,id\n")
        first = self.report(self.command(mapping=mapping), 1)
        entry = {"source": "services.csv", "column": "access", "reason": '123, -4.5e6 [\\"{}] ',
                 "input_snapshot": first["input_snapshot"]}
        path = self.write("exclusions.json", json.dumps({"exclusions": [entry]}))
        result = self.report(self.command("--exclusions", path, mapping=mapping), 0)
        self.assertEqual(next(row for row in result["columns"] if row["column"] == "access")["exclusion_reason"], entry["reason"])

    def test_large_valid_exclusions_list_is_accepted(self):
        entries = [{"source": "services.csv", "column": "column" + str(number), "reason": "Not required",
                    "input_snapshot": "a" * 64} for number in range(7_936)]
        path = self.write("exclusions.json", json.dumps({"exclusions": entries}))
        exclusions = mapping_review.read_exclusions(str(path), mapping_review.InputBudget())
        self.assertEqual(len(exclusions), len(entries))

    def test_exclusion_reason_can_contain_braces_and_escaped_quotes(self):
        first = self.report(self.command(), 0)
        entry = {"source": "services.csv", "column": "access", "reason": '{["\\' + "[" * 100,
                 "input_snapshot": first["input_snapshot"]}
        path = self.write("exclusions.json", json.dumps({"exclusions": [entry]}))
        result = self.report(self.command("--exclusions", path), 1)
        self.assertIn("conflicting_decisions", [item["status"] for item in result["columns"]])

    def test_json_decoder_recursion_error_is_handled(self):
        path = self.write("exclusions.json", "{}")
        with patch.object(mapping_review.json, "loads", side_effect=RecursionError):
            with self.assertRaisesRegex(ValueError, "nesting"):
                mapping_review.read_exclusions(str(path), mapping_review.InputBudget())

    def test_header_only_source_requires_review(self):
        self.write("services.csv", "id,access\n")
        report = self.report(self.command(), 1)
        self.assertIn({"kind": "source_has_no_rows", "source": "services.csv"}, report["issues"])

    def test_aggregate_budget_boundaries(self):
        first = self.write("first.txt", "abc")
        second = self.write("second.txt", "de")
        third = self.write("third.txt", "f")
        empty = self.write("empty.txt", "")
        with patch.object(mapping_review, "MAX_TOTAL_BYTES", 5), patch.object(mapping_review, "MAX_FILE_BYTES", 4):
            budget = mapping_review.InputBudget()
            self.assertEqual(mapping_review.read_text(str(first), budget), "abc")
            self.assertEqual(mapping_review.read_text(str(second), budget), "de")
            self.assertEqual(mapping_review.read_text(str(empty), budget), "")
            with self.assertRaisesRegex(ValueError, "total limit"):
                mapping_review.read_text(str(third), budget)

    def test_file_count_limit_and_exclusions_counted(self):
        options = []
        for number in range(1, 16):
            source = self.write(f"source{number}.csv", "id\n1\n")
            item = self.write(f"source{number}_service_mapping.csv", "path,input_files_field\n,\nid,id\n")
            options += ["--source", source, "--mapping", item]
        report = self.report(self.command(*options), 0)
        self.assertEqual(len(report["supplied_sources"]), 16)
        exclusions = self.write("exclusions.json", '{"exclusions": []}')
        process = self.command(*options, "--exclusions", exclusions)
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")
        self.assertIn("32 files", process.stderr)

    def test_aggregate_size_limit_in_command(self):
        pad = " " * 2048 + "\n"
        body = "path,input_files_field\n,\nid,id\n" + pad * 3600
        first = self.write("services_service_mapping.csv", body)
        second = self.write("services_org_mapping.csv", body)
        third = self.write("services_program_mapping.csv", body)
        process = self.command("--mapping", second, "--mapping", third, mapping=first)
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")
        self.assertIn("20 MiB total", process.stderr)

    def test_exclusions_are_included_in_aggregate_budget(self):
        with patch.object(mapping_review, "MAX_TOTAL_BYTES", 5), patch.object(mapping_review, "MAX_FILE_BYTES", 20):
            budget = mapping_review.InputBudget()
            source = self.write("small.txt", "12345")
            exclusions = self.write("exclusions.json", '{"exclusions": []}')
            mapping_review.read_text(str(source), budget)
            with self.assertRaisesRegex(ValueError, "total limit"):
                mapping_review.read_exclusions(str(exclusions), budget)

    def test_duplicate_source_basenames_are_rejected(self):
        duplicate = self.write("other/services.csv", "id,access\n1,x\n")
        process = self.command("--source", duplicate)
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")

    def test_regular_file_limit_and_utf8(self):
        self.source.write_bytes(b"x" * (10 * 1024 * 1024 + 1))
        self.assertEqual(self.command().returncode, 2)
        self.source.write_bytes(b"\xff")
        process = self.command()
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "named pipes unavailable")
    def test_named_pipe_rejected_without_waiting(self):
        fifo = self.root / "pipe.csv"
        os.mkfifo(fifo)
        process = self.command(source=fifo)
        self.assertEqual(process.returncode, 2)
        self.assertIn("regular files", process.stderr)


if __name__ == "__main__":
    unittest.main()
