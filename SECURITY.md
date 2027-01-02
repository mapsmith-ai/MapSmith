# Security policy

> Published advisories:
> [GHSA-36xg-cr27-6r4m](https://github.com/mapsmith-ai/MapSmith/security/advisories/GHSA-36xg-cr27-6r4m) — a dataset in GeoJSON, GML, FlatGeobuf and other GDAL formats could make PROJ open files outside the workspace and network shares. Affects >= 0.2.0 < 0.10.1, fixed in 0.10.1.
> [GHSA-3wvg-2qh8-8gg6](https://github.com/mapsmith-ai/MapSmith/security/advisories/GHSA-3wvg-2qh8-8gg6) — a coordinate reference system could make PROJ read files outside the workspace and open network shares, in the tools and in `run_sql`. Affects >= 0.2.0 < 0.10.0, fixed in 0.10.0.
> [GHSA-g95f-6vxv-mgv7](https://github.com/mapsmith-ai/MapSmith/security/advisories/GHSA-g95f-6vxv-mgv7) — `run_sql` could install and load arbitrary DuckDB extensions, disclosing host credentials. Affects >= 0.1.0 < 0.4.0, fixed in 0.4.0.
> [GHSA-3rcc-xpw3-r4xh](https://github.com/mapsmith-ai/MapSmith/security/advisories/GHSA-3rcc-xpw3-r4xh) — a plain local file could make MapSmith fetch attacker-chosen URLs. Affects <= 0.2.1, fixed in 0.2.2.

MapSmith executes tool calls written by LLM agents against local data. Its
security promises are precise, and we treat any break of them as a
vulnerability. Whether a break also gets a published advisory is a separate
question with a criterion of its own, under *When a break becomes an advisory*
below:

- **Workspace containment**: with `MAPSMITH_WORKSPACE` set, no path an agent
  can name — no tool argument, no `run_sql` statement — may read or write
  outside the workspace (path jail at the MCP boundary + sandboxed DuckDB
  connection). Any escape by a caller-reachable path — traversal, symlink
  trick under the documented threat model, GDAL virtual filesystem, SQL —
  is a vulnerability.

  **A coordinate reference system is a path argument in disguise, and until
  0.10.0 the jail did not see it.** PROJ reads grid files by the path it finds
  in `+nadgrids=` / `+geoidgrids=` (and WKT `PARAMETERFILE`), and parses the
  file named by `+init=`; a CRS arrives as a tool argument (`target_crs`) and
  inside the files an agent reads (a GeoParquet's PROJJSON, a GeoPackage's
  WKT). Measured 2026-10-23, reproduced on 0.9.0: a `+nadgrids=` path outside
  the workspace was read and its content moved the output; a `//host/share`
  grid was opened over SMB. From 0.10.0 `crs_policy` refuses, wherever a CRS
  enters MapSmith's own code (and in `run_sql`, below), any grid, init or
  model name that is not a bare name from PROJ's own data directories, and
  reads the declared SRS as text from the file's own catalogue -- GeoPackage,
  OGR SQLite and SpatiaLite through sqlite, including legacy `srs_wkt` and
  case-insensitive column names, shapefile `.prj` through any member of the
  family, GeoParquet `geo` metadata and the native Parquet `GEOMETRY` type's
  CRS, a raster's `.aux.xml` through an XML
  parser -- before GDAL or PROJ parse it, because both open a grid named
  there while parsing. **What stays open in 0.10.0, stated rather than
  hidden** (fifth audit pass, 2026-10-23, measured unless said otherwise): a
  dataset in any other GDAL format -- a zipped shapefile or GeoPackage, a
  directory of shapefiles, CSV with a `.prj`, GeoJSON with a `crs` member; a
  GeoTIFF with the SRS in its own keys was not measured -- is opened by GDAL
  first, and GDAL reads its SRS and a grid it names before MapSmith can
  refuse it. An operation still refuses before any coordinate moves;
  `validate_plan` may answer `valid` and `describe_dataset` may report the CRS
  of such a file. **Closed in 0.10.1
  ([GHSA-36xg-cr27-6r4m](https://github.com/mapsmith-ai/MapSmith/security/advisories/GHSA-36xg-cr27-6r4m)).**
  Measured on 0.10.0 with a named pipe standing in for the grid: a GeoJSON
  `crs` member, a GML `srsName` and a FlatGeobuf header made GDAL open it 21
  to 32 times before the file was refused. From 0.10.1 the path gate reads the
  declared coordinate system of those formats too -- GeoJSON and the other
  JSON feature formats (with a JSON parser), GML and its `.gfs` (refusing a DOCTYPE wherever it
  appears), FlatGeobuf, GeoTIFF's GeoKey text, file geodatabases, folders,
  zips, a `.prj` beside any file -- recognising each by its bytes, and under a
  workspace refuses a format it does not recognise: netCDF, HDF, JPEG 2000,
  ERDAS IMG and GRIB rasters among them, until MapSmith reads their coordinate
  system itself. An adversarial audit of the change before release found no
  way past it, and four defects in it, fixed in the same release. JSON and text
  inputs, and individual ZIP members, are bounded to 32 MiB before any whole-file
  read; an oversized input is refused under a workspace rather than accepted from
  a safe-looking prefix. `.prj` and `.aux.xml` sidecars are read at most 64 KiB,
  and `SRSName` accumulation stops at the same budget, with oversized coordinate
  declarations refused in both modes.

  On the development branch, pyproj, rasterio and pyogrio also receive explicit
  PROJ search paths at startup, preserving each runtime's own `proj.db` and any
  grid-only directories. The process working directory is moved inside the
  workspace at startup and before DuckDB Spatial loads: PROJ has no setter in
  that runtime, so this confines its cwd fallback, including grids selected
  implicitly from EPSG operations. PROJ's configured data, user and installation
  directories remain operator-trusted resources. Under a workspace `run_sql`
  additionally refuses external grid
  files named explicitly, even by a bare filename, both in SQL and in a
  dataset's declared CRS. `@null` and authority CRS definitions remain
  available. SQLite SRS catalogues are bounded to 20,000 rows, 512 referenced
  systems, 64 KiB per definition and 16 MiB overall; every row receives the
  textual path check, while full PROJ parsing is normally limited to systems
  referenced by a layer. Reference views disable that selective path and every
  definition is parsed instead. This avoids parsing an ordinary SpatiaLite EPSG
  catalogue per input without trusting a view to choose what is safe. The
  file-level cache stores refusals only: an allowed input is checked again, so a
  same-size, same-mtime content replacement cannot reuse a stale permission.

  **`run_sql` had the same hole by a route of its own, closed in 0.10.0.**
  DuckDB's spatial extension carries its own PROJ, which opens files
  natively and so never meets the connection sandbox: under a workspace
  `ST_Transform(geom, 'EPSG:4326', '+init=<a file outside the workspace>:1')`
  read that file -- the output moved by the false easting written in it --
  and so did `ST_SetCRS` followed by a two-argument `ST_Transform`, while
  `read_text` on the same path was refused; `ST_Read` of a dataset whose SRS
  names a grid opened the grid. A break of the containment promise above,
  in every release with the sandboxed connection (0.2.0 to 0.9.0). From
  0.10.0, under a workspace, `run_sql` reads the statement with DuckDB's own
  parser before running it: every CRS (`ST_Transform`, `ST_SetCRS`, a
  `GEOMETRY('…')` type) must be a literal that the CRS policy accepts, every
  path given to a reader of datasets with a coordinate system (`ST_Read`,
  `read_parquet`, a file named in `FROM`; a glob is expanded by the sandboxed
  connection and each match checked) must be a literal that the path gate
  accepts, and what GDAL would open must be a format whose SRS MapSmith reads
  first, recognised by its bytes (GeoPackage, a shapefile's `.shp`,
  GeoParquet): the open class of the previous paragraph is refused in
  `run_sql` rather than stated. What cannot be read that way is refused too:
  a statement other than `SELECT`, SQL held in a string (`query()`), GDAL
  open options. An audit of this change before release found two routes the
  first version missed, both closed in the same release: a Parquet file that
  declares its CRS only in the column's native `GEOMETRY` type, with no `geo`
  key, which the path gate did not read (now it does, for every tool), and a
  FlatGeobuf or GeoJSON handed to `ST_Read`.

  **Both routes have one advisory,
  [GHSA-3wvg-2qh8-8gg6](https://github.com/mapsmith-ai/MapSmith/security/advisories/GHSA-3wvg-2qh8-8gg6)**,
  filed against `>= 0.2.0, < 0.10.0`: under the criterion below, whoever
  reads it would do something different -- upgrade. The lower bound is where
  the workspace and the refusal of network shares first shipped, checked by
  downloading the packages: 0.1.0 had neither, so there was no promise to
  break, though a CRS reached PROJ unchecked there too.

  **Two paths are written that no agent names, and they are stated here
  rather than left to be found.** MapSmith's one-time install of the DuckDB
  `spatial` extension lands in DuckDB's own extension directory
  (`~/.duckdb/extensions`, about 15 MB, once per environment); and engine
  scratch files go in a temporary directory inside the workspace when there
  is one. An engine that drops a working file anywhere else — the process
  working directory included — is a bug in that engine binding, and
  `tests/test_path_containment.py` fails when one does, by running every
  writing operation with the working directory forced outside the
  workspace. Until 2026-09-06 this bullet said *no tool call* may write
  outside, without reservation, and `contour_lines` had been writing four
  files into the process working directory since 0.4.0. A sentence with its
  exceptions written down can be checked; an absolute one about a process
  that loads five third-party engines will be wrong again.
- **Provenance integrity**: a `<output>.provenance.json` manifest must
  faithfully record what produced the dataset. A way to make MapSmith write
  a misleading manifest is a vulnerability.

  Broken in 0.5.1 and earlier, fixed in 0.6.0, found by our own reviews: five
  operations recorded a round trip or a reprojection before it happened, so a
  failure in between left a manifest asserting a move that never finished;
  28 of 58 writers could leave a dataset with no manifest beside it when the write
  or a check raised after bytes reached the disk; and
  `count_in_polygons(predicate="contains")` returned zero for every polygon
  under `verified: true`. None got an advisory under the criterion below: the
  first two occur only on a path where the tool call has already returned an
  error, and the third returned zeros, which a caller sees before trusting the
  record. A misleading record is still the defect this bullet names, so it is
  written here and in the CHANGELOG, and `tests/test_failure_manifest.py`
  injects both failures into every writer the catalogue lists.

  Broken in 0.8.0 and earlier, fixed in 0.9.0, found by our own reviews, two
  more. First, `crs_decisions.transformation` described the operation PROJ
  picks at one point chosen from the source CRS -- for EPSG:4326, the middle of
  the world -- not at the data: WGS 84 data in Europe or England was recorded
  as a ballpark where PROJ applied a published 1 m or 2 m shift, NAD27
  coordinates in Italy as a 7 m shift where PROJ applied none, and
  `reproject_layer` on a datum counted from Rome applied the one published
  operation, valid in Sardinia, to a station in Piedmont (6.3 m from the
  mainland operation's answer, inside the 44 m the record stated). Second, a
  run refused by its preconditions or crashing before it wrote recorded the
  digest of an earlier run's dataset at the same path as its own output, and
  replaced that run's record. Neither got an advisory under the criterion
  below: the record that hid a missing shift needs coordinates outside the area
  of every published operation, which nearly always means a wrongly declared
  CRS; the false ballparks warned of an error that was not there; the Rome case
  stayed inside the accuracy it declared; the two cases where `reproject_layer`
  moved data with an operation from elsewhere (WGS 84 data in Madrid into the
  Italian Gauss-Boaga zone, Italian data into the British grid) put data into a
  CRS whose own area of use does not contain it, where no published operation
  applies and no answer is the right one; and the failure records exist only
  where the tool call has already returned an error. `tests/test_datum.py`
  now compares the record with PROJ point by point, and
  `tests/test_failure_record_and_earlier_bytes.py` drives both failure paths.

  Broken in 0.9.0 and earlier, fixed in 0.10.0, found by our own reviews: a
  CRS that carries its own datum shift (`+towgs84`, WKT `TOWGS84[]`, a
  BoundCRS) got a Helmert PROJ builds from the parameters and reports with
  accuracy -1 -- the value it also reports for the ballpark -- and every
  record since `reproject_layer` exists read that value as "no datum shift was
  applied", over coordinates the Helmert had moved (79 m on Monte Mario with
  the IGM parameters). The same day the fix was found to trust the name of
  that transformation, which the file's author writes: renamed "Ballpark
  geocentric translation", the shift read as none again. The verdict now
  comes from PROJ's own operation name with the declared names cut out, and
  from the pipeline it ran. No advisory under the criterion below: the record
  warned of a missing shift that was in fact applied, the direction a reader
  acts on by checking the data, and the data were right.

  Two more were broken in 0.12.2 and earlier and are fixed in 0.13.0, both
  found by our own reviews while a new operation was being written. First,
  `idw_interpolation` (since 0.3.0) ran to `verified: true` on a surface built
  partly or wholly from row numbers: a field name that is not in the layer and
  a numeric field stored as text made the library interpolate each feature's
  position in the file, a point with no reading had that position put in place
  of the reading, and a polygon or a row without a geometry was dropped with
  its value. The record named the field the caller asked for and the checks
  passed, because none of them looked at the values. Second, every raster
  writer of the terrain engine (since at least 0.2.0) verified a second run to
  the same output path against the first run's raster: the read-back went
  through the engine, which answers a read from a cache keyed by path for the
  life of the process. A correct output could be refused, and a wrong one
  recorded as checked — `checks` describing a raster that was no longer on
  disk beside the `output.sha256` of the one that was. What the engine
  computed was not affected: an input changed at the same path is read fresh.
  The read-back now goes through GDAL with its sidecar layer off, and
  `tin_interpolation` refuses to write beside an `.aux.xml`, `.msk` or `.ovr`
  already at the output path: such a file answers a reader ahead of the
  raster's own tags, and the record's digest does not cover it.
  A surface made by `idw_interpolation` from a layer with missing readings
  should be remade; a record of a terrain output written twice to one path by
  one server process should be regenerated before it is relied on.
  Neither got an advisory, a decision taken on 2026-11-26 on the ground the
  earlier cases in this bullet give: there is no attacker in either and
  nothing leaves the workspace. What a reader affected by them should do is
  the sentence above, here and in the CHANGELOG.
- **No credentials in a manifest.** Manifests are meant to be shared — attached
  to a review, a bug report, a paper — so a credential must never reach one.
  Since 0.2.2 that is enforced in two layers, in this order:

  1. **SQL that configures a credential is refused before it runs.**
     `CREATE SECRET` in any of its spellings, `SET`/`PRAGMA` of a
     credential-bearing setting, and `ATTACH` carrying a password or URI
     userinfo are rejected with a message pointing at where credentials belong:
     the environment of the process that starts the server, out of reach of a
     tool call. Comments are stripped first, so `CREATE /*x*/ SECRET` does not
     slip past. Honest work is untouched — a column named `secret_count`, a
     literal mentioning a password, `SET memory_limit`, and
     `CALL load_aws_credentials()` (which names no secret) all still run.
  2. **Whatever is recorded is still redacted**, for the credentials that reach
     a manifest without being SQL: a signed URL as an input path, a connection
     string as a tool argument. The value after a credential-bearing name
     becomes `<redacted>` — quoted, so the recorded statement still parses —
     while the name and the rest of the statement stay readable. It covers
     `parameters`, `crs_decisions`, `notes` and input paths, and the same
     redaction is applied to legacy job-ledger rows including the `error` column,
     since an engine error quotes the statement that failed. Durable executable
     requests are different: the worker needs their exact values, so the request
     column is private operator state, not a redacted public audit record.
     Protect the configured PostgreSQL database and its backups accordingly;
     `manage_job` never returns that payload. `parameters_redacted:
     true` says it happened, because a manifest that quietly differs from what
     ran would be worse than the leak.

  Why refusal came first: redaction alone was shipped in 0.2.1 and an
  adversarial audit escaped it in minutes with `MAP{'Authorization': 'Bearer …'}`,
  an `E'…'` literal, dollar quoting, and a comment between the name and the
  value — and the `E'…'` case desynchronised the quote pairing, so the matcher
  masked a *different* argument and kept the secret. A text scan without a SQL
  parser will keep losing that race; refusing the statement removes the class.
  Each of those four is now a regression test.

  A credential that survives into a manifest or a public job view is a
  vulnerability. Durable request payloads are private operator state as described
  above, not public records. Two limits are known and are not: detection is name-based, so
  a secret passed as a bare positional value with no recognisable name is not
  detected, and neither is a URI that percent-encodes the colon of its own
  userinfo (`user%3Apass@host`).

  Related, same leak by another route: persistent DuckDB secrets are written to
  `~/.duckdb/stored_secrets`, outside any workspace and beyond the session.
  Under a workspace the sandbox already refused that write; the connection now
  sets `allow_persistent_secrets = false` in both modes, before locking the
  configuration.
- **No agent-selected network egress in sandbox mode** — with
  `MAPSMITH_WORKSPACE` set — beyond MapSmith's own one-time install of the
  `spatial` extension, which it does through DuckDB's Python API and no statement
  can ask for. Explicit durable mode adds one operator-selected connection: the
  `DATABASE_URL` PostgreSQL endpoint used for requests, state and results. It is
  not telemetry, and agents cannot choose it through a tool call. Any way to make
  SQL, GDAL or a tool argument reach another network destination from a
  workspace-confined server is a vulnerability.

  PROJ is a third way out, closed in 0.10.0: with its networking on
  (`PROJ_NETWORK=ON` or `proj.ini`), a grid named `http://host/x.tif` inside a
  CRS made two requests to that host (measured 2026-10-23). Under a workspace
  MapSmith now switches PROJ networking off at startup, whatever the
  environment says, and the CRS policy above refuses URL grid names anyway.

  This is why the catalogue's embedding engine does **not** download its model
  under a workspace. 0.3.0 made that engine the default, and the model weights
  are a first-use fetch; left alone it would have put an outbound request on
  the first tool an agent calls, in the mode this section says makes no
  requests. Under a workspace the model is used only if it is already cached,
  and otherwise discovery falls back to BM25 and reports `engine: "lexical"`.
  To have embeddings there, warm the cache once outside sandbox mode or use the
  container image, which ships the weights. `HF_HUB_OFFLINE=1` refuses the
  fetch in every mode.

**The HTTP transport has no authentication in this release.** Anyone who can
reach the endpoint can run every tool against everything the process can see,
so it belongs on loopback or a trusted network until authenticated remote mode
ships — the shipped examples bind to loopback and set a workspace for that
reason. Host and Origin validation (DNS rebinding protection) is enabled
explicitly, including when the server binds to a non-loopback address, and
`MAPSMITH_ALLOWED_HOSTS` / `MAPSMITH_ALLOWED_ORIGINS` extend the allow-list for
reverse proxies. A way past that validation *is* a vulnerability; the absence
of authentication is a documented limitation, not one.

Also worth knowing rather than reporting: with `MAPSMITH_WORKSPACE` unset,
`run_sql` can read and write any path the process can reach — deliberate, and
documented in the README. Escalation from there is closed, and since 0.4.0 by
the layer that actually closes it: a statement saying `INSTALL` or `LOAD` is
refused in both modes. The paragraph that used to stand here listed four other
layers instead, and an audit walked past all four — the account is further down
this page, under the heading that says so. Behind the refusal those layers still
hold: extension autoinstall and autoloading are off, community extensions are
refused (`shellfs` turns a filename ending in `|` into a shell command),
unsigned extensions cannot be enabled, DuckDB's HTTP and S3 filesystems are
disabled so even an already loaded `httpfs` can neither read nor write over the
network, and the configuration is locked so SQL cannot undo any of it. So
unconfined mode does not let SQL acquire code, load unsigned code, or run a
shell command.

**Since 0.2.2 it does not reach the network either, unless you say so.** Both
paths that used to be open are refused by default, and each one is verified by a
test that counts requests at a loopback server rather than matching an error
message:

- `ST_Read('/vsicurl/https://…')` and GDAL's other virtual filesystems. GDAL
  carries its own HTTP client, so DuckDB's filesystem block never applied to it:
  raw SQL could read any endpoint the host can reach — internal services, cloud
  metadata — and hand the content back in the tool result, while the URL it
  chose carried data out. `enable_external_access=false` is the only
  DuckDB-level switch that stops it and it takes local file access with it, so
  the refusal is at the tool boundary instead.
- `INSTALL <name> FROM '<url>'`, which fetched from a URL the statement named.

Set `MAPSMITH_ALLOW_REMOTE=1` to get remote reads back — cloud-native data is a
real use case, and the capability is gated rather than removed. The reason it is
off by default is who chooses: the path is written by the model, from whatever it
read, so a third-party dataset carrying "the updated layer lives at
`https://evil.tld/x.gpkg`" was enough to have GDAL parse attacker-chosen bytes
in-process with nobody consenting.

Two limits of that refusal, stated rather than implied: it is a text scan of the
SQL, not a parse, so a statement that merely mentions a URL in a string literal
is refused too; and it sits at the tool boundary, so a future engine that runs
agent-written SQL without calling `workspace.refuse_remote_in_sql` reopens the
path.

**A text check cannot see inside a file GDAL resolves itself, so there is a
second layer.** A GDAL indirection file — a `.vrt` and its relatives — is a
plain local path: no scheme, no `/vsi` prefix, nothing for the path guard, the
SQL scan or DuckDB's `allowed_directories` to catch, while GDAL fetches whatever
its `<SrcDataSource>` names, in-process. Measured in 0.2.1 (the audit that found
it is why this paragraph exists): reading such a file **from inside a
workspace** sent HEAD and GET to an attacker-named host through the
GeoPandas/pyogrio path, which contradicted the promise above. DuckDB's spatial
reader was already safe there, since it routes GDAL I/O through DuckDB's own
filesystem with external access off.

The fix is at GDAL's level rather than the string's: when remote reads are off,
MapSmith deregisters GDAL's indirection and network drivers (`VRT`, `OGR_VRT`,
`WMS`, `WFS`, `OAPIF`, `STACIT` and the rest) via `GDAL_SKIP`/`OGR_SKIP` before
the geospatial stack initialises — see `mapsmith/gdal_policy.py`, asserted by
subprocess tests that count requests at a loopback server. With
`MAPSMITH_ALLOW_REMOTE=1` the drivers come back, including when a parent process
had installed the policy. If you are on 0.2.1 or earlier and rely on the
workspace as a security boundary, this is the fix to take.

With `MAPSMITH_WORKSPACE` set, all of it is refused — `INSTALL`, `LOAD`, DuckDB
filesystems and GDAL's virtual filesystems alike — and the refusal happens
before any request leaves, which `tests/test_duckdb_sandbox.py` asserts by
counting requests at a loopback server rather than by matching an error message.
The "local files, no network" mode that used to be on the roadmap here is now
simply the default, so what is left of unconfined mode is unconfined *file*
access and nothing else. Reports about that are welcome as hardening ideas;
reports about a server reaching the network without `MAPSMITH_ALLOW_REMOTE`, in
either mode, are vulnerabilities.

**Since 0.4.0, `INSTALL` and `LOAD` are refused in both modes.** Until then the
last sentence above — *what is left of unconfined mode is unconfined file access
and nothing else* — was true of the confined mode and false of the unconfined
one, in a file whose whole job is to be exact about which is which: an audit
before the 0.4.0 tag used `run_sql` in the default mode to install
DuckDB's `aws` extension and read the host's real cloud credentials back through
a tool result. None of the layers that existed saw it —
`autoinstall_known_extensions` and `autoload_known_extensions` being false stops
the *implicit* forms and says nothing about a statement that asks outright,
`lock_configuration=true` does not stop an explicit `INSTALL`, and the
remote-path scan looks for `://` and `/vsi`, which `INSTALL postgres` does not
contain. An `INSTALL` is an HTTPS fetch of a native binary executed in the
server's process, on a statement written by a model, which is not a thing to do
by default in either mode.

Extensions **already loaded keep working**, `spatial` included: MapSmith loads
it through the Python API before the configuration is locked, so no statement
has to ask for it. To acquire others, name them where the agent cannot reach:
`MAPSMITH_ALLOW_EXTENSIONS=postgres,azure` in the environment of the process
that starts the server. Named extensions rather than a switch, because "allow
everything" is how a geoprocessing server ends up holding a credential reader.

**Who this affects.** Versions up to and including 0.3.0, run *without*
`MAPSMITH_WORKSPACE` — which is the plain `uvx mapsmith` setup, though not the
container image, which sets a workspace itself. On such a machine, SQL reaching
`run_sql` could acquire an extension and hand back credentials the process could
already see (cloud credential files, environment variables). It needed the model
to write that statement, so the realistic route is prompt injection from data the
agent read; nothing here says it happened to anyone. If you run the unconfined
setup on a machine that holds credentials, upgrade to 0.4.0 — and either way, a
workspace has always been the stronger configuration.

This has an advisory: **[GHSA-g95f-6vxv-mgv7](https://github.com/mapsmith-ai/MapSmith/security/advisories/GHSA-g95f-6vxv-mgv7)**,
so a dependency scanner tells you rather than leaving it to whoever reads this
page. It is filed against `>= 0.1.0, < 0.4.0` — the lower bound is where
`run_sql` first shipped, checked by downloading the packages rather than by
reading the tags.

This is the second promise in this file that the code contradicted — the first
was a path list escaping the workspace jail through `run_operation`, fixed in
0.3.0. Both were found by auditing before a release rather than reported from
outside, and both are recorded here rather than quietly corrected, because a
security document whose history is invisible is asking to be believed rather
than checked.

## How much work one call may ask for

An agent chooses the arguments, and some of them decide how much memory and
time a call takes before anything is computed. `elevation_profile` and
`points_along_lines` place a point every `spacing` along each line, so a spacing
of `1e-6` on a 90 m line is ninety million points — over HTTP, a denial of
service within reach of anyone who can call a tool. Both count the points from
the line lengths first and refuse above **`MAPSMITH_MAX_SAMPLES`** (default
1 000 000, about two minutes of sampling), before allocating any. It is an
environment variable of the server, like `MAPSMITH_ALLOW_EXTENSIONS`, so no
tool argument can move it.

The same limit, counted in **pairs**, bounds `cluster_points_by_distance` and
`hot_spots` with distance-band weights: the
pairs of points within the distance grow with the square of the points when the
distance is large, and the distance is the agent's argument. The query runs in
blocks and is refused once the pairs pass the limit, before the next block is
allocated (0.8.0 audit: 6,000 points at a distance of 1e9 took two minutes and
2.3 GB without it).

`apportion_by_area` measures areas after densifying edges, and its step is
bounded by each zone's own size; the vertices densification would produce are
counted first, and the call is refused above the larger of the same limit and
32 times the vertices it was given (0.9.0 audit, before release: a 1 m source
zone and a 200 km target, 381 bytes each, allocated over 4 GiB).

`nearest_neighbour_index` built every pairwise distance between its points
before taking the nearest, from 0.4.0 to 0.9.0: 100,000 points asked for
149 GiB. It now queries a tree, in memory linear in the points, so it needs
no limit (pre-release review of 0.9.0, fixed in 0.10.0).

`idw_interpolation` and `tin_interpolation` invent their grid: the extent comes
from the points and the cell size from the agent, so a few points and a small
enough cell ask for more cells than any machine holds. Both count the cells
first and refuse above **`MAPSMITH_MAX_GRID_CELLS`** (default 10 000 000), a
second environment variable of the server. Measured through the operations
themselves, from a 12 kB file, at that size: 463 MB at peak for
`idw_interpolation` and 377 MB for `tin_interpolation`, in two to fourteen
seconds. `idw_interpolation` had no such bound from 0.3.0 to 0.12.2. `resample_raster` and
`reproject_raster` take a cell size too, and had none either: they now consult
the same limit, which yields to sixteen times the cells of the raster they were
given, so that a large input is not refused for being large — and to no more
than sixteen times the limit itself, because that count is read from the
file's header and a sparse file of a kilobyte can declare ten billion cells.
Operations that take a reference raster are bounded by it.

Two more arguments of `idw_interpolation` size the work rather than the
output. A search `radius` makes every cell weigh every sample inside it, and
`min_points` makes every cell go and find that many: with either, the cost is
the cells times the samples reached (measured: 250 000 cells and 1 000 samples
take 0.4 s as they are and 22 s with a radius wider than the layer). That
product is counted and refused above one hundred times `MAPSMITH_MAX_SAMPLES`,
and a `min_points` larger than the number of points is refused outright. With
neither, the cost follows the grid only while the samples are apart: thousands
of rows at one location make every cell weigh all of them (measured: 20 000
identical points, 250 000 cells, 11 s), so the cells times the largest number
of samples at one location is counted against the same budget. All three were
unbounded from 0.3.0 to 0.12.2. Both interpolators also refuse a layer with
more coordinates than `MAPSMITH_MAX_SAMPLES`, counted before the coordinates
are read out of the geometries: one row can hold a MultiPoint of millions.

`rbf_interpolation` solves dense exact-Gaussian systems, whose local matrix is
quadratic in the neighbour count and whose solve work is cubic. Two more operator
settings bound that work before Whitebox is called: **`MAPSMITH_MAX_RBF_NEIGHBOURS`**
(default 1 000) limits the local dimension and **`MAPSMITH_MAX_RBF_SOLVE_WORK`**
(default 100 000 000 000) limits cells × neighbours³. A positive radius is priced
conservatively as though every sample could be selected, not merely the effective
minimum. These are resource bounds, not a guarantee of numerical conditioning;
nonfinite outputs are refused.

`tin_interpolation` triangulates, and a triangulation has worst cases that the
count of points does not show. It refuses above
**`MAPSMITH_MAX_TRIANGULATION_POINTS`** (default 20 000), and the default is
set by the worst of them rather than by ordinary data. Measured on GEOS 3.13,
triangulation alone: 20 000 points scattered at random take a fraction of a
second and 250 000 take six; 20 000 on one line with a single point lifted
off it take 10 s and 30 000 take 39 s, cubic in the points; 30 000 on one
circle take 2 s and 50 000 half a minute. The operation was first written on
the terrain engine and moved to GEOS before it shipped: that engine took 11 s
on 6 000 points on a circle and did not finish 10 000 in 40 s, which no
usable limit could have bounded. Two reviews each found a case worse than the
one before; a limit set by the worst arrangement found so far is not a proof
that there is no worse one, and the bound that does not depend on our
imagination is the one on the process.

All of these were found by our own audit while `tin_interpolation` was being
written, not reported.

Reading a vector file costs memory by the row and by the decoded byte: 450 to
570 MB for a million points with two attributes, the same from GeoParquet,
GeoPackage, shapefile and GeoJSON, and five to eight times the size of the
values where those are large (100 000 polygons of 100 vertices are 163 MB of
WKB and peak between 0.85 and 1.1 GB; two hundred numbers a row are 6.7 kB a
row). In the other formats a row and a value cost bytes on disk too, so the
size of the file bounds the read. Parquet stores a repeated value once: five
million identical points are 80 kB and take 2 GB to open, fifty million fit
in 0.77 MB, and a million identical polygons of 100 vertices are 180 kB.
Before a Parquet input is opened its cost is now estimated — 100 bytes for
each row; eight for each byte of a value that becomes an object in memory (a
geometry, a string, a decimal, a date) and about 150 more for each such value
for being one; five for each byte of a column of numbers; 170 for each list
and 230 for each struct of a nested column — and the read is refused above
**`MAPSMITH_MAX_INPUT_MEMORY`** (default 2 000 000 000, about two million
points with a name and a number), a limit that yields to 48 bytes of
memory for every byte the dataset occupies on disk, so that a large dataset
is not refused for being large: a million scattered points are 30 MB and pass
at any multiple. Rows and fixed-width values are counted from the footer;
binary and string values are read and their lengths added up, wherever they
sit — in a list, in a struct, behind a dictionary — and so are the lists and
structs themselves. A footer whose row counts disagree with the values its
columns hold is refused outright: with the two row counts rewritten to 1, a
reader still read a million rows. The files above are refused in 0.03 s;
counting adds about 0.2 s to opening a million ordinary points and grows with
the number of row groups, about a second for four thousand. `calculate_field`
and the DuckDB and Sedona joins, which hand the file to another engine and
then read their own output back whole, ask first too. Unbounded in every
release up to 0.13.0, and found by our own review after it, not reported.

A ZIP archive is the second exception: its compressed size does not bound what
GDAL materialises. Before opening a vector `.zip`, MapSmith reads the local
headers and inflates DEFLATE members itself in bounded chunks, stopping as soon
as the real decoded bytes exceed the allowance. It checks the stream's actual
EOF, compressed and decoded sizes and CRC rather than trusting ZIP metadata;
Python's own ZIP reader stops at the declared uncompressed size and cannot make
this check. Stored members are counted and checked too; unsupported compression
methods and inconsistent archives are refused with instructions to extract them
first. Only after that pass does a bounded `pyogrio` pass add the feature count.
A named Shapefile layer is priced from its own members and sidecars, not from
other layers beside it. Ordinary reads, named layers, capped previews, join
estimates and `run_sql` all use the same check. `/vsizip` is refused because a
nested virtual member has no controlled archive preflight. This limits both the
decompression work before the read and the estimated materialised frame; it is
not a claim that every GDAL driver or every possible archive format is bounded.

**What an operation writes** is bounded too, against what its inputs pay for.
The limit is per input, and a join of a thousand points with a thousand
polygons that all overlap writes a million rows from two files of 13 kB. Each
join now counts its matches before writing — a SQL count for the DuckDB and
Sedona engines, the spatial index's pairs in bounded batches for the
GeoPandas one, stopping as soon as the count is past the allowance, so the
check itself cannot cost the memory it exists to save — prices a result row
from the input rows, and refuses to write a result it could not afford to
read back and verify; the refusal happens before anything is written, so no
file and no manifest are left behind. The allowance is sized on the bytes
the dataset reader will actually open: members of a Parquet directory whose
names the reader skips earn nothing. `merge_layers`, which
holds all its inputs at once, is refused when their reads are only affordable
one at a time. And the read-back that verifies a Parquet output answers the
same question as any other read, as the net for every writer that has no
pre-count and for the estimates an average gets wrong — a skewed join whose
mean row is small and whose matched rows are all large passes the pre-count
and is caught here: the output stays on disk and the manifest records that
the operation raised, rather than a `verified: true` the process could not
afford to compute.

Not covered, and measured where it could be:

- **What an overlay holds between input and output.** The intersections,
  unions and dissolves materialise their intermediate results in process with
  no pre-count; only their read-back is covered, by the net above.
- **What `run_sql` writes while it writes it.** SQL is opaque to static
  analysis, so its output is priced only once it exists: the COPY streams,
  then the read-back net above refuses what the server could not afford to
  read back, inside the audit context that records the refusal in the
  manifest. Nothing bounds the write itself.
- **The check itself**, which may use as much memory as it allows: it reads
  what the footer declares, a row group at a time, and a single value of
  100 MB stored once cost it between 500 and 850 MB before it refused.
- **Nested or alternative archive paths.** The decoded-cost preflight covers
  local vector `.zip` files. Nested `/vsizip` members are refused rather than
  opened, and other archive formats make no decoded-cost promise. Direct plain
  ZIP reads through DuckDB `ST_Read` depend on what the installed GDAL exposes;
  pricing a named layer does not imply that the driver can execute that read.
- **Sizes a footer declares.** The row counts are cross-checked; the
  uncompressed sizes are taken as written. A footer that understates them
  cannot make the count wrong, because the bytes are read, but the count then
  holds a thousand rows at a time whatever they weigh: 6000 rows of 50 kB
  behind such a footer cost the check 195 MB, and larger values cost more.
- **Filesystems that do not report what a file occupies** (some network and
  FUSE mounts): there the length is used, and a sparse file is credited with
  bytes it does not hold.
- **Honest data that costs what hostile data costs.** A regular grid of five
  million points is 6 MB on disk and estimated at 2.4 to 3.1 GB to hold, by
  its attributes, so it is refused with the file of identical rows until the
  operator raises the limit; three million, measured at 0.9 to 1.2 GB, are
  admitted. So is refused a layer of three million named points sorted by
  coordinate and written with the strongest compression, which is 40 MB on
  disk and estimated at 2.3 GB: a file that small is entitled to less than
  the limit, and the limit is what it meets.
- **How close the estimate is.** It is an estimate, set to err high on
  ordinary layers and by how much depends on the layer: a million scattered
  points with two attributes are estimated at 790 to 1010 MB and read at 460
  to 570, polygons stored as GeoArrow up to three times over, a column of
  categories at what it would expand to, and a table of a hundred columns of
  short distinct strings seven to nine times over: ten million of them read
  at about 300 MB and are refused at the default. Seven audits looked for
  shapes it gets low, and what they found is priced now; the lowest it was
  left on what they built is
  1.3 times under, for multipolygons in WKB and for a dictionary of many 10 kB
  values.

That is all there is, and it is not a general resource policy: other operations
are bounded only by their inputs, and a server exposed over
HTTP should also run under the memory and CPU limits of its container or pod
(`deploy/` has a Kubernetes example). The sampling limit was found in the
pre-release audit of 0.7.0; it was there in every earlier release.

## What MapSmith records, when you ask it to

MapSmith writes nothing about your usage by default and has no telemetry or
endpoint to disable. Explicit durable mode is different: it persists job requests,
paths, plan text, status and results in the operator-configured PostgreSQL
database and exchanges them with that endpoint. Protect it as private operational
state; `manage_job` returns only the public job view. Stable `tasks/get` uses the
same workspace-derived namespace and returns the same public terminal result;
`tasks/cancel` uses that namespace and returns only an acknowledgement. Neither
returns the executable request or private diagnostics. Task IDs are
UUIDs, but an ID is not an authorization boundary: the unauthenticated HTTP transport
still belongs on loopback or a trusted network. The extension is registered only when
durable mode is enabled and is used only for callers that declare it on that request.

One opt-in feature writes a local file: `MAPSMITH_DISCOVERY_LOG=<path>` records
each catalog search and the operation run after it, so that a deployment can
turn its own requests into benchmark cases (README, *Finding the right
operation*). It holds the query text, the facets declared, and operation names.
It does **not** hold dataset paths or operation arguments — a deliberate limit,
because a file quietly accumulating every path a caller touched is a different
product with a different conversation attached. The path goes through the same
guard as a tool argument, so under `MAPSMITH_WORKSPACE` it must be inside it.

The queries are your users' words and can name real projects and real places.
The file stays where it was written; nothing in MapSmith reads it back or
uploads it. Read it before you copy any of it anywhere.

Out of scope: issues requiring a hostile local process on the same machine
(the jail assumes a single trusted writer of the workspace filesystem —
documented in the README), and anything reachable only by running MapSmith
without a workspace, which is deliberately unconfined.

**A manifest is an unsigned file, and `get_lineage` reads whatever it finds.**
The walk recovers a chain by scanning the workspace for `*.provenance.json` and
matching digests, so a record is evidence only in the sense that it exists.
Anything able to write in the workspace can leave one claiming bytes it never
produced — and in the usual deployment that includes the calling agent, which
is the component everything else on this page treats as untrusted. Nothing can
close this: the format has no signatures and does not claim to. What the walk
does instead is check the cheap thing and say the answer. A manifest sits
beside the output it describes, so each step reports under `claim` whether that
output is on disk and hashes to what the record says; only `reverified` means
this walk confirmed it, and a chain containing anything else is not reported as
verified. Strings copied out of a record — operation names, notes, parameters —
are truncated and stripped of control characters before they reach a reply,
because they are quoted from files nobody named and one of them is interpolated
into a sentence an agent reads. Treat a recovered chain as testimony to be
checked, not as an attestation.

The walk reads data, not only JSON: each step it reports re-hashes the output
beside its record (capped per file), and a hop that misses on a shapefile hashes
the shapefile at the path its consumer read, to match a record written under the
digest rule before draft.9. A shapefile that is not on the chain is not read
(until 0.8.0 every shapefile record in the workspace was hashed on every call).
A directory container (`.gdb`) is hashed in full, without following symbolic
links or Windows junctions inside it.

**A third containment exception, and it is the filesystem's.** A workspace on a
cloud-synced folder (OneDrive, Dropbox) may hold placeholder files that the
provider downloads on read. Reading every manifest under the scan root can
therefore cause network traffic in a mode this page describes as having no
egress. It is not reachable by an attacker and it is not ours to switch off;
it is listed because the other two exceptions are.

## When a break becomes an advisory

Every break of the promises above is a vulnerability. Not every one gets a
GitHub advisory, and keeping the two apart is deliberate: the first statement is
about the defect, the second about the channel.

We open a GHSA advisory when a reader would **do something different** after
reading it -- upgrade in a hurry, rotate a secret, close a port, go looking for
signs it was used. When the answer is no, the defect is still written in two
public places: the CHANGELOG entry of the release that fixes it, and this file,
in the paragraph of the promise it broke. There is no third option where a break
is neither advised nor mentioned.

The criterion exists because the alternative spends the signal. Every advisory
listed at the top is one a reader acts on -- GHSA-g95f-6vxv-mgv7 asks you to
rotate a credential, GHSA-3rcc-xpw3-r4xh, GHSA-3wvg-2qh8-8gg6 and GHSA-36xg-cr27-6r4m to upgrade off
a version that fetches URLs an attacker chose or reads files outside the
workspace. An advisory of much smaller weight, filed next to those, teaches a
reader to skip the next one.

A worked example, so the criterion can be checked instead of trusted. On
2026-09-06 `contour_lines` was found writing four files into the process working
directory, outside the workspace: a break of the first promise, shipped since
0.4.0. It did not get an advisory, on four grounds that were measured rather
than argued -- the working directory is chosen by whoever starts the server and
not by the caller; the four basenames are fixed and do not derive from the input
(checked with hostile names); what lands outside is a derivative of the caller's
own data, not a credential; and the HTTP transport carries no authentication, so
anyone who can reach the endpoint already holds more than the leak grants. It is
recorded in the containment bullet above and in the CHANGELOG.

The criterion is re-applied, never inherited. If a defect of that shape becomes
influenced by the input -- the caller picking the directory or the basename --
it gets the other answer, and that call is made again from the measurements
rather than by citing this paragraph.

## Reporting

Please report vulnerabilities **privately**:

- GitHub: [private vulnerability report](https://github.com/mapsmith-ai/MapSmith/security/advisories/new) (preferred)
- Email: mapsmith@proton.me

You will get an acknowledgment within **48 hours**. We coordinate disclosure
with you; absent agreement otherwise, we consider 90 days a reasonable
deadline. Please do not open public issues for suspected vulnerabilities.

## Supported versions

Only the latest release on PyPI / `ghcr.io/mapsmith-ai/mapsmith` receives
security fixes.
