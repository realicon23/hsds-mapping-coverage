import csv
import hashlib
import hmac
import json
import random
import unittest
from dataclasses import asdict
from io import StringIO
from unittest.mock import patch

import coverage_review
from coverage_review import Exclusion, ParseBudget, read_mapping, read_source


TEST_KEY = bytes(range(32))


def input_snapshot(sources, mappings):
    return coverage_review.input_snapshot(sources, mappings, TEST_KEY)


def review(sources, mappings, exclusions=None):
    return coverage_review.review(sources, mappings, exclusions, snapshot_key=TEST_KEY)


class InputBudgetTests(unittest.TestCase):
    def test_record_budget_is_shared_across_sources_and_mappings(self):
        with patch.object(coverage_review, "MAX_CSV_RECORDS", 5):
            budget = ParseBudget()
            read_source("services.csv", "id\n1\n", budget)
            read_mapping("services_service_mapping.csv", "services.csv", "path,input_files_field\n,\nid,id\n", budget)
            self.assertEqual(budget.records, 5)
            with self.assertRaisesRegex(ValueError, "records"):
                read_source("other.csv", "id\n", budget)

    def test_field_budget_accepts_boundary_and_rejects_next_field(self):
        with patch.object(coverage_review, "MAX_CSV_FIELDS", 4):
            budget = ParseBudget()
            read_source("services.csv", "id,name\n1,A\n", budget)
            self.assertEqual(budget.fields, 4)
            with self.assertRaisesRegex(ValueError, "fields"):
                read_source("other.csv", "id\n", budget)

    def test_per_record_limit_applies_to_source_and_mapping_rows(self):
        with patch.object(coverage_review, "MAX_FIELDS_PER_RECORD", 2):
            read_source("services.csv", "id,name\n1,A\n")
            for text in ("id,name,extra\n", "id,name\n1,A,extra\n"):
                with self.subTest(text=text), self.assertRaisesRegex(ValueError, "record"):
                    read_source("services.csv", text)
            with self.assertRaisesRegex(ValueError, "record"):
                read_mapping("services_service_mapping.csv", "services.csv", "path,input_files_field\n,\nid,id,extra\n")

    def test_mapping_reference_limits_apply_across_files(self):
        with patch.object(coverage_review, "MAX_MAPPING_REFERENCES", 3), patch.object(coverage_review, "MAX_REFERENCES_PER_INSTRUCTION", 2):
            budget = ParseBudget()
            read_mapping("services_a_mapping.csv", "services.csv", "path,input_files_field\n,\nid,id;name\n", budget)
            read_mapping("services_b_mapping.csv", "services.csv", "path,input_files_field\n,\nid,id\n", budget)
            self.assertEqual(budget.references, 3)
            with self.assertRaisesRegex(ValueError, "100,000"):
                read_mapping("services_c_mapping.csv", "services.csv", "path,input_files_field\n,\nid,id\n", budget)
            with self.assertRaisesRegex(ValueError, "256 input"):
                read_mapping("services_c_mapping.csv", "services.csv", "path,input_files_field\n,\nid,id;;name\n")

    def test_destination_component_limit(self):
        with patch.object(coverage_review, "MAX_DESTINATION_COMPONENTS", 2):
            read_mapping("services_a_mapping.csv", "services.csv", "path,input_files_field\n,\na.b,id\n")
            with self.assertRaisesRegex(ValueError, "path components"):
                read_mapping("services_a_mapping.csv", "services.csv", "path,input_files_field\n,\na.b.c,id\n")

    def test_total_destination_components_are_shared_across_mappings(self):
        with patch.object(coverage_review, "MAX_TOTAL_DESTINATION_COMPONENTS", 5):
            budget = ParseBudget()
            read_mapping("services_a_mapping.csv", "services.csv", "path,input_files_field\n,\na.b.c,id\n", budget)
            read_mapping("services_b_mapping.csv", "services.csv", "path,input_files_field\n,\nd.e,id\n", budget)
            self.assertEqual(budget.destination_components, 5)
            with self.assertRaisesRegex(ValueError, "100,000 destination"):
                read_mapping("services_c_mapping.csv", "services.csv", "path,input_files_field\n,\nf,id\n", budget)

    def test_csv_precheck_matches_standard_reader_for_fictional_records(self):
        randomiser = random.Random(2026)
        alphabet = 'ab,\r\n" '
        for _ in range(500):
            rows = [["".join(randomiser.choice(alphabet) for _ in range(randomiser.randrange(12)))
                     for _ in range(randomiser.randrange(4))] for _ in range(randomiser.randrange(1, 6))]
            output = StringIO(newline="")
            csv.writer(output, lineterminator="\r\n").writerows(rows)
            text = output.getvalue()
            expected = list(csv.reader(StringIO(text, newline=""), strict=True))
            with patch.object(coverage_review, "MAX_FIELDS_PER_RECORD", 3):
                actual = list(csv.reader(coverage_review.bounded_csv_lines(text), strict=True))
            self.assertEqual(actual, expected, repr(text))

    def test_csv_precheck_handles_quoted_newlines_and_escaped_quotes(self):
        text = '"a,one\r\nline","say ""hello""",z\r\n1,2,3\r\n'
        with patch.object(coverage_review, "MAX_FIELDS_PER_RECORD", 3):
            source = read_source("services.csv", text)
            self.assertEqual(source.columns, ("a,one\r\nline", 'say "hello"', "z"))
            self.assertEqual(len(source.rows), 1)
            with self.assertRaisesRegex(ValueError, "CSV record"):
                read_source("services.csv", text + '"quoted,\nfield",2,3,4\n')

    def test_precheck_rejects_wide_line_before_yielding_it(self):
        lines = coverage_review.bounded_csv_lines("," * 2_000_000 + "\n")
        with self.assertRaisesRegex(ValueError, "CSV record"):
            next(lines)

    def test_invalid_quoted_csv_is_still_rejected(self):
        for text in ('id,name\n1,"unfinished\n', 'id,name\n1,"bad"text\n'):
            with self.subTest(text=text), self.assertRaises(csv.Error):
                read_source("services.csv", text)

    def test_snapshot_uses_keyed_previous_serialisation(self):
        source = read_source("services.csv", "id,access\n1,Caf\u00e9\n")
        item = read_mapping("services_service_mapping.csv", "services.csv", "path,input_files_field\n,\nid,id\n")
        payload = {"sources": [asdict(source)], "mappings": [asdict(item)]}
        old = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        self.assertEqual(input_snapshot([source], [item]), hmac.new(TEST_KEY, old.encode("utf-8"), hashlib.sha256).hexdigest())
        self.assertNotEqual(input_snapshot([source], [item]), hashlib.sha256(old.encode("utf-8")).hexdigest())

    def test_snapshot_matches_old_serialisation_for_multiple_mappings(self):
        source = read_source("services.csv", 'id,note\n1,"first\nsecond"\n')
        mappings = [read_mapping("services_org_mapping.csv", "services.csv", "path,input_files_field\n,\n,id\n"),
                    read_mapping("services_service_mapping.csv", "services.csv", "path,input_files_field,split,strip,transform\n,\nid,id;note,,,custom\n")]
        payload = {"sources": [asdict(source)], "mappings": [asdict(item) for item in sorted(mappings, key=lambda item: item.name)]}
        old = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        self.assertEqual(input_snapshot([source], mappings), hmac.new(TEST_KEY, old.encode("utf-8"), hashlib.sha256).hexdigest())

    def test_snapshot_requires_a_32_byte_key_and_changes_with_key(self):
        source = read_source("services.csv", "id\n1\n")
        for key in (b"", b"x" * 31, b"x" * 33, "x" * 32):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "32 bytes"):
                coverage_review.input_snapshot([source], [], key)
        first = coverage_review.input_snapshot([source], [], TEST_KEY)
        self.assertNotEqual(first, coverage_review.input_snapshot([source], [], bytes(reversed(TEST_KEY))))


def mapping(name, lines, source="services.csv", filter_row=","):
    name = source[:-4] + "_" + name[:-4] + "_mapping.csv"
    return read_mapping(name, source, "path,input_files_field,split,strip,transform\n" + filter_row + "\n" + lines)


class CoverageReviewTests(unittest.TestCase):
    def setUp(self):
        self.source = read_source(
            "services.csv",
            "id,appointment_rule,internal_notes,service_status,telephone,mobile\n"
            "s1,Appointment required,Old note,active,123,456\n"
            "s2,Booking required,Another note,inactive,789,012\n",
        )

    def column(self, report, name):
        return next(item for item in report["columns"] if item["column"] == name)

    def test_unmapped_column_needs_review(self):
        result = review([self.source], [mapping("a.csv", "id,id\n")])
        self.assertEqual(self.column(result, "appointment_rule")["status"], "needs_review")
        self.assertNotIn("Appointment required", repr(result))

    def test_reviewed_exclusion_with_reason(self):
        exclusion = Exclusion("Not required", input_snapshot([self.source], []))
        result = review([self.source], [], {("services.csv", "internal_notes"): exclusion})
        self.assertEqual(self.column(result, "internal_notes")["status"], "exclusion_recorded")
        self.assertEqual(self.column(result, "internal_notes")["exclusion_reason"], "Not required")

    def test_exclusion_conflicts_with_mapping(self):
        mappings = [mapping("a.csv", "application_process,appointment_rule\n")]
        result = review([self.source], mappings, {("services.csv", "appointment_rule"): Exclusion("Excluded", input_snapshot([self.source], mappings))})
        self.assertEqual(self.column(result, "appointment_rule")["status"], "conflicting_decisions")

    def test_new_column_needs_review(self):
        result = review([self.source], [], {("services.csv", "internal_notes"): Exclusion("Excluded", input_snapshot([self.source], []))})
        self.assertEqual(self.column(result, "mobile")["status"], "needs_review")

    def test_filter_and_output(self):
        result = review([self.source], [mapping("a.csv", "status,service_status\n", filter_row="service_status,active")])
        item = self.column(result, "service_status")
        self.assertEqual(item["status"], "referenced")
        self.assertEqual({ref["kind"] for ref in item["references"]}, {"output", "filter"})
        self.assertEqual(result["issues"], [])

    def test_filter_only(self):
        result = review([self.source], [mapping("a.csv", "id,id\n", filter_row="service_status,active")])
        self.assertEqual(self.column(result, "service_status")["status"], "used_for_filtering")

    def test_missing_filter_column(self):
        result = review([self.source], [mapping("a.csv", "id,id\n", filter_row="missing,active")])
        self.assertEqual(result["issues"][0]["kind"], "missing_filter_column")

    def test_filter_without_matches(self):
        result = review([self.source], [mapping("a.csv", "id,id\n", filter_row="service_status,closed")])
        self.assertEqual(result["issues"][0]["kind"], "filter_matches_no_rows")

    def test_multiple_mapping_files(self):
        result = review([self.source], [mapping("a.csv", "phones[].number,telephone\n"), mapping("b.csv", "contact_number,telephone\n")])
        refs = self.column(result, "telephone")["references"]
        self.assertEqual({ref["mapping"] for ref in refs}, {"services_a_mapping.csv", "services_b_mapping.csv"})

    def test_multiple_destinations_in_one_mapping(self):
        result = review([self.source], [mapping("a.csv", "phones[].number,telephone\ncontact_number,telephone\n")])
        refs = self.column(result, "telephone")["references"]
        self.assertEqual({ref["destination"] for ref in refs}, {"phones[].number", "contact_number"})

    def test_multiple_columns_for_one_destination(self):
        result = review([self.source], [mapping("a.csv", "phones[].number,telephone;mobile\n")])
        for name in ("telephone", "mobile"):
            self.assertEqual(self.column(result, name)["references"][0]["destination"], "phones[].number")

    def test_missing_mapping_column_is_not_guessed(self):
        result = review([self.source], [mapping("a.csv", "phones[].number,phone\n")])
        self.assertEqual(result["issues"][0]["kind"], "missing_mapping_column")
        self.assertEqual(self.column(result, "telephone")["status"], "needs_review")

    def test_custom_transform_dependencies_are_unknown(self):
        result = review([self.source], [mapping("a.csv", "name,id,,,custom_function\n")])
        self.assertEqual(result["additional_custom_dependencies_unknown"], ["services.csv"])

    def test_malformed_source_and_exclusions_rejected(self):
        for text in ("id,id\na,b\n", "id,name\na\n", "id, name\na,b\n"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                read_source("bad.csv", text)
        with self.assertRaises(ValueError):
            review([self.source], [], {("services.csv", "internal_notes"): Exclusion(" ", input_snapshot([self.source], []))})
        with self.assertRaises(ValueError):
            review([self.source], [], {("services.csv", "unknown"): Exclusion("Reason", input_snapshot([self.source], []))})
        with self.assertRaises(ValueError):
            read_mapping("services_service_mapping.csv", "services.csv", "input_files_field,path\n,\nid,id\n")
        with self.assertRaises(ValueError):
            mapping("bad.csv", "id,id\n", filter_row="service_status,")

    def test_excluded_filter_column_is_a_conflict(self):
        item = mapping("a.csv", "id,id\n", filter_row="service_status,active")
        result = review([self.source], [item], {("services.csv", "service_status"): Exclusion("Not needed", input_snapshot([self.source], [item]))})
        self.assertEqual(self.column(result, "service_status")["status"], "conflicting_decisions")

    def test_same_column_in_different_sources_is_not_combined(self):
        other = read_source("other.csv", "id,telephone\ns3,456\n")
        item = mapping("a.csv", "phones[].number,telephone\n")
        result = review([self.source, other], [item])
        rows = [row for row in result["columns"] if row["column"] == "telephone"]
        self.assertEqual({row["source"]: row["status"] for row in rows}, {"services.csv": "referenced", "other.csv": "needs_review"})

    def test_missing_source_and_duplicate_mapping_names(self):
        other = mapping("a.csv", "id,id\n", source="missing.csv")
        self.assertIn("missing_source", [issue["kind"] for issue in review([self.source], [other])["issues"]])
        with self.assertRaises(ValueError):
            review([self.source], [other, other])

    def test_fictional_omission_fixture(self):
        source = read_source("services.csv", "id,name,eligibility,access\nsvc-1,Community advice,Adults aged 18 and over,Appointment required\n")
        item = mapping("a.csv", "id,id\nname,name\neligibility_description,eligibility\n")
        result = review([source], [item])
        self.assertEqual(self.column(result, "access")["status"], "needs_review")

    def test_changed_source_invalidates_exclusion(self):
        original = read_source("services.csv", "id,access\n1,Staff parking\n")
        changed = read_source("services.csv", "id,access\n1,Appointment required\n")
        exclusion = Exclusion("Excluded", input_snapshot([original], []))
        result = review([changed], [], {("services.csv", "access"): exclusion})
        self.assertEqual(self.column(result, "access")["status"], "needs_review")
        self.assertIn("stale_exclusion", [issue["kind"] for issue in result["issues"]])

    def test_changed_mapping_invalidates_exclusion(self):
        initial = mapping("a.csv", "id,id\n")
        changed = mapping("a.csv", "id,id\nname,telephone\n")
        exclusion = Exclusion("Excluded", input_snapshot([self.source], [initial]))
        result = review([self.source], [changed], {("services.csv", "internal_notes"): exclusion})
        self.assertEqual(self.column(result, "internal_notes")["status"], "needs_review")
        self.assertIn("stale_exclusion", [issue["kind"] for issue in result["issues"]])

    def test_snapshot_order_does_not_change_identity(self):
        a = mapping("a.csv", "id,id\n")
        b = mapping("b.csv", "name,telephone\n")
        self.assertEqual(input_snapshot([self.source], [a, b]), input_snapshot([self.source], [b, a]))

    def test_conflicting_destination_marks_mapping_invalid(self):
        for lines in ("name,id\nname,telephone\n", "name,id\nname.first,telephone\n", "locations[].name,id\nlocations.name,telephone\n"):
            with self.subTest(lines=lines):
                result = review([self.source], [mapping("a.csv", lines)])
                self.assertIn("conflicting_destination", [issue["kind"] for issue in result["issues"]])
                self.assertEqual(self.column(result, "id")["status"], "needs_review")
                self.assertFalse(self.column(result, "id")["references"][0]["declared_checks_passed"])

    def test_missing_mapping_reference_invalidates_other_references(self):
        result = review([self.source], [mapping("a.csv", "name,id\nphones[].number,phone\n")])
        self.assertIn("missing_mapping_column", [issue["kind"] for issue in result["issues"]])
        self.assertEqual(self.column(result, "id")["status"], "needs_review")

    def test_mapping_must_match_source_filename(self):
        with self.assertRaises(ValueError):
            read_mapping("other_service_mapping.csv", "services.csv", "path,input_files_field\n,\nid,id\n")

    def test_scope_and_missing_mapping_reported(self):
        result = review([self.source], [])
        self.assertEqual(result["supplied_sources"], ["services.csv"])
        self.assertEqual(result["supplied_mappings"], [])
        self.assertEqual(result["scope"], "listed source and mapping files")
        self.assertIn("no_mapping_supplied", [issue["kind"] for issue in result["issues"]])

    def test_header_only_source_is_reported(self):
        source = read_source("services.csv", "id,access\n")
        item = mapping("a.csv", "id,id\napplication_process,access\n")
        result = review([source], [item])
        self.assertIn({"kind": "source_has_no_rows", "source": "services.csv"}, result["issues"])

    def test_populated_source_has_no_empty_source_finding(self):
        item = mapping("a.csv", "id,id\n")
        result = review([self.source], [item])
        self.assertNotIn("source_has_no_rows", [issue["kind"] for issue in result["issues"]])

    def test_custom_transformation_is_not_declared_valid(self):
        item = mapping("a.csv", "name,id,,,unknown_function\n")
        result = review([self.source], [item])
        reference = self.column(result, "id")["references"][0]
        self.assertNotIn("mapping_valid", reference)
        self.assertTrue(reference["declared_checks_passed"])
        checks = result["mapping_checks"][0]
        self.assertEqual(checks["hsds_schema"], "not_checked")
        self.assertEqual(checks["custom_transform_execution"], "not_checked")
        self.assertEqual(checks["transformation_execution"], "not_checked")
        self.assertEqual(result["additional_custom_dependencies_unknown"], ["services.csv"])

    def test_incomplete_rows_include_mapping_and_logical_csv_row(self):
        item = mapping("a.csv", "name,id\n,telephone\ncontact,\"\"\nnotes,,strip,,\n")
        result = review([self.source], [item])
        issues = [issue for issue in result["issues"] if issue["kind"] == "incomplete_mapping_row"]
        self.assertEqual(issues, [
            {"kind": "incomplete_mapping_row", "mapping": item.name, "csv_record_number": 4, "problem": "missing_destination"},
            {"kind": "incomplete_mapping_row", "mapping": item.name, "csv_record_number": 6, "problem": "missing_input"},
        ])
        self.assertEqual(result["mapping_checks"][0]["incomplete_rows"], 2)
        self.assertFalse(self.column(result, "id")["references"][0]["declared_checks_passed"])

    def test_ignored_template_descriptions_and_blank_rows(self):
        text = "path,input_files_field,split,strip,description\n,,,,\nname,id,,,Identifier\nnotes,,,,Optional description\n,,,,Section note\n,,,,\n"
        item = read_mapping("services_service_mapping.csv", "services.csv", text)
        self.assertEqual(item.incomplete_rows, ())
        self.assertEqual(len(item.instructions), 1)

    def test_incomplete_semicolon_list_and_transform_without_input(self):
        item = mapping("a.csv", "name,;;;\nnotes,,,,some_function\n")
        self.assertEqual(item.incomplete_rows, ((3, "missing_input"), (4, "missing_input")))

    def test_unmapped_source_exclusion_and_snapshot_explanations(self):
        exclusion = Exclusion("No longer needed", input_snapshot([self.source], []))
        result = review([self.source], [], {("services.csv", "internal_notes"): exclusion})
        self.assertEqual(self.column(result, "internal_notes")["status"], "exclusion_recorded")
        self.assertEqual(result["snapshot_purpose"], "input change detection")

    def test_missing_source_leaves_checks_unknown(self):
        item = mapping("a.csv", "id,id\n", source="missing.csv")
        checks = review([self.source], [item])["mapping_checks"][0]
        self.assertFalse(checks["source_supplied"])
        self.assertEqual(checks["source_columns"], "not_checked")
        self.assertEqual(checks["hsds_schema"], "not_checked")

    def test_quoted_newline_row_number_is_logical_record(self):
        item = mapping("a.csv", 'name,"id\nwith newline"\n,telephone\n')
        self.assertEqual(item.incomplete_rows, ((4, "missing_destination"),))
        result = review([self.source], [item])
        issue = next(issue for issue in result["issues"] if issue["kind"] == "incomplete_mapping_row")
        self.assertEqual(issue["csv_record_number"], 4)
        self.assertNotIn("row", issue)

    def test_zero_filter_result_does_not_claim_execution(self):
        item = mapping("a.csv", "name,id\n", filter_row="service_status,closed")
        result = review([self.source], [item])
        self.assertIn("filter_matches_no_rows", [issue["kind"] for issue in result["issues"]])
        self.assertEqual(result["mapping_checks"][0]["transformation_execution"], "not_checked")

    def test_dotted_output_source_requires_review(self):
        source = read_source("services.csv", "id,customer.city\n1,Hull\n")
        item = mapping("a.csv", "name,customer.city\n")
        result = review([source], [item])
        self.assertEqual(self.column(result, "customer.city")["status"], "needs_review")
        self.assertEqual(result["mapping_checks"][0]["source_paths"], "requires_review")
        self.assertEqual(result["issues"], [{"kind": "source_path_requires_review", "mapping": item.name, "column": "customer.city", "use": "output"}])

    def test_dotted_filter_match_is_not_assumed(self):
        source = read_source("services.csv", "id,customer.city\n1,Hull\n")
        item = mapping("a.csv", "name,id\n", filter_row="customer.city,Hull")
        result = review([source], [item])
        self.assertEqual(result["mapping_checks"][0]["filter_match"], "not_checked")
        self.assertEqual(self.column(result, "customer.city")["status"], "needs_review")
        self.assertEqual(result["issues"], [{"kind": "source_path_requires_review", "mapping": item.name, "column": "customer.city", "use": "filter"}])

    def test_dotted_missing_source_reports_both_issues(self):
        result = review([self.source], [mapping("a.csv", "name,customer.city\n")])
        self.assertEqual({item["kind"] for item in result["issues"]}, {"missing_mapping_column", "source_path_requires_review"})

    def test_separate_valid_mapping_still_reports_its_reference(self):
        source = read_source("services.csv", "id,customer.city\n1,Hull\n")
        valid = mapping("a.csv", "name,id\n")
        ambiguous = mapping("b.csv", "name,customer.city\n")
        result = review([source], [valid, ambiguous])
        self.assertEqual(self.column(result, "id")["status"], "referenced")
        self.assertEqual(self.column(result, "customer.city")["status"], "needs_review")

    def test_empty_template_is_explicit(self):
        item = mapping("a.csv", "name,\n")
        result = review([self.source], [item])
        self.assertIn({"kind": "no_instructions_supplied", "mapping": item.name}, result["issues"])
        self.assertEqual(result["mapping_checks"][0]["source_columns"], "not_applicable")
        self.assertEqual(result["mapping_checks"][0]["destination_conflicts"], "not_applicable")

    def test_filter_without_output_instructions_is_explicit(self):
        item = mapping("a.csv", "name,\n", filter_row="service_status,active")
        result = review([self.source], [item])
        self.assertIn({"kind": "no_instructions_supplied", "mapping": item.name}, result["issues"])
        self.assertEqual(result["mapping_checks"][0]["filter_match"], "match_found")
        self.assertEqual(self.column(result, "service_status")["status"], "needs_review")

    def test_non_dotted_filter_results_are_distinct(self):
        matched = review([self.source], [mapping("a.csv", "name,id\n", filter_row="service_status,active")])
        missed = review([self.source], [mapping("a.csv", "name,id\n", filter_row="service_status,closed")])
        missing = review([self.source], [mapping("a.csv", "name,id\n", filter_row="unknown,closed")])
        self.assertEqual(matched["mapping_checks"][0]["filter_match"], "match_found")
        self.assertEqual(missed["mapping_checks"][0]["filter_match"], "no_match_found")
        self.assertEqual(missing["mapping_checks"][0]["filter_match"], "not_checked")

    def test_dotted_source_filename_requires_review(self):
        source = read_source("services.archive.csv", "id,status\n1,active\n")
        item = mapping("a.csv", "name,id\n", source=source.name, filter_row="status,active")
        result = review([source], [item])
        self.assertEqual(self.column(result, "id")["status"], "needs_review")
        self.assertEqual(result["mapping_checks"][0]["filter_match"], "not_checked")
        self.assertIn({"kind": "source_path_requires_review", "mapping": item.name,
                       "source": source.name, "use": "source_file"}, result["issues"])

    def test_dotted_filename_without_references_needs_no_path_check(self):
        source = read_source("services.archive.csv", "id\n1\n")
        item = mapping("a.csv", "name,\n", source=source.name)
        result = review([source], [item])
        self.assertEqual(result["mapping_checks"][0]["source_paths"], "not_applicable")
        self.assertEqual(result["issues"], [{"kind": "no_instructions_supplied", "mapping": item.name}])

    def test_wildcard_output_columns_require_review(self):
        for column in ("*", "**", "plan*name"):
            with self.subTest(column=column):
                source = read_source("services.csv", f"id,{column}\n1,active\n")
                item = mapping("a.csv", f"name,{column}\n")
                result = review([source], [item])
                self.assertEqual(self.column(result, column)["status"], "needs_review")
                self.assertFalse(self.column(result, column)["references"][0]["declared_checks_passed"])
                self.assertEqual(result["mapping_checks"][0]["source_paths"], "requires_review")
                self.assertIn({"kind": "source_path_requires_review", "mapping": item.name,
                               "column": column, "use": "output"}, result["issues"])

    def test_wildcard_filter_is_not_compared_as_literal(self):
        for column in ("*", "**", "plan*name"):
            with self.subTest(column=column):
                source = read_source("services.csv", f"id,{column}\n1,active\n")
                item = mapping("a.csv", "name,id\n", filter_row=f"{column},active")
                result = review([source], [item])
                self.assertEqual(result["mapping_checks"][0]["filter_match"], "not_checked")
                self.assertEqual(self.column(result, column)["status"], "needs_review")
                self.assertNotIn("filter_matches_no_rows", [issue["kind"] for issue in result["issues"]])

    def test_wildcard_source_filename_requires_review(self):
        for name in ("*.csv", "**.csv", "archive*2026.csv"):
            with self.subTest(name=name):
                source = read_source(name, "id,status\n1,active\n")
                item = mapping("a.csv", "name,id\n", source=name, filter_row="status,active")
                result = review([source], [item])
                self.assertEqual(self.column(result, "id")["status"], "needs_review")
                self.assertEqual(result["mapping_checks"][0]["filter_match"], "not_checked")
                self.assertIn({"kind": "source_path_requires_review", "mapping": item.name,
                               "source": name, "use": "source_file"}, result["issues"])

    def test_wildcard_filename_without_references(self):
        source = read_source("*.csv", "id\n1\n")
        item = mapping("a.csv", "name,\n", source=source.name)
        result = review([source], [item])
        self.assertEqual(result["mapping_checks"][0]["source_paths"], "not_applicable")
        self.assertEqual(result["issues"], [{"kind": "no_instructions_supplied", "mapping": item.name}])

    def test_mixed_source_columns_keep_declarations_without_clearing(self):
        source = read_source("services.csv", "id,*,status\n1,active,open\n")
        item = mapping("a.csv", "name,id;*\n", filter_row="status,open")
        result = review([source], [item])
        self.assertEqual(self.column(result, "id")["status"], "needs_review")
        self.assertEqual(self.column(result, "*")["status"], "needs_review")
        self.assertEqual(result["mapping_checks"][0]["filter_match"], "match_found")

    def test_ordinary_names_and_filenames_remain_checked(self):
        item = mapping("a.csv", "name,id\n", filter_row="service_status,active")
        result = review([self.source], [item])
        self.assertEqual(result["mapping_checks"][0]["source_paths"], "no_full_stops_or_asterisks_found")
        self.assertEqual(self.column(result, "id")["status"], "referenced")


if __name__ == "__main__":
    unittest.main()
