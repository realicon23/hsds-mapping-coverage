# Mapping Coverage Review

Check how CSV columns are used in [Stevens Blueprint's HSDS Transformer](https://github.com/stevensblueprint/hsds-transformer) mappings, from output fields to filters. Find columns that need review and record reasons for intentional exclusions. The mapping checks target revision `6486294a7aac8fbce1bb4e021fe6e810c1f335df`.

## Requirements

Python 3.9 or later. The project uses the Python standard library.

## Run the example

Create a private snapshot key outside the project directory:

```sh
python3 -B -m snapshot_key "$HOME/.mapping-coverage-review.key"
```

Keep the key private and back it up securely. The command creates a new file and will refuse to replace an existing one. On POSIX systems, the review command requires a key file with no group or other permissions. Use the same key for reports and exclusions that belong together.

Run the fictional example from the project directory:

```sh
python3 -B -m mapping_review \
  --source examples/services.csv \
  --mapping examples/services_service_mapping.csv \
  --snapshot-key-file "$HOME/.mapping-coverage-review.key"
```

The command writes a JSON report to standard output. In the example, `id` and `name` are referenced by the mapping. `eligibility` has the status `needs_review` because the mapping does not refer to it.

Repeat `--source` and `--mapping` for more files. A mapping filename follows `source_entity_mapping.csv`; for example, `services_service_mapping.csv` refers to `services.csv`.

## Exclusions

An exclusion records a decision that a source column does not need a mapping. Run a review first, then use its `input_snapshot` in an exclusions JSON file:

```json
{
  "exclusions": [
    {
      "source": "services.csv",
      "column": "eligibility",
      "reason": "Not required for this export",
      "input_snapshot": "<input_snapshot from the report>"
    }
  ]
}
```

Pass the file with `--exclusions exclusions.json`. A changed input or key makes the decision stale and returns the column for review. Snapshots track input changes; they do not identify a reviewer.

## Report

The `columns` list contains each source column, its status, and its mapping references. The `issues` list describes findings such as missing columns or conflicting destinations. `mapping_checks` gives the result of individual checks. Custom transformations can depend on additional columns, so the report flags them for review.

The tool checks declared references and compares ordinary filter values with source rows. HSDS schema validation and transformation execution require separate checks. Reports contain column names, mapping paths, and exclusion reasons, so protect them as appropriate for the data.

For a completed report, exit status `0` means no review findings and `1` means review is required. Invalid input returns `2`. Run `python3 -B -m mapping_review --help` for input limits.

## Tests

```sh
python3 -B -m unittest discover
```
