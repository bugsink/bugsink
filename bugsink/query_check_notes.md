# Deferred query optimizations

These are known query costs we have deferred while putting the query checks in
place. Their exceptions do not mean the reports were false positives.

## K1: object-storage cleanup

`cleanup_objectstorage` checks the database separately for each stored object.
This maintenance command is not a priority for optimization. A future batched
scan must preserve the fresh check under the writer lock before deleting data,
so a concurrent upload cannot lose its contents.

## K2: artifact assemblies for multiple projects

`artifact_bundle_assemble` calls `get_or_create` for each requested project.
The lookup count therefore grows with the project list. A future change can
fetch existing assemblies together and create missing ones in bulk, preserving
assembly states and the existing write transaction.

## K3: authorization for multiple artifact projects

The same endpoint checks the token user's project-admin access separately for
each project. Those membership lookups can potentially be batched. Any change
must preserve project-admin and team-admin access, accepted membership, and the
requirement that the token may upload to every requested project.
