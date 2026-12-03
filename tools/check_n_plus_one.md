# Static N+1 checks

Run this on demand, for example when reviewing a change:

```sh
python tools/check_n_plus_one.py
python tools/check_n_plus_one.py files/views.py tags/search.py
```

This is an experimental source check. It uses Python's standard library and
reads tracked Python files without importing the application or opening a database.
Tests, migrations, the retired admin, tools and the copied `sentry` code are excluded.
File arguments restrict reports; helpers elsewhere are still indexed.

It reports loops containing ORM reads that depend on the loop item, including
comprehensions and calls through up to two named helpers. Reports include the
loop location, query location and helper call chain. `--helper-depth=0` checks
only direct queries; `--json` produces structured output. Exit codes are 0 for
no reports, 1 for review candidates and 2 for invalid arguments or syntax.

## GitHub Actions

The Linters workflow runs the checker and its own tests on every CI run.
No dependencies or database are needed. It scans the whole repository because
changes to helpers can affect loops in other files.

Source reports currently produce a warning, while checker errors and failing
self-tests fail the job. Existing diagnostic, retention and deliberate batching
reports still need to be accounted for before source reports can block PRs.
The step log includes locations and helper call chains for review.

## What a report means

A report is a starting point for review. Batching, maintenance commands and
small fixed loops can deliberately repeat queries. Existing `ignore_query_checks`
and `query_location_limit` annotations are respected. Separately checked batch
scopes stop counts being combined across batches; per-item queries inside those
scopes are still reported.

The check distinguishes query execution from building a lazy queryset, and
materialized lists from unevaluated querysets. It does not model every branch or
Django queryset cache, so some evaluations may reuse results rather than execute
SQL. Confirm the cost before changing code or adding an exception.

## What it misses

This version requires a model manager or queryset it can identify from source.
It does not infer relation or deferred-field loads, inspect templates, resolve
arbitrary object methods or dynamic model factories, or follow every assignment
and mutation. It skips while loops and queries unrelated to the loop item.
Missing a report does not establish that the code has constant query cost.

Keep the automatic runtime checks: they see actual queries, including implicit
loads. Source checks also see paths that tests never execute with multiple rows.
Neither establishes that an optimization is worthwhile.

The checker's own tests run without Django:

```sh
python -m unittest discover -s tools -p 'test_check_n_plus_one.py'
```
