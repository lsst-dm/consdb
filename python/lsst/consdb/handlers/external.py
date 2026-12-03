# This file is part of consdb.
#
# Developed for the LSST Data Management System.
# This product includes software developed by the LSST Project
# (http://www.lsst.org).
# See the COPYRIGHT file at the top-level directory of this distribution
# for details of code ownership.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

import logging
from typing import Any

import astropy.time
import sqlalchemy
import sqlalchemy.dialects.postgresql
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Path, Query
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from ..cdb_schema import (
    AllowedFlexType,
    AllowedFlexTypeEnum,
    InstrumentTable,
    ObservationIdType,
    ObsTypeEnum,
    convert_to_flex_type,
)
from ..config import config
from ..consistency_queries import CONSISTENCY_QUERIES
from ..dependencies import (
    InstrumentName,
    get_db,
    get_instrument_list,
    get_instrument_table,
    get_logger,
    require_writer,
)
from ..exceptions import BadValueException
from ..models import (
    AddKeyRequestModel,
    AddKeyResponseModel,
    IndexResponseModel,
    InsertDataModel,
    InsertDataResponse,
    InsertFlexDataModel,
    InsertFlexDataResponse,
    InsertMultipleRequestModel,
    InsertMultipleResponseModel,
    QueryRequestModel,
    QueryResponseModel,
    TableConsistencyModel,
)
from .consistency_page import TABLE_CONSISTENCY_HTML

external_router = APIRouter()
"""FastAPI router for all external handlers."""


@external_router.get(
    "/",
    description="Application root",
    summary="Application root",
)
def external_root(
    instrument_list: list[str] = Depends(get_instrument_list),
) -> IndexResponseModel:
    """Application root URL /consdb/."""

    return IndexResponseModel(
        name=config.name,
        version=config.version,
        description=config.description,
        repository_url=config.repository_url,
        documentation_url=config.documentation_url,
        instruments=instrument_list,
        obs_types=[o.value for o in ObsTypeEnum],
        dtypes=[d.value for d in AllowedFlexTypeEnum],
    )


@external_router.get(
    "/table_consistency",
    summary="Interactive table consistency report",
    description=(
        "Self-contained HTML page that displays consistency-rule violations for "
        "an instrument and observing day, fetched from the JSON endpoint below."
    ),
    response_class=HTMLResponse,
    include_in_schema=False,
)
def table_consistency_page() -> HTMLResponse:
    """Serve the interactive table consistency report page."""

    return HTMLResponse(content=TABLE_CONSISTENCY_HTML)


@external_router.get(
    "/table_consistency/{instrument}/{day_obs}",
    summary="Report table consistency rule violations for one observing day",
    description=(
        "Return one row per consistency-rule violation for the requested "
        "instrument and observing day, identified by (rule, day_obs, seq_num)."
    ),
)
def table_consistency(
    instrument: str = Path(title="Instrument name"),
    day_obs: int = Path(title="Observation day in YYYYMMDD format"),
    db: Session = Depends(get_db),
    logger: logging.Logger = Depends(get_logger),
) -> list[TableConsistencyModel]:
    """Return consistency-rule violations for one observing day."""

    instrument_lower = instrument.lower()
    if instrument_lower not in CONSISTENCY_QUERIES:
        raise BadValueException("instrument", instrument, list(CONSISTENCY_QUERIES.keys()))
    query = CONSISTENCY_QUERIES[instrument_lower]

    logger.info(
        "table consistency query for instrument=%s day_obs=%s",
        instrument_lower,
        day_obs,
    )
    rows = db.execute(sqlalchemy.text(query), {"day_obs": day_obs}).mappings().all()
    return [TableConsistencyModel.model_validate(row) for row in rows]


@external_router.post(
    "/flex/{instrument}/{obs_type}/addkey",
    dependencies=[Depends(require_writer)],
    summary="Add a flexible metadata key",
    description="Add a flexible metadata key for the specified instrument and obs_type.",
)
def add_flexible_metadata_key(
    instrument: InstrumentName,
    obs_type: ObsTypeEnum,
    data: AddKeyRequestModel,
    db: Session = Depends(get_db),
    logger: logging.Logger = Depends(get_logger),
    instrument_table: InstrumentTable = Depends(get_instrument_table),
) -> AddKeyResponseModel:
    """Add a key to a flexible metadata table."""

    schema_table = instrument_table.get_flexible_metadata_schema(obs_type)
    insert_stmt = schema_table.insert().values(
        key=data.key,
        dtype=data.dtype.value,
        doc=data.doc,
        unit=data.unit,
        ucd=data.ucd,
    )
    db.execute(insert_stmt)
    db.commit()
    # Update cached copy without re-querying database.
    instrument_table.flexible_metadata_schemas[obs_type.lower()][data.key] = [
        data.dtype.value,
        data.doc,
        data.unit,
        data.ucd,
    ]
    return AddKeyResponseModel(
        message="Key added to flexible metadata",
        key=data.key,
        instrument=instrument,
        obs_type=obs_type,
    )


@external_router.get(
    "/flex/{instrument}/{obs_type}/schema",
    summary="Get all flexible metadata keys",
    description="Flex schema for the given instrument and observation type.",
)
def get_flexible_metadata_keys(
    instrument: InstrumentName = Path(title="Instrument name"),
    obs_type: ObsTypeEnum = Path(title="Observation type"),
    instrument_table: InstrumentTable = Depends(get_instrument_table),
) -> dict[str, tuple[str, str, str | None, str | None]]:
    """Returns the flex schema for the given instrument and
    observation type.
    """

    obs_type = obs_type.lower()
    _ = instrument_table.compute_flexible_metadata_table_name(obs_type)
    instrument_table.refresh_flexible_metadata_schema(obs_type)

    return instrument_table.flexible_metadata_schemas[obs_type]


@external_router.get(
    "/flex/{instrument}/{obs_type}/obs/{obs_id}",
    description="Flex schema for the given instrument and observation type.",
)
def get_flexible_metadata(
    instrument: InstrumentName,
    obs_type: ObsTypeEnum = Path(title="Observation type"),
    obs_id: ObservationIdType = Path(title="Observation ID"),
    k: list[str] = Query([], title="Columns to retrieve"),
    db: Session = Depends(get_db),
    logger: logging.Logger = Depends(get_logger),
    instrument_table: InstrumentTable = Depends(get_instrument_table),
) -> dict[str, AllowedFlexType]:
    """Retrieve values for an observation from a flexible metadata table."""

    table = instrument_table.get_flexible_metadata_table(obs_type)
    schema = instrument_table.flexible_metadata_schemas[obs_type]
    result = {}

    query = db.query(table.c.key, table.c.value).filter(table.c.obs_id == obs_id)
    if len(k) > 0:
        query = query.filter(table.c.key.in_(k))
    rows = query.all()
    for key, value in rows:
        if key not in schema:
            instrument_table.refresh_flexible_metadata_schema(obs_type)
        schema = instrument_table.flexible_metadata_schemas[obs_type]
        dtype = schema[key][0]
        result[key] = convert_to_flex_type(AllowedFlexTypeEnum(dtype), value)
    return result


@external_router.post(
    "/flex/{instrument}/{obs_type}/obs/{obs_id}",
    dependencies=[Depends(require_writer)],
)
def insert_flexible_metadata(
    instrument: InstrumentName,
    obs_type: ObsTypeEnum,
    obs_id: ObservationIdType,
    data: InsertFlexDataModel = Body(title="Data to insert or update"),
    u: int | None = Query(0, title="Update if exists"),
    db: Session = Depends(get_db),
    logger: logging.Logger = Depends(get_logger),
    instrument_table: InstrumentTable = Depends(get_instrument_table),
) -> InsertFlexDataResponse:
    """Insert or update key/value pairs in a flexible metadata table."""
    table = instrument_table.get_flexible_metadata_table(obs_type)
    schema = instrument_table.flexible_metadata_schemas[obs_type]

    value_dict = data.values
    if any(key not in schema for key in value_dict):
        instrument_table.refresh_flexible_metadata_schema(obs_type)
        schema = instrument_table.flexible_metadata_schemas[obs_type]
    for key, value in value_dict.items():
        if key not in schema:
            raise BadValueException("key", key, list(schema.keys()))

        # check value against dtype
        dtype = schema[key][0]
        if dtype != type(value).__name__:
            raise BadValueException(f"{dtype} value", value, [type(value).__name__])

    # N.B. all tables handled by this function have multi column primary keys,
    # so no need to check whether this is the case or to branch accordingly.

    if obs_type == "exposure":
        day_obs, seq_num = instrument_table.get_day_obs_and_seq_num(obs_id)
        primary_key_columns = ["day_obs", "seq_num", "key"]
        primary_key_values = {"day_obs": day_obs, "seq_num": seq_num}
    elif obs_type == "ccdexposure":
        day_obs, seq_num, detector = instrument_table.get_day_obs_and_seq_num_and_detector(obs_id)
        primary_key_columns = ["day_obs", "seq_num", "detector", "key"]
        primary_key_values = {"day_obs": day_obs, "seq_num": seq_num, "detector": detector}
    else:
        raise BadValueException("obs_type", obs_type, ["exposure", "ccdexposure"])

    for key, value in value_dict.items():
        value_str = str(value)

        # Make sure all required columns are present in the insert.
        values = {"obs_id": obs_id, "key": key, "value": value_str} | primary_key_values

        stmt: sqlalchemy.sql.dml.Insert
        stmt = sqlalchemy.dialects.postgresql.insert(table).values(**values)
        if u != 0:
            stmt = stmt.on_conflict_do_update(index_elements=primary_key_columns, set_={"value": value_str})

        logger.debug(str(stmt))
        _ = db.execute(stmt)

        db.commit()
    return InsertFlexDataResponse(
        message="Flexible metadata inserted",
        instrument=instrument,
        obs_type=obs_type,
        obs_id=obs_id,
    )


def validate_columns(
    table_obj: sqlalchemy.sql.schema.Table, valdict: dict[str, Any], check_for_missing: bool = True
) -> None:
    """Checks for extra or missing columns in the dictionary.

    All items in the dictionary must correspond to a column name in table_obj,
    and all non-nullable columns in table_obj must be present in valdict.

    Parameters
    ----------
    table_obj : `~sqlalchemy.sql.schema.Table`
        The table into which valdict will be inserted.
    valdict : `dict[str, Any]`
        The data that will be inserted into the table.
    check_for_missing : `bool`
        If True, make sure all of the non-nullable columns
        in the table_obj table are contained in valdict.

    Raises
    ------
    BadValueException
        If valdict is not compatible with the table_obj table.
    """
    # Check for missing columns in valdict.
    if check_for_missing:
        missing_columns = []
        for column in table_obj.columns:
            if not column.nullable and column.name not in valdict:
                missing_columns.append(column.name)

        if missing_columns:
            raise BadValueException("missing columns", ",".join(missing_columns))

    # Check for extra columns in valdict that would be unconsumed.
    valid_columns = {column.name for column in table_obj.columns}
    extra_columns = set(valdict.keys()) - valid_columns
    if extra_columns:
        raise BadValueException("extra columns", ",".join(extra_columns))

    # JSON objects and arrays are only meaningful for JSON/JSONB columns.
    # Request validation accepts them for any column because it has no view of
    # the schema, so reject the mismatched ones here; otherwise psycopg fails
    # to adapt the value and the driver error surfaces as a 500.
    non_json_columns = [
        name
        for name, value in valdict.items()
        if isinstance(value, (dict, list)) and not isinstance(table_obj.columns[name].type, sqlalchemy.JSON)
    ]
    if non_json_columns:
        raise BadValueException("JSON value for non-JSON columns", ",".join(sorted(non_json_columns)))


# ---------------------------------------------------------------------------
# /insert/ endpoint family
#
# These endpoints write rows into a per-instrument schema
# (``cdb_{instrument}``).
#
# Three URL shapes address a row three different ways; all four endpoint
# variants share the same body model (column/value pairs) and the same
# upsert semantics (``?u=0`` -> insert only, ``?u=1`` -> upsert against the
# table's primary key on conflict).
#
#   POST /insert/{instr}/{table}/by_seq_num/{day_obs}/{seq_num}
#       Composite key supplied by the URL. Body carries the remaining
#       columns. Used for exposure-level child tables whose primary key is
#       ``(day_obs, seq_num)``.
#
#   POST /insert/{instr}/{table}/by_seq_num/{day_obs}/{seq_num}/{detector}
#       Same shape with a trailing ``detector`` segment, for ccdexposure-
#       level child tables whose primary key is ``(day_obs, seq_num,
#       detector)``.
#
#   POST /insert/{instr}/{table}/obs/{obs_id}
#       Older, more permissive form. The URL carries the natural-id column
#       (``visit_id``, ``exposure_id``, ``ccdvisit_id``, ``ccdexposure_id``,
#       ...) and any missing composite-key columns are looked up from the
#       parent table via ``InstrumentTable.composite_key_for``. New code
#       should prefer the ``by_seq_num`` forms above.
#
#   POST /insert/{instr}/{table}
#       Bulk variant of the ``obs/`` form. Body is an ``obs_dict`` keyed by
#       natural id; each value follows the per-row path.
#
# Column validation lives in ``validate_columns()``: it rejects extra
# columns and (when ``u=0``) missing non-nullable columns.
#
# The parent ``exposure`` and ``ccdexposure`` tables are owned by the hinfo
# service, which writes them directly from the header service. None of these
# endpoints may touch them: they hold the rows every child table's composite
# key is resolved against.
# ---------------------------------------------------------------------------

INSERT_FORBIDDEN_TABLES = frozenset({"exposure", "ccdexposure"})


def _day_obs_tables(instrument_table: InstrumentTable, forbidden: set[str]) -> list[str]:
    """Names of the tables the insert endpoints accept.

    Those with a ``day_obs`` column, minus the hinfo-owned tables in
    ``forbidden``. Only computed on the error path, as the suggestion list
    in a ``BadValueException``.
    """
    return [
        name
        for name, table in instrument_table.schemas.tables.items()
        if "day_obs" in table.columns and name not in forbidden
    ]


def _insert_by_day_obs_seq_num(
    instrument: InstrumentName,
    table: str,
    day_obs: int,
    seq_num: int,
    detector: int | None,
    data: InsertDataModel = Body(title="Data to insert or update"),
    u: int | None = Query(0, title="Update if data already exist"),
    db: Session = Depends(get_db),
    logger: logging.Logger = Depends(get_logger),
    instrument_table: InstrumentTable = Depends(get_instrument_table),
) -> InsertDataResponse:
    """Shared implementation for the two ``by_seq_num`` endpoints.

    ``detector`` is ``None`` for the two-segment URL and an int for the
    three-segment URL; the on-conflict key is widened accordingly.
    """

    # Accept either ccdvisit1_quicklook or cdb_lsstcam.ccdvisit1_quicklook
    # form in the URL; canonicalize to the fully-qualified form for the table
    # lookup.
    schema = f"cdb_{instrument}."
    table_name = table.lower()
    if not table.lower().startswith(schema):
        table_name = schema + table_name

    forbidden = {schema + name for name in INSERT_FORBIDDEN_TABLES}

    if table_name in forbidden or table_name not in instrument_table.schemas.tables:
        raise BadValueException("table", table_name, _day_obs_tables(instrument_table, forbidden))

    # by_seq_num is only meaningful for tables that actually have
    # day_obs + seq_num. Reject anything else with the list of valid targets.
    table_obj = instrument_table.schemas.tables[table_name]
    if "day_obs" not in table_obj.columns:
        raise BadValueException("table", table_name, _day_obs_tables(instrument_table, forbidden))

    # The URL provides day_obs/seq_num/detector authoritatively; the body
    # carries everything else. Layer URL values on top of body values so the
    # URL wins on any accidental overlap.
    valdict_insert = data.values | {"day_obs": day_obs, "seq_num": seq_num}
    if detector is not None:
        valdict_insert["detector"] = detector
    validate_columns(table_obj, valdict_insert, u == 0)

    # ON CONFLICT key matches the URL-supplied composite key, not the table's
    # full primary key. This means upsert semantics align with what the caller
    # addressed in the URL: same (day_obs, seq_num[, detector]) -> update.
    #
    # The SET clause is built from ``valdict_insert`` (URL-overlaid) with the
    # conflict columns stripped: any body-supplied values for those columns
    # are deliberately ignored — the URL is authoritative, and we never
    # rewrite the matched row's key.
    stmt: sqlalchemy.sql.dml.Insert
    stmt = sqlalchemy.dialects.postgresql.insert(table_obj).values(valdict_insert)
    if u != 0:
        conflict_columns = ["day_obs", "seq_num"]
        if detector is not None:
            conflict_columns.append("detector")
        update_dict = {k: v for k, v in valdict_insert.items() if k not in conflict_columns}
        stmt = stmt.on_conflict_do_update(index_elements=conflict_columns, set_=update_dict)
    logger.debug(str(stmt))
    _ = db.execute(stmt)
    db.commit()
    obs_id = (day_obs, seq_num, detector) if detector is not None else (day_obs, seq_num)
    return InsertDataResponse(
        message="Data inserted",
        instrument=instrument,
        obs_id=obs_id,
        table=table_name,
    )


@external_router.post(
    "/insert/{instrument}/{table}/by_seq_num/{day_obs}/{seq_num}",
    dependencies=[Depends(require_writer)],
    summary="Insert data row indexed by day_obs and seq_num",
)
def insert_by_day_obs_seq_num(
    instrument: InstrumentName,
    table: str,
    day_obs: int,
    seq_num: int,
    data: InsertDataModel = Body(title="Data to insert or update"),
    u: int | None = Query(0, title="Update if data already exist"),
    db: Session = Depends(get_db),
    logger: logging.Logger = Depends(get_logger),
    instrument_table: InstrumentTable = Depends(get_instrument_table),
) -> InsertDataResponse:
    return _insert_by_day_obs_seq_num(
        instrument,
        table,
        day_obs,
        seq_num,
        None,
        data,
        u,
        db,
        logger,
        instrument_table,
    )


@external_router.post(
    "/insert/{instrument}/{table}/by_seq_num/{day_obs}/{seq_num}/{detector}",
    dependencies=[Depends(require_writer)],
    summary="Insert data row indexed by day_obs, seq_num, and detector",
)
def insert_by_day_obs_seq_num_detector(
    instrument: InstrumentName,
    table: str,
    day_obs: int,
    seq_num: int,
    detector: int = Path(title="Detector number (if applicable)"),
    data: InsertDataModel = Body(title="Data to insert or update"),
    u: int | None = Query(0, title="Update if data already exist"),
    db: Session = Depends(get_db),
    logger: logging.Logger = Depends(get_logger),
    instrument_table: InstrumentTable = Depends(get_instrument_table),
) -> InsertDataResponse:
    return _insert_by_day_obs_seq_num(
        instrument,
        table,
        day_obs,
        seq_num,
        detector,
        data,
        u,
        db,
        logger,
        instrument_table,
    )


@external_router.post(
    "/insert/{instrument}/{table}/obs/{obs_id}",
    dependencies=[Depends(require_writer)],
    summary="Insert data row",
)
def insert(
    instrument: InstrumentName,
    table: str,
    obs_id: ObservationIdType,
    data: InsertDataModel = Body(title="Data to insert or update"),
    u: int | None = Query(0, title="Update if data already exist"),
    db: Session = Depends(get_db),
    logger: logging.Logger = Depends(get_logger),
    instrument_table: InstrumentTable = Depends(get_instrument_table),
) -> InsertDataResponse:
    """Insert or update column/value pairs in a ConsDB table.

    Not recommended for new code. Instead, using the endpoint at
    `/insert/{instrument}/{table}/by_seq_num/{day_obs}/{seq_num}` or
    `/insert/{instrument}/{table}/by_seq_num/{day_obs}/{seq_num}/{detector}`
    is recommended.
    """

    schema = f"cdb_{instrument}."
    table_name = table.lower()
    if not table.lower().startswith(schema):
        table_name = schema + table_name

    # Verify that this table is allowed with this endpoint.
    forbidden = {schema + name for name in INSERT_FORBIDDEN_TABLES}

    if table_name in forbidden or table_name not in instrument_table.schemas.tables:
        raise BadValueException("table", table_name, _day_obs_tables(instrument_table, forbidden))

    table_obj = instrument_table.schemas.tables[table_name]
    if "day_obs" not in table_obj.columns:
        raise BadValueException("table", table_name, _day_obs_tables(instrument_table, forbidden))

    # The URL's ``obs_id`` is the value of whatever natural-id column this
    # table uses (visit_id for visit1_quicklook, ccdvisit_id for
    # ccdvisit1_quicklook, etc.). ``obs_id_column`` resolves that mapping.
    valdict = data.values
    obs_id_colname = instrument_table.obs_id_column[table_name]
    valdict[obs_id_colname] = obs_id

    # Look up any composite-key columns the body omitted; merge so body
    # values win on collisions. Unlike ``by_seq_num``, this endpoint
    # doesn't carry composite-key columns in the URL.
    valdict = instrument_table.composite_key_for(table_name, obs_id, valdict) | valdict

    validate_columns(table_obj, valdict, u == 0)

    # Upsert against the table's *full* primary key. For tables with
    # composite PKs (most of them post-OSW-1617) this is wider than the
    # natural-id column alone; the fallback to ``obs_id_colname`` only
    # matters for tables without an explicit primary key declaration.
    stmt: sqlalchemy.sql.dml.Insert
    stmt = sqlalchemy.dialects.postgresql.insert(table_obj).values(valdict)
    if u != 0:
        primary_key_columns = [col.name for col in table_obj.primary_key.columns]
        if not primary_key_columns:
            primary_key_columns = [obs_id_colname]
        stmt = stmt.on_conflict_do_update(index_elements=primary_key_columns, set_=valdict)
    logger.debug(str(stmt))
    _ = db.execute(stmt)
    db.commit()
    return InsertDataResponse(
        message="Data inserted",
        instrument=instrument,
        obs_id=obs_id,
        table=table_name,
    )


@external_router.post(
    "/insert/{instrument}/{table}",
    dependencies=[Depends(require_writer)],
    summary="Insert multiple data rows",
)
def insert_multiple(
    instrument: InstrumentName,
    table: str,
    data: InsertMultipleRequestModel = Body(title="Data to insert or update"),
    u: int | None = Query(0, title="Update if data already exist"),
    db: Session = Depends(get_db),
    logger: logging.Logger = Depends(get_logger),
    instrument_table: InstrumentTable = Depends(get_instrument_table),
) -> InsertMultipleResponseModel:
    """Insert or update multiple observations in a ConsDB table.

    Body shape is ``{"obs_dict": {<obs_id>: {<col>: <val>, ...}, ...}}``;
    each key is the natural id of one row. All rows hit the same target
    table and are written in a single ``INSERT ... VALUES (...)`` statement.

    Raises
    ------
    BadJsonException
        Raised if JSON is absent or missing a required key.

    BadValueException
        Raised if instrument or observation type is invalid.
    """

    schema = f"cdb_{instrument}."
    table_name = table.lower()
    if not table.lower().startswith(schema):
        table_name = schema + table_name

    # Verify that this table is allowed with this endpoint.
    forbidden = {schema + name for name in INSERT_FORBIDDEN_TABLES}

    if table_name in forbidden or table_name not in instrument_table.schemas.tables:
        raise BadValueException("table", table_name, _day_obs_tables(instrument_table, forbidden))

    table_obj = instrument_table.schemas.tables[table_name]
    if "day_obs" not in table_obj.columns:
        raise BadValueException("table", table_name, _day_obs_tables(instrument_table, forbidden))

    obs_id_colname = instrument_table.obs_id_column[table_name]

    # Felis-declared timestamp columns. Body values for these are JSON strings
    # (ISO-8601 in TAI per ConsDB convention) and need to be converted to
    # datetimes before SQLAlchemy can bind them.
    timestamp_columns = instrument_table.get_timestamp_columns(table_name)

    # Process each row individually — fill composite-key columns, convert
    # timestamps, validate — before collecting them into a single bulk INSERT.
    bulk_data = []
    for obs_id, valdict in data.obs_dict.items():
        valdict[obs_id_colname] = obs_id

        valdict = instrument_table.composite_key_for(table_name, obs_id, valdict) | valdict

        # Convert timestamps in the input from string to datetime
        for column in timestamp_columns:
            if column in valdict and valdict[column] is not None:
                timestamp = valdict[column]
                timestamp = astropy.time.Time(timestamp, format="isot", scale="tai")
                valdict[column] = timestamp.to_datetime()

        validate_columns(table_obj, valdict, u == 0)
        bulk_data.append(valdict)

    try:
        if bulk_data:
            # One multi-row INSERT for all caller-supplied rows. With ``u=1``
            # each row independently upserts on the table's primary key,
            # pulling its replacement values from EXCLUDED (the conflicting
            # row Postgres tried to insert).
            stmt = sqlalchemy.dialects.postgresql.insert(table_obj).values(bulk_data)
            if u != 0:
                update_dict = {col.key: stmt.excluded[col.key] for col in table_obj.columns}
                primary_key_columns = [col.name for col in table_obj.primary_key.columns]
                if not primary_key_columns:
                    primary_key_columns = [obs_id_colname]
                stmt = stmt.on_conflict_do_update(index_elements=primary_key_columns, set_=update_dict)

            db.execute(stmt)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Failed to insert or update data")
        raise

    return InsertMultipleResponseModel(
        message="Data inserted",
        table=table,
        instrument=instrument,
        obs_id=data.obs_dict.keys(),
    )


@external_router.get(
    "/query/{instrument}/{obs_type}/obs/{obs_id}",
    summary="Get all metadata",
    description="Get all metadata for a given observation.",
)
def get_all_metadata(
    instrument: InstrumentName,
    obs_type: ObsTypeEnum,
    obs_id: ObservationIdType,
    flex: bool = Query(False, title="Include flexible metadata"),
    db: Session = Depends(get_db),
    logger: logging.Logger = Depends(get_logger),
    instrument_table: InstrumentTable = Depends(get_instrument_table),
) -> dict[str, Any]:
    """Get all information about an observation.

    Parameters
    ----------
    instrument: `str`
        Name of the instrument (e.g. ``LATISS``).
    obs_type: `str`
        Name of the observation type (e.g. ``Exposure``).
    obs_id: `int`
        Unique observation identifier.
    flex: bool
        Include flexible metadata if set to "1" (URL query parameter).

    Returns
    -------
    json_dict: `dict` [ `str`, `Any` ]
        JSON response with 200 HTTP status on success.
        Response is a dict with columns as keys.

    Raises
    ------
    """

    obs_type = obs_type.lower()
    view_name = instrument_table.compute_wide_view_name(obs_type)
    view = instrument_table.schemas[view_name]
    obs_id_column = instrument_table.obs_id_column[view_name]
    result = {}

    row = db.query(view).filter(view.c[obs_id_column] == obs_id).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail=f"Observation {obs_id} not found.")

    result = dict(row)

    if flex:
        flex_result = get_flexible_metadata(instrument, obs_type, obs_id)
        result.update(flex_result)
    return result


@external_router.post("/query")
def query(
    data: QueryRequestModel = Body(title="SQL query string"),
    commit: int | None = Query(1, title="Apply commit to the transaction."),
    x_auth_request_user: str | None = Header(None, include_in_schema=False),
    db: Session = Depends(get_db),
    logger: logging.Logger = Depends(get_logger),
) -> QueryResponseModel:
    """Query the ConsDB database.

    Parameters
    ----------
    query: `str`
        SQL query string (JSON POST data).

    Returns
    -------
    json_dict: `dict` [ `str`, `Any` ]
        JSON response with 200 HTTP status on success.
        Response is a dict with a ``columns`` key with value being a list
        of string column names and a ``data`` key with value being a list
        of rows, plus a ``truncated`` flag and a ``total_rows`` count.

    Notes
    -----
    Results are capped at ``config.max_rows`` rows. This is 1 million rows
    by default. If the query returns more rows than this limit, the remaining
    rows are discarded and ``truncated`` is set to True in the response so
    that callers can distinguish between a complete result and a truncated one.
    ``total_rows`` gives the number of rows the query produced before the cap
    was applied, or None if the driver cannot report it.
    """

    user_info = f" (user={x_auth_request_user})" if x_auth_request_user else ""
    logger.info("pqserver query endpoint%s:\n%r", user_info, data.query)

    columns = []
    rows = []
    truncated = False
    total_rows = None

    with db.begin() as transaction:
        result = None
        try:
            connection = db.connection()
            statement_timeout_ms = config.statement_timeout_seconds * 1000
            connection.exec_driver_sql(
                "SELECT set_config('statement_timeout', %s, true)",
                (str(statement_timeout_ms),),
            )
            result = connection.exec_driver_sql(
                data.query,
                execution_options={"preserve_rowcount": True},
            )
            if result.returns_rows:
                columns = list(result.keys())
                rows_fetched = 0

                # Pull total_rows from the result set's rowcount, if available.
                # If not available, sorry user but you are out of luck.
                if result.rowcount >= 0:
                    total_rows = result.rowcount

                while rows_fetched < config.max_rows:
                    batch = result.fetchmany(min(config.fetch_size, config.max_rows - rows_fetched))
                    if not batch:
                        break
                    rows.extend([list(r) for r in batch])
                    rows_fetched += len(batch)

                # After we reach the cap, peek into one more row. If it exists,
                # set the truncated flag.
                if rows_fetched >= config.max_rows:
                    truncated = bool(result.fetchmany(1))
                    if truncated:
                        logger.warning(
                            "query truncated at %d (of %s) rows%s:\n%r",
                            config.max_rows,
                            total_rows,
                            user_info,
                            data.query,
                        )
            else:
                columns = ["commit"]
                rows = [[commit]]

            if commit != 1:
                transaction.rollback()
        finally:
            if result is not None:
                result.close()

    return QueryResponseModel(
        columns=columns,
        data=rows,
        truncated=truncated,
        total_rows=total_rows,
    )


@external_router.get("/schema")
def list_instruments(
    instrument_list: list[str] = Depends(get_instrument_list),
) -> list[str]:
    """Retrieve the list of instruments available in ConsDB."""

    return instrument_list


@external_router.get("/schema/{instrument}")
def list_table(
    instrument: InstrumentName,
    instrument_table: InstrumentTable = Depends(get_instrument_table),
) -> list[str]:
    """Retrieve the list of tables for an instrument."""

    schema = instrument_table.schemas
    return list(schema.tables.keys())


@external_router.get("/schema/{instrument}/{table}")
def schema(
    instrument: InstrumentName = Path(description="Instrument name"),
    table: str = Path(description="Table name to retrieve schema"),
    instrument_table: InstrumentTable = Depends(get_instrument_table),
) -> dict[str, list[str | None]]:
    """Retrieve the descriptions of columns in a ConsDB table.

    Parameters
    ----------
    instrument: `str`
        Name of the instrument (e.g. ``LATISS``).
    table: `str`
        Name of table.

    Returns
    -------
    json_dict: `dict` [ `str`, `list` [ `str` ] ]
        JSON response with 200 HTTP status on success.
        Response is a dict with column names as keys and lists of data type
        and documentation strings as values.

    Raises
    ------
    BadValueException
        Raised if instrument is invalid.
    """

    schema = instrument_table.schemas
    if not table.startswith(f"cdb_{instrument}."):
        table = f"cdb_{instrument}.{table}"
    table = table.lower()
    if table not in schema.tables:
        raise BadValueException("table", table, list(schema.tables.keys()))
    return {c.name: [str(c.type), c.doc] for c in schema.tables[table].columns}
