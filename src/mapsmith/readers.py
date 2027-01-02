"""The one place MapSmith opens a vector dataset.

Why it has to be one place. GeoParquet 2.0 moved geometry into Parquet's own
``GEOMETRY``/``GEOGRAPHY`` logical types and demoted the ``geo`` metadata key to
optional, so "open a vector file" grew a second branch. In 0.2.2 that branch was
added to two of the six read paths and not to the other four (#28): the same
file that ``describe_layer`` opened, ``preview_map`` refused, in the same
session. A capability that lives in one function cannot be half-applied; one
that is copied into six call sites cannot stay applied.

The other half of #28 was mixing up two different questions. *Resolving* a CRS
declaration answers "what coordinate system is this", and its failure must be
honest — ``None`` plus a reason. *Labelling* a CRS answers "what do we write in
the manifest", and it may compress. Feeding a label back in as if it were a CRS
made a file that states its CRS read as CRS-less, whenever the CRS had no EPSG
code and pyproj happened to name it ``unknown``. So resolution lives here and
returns pyproj objects; presentation lives in :func:`mapsmith.verify.crs_label`
and returns strings, and neither calls the other.
"""

from __future__ import annotations

import json
import os
import struct
import zlib
from contextlib import ExitStack, suppress
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo

import geopandas as gpd

from . import crs_policy, limits
from .errors import DomainValueError

if TYPE_CHECKING:
    from pyproj import CRS

# Where an unresolvable CRS declaration leaves its explanation, so the CRS
# precondition can say *why* a file with a visible `crs` field reads as CRS-less
# instead of just reporting "no CRS" and leaving the agent to guess.
CRS_REASON = "mapsmith_crs_reason"

NATIVE_GEO_TYPES = ("Geometry", "Geography")


def native_geometry_columns(path: str) -> list[tuple[str, str]]:
    """Every ``GEOMETRY``/``GEOGRAPHY`` column of a Parquet file, with its raw
    CRS declaration, in schema order. Empty when there are none."""
    import pyarrow.parquet as pq

    try:
        schema = pq.ParquetFile(path).schema
    except Exception:  # noqa: BLE001 — probing must never break the caller
        return []
    found = []
    for index in range(len(schema)):
        column = schema.column(index)
        try:
            described = json.loads(column.logical_type.to_json())
        except Exception:  # noqa: BLE001, S112 — a type with no JSON form is not geometry
            continue
        if described.get("Type") in NATIVE_GEO_TYPES:
            found.append((column.name, described.get("crs") or ""))
    return found


def native_geometry_column(path: str) -> tuple[str, str] | None:
    """Column name and raw CRS declaration of a Parquet file that stores geometry
    in Parquet's own ``GEOMETRY``/``GEOGRAPHY`` logical types, or None.

    That storage is what GeoParquet 2.0 requires, and such a file may carry no
    ``geo`` metadata key at all — the key is optional in 2.0. Files like this are
    already produced by DuckDB (``geoparquet_version 'NONE'`` or ``'BOTH'``) and
    by recent GDAL, so "a Parquet file with geometry in it" no longer implies a
    ``geo`` key, and reading one as CRS-less would refuse valid work for a wrong
    reason (#23).
    """
    found = native_geometry_columns(path)
    return found[0] if found else None


def _refuse_declared(path: str, *, _zip_checked: bool = False) -> None:
    """Refuse a file whose declared coordinate system names a file or a host, before opening it."""
    if not _zip_checked:
        _refuse_costly_zip_stream(path)
    crs_policy.refuse_declared_in_file(path)


def _checked(frame: Any, path: str) -> Any:
    """The frame a reader returns, refused when the CRS it carries names a file or a host.

    GeoParquet's CRS reaches the frame through geopandas, never through
    `native_crs`; GDAL's drivers carry the file's WKT the same way. One gate
    for every read path (`crs_policy`, 2026-10-23).
    """
    crs = getattr(frame, "crs", None)
    if crs is not None:
        why = crs_policy.reason_to_refuse(crs)
        if why:
            raise DomainValueError(f"{path}: the file's coordinate system is refused: {why}.")
    return frame


def _admitted(crs: Any) -> tuple[Any, str | None]:
    """A parsed CRS, or the reason the policy refuses it: a grid or init file it names.

    The CRS a file declares is data the file's author wrote, and PROJ reads
    grid files by the path it finds there (`crs_policy`, 2026-10-23).
    """
    why = crs_policy.reason_to_refuse(crs)
    if why:
        return None, f"the file's coordinate system is refused: {why}."
    return crs, None


def native_crs(path: str, declaration: str) -> tuple[CRS | None, str | None]:
    """Resolve a native Parquet CRS declaration: ``(CRS, None)`` or ``(None, why)``.

    The Parquet geospatial spec allows several forms, and MapSmith has met four
    of them in the wild: absent (the spec's default, ``OGC:CRS84``), an authority
    string (``EPSG:3857``), ``projjson:<key>`` pointing into the file's key-value
    metadata, and — what DuckDB writes — a whole PROJJSON document inline.

    ``srid:<n>`` is deliberately NOT resolved. The spec defines it as a numeric
    spatial reference identifier and names no authority (its own example is
    ``srid:0``), so reading it as ``EPSG:<n>`` would be MapSmith inventing a
    coordinate system and recording it as fact — the exact bug fixed in 0.2.1
    when ``crs: null`` was being read as CRS84.

    Every refusal carries its reason. Returning a bare ``None`` told the agent
    "this file has no CRS" about a file whose schema visibly has a ``crs``
    field, which is true of the result and false of the file. A malformed
    declaration is refused the same way rather than allowed to raise: a raw
    ``pyproj.CRSError`` reaching the caller beats MapSmith's own message, which
    is what the precondition ordering exists to prevent.
    """
    from pyproj import CRS
    from pyproj.exceptions import CRSError

    text = declaration.strip()
    if not text:
        # Absent is not unknown: the spec's default is OGC:CRS84.
        return CRS.from_user_input("OGC:CRS84"), None
    if text.startswith("{"):
        try:
            return _admitted(crs_policy.parse(text))
        except (CRSError, ValueError) as exc:
            return None, (
                "the file carries an inline PROJJSON coordinate system that PROJ "
                f"cannot read ({exc}). The file needs rewriting with a CRS its own "
                "toolchain can produce; MapSmith will not guess at the intent."
            )
    if text.lower().startswith("projjson:"):
        import pyarrow.parquet as pq

        key = text.split(":", 1)[1]
        document = (pq.ParquetFile(path).metadata.metadata or {}).get(key.encode())
        if document is None:
            return None, (
                f"the file declares its coordinate system as '{text}', but there is "
                f"no '{key}' entry in its key-value metadata to point at. The file "
                "is internally inconsistent and needs rewriting at the source."
            )
        try:
            return _admitted(crs_policy.parse(document.decode()))
        except (CRSError, ValueError, UnicodeDecodeError) as exc:
            return None, (
                f"the file's '{key}' metadata entry is not a coordinate system PROJ "
                f"can read ({exc})."
            )
    if text.lower().startswith("srid:"):
        return None, (
            f"the file declares its coordinate system as '{text}'. The Parquet "
            "geospatial spec defines srid as a bare numeric identifier and names no "
            "authority for it (its own example is 'srid:0'), so MapSmith will not "
            f"read it as EPSG:{text.split(':', 1)[1]} — that would be inventing a "
            "coordinate system and recording it as fact. Rewrite the file with an "
            "authority string, or assign the CRS explicitly if you know which one "
            "it means."
        )
    # Before PROJ parses it: `+init=<file>` is read during parsing.
    if why := crs_policy.reason_to_refuse_text(text):
        return None, f"the file's coordinate system is refused: {why}."
    try:
        return _admitted(crs_policy.parse(text))
    except (CRSError, ValueError) as exc:
        return None, (
            f"the file declares its coordinate system as '{text}', which PROJ does "
            f"not recognise ({exc})."
        )


def gpkg_layers(path: str) -> list[str] | None:
    """The layer names of a container, or None when they cannot be listed.

    None and [] must stay distinct: an empty list means "listed, nothing in
    there", while None means "we do not know what is in there" — and the only
    safe thing to do with a container of unknown contents is refuse to rewrite
    it. Collapsing the failure into [] made the caller's fail-closed branch
    unreachable, so an unlistable GeoPackage looked exactly like a single-layer
    one and the repair went ahead.
    """
    with suppress(Exception):
        from pyogrio import list_layers

        return [str(row[0]) for row in list_layers(path)]
    return None


def ambiguous_layers(path: str) -> list[str] | None:
    """Layer names of a MULTI-layer OGR source, or None when there is nothing
    to choose: single layer, unlistable, or not an OGR path at all.

    Despite its name, :func:`gpkg_layers` lists any OGR source; this wrapper
    only adds the question that matters here — is there more than one?
    """
    if str(path).lower().endswith(".parquet"):
        return None
    layers = gpkg_layers(path)
    return layers if layers and len(layers) > 1 else None


def refuse_ambiguous_container(path: str) -> None:
    """Raise for a multi-layer container nobody chose a layer of (issue #29).

    GDAL's default — the first layer — answers a question the caller never
    asked, and the manifest could not honestly record which data produced the
    numbers. Refusing is the only answer every component can give
    consistently; the message tells the agent how to choose instead.
    """
    layers = ambiguous_layers(path)
    if not layers:
        return
    shown = ", ".join(layers[:8]) + (", ..." if len(layers) > 8 else "")
    raise DomainValueError(
        f"{path} holds {len(layers)} layers ({shown}) and no layer was chosen. "
        "MapSmith will not pick one for you: the format's default is simply the "
        "first layer, which may not be the one you mean, and the provenance "
        "manifest could not honestly say which data produced the numbers. "
        "Inspect the container with describe_dataset, which lists the layers, "
        "then extract the one you mean into its own dataset: "
        "run_operation(operation='extract_layer', arguments={'input_path': "
        f"'{path}', 'layer': '<name>', 'output_path': ...}}). It has no tool of "
        "its own, like most of the catalogue. For a condition on the rows as "
        "well, run_sql can do both at once."
    )


def _native_columns_when_geo_crs_is_absent(path: str) -> tuple[list[tuple[str, str]], str]:
    """Native geometry columns whose declaration must win over the CRS84 default, and their primary column."""
    columns = native_geometry_columns(path)
    if not columns:
        return [], ""
    import pyarrow.parquet as pq

    raw_geo = (pq.read_schema(path).metadata or {}).get(b"geo")
    primary = columns[0][0]
    if raw_geo:
        geo = json.loads(raw_geo)
        primary = geo.get("primary_column", "geometry")
        spec = geo.get("columns", {}).get(primary, {})
        if "crs" in spec:
            return [], primary  # an explicit value, including null, keeps the 1.x meaning
    declaration = next((value for name, value in columns if name == primary), "")
    return (columns, primary) if declaration.strip() else ([], primary)


def _read_geoparquet(path: str, *, allow_no_geometry: bool) -> gpd.GeoDataFrame:
    """GeoParquet 1.x through GeoPandas, 2.0-native through pyarrow.

    GeoPandas 1.1 raises ``Missing geo metadata`` on a 2.0-native file, which
    reached the agent as the tool's error — not our message, no hint, and
    misleading, since the file does carry geospatial metadata. The geometry is
    WKB either way, so reading it is a matter of looking in the other place.
    """
    import pyarrow.parquet as pq

    try:
        frame = gpd.read_parquet(path)
    except ValueError as exc:
        if "geo metadata" not in str(exc).lower():
            raise
        original = exc
        columns = native_geometry_columns(path)
        primary = columns[0][0] if columns else ""
    else:
        columns, primary = _native_columns_when_geo_crs_is_absent(path)
        if not columns:
            return frame
    if not columns:
        if not allow_no_geometry:
            raise original  # genuinely no geometry anywhere: keep the original error
        import pandas as pd

        table = pd.read_parquet(path)
        if len(table):
            # The tolerated case is DuckDB's zero-row COPY output, and only that.
            # A file with rows and no geometry read as an empty geometry column
            # produces "N/N invalid geometries", which is critical, which calls
            # the repair that rewrites the file — the shape of the bug #28 closed.
            raise original
        return gpd.GeoDataFrame(table, geometry=gpd.GeoSeries([], dtype="geometry"))

    raw_geo = (pq.read_schema(path).metadata or {}).get(b"geo")
    geo_columns = json.loads(raw_geo).get("columns", {}) if raw_geo else {}
    frame = pq.read_table(path).to_pandas()
    reason = None
    for name, declaration in columns:
        spec = geo_columns.get(name, {})
        if "crs" in spec and spec["crs"] is None:
            crs, why = None, "the file declares its coordinate system as null (undefined or unknown)."
        elif "crs" in spec:
            explicit = spec["crs"] if isinstance(spec["crs"], str) else json.dumps(spec["crs"])
            crs, why = native_crs(path, explicit)
        else:
            crs, why = native_crs(path, declaration)
        # `.rename(name)` is load-bearing: `from_wkb` drops the Series name, so
        # the geometry silently became "geometry" — and the mechanical repair
        # then rewrites the user's file under that name, defeating the care
        # `verify._repair_invalid_geometry` takes never to assume it.
        frame[name] = gpd.GeoSeries.from_wkb(frame[name], crs=crs).rename(name)
        if name == primary:
            reason = why
    # Every native geometry column is read as geometry, not only the active one:
    # one left as raw bytes survives a round-trip as an opaque binary field and
    # loses both its logical type and its CRS.
    gdf = gpd.GeoDataFrame(frame, geometry=primary)
    if reason:
        gdf.attrs[CRS_REASON] = reason
    return gdf


def read_vector(path: str) -> gpd.GeoDataFrame:
    """Open a vector dataset. Every operational read path goes through here.

    GeoParquet is read natively rather than through GDAL: GDAL's Parquet driver
    is not bundled in the wheels, so routing ``.parquet`` through ``read_file``
    breaks on a default install.

    A multi-layer container with no chosen layer is REFUSED (issue #29, closed
    the day Argleton's trap 006 measured the old behaviour). GDAL's default —
    the first layer — answered a question the caller never asked, silently:
    quieter even than the bare pyogrio call, whose stderr warning this reader
    used to swallow. Refusal is the one answer every component can give
    consistently; ``verify.probe_crs`` returns ``unknown`` for the same case so
    the dispatcher and the plan validator never inspect a layer no operation
    will read. The single deliberate exception stays in
    :func:`read_vector_or_table`: verification prefers the stem-named layer of
    outputs MapSmith wrote and named itself.
    """
    streamed = _refuse_costly_zip_stream(path)
    _refuse_declared(path, _zip_checked=streamed is not None)
    if str(path).lower().endswith(".parquet"):
        _refuse_more_rows_than_the_file_pays_for(path)
        return _checked(_read_geoparquet(path, allow_no_geometry=False), path)
    refuse_ambiguous_container(path)
    _refuse_costly_zip(path, _streamed=streamed)
    return _checked(gpd.read_file(path), path)


def _refuse_more_rows_than_the_file_pays_for(path: str) -> tuple[int, int, int, int]:
    """The one input format whose size on disk does not bound what reading it costs.

    Parquet stores a repeated value once, so a file of rows that are all alike
    is kilobytes for millions of them, and every one becomes a geometry object
    in memory. Here and not in :func:`_read_geoparquet`: every reader comes
    through one of the two call sites, and the engines that open a Parquet
    themselves call the same check through :func:`refuse_costly_input`.

    Verification's read-back is counted too: the joins price their fan-out
    before writing, but an estimate made of averages can underprice what the
    rows hold, and operations with no pre-count write whatever they write. An
    output MapSmith cannot afford to read back is an output it cannot report
    as verified — the refusal lands in the manifest as the operation's
    failure, with the file left on disk.
    """
    return refuse_costly_parquet(path)


def _zip_metadata_error(path: str, member: ZipInfo, detail: str) -> DomainValueError:
    return DomainValueError(
        f"{path}: archive metadata for member {member.filename!r} {detail}. "
        "The compressed stream and the declaration disagree. Extract the archive, "
        "rebuild it with a standard ZIP writer, and then read the extracted dataset."
    )


def _shapefile_member_layer(name: str) -> str | None:
    basename = PurePosixPath(name).name.casefold()
    for suffix in (
        ".shp.xml", ".shp", ".shx", ".dbf", ".prj", ".cpg", ".qix",
        ".sbn", ".sbx", ".aih", ".ain", ".aat", ".fix",
    ):
        if basename.endswith(suffix):
            return basename[: -len(suffix)]
    return None


def _stream_zip_member(raw: Any, path: str, member: ZipInfo, emit: Any) -> None:
    raw.seek(member.header_offset)
    header = raw.read(30)
    if len(header) != 30 or header[:4] != b"PK\x03\x04":
        raise _zip_metadata_error(path, member, "has no valid local header")
    flags, method = struct.unpack_from("<HH", header, 6)
    if flags & 1:
        raise DomainValueError(
            f"{path}: encrypted ZIP member {member.filename!r} cannot be cost-checked. "
            "Extract it before asking MapSmith to read it."
        )
    if method != member.compress_type:
        raise _zip_metadata_error(path, member, "declares two compression methods")
    name_length, extra_length = struct.unpack_from("<HH", header, 26)
    raw.seek(member.header_offset + 30 + name_length + extra_length)

    if member.compress_type == ZIP_STORED:
        if member.file_size != member.compress_size:
            raise _zip_metadata_error(path, member, "has unequal stored sizes")
        remaining = member.compress_size
        while remaining:
            chunk = raw.read(min(1024 * 1024, remaining))
            if not chunk:
                raise _zip_metadata_error(path, member, "ends before the stored data")
            remaining -= len(chunk)
            emit(chunk)
        return
    if member.compress_type != ZIP_DEFLATED:
        raise DomainValueError(
            f"{path}: ZIP member {member.filename!r} uses compression method "
            f"{member.compress_type}, which MapSmith cannot cost-check safely. "
            "Extract it with a trusted tool before asking MapSmith to read it."
        )

    decoder = zlib.decompressobj(-15)
    fed = 0
    while not decoder.eof:
        chunk = raw.read(1024 * 1024)
        if not chunk:
            raise _zip_metadata_error(path, member, "ends before the deflate stream")
        fed += len(chunk)
        pending = chunk
        while pending:
            output = decoder.decompress(pending, 1024 * 1024)
            pending = decoder.unconsumed_tail
            if output:
                emit(output)
            if decoder.eof:
                break
    consumed = fed - len(decoder.unused_data)
    if consumed != member.compress_size:
        raise _zip_metadata_error(path, member, "has the wrong compressed size")


def _refuse_costly_zip_stream(path: str, layer: str | None = None) -> tuple[int, int] | None:
    """Validate and price decoded streams without calling GDAL or the CRS reader."""
    if not str(path).lower().endswith(".zip"):
        return None
    try:
        on_disk = bytes_on_disk(path)
    except OSError:
        return None
    decoded = 0
    allowance = limits.input_memory_allowance(on_disk)
    with ExitStack() as stack:
        try:
            archive = stack.enter_context(ZipFile(path))
            raw = stack.enter_context(Path(path).open("rb"))
        except (OSError, BadZipFile):
            return None  # Not a ZIP after all: leave the driver and its error in charge.

        members = [member for member in archive.infolist() if not member.is_dir()]
        if layer is not None:
            selected = [
                member for member in members
                if _shapefile_member_layer(member.filename) == layer.casefold()
            ]
            if selected:
                members = selected
        for member in members:
            member_decoded = 0
            member_crc = 0

            def emit(data: bytes, member: ZipInfo = member) -> None:
                nonlocal decoded, member_decoded, member_crc
                member_decoded += len(data)
                if member_decoded > member.file_size:
                    raise _zip_metadata_error(path, member, "has the wrong decoded size")
                member_crc = zlib.crc32(data, member_crc)
                decoded += len(data)
                if limits.estimated_read_memory(0, decoded) > allowance:
                    limits.refuse_too_costly_a_read(
                        None, decoded, on_disk, path, complete=False
                    )

            _stream_zip_member(raw, path, member, emit)
            if member_decoded != member.file_size:
                raise _zip_metadata_error(path, member, "has the wrong decoded size")
            if member_crc != member.CRC:
                raise _zip_metadata_error(path, member, "has the wrong CRC")
    return decoded, on_disk


def _refuse_costly_zip(
    path: str,
    layer: str | None = None,
    _streamed: tuple[int, int] | None = None,
) -> tuple[int, int, int, int] | None:
    """Price a ZIP by its real decoded stream, then by its feature rows.

    Python's ZipExtFile stops at the declared uncompressed size, so it cannot
    detect a stream that hides more output behind smaller metadata. Read local
    headers and inflate DEFLATE independently with bounded output chunks. Check
    the real EOF, compressed size, decoded size and CRC before OGR sees the path.
    """
    if not str(path).lower().endswith(".zip"):
        return None
    streamed = _streamed if _streamed is not None else _refuse_costly_zip_stream(path, layer)
    if streamed is None:
        return None
    decoded, on_disk = streamed

    import pyogrio

    layers = [layer] if layer is not None else list(gpkg_layers(path) or [])
    rows = 0
    try:
        for name in layers or [None]:
            info = pyogrio.read_info(path, layer=name, force_feature_count=True)
            count = int(info.get("features") or 0)
            if count < 0:
                raise DomainValueError("the driver returned no feature count")
            rows += count
    except (OSError, ValueError, RuntimeError) as exc:
        raise DomainValueError(
            f"{path} cannot be sized before it is read: its driver cannot count "
            "the archive's features. Extract it and count the rows before asking "
            "MapSmith to read it."
        ) from exc
    limits.refuse_too_costly_a_read(rows, decoded, on_disk, path)
    return rows, decoded, 0, on_disk


def _bytes_on_disk(file: Path) -> int:
    """What the file occupies, not what it says it is long.

    A sparse file reports its logical length and holds almost nothing: a 3 GiB
    hole between the data and the footer of a 770 kB Parquet bought fifty
    million rows of entitlement (audit). Where the filesystem does not say what
    is allocated — some network and FUSE mounts report nothing for every file —
    the length is all there is to go by, and `SECURITY.md` says so.
    """
    length = file.stat().st_size
    allocated = 0
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        kernel32.GetCompressedFileSizeW.restype = ctypes.c_ulong
        kernel32.GetCompressedFileSizeW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_ulong)]
        high = ctypes.c_ulong(0)
        low = kernel32.GetCompressedFileSizeW(str(file), ctypes.byref(high))
        if low != 0xFFFFFFFF:
            allocated = (high.value << 32) + low
    else:
        allocated = getattr(file.stat(), "st_blocks", 0) * 512
    return min(length, allocated) if allocated else length


def bytes_on_disk(path: str) -> int:
    """What a dataset occupies on disk: :func:`_bytes_on_disk` for a file, the
    sum over its files for a directory dataset. For callers that price an
    operation against the bytes its inputs occupy (`limits` allowances) —
    never `st_size`, which a sparse file inflates into unearned allowance.
    """
    file = Path(path)
    if file.is_dir():
        # A directory dataset is read through the dataset reader, which skips
        # members whose name starts with `_` or `.`: bytes the reader never
        # opens must not earn the allowance they multiply (geo-review,
        # 2026-12 — a payload in `_ignored/` took a refused join back under
        # the limit). A directory no dataset reader recognises counts whole.
        try:
            import pyarrow.dataset as ds

            members = [Path(member) for member in ds.dataset(path, format="parquet").files]
        except (OSError, ValueError, RuntimeError):
            # Fallback for a directory no dataset reader recognises: count
            # everything EXCEPT what any dataset reader would skip — the
            # fallback must not reintroduce the invisible bytes it exists to
            # exclude (geo-review, 2026-12).
            members = [
                member
                for member in file.rglob("*")
                if member.is_file()
                and not any(
                    part.startswith(("_", ".")) for part in member.relative_to(file).parts
                )
            ]
        return sum(_bytes_on_disk(member) for member in members)
    return _bytes_on_disk(file)


#: Bytes a value of each fixed-width Parquet physical type decodes to. A
#: FIXED_LEN_BYTE_ARRAY carries its own length in the schema.
_FIXED_WIDTHS = {"BOOLEAN": 1, "INT32": 4, "FLOAT": 4, "INT64": 8, "DOUBLE": 8, "INT96": 12}

#: What a value costs for being an object, in the bytes the estimate multiplies
#: by eight: about 150 bytes each, whatever the value holds. A binary or a
#: string becomes a Python object and so does a decimal, a date or a time;
#: measured, a hundred decimal columns estimated at 73 MB by their width read
#: at 456, and eighty columns of 65 536 distinct two-byte values read at 221
#: bytes a value (audit, twice).
_OBJECT_VALUE_BYTES = 19
_OBJECT_LOGICAL_TYPES = {"DECIMAL", "DATE", "TIME"}

#: What a list and a struct cost for being one, in actual bytes: each list in a
#: column becomes an array and each struct a dictionary. Three million structs
#: of one small number in a list were 1.1 MB on disk, 129 MB by their widths
#: and 700 MB to read, 233 bytes a struct; three million short inner lists 168
#: bytes each (audit).
_LIST_OBJECT_BYTES = 170
_STRUCT_OBJECT_BYTES = 230

#: Bytes one counting batch may materialise, and the most rows it may hold.
#: The first is sized from what the footer says a row weighs, and a footer can
#: say anything: with its uncompressed size rewritten to nothing, 6000 rows of
#: 50 kB were decoded in one batch and the check itself peaked at 775 MB
#: (audit). The second does not depend on the footer. A thousand rows at a time
#: costs 0.2 s on a million ordinary points where 65 536 cost 0.1, and the same
#: file then peaks at 195 MB.
_COUNTING_BATCH_BYTES = 16_000_000
_COUNTING_BATCH_ROWS = 1024

#: Memory one look at a row group's dictionaries may take. Decoding a
#: dictionary costs about 150 bytes a distinct value however short, and a
#: single look at eighty columns of 65 536 values cost 990 MB (audit): the
#: columns are looked at in groups that fit this.
_DICTIONARY_PROBE_BYTES = 64_000_000


def _is_binary_like(kind: Any) -> bool:
    import pyarrow as pa

    return (
        pa.types.is_binary(kind)
        or pa.types.is_large_binary(kind)
        or pa.types.is_string(kind)
        or pa.types.is_large_string(kind)
    )


def _children(array: Any) -> list[Any]:
    """The arrays inside a nested Arrow array, or none."""
    import pyarrow as pa

    kind = array.type
    if pa.types.is_struct(kind):
        return [array.field(i) for i in range(kind.num_fields)]
    if pa.types.is_map(kind):
        return [array.keys, array.items]
    if pa.types.is_list(kind) or pa.types.is_large_list(kind) or pa.types.is_fixed_size_list(kind):
        return [array.flatten()]
    return []


def _variable_bytes(array: Any) -> int:
    """Bytes the binary and string values inside an Arrow array decode to.

    Inside, because they are not always at the top: a list of binaries, a
    struct with a string in it and a column typed as a dictionary of binaries
    all cost what their values add up to, and a count that looked only at
    top-level binary columns took them for nothing (audit: 249 MB to open
    where the estimate said 1). Fixed-width values are not counted here; the
    footer counts those.
    """
    import pyarrow as pa
    import pyarrow.compute as pc

    array = getattr(array, "storage", array)
    kind = array.type
    if pa.types.is_dictionary(kind):
        if not _is_binary_like(array.dictionary.type) or not len(array.dictionary):
            return 0
        lengths = pc.binary_length(array.dictionary)
        return pc.sum(pc.take(lengths, array.indices)).as_py() or 0
    if _is_binary_like(kind):
        return pc.sum(pc.binary_length(array)).as_py() or 0
    return sum(_variable_bytes(child) for child in _children(array))


def _object_bytes(array: Any) -> int:
    """Bytes the lists and structs inside an Arrow array cost for being objects.

    The footer counts the values at the bottom of a nested column and says
    nothing of how many lists and structs hold them, which is what they cost:
    one array for every list and one dictionary for every struct, at every
    level.
    """
    import pyarrow as pa

    array = getattr(array, "storage", array)
    kind = array.type
    if pa.types.is_dictionary(kind):
        return 0
    own = 0
    if pa.types.is_struct(kind):
        own = len(array) * _STRUCT_OBJECT_BYTES
    elif _children(array):
        own = len(array) * _LIST_OBJECT_BYTES
    return own + sum(_object_bytes(child) for child in _children(array))


def _longest_dictionary_value(array: Any) -> int:
    """Bytes of the longest value a dictionary inside this array holds.

    Asked of one row read with the dictionaries kept: where a column is
    dictionary encoded that hands back the whole dictionary and one index. A
    value 100 kB long and stored once is what makes a few thousand rows cost
    hundreds of megabytes, and this is where it shows — at the top level or
    inside a struct, where the first version of this did not look and the
    check itself ran to 820 MB on a file of 130 kB (audit).
    """
    import pyarrow as pa
    import pyarrow.compute as pc

    array = getattr(array, "storage", array)
    if pa.types.is_dictionary(array.type):
        if not _is_binary_like(array.dictionary.type) or not len(array.dictionary):
            return 0
        return pc.max(pc.binary_length(array.dictionary)).as_py() or 0
    return max((_longest_dictionary_value(child) for child in _children(array)), default=0)


def _counted_from_the_footer(plain: Any, path: str) -> tuple[int, int, int, list[dict[str, Any]]]:
    """`(rows, bytes of numbers, bytes of values, row groups that must be read)`.

    Refuses a footer that disagrees with itself. The file's row count, each row
    group's and the value count of every column that holds one value a row are
    the same number in anything a writer produces, and they are read by
    different parts of a reader: with only the row counts rewritten to 1, a
    counting pass stopped after one row and the read went on to all of them
    (audit, twice — the second time after the first fix).
    """
    footer, schema = plain.metadata, plain.schema
    leaves = [schema.column(j) for j in range(footer.num_columns)]
    rows = numbers = values = 0
    to_read = []
    for index in range(footer.num_row_groups):
        group = footer.row_group(index)
        variable = nested = 0
        columns: dict[str, int] = {}  # top-level columns to read, and what a look at their dictionaries may cost
        for j, leaf in enumerate(leaves):
            chunk = group.column(j)
            flat = leaf.max_repetition_level == 0
            top = leaf.path.split(".")[0]
            if flat and chunk.num_values != group.num_rows:
                raise DomainValueError(
                    f"{path} is not a Parquet file MapSmith will read: row group {index} "
                    f"declares a row count of {group.num_rows:,} and its column "
                    f"{leaf.path!r} holds {chunk.num_values:,} values. A writer produces "
                    "the same number for both; a file where they differ cannot be sized "
                    "before it is read."
                )
            if "." in leaf.path:
                columns.setdefault(top, 0)  # lists and structs are counted by reading
            if leaf.physical_type == "BYTE_ARRAY":
                variable += chunk.total_uncompressed_size
                values += chunk.num_values * _OBJECT_VALUE_BYTES
                look = chunk.num_values * 150 + chunk.total_uncompressed_size
                columns[top] = columns.get(top, 0) + (look if chunk.has_dictionary_page else 0)
                continue
            logical = getattr(leaf.logical_type, "type", "")
            if logical in _OBJECT_LOGICAL_TYPES:
                values += chunk.num_values * _OBJECT_VALUE_BYTES
                continue
            width = _FIXED_WIDTHS.get(leaf.physical_type) or max(leaf.length, 1)
            if flat and "." not in leaf.path:
                numbers += chunk.num_values * width
            elif flat:
                # A field of a struct: every field is an object in the row's
                # dictionary whatever its width. Two hundred booleans a row
                # were 65 MB by their width and 362 read (audit).
                values += chunk.num_values * max(width, 8)
            else:
                # Numbers in a list stay numbers; the lists are counted on reading.
                numbers += chunk.num_values * width
                nested += chunk.num_values * width
        rows += group.num_rows
        if columns and group.num_rows:
            to_read.append({
                "index": index,
                "columns": columns,
                "declared": variable,
                "per_row": (variable + nested) / group.num_rows,
            })
    if footer.num_rows != rows:
        raise DomainValueError(
            f"{path} is not a Parquet file MapSmith will read: it declares "
            f"{footer.num_rows:,} rows and its row groups {rows:,}."
        )
    return rows, numbers, values, to_read


def _dictionary_lengths(keeping: Any, index: int, columns: dict[str, int]) -> dict[str, int]:
    """The longest dictionary value of each column of a row group, a few columns at a time."""
    longest = dict.fromkeys(columns, 0)
    pending = [name for name, look in columns.items() if look]
    while pending:
        pack, cost = [pending.pop(0)], 0
        cost = columns[pack[0]]
        while pending and cost + columns[pending[0]] <= _DICTIONARY_PROBE_BYTES:
            cost += columns[pending[0]]
            pack.append(pending.pop(0))
        for batch in keeping.iter_batches(batch_size=1, row_groups=[index], columns=pack):
            for name, column in zip(batch.schema.names, batch.columns, strict=True):
                longest[name] = _longest_dictionary_value(column)
            break
    return longest


def refuse_costly_input(path: str) -> tuple[int, int, int, int] | None:
    """For an engine that opens an input itself: the check this reader makes.

    `calculate_field` and the DuckDB and Sedona joins hand the file to another
    engine, which streams it, and then read their own output back in full: two
    million identical rows in 30 kB went through `calculate_field` to
    `verified: true` at 926 MB (audit). Parquet and compressed archives are
    counted, here as in :func:`read_vector`.

    Returns what the counting pass found — ``(rows, value bytes, number bytes,
    bytes on disk)`` — or None for a format whose read its size on disk bounds.
    """
    if str(path).lower().endswith(".parquet"):
        return refuse_costly_parquet(path)
    return _refuse_costly_zip(path)


def refuse_costly_parquet(path: str) -> tuple[int, int, int, int]:
    """Refuse a Parquet input that would take more memory to read than it may.

    Every path that opens a caller's Parquet comes here first: this reader,
    and the engines that hand the file to DuckDB or Sedona and then read their
    own output back in full. `limits.refuse_too_costly_a_read` has the
    arithmetic and the measurements; this is where its numbers come from.

    Rows, fixed-width values and the number of values that become objects are
    counted from the footer, which costs nothing. Binary and string values,
    wherever they sit, are read and their lengths added up, and so are the
    lists and structs of nested columns, which the footer does not count. A
    column whose dictionary holds a value far longer than its row group spends
    per row is a column of repeated values: it is read alone, from the
    dictionary and its indices, and the values are never written out. The rest
    is read plainly, which is ten times faster on values that do not repeat,
    a thousand rows at a time. The pass as a whole is bounded by the
    uncompressed size the footer declares, which is checked first.
    """
    import pyarrow.dataset as ds
    import pyarrow.parquet as pq

    # A directory of Parquet files is one dataset to GeoPandas, and was read as
    # one before this check existed. Counted from the files the dataset reader
    # itself will open, whatever they are called: a glob for `*.parquet` let a
    # directory through with its rows in a file named `big.pq` (audit).
    files = (
        [Path(file) for file in ds.dataset(path, format="parquet").files]
        if Path(path).is_dir()
        else [Path(path)]
    )
    on_disk = sum(_bytes_on_disk(file) for file in files)
    allowance = limits.input_memory_allowance(on_disk)

    rows = numbers = values = declared = 0
    plans = []
    for file in files:
        # One reader for the footer and the plain pass, whatever the number of
        # row groups: opening the file again for each made a thousand groups
        # take 9 s to count (audit).
        plain = pq.ParquetFile(file)
        in_file, file_numbers, file_values, to_read = _counted_from_the_footer(plain, path)
        rows += in_file
        numbers += file_numbers
        values += file_values
        declared += sum(group["declared"] for group in to_read)
        plans.extend((file, plain, group) for group in to_read)

    def refuse_if_over(counted: int, *, complete: bool) -> None:
        limits.refuse_too_costly_a_read(
            rows, counted, on_disk, path, number_bytes=numbers, complete=complete
        )

    # The rows and what the footer counts, then what it says has to be
    # decompressed: all before any page is touched.
    refuse_if_over(values, complete=False)
    refuse_if_over(values + declared, complete=False)

    keepers: dict[Path, Any] = {}
    read = objects = 0

    def count(reader: Any, index: int, names: list[str], batch_rows: int) -> None:
        nonlocal read, objects
        for batch in reader.iter_batches(batch_size=batch_rows, row_groups=[index], columns=names):
            read += sum(_variable_bytes(column) for column in batch.columns)
            objects += sum(_object_bytes(column) for column in batch.columns)
            counted = values + read + objects // limits.INPUT_MEMORY_PER_VALUE_BYTE
            if limits.estimated_read_memory(rows, counted, numbers) > allowance:
                refuse_if_over(counted, complete=False)

    for file, plain, group in plans:
        if file not in keepers:
            leaves = [plain.schema.column(j) for j in range(plain.metadata.num_columns)]
            paths = [leaf.path for leaf in leaves if leaf.physical_type == "BYTE_ARRAY"]
            keepers[file] = pq.ParquetFile(file, read_dictionary=paths) if paths else None
        keeping, index, per_row = keepers[file], group["index"], group["per_row"]
        longest = (
            _dictionary_lengths(keeping, index, group["columns"])
            if keeping is not None
            else dict.fromkeys(group["columns"], 0)
        )
        repeated = [name for name, length in longest.items() if length > 8 * per_row]
        ordinary = [name for name in longest if name not in repeated]
        widest = max([per_row, 1, *(longest[name] for name in ordinary)])
        if ordinary:
            rows_at_once = int(min(_COUNTING_BATCH_ROWS, max(1, _COUNTING_BATCH_BYTES // widest)))
            count(plain, index, ordinary, rows_at_once)
        for name in repeated:
            count(keeping, index, [name], _COUNTING_BATCH_ROWS)
    counted = values + max(read, declared) + objects // limits.INPUT_MEMORY_PER_VALUE_BYTE
    refuse_if_over(counted, complete=True)
    # What the join pre-counts and the merge sum are priced from: returning the
    # count costs nothing, it was made anyway.
    return rows, counted, numbers, on_disk


def estimated_row_bytes(path: str) -> tuple[float, float, int]:
    """``(value bytes per row, number bytes per row, bytes on disk)`` for a join's pre-count.

    The join counts its matches before writing and prices each output row as
    the average input row. For Parquet the counting pass has just made those
    numbers, and making them refuses an input the engine may not read — the
    same enforcement :func:`refuse_costly_input` always carried. A ZIP uses
    its decoded bytes and feature rows. For the remaining formats the size on
    disk bounds the read, so the per-row cost is the file spread over its rows
    in the units of the estimate (held memory is about the disk size); a driver
    that cannot count rows cheaply prices them at zero and lets the read-back
    be the net for that case.
    """
    if str(path).lower().endswith(".parquet"):
        rows, values, numbers, on_disk = refuse_costly_parquet(path)
        if not rows:
            return 0.0, 0.0, on_disk
        return values / rows, numbers / rows, on_disk
    if archive := _refuse_costly_zip(path):
        rows, values, numbers, on_disk = archive
        if not rows:
            return 0.0, 0.0, on_disk
        return values / rows, numbers / rows, on_disk
    on_disk = bytes_on_disk(path)
    import pyogrio

    try:
        # Cheap metadata answers -1 where counting costs a scan (GML, MapInfo):
        # taken as a row count, that minus priced every output row NEGATIVELY
        # and turned the join's pre-count off (security audit, 2026-12). The
        # count is forced; one scan of this file is bounded by its size.
        rows = int(pyogrio.read_info(path, force_feature_count=True).get("features") or 0)
    except (OSError, ValueError, RuntimeError):
        # Every pyogrio error derives from RuntimeError; a driver that cannot
        # count the rows cheaply prices them at zero, and the read-back is the
        # net for that case.
        rows = 0
    if rows < 0:
        raise DomainValueError(
            f"{path} cannot be sized before it is read: its driver cannot count "
            "its rows, so a join cannot price what writing the result would "
            "cost. Join it with engine='geopandas', which prices the frames it "
            "actually reads."
        )
    if not rows:
        return 0.0, 0.0, on_disk
    return on_disk / (limits.INPUT_MEMORY_PER_VALUE_BYTE * rows), 0.0, on_disk


def estimated_read_cost(path: str) -> tuple[int, int]:
    """``(estimated bytes to read it, bytes on disk)``, for a merge's sum.

    Parquet and ZIP inputs are priced by their counting passes; the remaining
    formats cannot hide what they hold, so their read costs about what they occupy.
    """
    if str(path).lower().endswith(".parquet"):
        rows, values, numbers, on_disk = refuse_costly_parquet(path)
        return limits.estimated_read_memory(rows, values, numbers), on_disk
    if archive := _refuse_costly_zip(path):
        rows, values, numbers, on_disk = archive
        return limits.estimated_read_memory(rows, values, numbers), on_disk
    on_disk = bytes_on_disk(path)
    return on_disk, on_disk


def read_named_layer(path: str, layer: str) -> gpd.GeoDataFrame:
    """One named layer of a multi-layer container.

    The counterpart of :func:`refuse_ambiguous_container`: that function exists
    because nobody chose, and this one because somebody did. The ambiguity the
    refusal protects against is gone the moment a name is given, so this is the
    one read that is allowed past it — and it lives here, with every other
    "open a vector dataset" decision, rather than at the call site. #28 was that
    decision in six copies with four of them missing a branch.

    An unknown name is refused with the real list rather than answered with an
    empty frame: a typo and an empty layer are different problems, and only one
    of them is the caller's data.
    """
    # Before asking OGR anything: a GeoParquet has no layers to choose between,
    # and whether GDAL can even list it depends on whether the build has the
    # Arrow driver. Deciding by installed driver is how the same call reads one
    # file two ways on two machines — and `read_vector` routes .parquet away
    # from OGR on purpose, for the 2.0 types and the CRS-declaration branch.
    if str(path).lower().endswith(".parquet"):
        raise DomainValueError(
            f"{path} is a GeoParquet: a single dataset, with no layers to choose "
            "between. Read it directly — there is nothing to extract."
        )
    streamed = _refuse_costly_zip_stream(path, layer)
    _refuse_declared(path, _zip_checked=streamed is not None)
    available = gpkg_layers(path)
    if not available:
        raise DomainValueError(
            f"{path} holds no listable layers. It is either a single-dataset format "
            "— a GeoJSON, a shapefile — which needs no extraction and can be read "
            "directly, or it is not an OGR source at all."
        )
    if layer not in available:
        raise DomainValueError(
            f"{path} has no layer {layer!r}. It holds: {sorted(available)}. Layer "
            "names are case-sensitive; describe_dataset lists them with their "
            "feature counts and geometry types."
        )
    _refuse_costly_zip(path, layer=layer, _streamed=streamed)
    return _checked(gpd.read_file(path, layer=layer), path)


def read_vector_or_table(path: str) -> gpd.GeoDataFrame:
    """As :func:`read_vector`, but a Parquet file with no geometry *at all*
    becomes a frame with an empty geometry column instead of an error.

    Only verification wants this, and it wants one more thing: for a
    GeoPackage, the layer named after the file stem. Verification runs on
    outputs, which MapSmith wrote and named itself, and GDAL handing back the
    first layer would verify a layer the operation never wrote and mark an
    unchecked output as verified. On *inputs* that same preference would fork
    from every other component (see :func:`read_vector`), so it stays here.
    """
    lower = str(path).lower()
    if lower.endswith(".parquet"):
        _refuse_declared(path)
        # The backstop: an output the server cannot afford to read back cannot
        # be reported as verified. The joins price their fan-out before
        # writing; this is the net for every path that writes without one.
        _refuse_more_rows_than_the_file_pays_for(path)
        return _checked(_read_geoparquet(path, allow_no_geometry=True), path)
    if lower.endswith(".gpkg"):
        stem = Path(path).stem
        layers = gpkg_layers(path) or []
        if stem in layers:
            _refuse_declared(path)
            return _checked(gpd.read_file(path, layer=stem), path)
        if len(layers) > 1:
            # Verification-only tolerance, chosen on purpose rather than
            # inherited from GDAL: a foreign multi-layer container must still
            # be INSPECTABLE for its defects so the checks land in a manifest,
            # and the repair separately refuses to rewrite containers.
            # Operational reads refuse this same case outright (#29).
            _refuse_declared(path)
            return _checked(gpd.read_file(path, layer=layers[0]), path)
    return read_vector(path)


def read_vector_capped(path: str, cap: int) -> tuple[gpd.GeoDataFrame, int, list[float] | None]:
    """``(at most cap rows, total feature count, full native bounds)``.

    OGR formats read only ``cap`` features and take count and bounds from the
    layer metadata, with no full scan. GeoParquet currently reads fully and
    subsets in memory — a pushdown read is a known follow-up. The count and the
    bounds always describe the WHOLE dataset, so a truncated preview never lies
    about the extent it stands for.
    """
    if str(path).lower().endswith(".parquet"):
        gdf = read_vector(path)
        total = len(gdf)
        bounds = [float(v) for v in gdf.total_bounds] if total else None
        return gdf.head(cap), total, bounds

    import pyogrio

    streamed = _refuse_costly_zip_stream(path)
    _refuse_declared(path, _zip_checked=streamed is not None)
    refuse_ambiguous_container(path)
    _refuse_costly_zip(path, _streamed=streamed)
    info = pyogrio.read_info(path)
    total = int(info.get("features") or -1)
    meta_bounds = info.get("total_bounds")
    if total < 0 or meta_bounds is None:  # driver without cheap metadata
        gdf = read_vector(path)
        total = len(gdf)
        bounds = [float(v) for v in gdf.total_bounds] if total else None
        return gdf.head(cap), total, bounds
    return _checked(gpd.read_file(path, max_features=cap), path), total, [float(v) for v in meta_bounds]


def crs_reason(frame: Any) -> str | None:
    """Why this frame has no CRS, when we know — see :data:`CRS_REASON`."""
    attrs = getattr(frame, "attrs", None) or {}
    return attrs.get(CRS_REASON)


def no_crs_message(frame: Any, base: str) -> str:
    """``base``, plus the reader's explanation when it has one.

    Several operations refuse a CRS-less input themselves, before
    ``verify_loaded_inputs`` can run, and each one used to throw the reason
    away — so the same file got an honest message from ``clip`` and a blind one
    from ``buffer_layer``. The reason belongs to the read, not to the caller
    that happens to notice first.
    """
    reason = crs_reason(frame)
    return f"{base} {reason[0].upper() + reason[1:]}" if reason else base


def refuse_missing_geometry(frame: Any, path: str, consequence: str) -> None:
    """Refuse features with no geometry, or an empty one, saying what they would do.

    An operation that has nowhere to put a feature without a position either
    crashed on it -- `thin_points` with an AttributeError, the sampler turning
    a NaN coordinate into a cell index, the line operations sorting a set
    holding None -- or would have to drop it without saying so. Refused, with
    the count and the consequence, like `cluster_points_by_distance` does
    (found by review, 2026-09-29).
    """
    import shapely

    geoms = frame.geometry.to_numpy()
    missing = int((shapely.is_missing(geoms) | shapely.is_empty(geoms)).sum())
    if missing:
        raise DomainValueError(
            f"{path} has {missing} feature(s) with no or an empty geometry. "
            f"{consequence} Remove those features first."
        )
