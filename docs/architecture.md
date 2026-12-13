# Extending the register

## Data path

The CLI and worker orchestrate discovery, retrieval and replay. The dashboard uses Starlette, Jinja and local CSS. A separate frontend build is unnecessary. Filter values are bound SQL parameters. Search uses SQLite FTS5 trigrams for literal strings of three or more characters and substring matching for shorter terms.

1. The registry discovers country and source directories in `libs/scrapers/src/planning_scrapers`. The source ID and external application ID form the stable key. Two portals can share an authority by setting `authority` in the manifest. Cross-portal identity matching remains manual.
2. The worker records complete enumerations in `ops_discoveries` and queues jobs. Partial discovery never marks missing cases. Each observation is checked against the latest source hash. Unchanged checks still appear in `ops_checks`. A return to an earlier value creates another version.
3. The adapter validates a Pydantic source record. SQLite stores the emitted JSON Schema in `native_schemas` and original structured values in `native_versions`. Each valid source version commits before normalisation. A failed mapping preserves the source and leaves the published view intact.
4. The normaliser returns `planning_schemas.Application`. Common indexed fields, dates, consultations, published comments and related cases are stored alongside a complete canonical JSON snapshot. Unmapped source details remain in native history. Each snapshot records observation time separately from normalisation time.
5. Rebuilding publishes a complete mapping generation per application in one transaction. The current pointer selects a generation for both history and latest state. The changes feed excludes initial observations, identical canonical states and duplicate generations.

## Add an Idox source

```sh
uv run planning scrapers new --country england --id example_council --provider idox
```

Replace the placeholder URL and name in the generated manifest. Specify capability flags after inspecting the public register. Override the inherited model and methods in `scraper.py` for local differences. Add representative tests for open and decided cases, missing sections, pagination, comments, identity and field mappings. Enable the source only after checking live results.

For a different provider follow the Camden example. Implement `discover`, `fetch`, `identity` and `normalise` from the protocol in `libs/core`. Never perform network requests inside normalisation. No scraper imports the storage package.

## Change a schema

- For a new native shape, increment the manifest's `native_version`. Supply `legacy_models` keyed by old version and a compatible normaliser when the new model cannot parse retained records.
- For a mapping correction increment `normaliser_version` and replay. Reusing a version intentionally leaves published rows untouched.
- For changes to the common representation increment `SCHEMA_VERSION` in `libs/schemas`. Add a migration to the storage package if physical columns change. Run `uv run planning normalise --all --rebuild` and check the historical differences before distribution.

## Live smoke check

Use a fresh path and run `uv run planning --db data/smoke.sqlite scrape tower_hamlets --limit 2`. Compare the unique native application count against the live register total. Check the dashboard against all three Details tabs and the two Comments tabs. Run a forced refresh with the same limit and inspect the checks and versions. A zero error count alone does not establish complete coverage.
