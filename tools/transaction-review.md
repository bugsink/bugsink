# Cross-transaction state

Bugsink serializes writers with `immediate_atomic`: write transactions run one
after another. Inside a write transaction, we can reason without another writer
changing the database underneath us. Facts read in an earlier transaction have
no such protection: another writer may have changed them before ours begins.

When reviewing a PR, look for database state carried from one transaction into
another. This includes model instances, query results and decisions based on
them. A single query outside an explicit transaction also counts as a transaction.

## Assessing a crossing

First check that the operation has the right transaction around it. Dependent
reads belong in one read transaction; a missing boundary may be a simple fix.

Follow the state from where it is read to where it is used. Ask what another
writer could change between those points, whether the later transaction checks
again, and what would go wrong if it does not.

For example, fetching a model before taking the writer lock and saving it inside
the lock can overwrite another writer's changes, including fields absent from
the submitted form. Locking only the save does not prevent that.

Middleware loads `request.user` before the view's transaction. Its `save()` is
disabled, including when a form tries to save it. For writes, fetch a fresh User
inside `immediate_atomic` before binding the form or applying changes.

A useful finding explains that sequence and its concrete, negative consequence.
Merely identifying a crossing is not enough.

## Deciding whether it matters

Consider practical relevance. Each of these weighs against pursuing a finding:

- It affects a diagnostic tool rather than ordinary application use.
- It affects a fallback rather than the normal path.
- It requires a secondary execution mode, such as eager task execution.
- There is no concurrent work to block or race with.

These factors can add up, but each matters individually.

## Recording the decision

For a non-obvious accepted crossing, explain why it is acceptable beside the
operation that raises the concern. Do not comment on trivial possibilities.

Use tests where they meaningfully protect the fix; a straightforward missing
transaction does not automatically warrant a race test.

## Running the tool on demand

You can run the static scan on demand, for example when reviewing a PR, to find
starting points for the review described above. From the repository root:

```sh
python tools/check_transaction_boundaries.py --base origin/main
```

This scans whole Python files changed since the branch split from `origin/main`,
including uncommitted changes and untracked files. Use the actual target branch
if it differs. For a focused scan, pass file or directory paths instead of
`--base`; with no arguments it scans the repository.

The tool looks for model lookups before `immediate_atomic` followed by `.save()`
inside it. It also follows objects passed to a form's `instance=` or a serializer,
including objects supplied by a caller. A refetch or `refresh_from_db()` inside
the transaction can remove a candidate. Output shows the save and the earlier
read or binding; use the sections above to decide whether there is a problem.
Candidates do not cause a nonzero exit status.

This is a small syntactic experiment, not a transaction checker. It does not
follow calls into helpers, resolve import aliases, or trace arbitrary data flow.
It misses scalar decisions, bulk writes, lazy querysets and objects received as
arguments unless locally bound to a form or serializer. It skips functions with
write-transaction decorators, tests, migrations, vendored Sentry and Django admin.
Branches are treated conservatively; aliases of a refreshed object may still
produce candidates. No output does not establish that the code is safe. Review
other uses of earlier database state yourself, following calls where needed.

To compare against historical code without changing your checkout, use
`--revision REF` with optional paths. The original messaging-service PATCH and
its fix provide a useful real-world check of the experiment:

```sh
python tools/check_transaction_boundaries.py --revision 5975a9a3^ alerts/api_views.py
python tools/check_transaction_boundaries.py alerts/api_views.py
```

Run the tool's tests with:

```sh
python -m unittest discover -s tools -p 'test_check_transaction_boundaries.py'
```
