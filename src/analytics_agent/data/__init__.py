"""BigQuery access.

Executor requirements (from the SQL Guard security review, 2026-11-23):
- never set `default_dataset`: unqualified names must resolve only to the guard's CTEs;
- always bind @salt from settings, and @brands for restricted scopes;
- dry-run first and reject if `referenced_tables` is not a subset of the source tables
  (backstop for guard bugs);
- set `maximum_bytes_billed` and a server-side `job_timeout_ms` (CPU-heavy queries such as
  GENERATE_ARRAY cross joins are not bounded by bytes);
- never return raw BigQuery errors with internals to the user.
"""
