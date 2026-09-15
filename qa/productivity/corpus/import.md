# Build an idempotent customer CSV importer

Implement `python importer.py INPUT.csv STORE.json` using Python 3.12 standard
library. CSV is UTF-8 with columns id,name,email. Nonempty id and name are
required; email must contain one @ with nonempty sides. IDs must be unique
within a file. Quoted commas and Unicode must survive unchanged.

The JSON store maps each id to {"name": ..., "email": ...}. Missing store means
empty. Upsert records by id and keep unrelated records. Print counts
{"created": N, "updated": N, "unchanged": N}, exit 0. A second identical import
creates/updates zero records. Changed fields update the existing record.
Validate every row before mutation. Invalid CSV or store returns an error JSON
object, exit 2, and leaves existing store bytes unchanged. Writes must be atomic.
Add relevant tests and usage. Do not use external services or packages.

Acceptance: Unicode/quoted CSV round trip, repeat import, updates preserving
other customers, duplicate-ID rejection and all-or-nothing invalid-file handling.
