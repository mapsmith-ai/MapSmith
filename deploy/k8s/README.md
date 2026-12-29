# Kubernetes deployment boundary

`deployment.yaml` is the single-replica Streamable HTTP example. Its
`ReadWriteOnce` workspace is suitable for synchronous execution on one node.

Do **not** add workers or scale that manifest to multiple nodes and call it a
supported durable deployment. Durable execution requires all of the following:

- an external, migrated PostgreSQL database reachable by API and workers;
- one workspace mounted at the **same absolute path** in every API and worker;
- a filesystem that supports create-only hard links across that shared mount;
- a migration one-shot completed before API and workers start;
- additionally, for a multi-node deployment, a shared filesystem whose semantics
  have been tested with the crash and concurrent-publication suite, not merely a
  volume advertised as RWX.

The current RWO example proves none of those properties for multi-node use.
An object-storage adapter is not implemented. Configure durable mode only after
the shared-filesystem requirement is actually satisfied:

```text
MAPSMITH_DURABLE_JOBS=1
DATABASE_URL=postgresql://…
MAPSMITH_WORKSPACE=/data
```

The HTTP endpoint still has no authentication. Keep it on a trusted network and
read [`SECURITY.md`](../../SECURITY.md) before exposing it.
