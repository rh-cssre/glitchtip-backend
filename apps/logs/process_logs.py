import logging
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from operator import itemgetter
from uuid import UUID

from django.db.utils import IntegrityError

from apps.shared.raw_sql import copy_rows, execute_unnest, is_unique_violation
from glitchtip import json_codec
from glitchtip.partition_manager import UUID7Helper

from .constants import LEVEL_MAP, LogLevel
from .models import compute_hash_bucket

logger = logging.getLogger(__name__)

# Maximum allowed time difference between client timestamp and server time
MAX_TIMESTAMP_DRIFT = timedelta(days=1)

# Numeric timestamps above this cannot be epoch seconds (1e11 is roughly
# year 5138); assume the client sent milli/micro/nanoseconds and rescale.
MAX_EPOCH_SECONDS = 1e11


async def update_log_statistics(
    stats_data: defaultdict[datetime, defaultdict[tuple[int, int, int, int], dict]],
) -> None:
    """
    Bulk upsert hourly log statistics by project, level, service bucket, and environment bucket.

    stats_data structure: {hour: {(project_id, level, service_bucket, environment_bucket): {"count": N, "organization_id": X}}}
    """
    data = []
    for date, inner_dict in stats_data.items():
        for (
            project_id,
            level,
            service_bucket,
            environment_bucket,
        ), stats in inner_dict.items():
            if (organization_id := stats.get("organization_id")) is not None:
                data.append(
                    [
                        date,
                        project_id,
                        organization_id,
                        level,
                        service_bucket,
                        environment_bucket,
                        stats["count"],
                    ]
                )

    if not data:
        return

    data.sort(key=itemgetter(0, 1, 2, 3, 4, 5))

    await execute_unnest(
        sql=(
            "INSERT INTO projects_logprojecthourlystatistic "
            "(date, project_id, organization_id, level, service_bucket, environment_bucket, count) "
            "SELECT * FROM unnest("
            "%s::timestamptz[], %s::bigint[], %s::bigint[], "
            "%s::smallint[], %s::smallint[], %s::smallint[], %s::int[]"
            ") "
            "ON CONFLICT (project_id, organization_id, date, level, service_bucket, environment_bucket) "
            "DO UPDATE SET count = projects_logprojecthourlystatistic.count + EXCLUDED.count"
        ),
        value_params=data,
    )


async def update_resource_lookup(resource_data: set[tuple[int, str, str]]) -> None:
    """
    Bulk upsert unique resource names to the lookup table.

    resource_data: set of (organization_id, name, type) tuples
    """
    if not resource_data:
        return

    data = sorted(
        [org_id, name, res_type] for org_id, name, res_type in resource_data if name
    )

    if not data:
        return

    await execute_unnest(
        sql=(
            "INSERT INTO logs_logresource "
            "(organization_id, name, type, first_seen, last_seen) "
            "SELECT organization_id, name, type, NOW(), NOW() "
            "FROM unnest(%s::int[], %s::text[], %s::text[]) "
            "    AS t(organization_id, name, type) "
            "ON CONFLICT (organization_id, name, type) "
            "DO UPDATE SET last_seen = NOW()"
        ),
        value_params=data,
    )


def validate_timestamp(client_timestamp: datetime, server_time: datetime) -> bool:
    """
    Validate that client timestamp is within acceptable drift from server time.

    Args:
        client_timestamp: Timestamp from client SDK
        server_time: Current server time

    Returns:
        True if timestamp is valid, False if it should be rejected
    """
    drift = abs(client_timestamp - server_time)
    return drift <= MAX_TIMESTAMP_DRIFT


def strip_nul(value):
    """Recursively remove NUL characters from strings in a JSON-shaped value.

    PostgreSQL cannot store NUL in text or jsonb columns, and one such
    value would fail the entire COPY batch at insert.
    """
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {strip_nul(k): strip_nul(v) for k, v in value.items()}
    if isinstance(value, list):
        return [strip_nul(v) for v in value]
    return value


def parse_span_id(span_id_str: str | None) -> int | None:
    """
    Parse span_id from hex string to signed 64-bit integer.

    OpenTelemetry span_id is 8 bytes (16 hex chars), an unsigned value.
    PostgreSQL BIGINT is signed 64-bit (-2^63 to 2^63-1), so we convert
    unsigned values with the high bit set to their signed two's complement.
    """
    if not span_id_str:
        return None
    try:
        clean_str = span_id_str.replace("-", "").replace("0x", "")
        value = int(clean_str, 16)
        # Convert unsigned 64-bit to signed 64-bit for PostgreSQL BIGINT
        if value >= (1 << 63):
            value -= 1 << 64
        return value
    except (ValueError, TypeError):
        return None


async def process_log_events(messages: list) -> int:
    """
    Process and bulk insert log events.

    Generates UUIDv7 from client timestamp (not server time), enabling
    time-based queries directly from the id field. Rejects logs with
    timestamps more than 1 day off from server time.

    Args:
        messages: List of LogTaskMessage objects containing log data

    Returns:
        Number of log events inserted
    """
    if not messages:
        return 0

    server_time = datetime.now(UTC)

    # Collect all log events to insert
    log_rows = []
    rejected_count = 0

    # Track statistics by hour, project, level, service bucket, and environment bucket
    project_hourly_stats: defaultdict[
        datetime, defaultdict[tuple[int, int, int, int], dict]
    ] = defaultdict(lambda: defaultdict(lambda: {"count": 0, "organization_id": None}))

    # Track unique resources for lookup table
    unique_resources: set[tuple[int, str, str]] = set()

    for message in messages:
        organization_id = message.organization_id
        project_id = message.project_id

        for log_item in message.logs:
            # Parse timestamp from the log item. The value is client
            # controlled, so a parse failure must reject the single log,
            # not raise and fail every message batched in this task.
            timestamp_val = log_item.get("timestamp")
            try:
                if isinstance(timestamp_val, (int, float)):
                    # Unix timestamp with fractional seconds. Rescale values
                    # sent as milli/micro/nanoseconds; anything still out of
                    # range (e.g. inf, nan) fails fromtimestamp below.
                    scaled = timestamp_val
                    for _ in range(3):
                        if abs(scaled) <= MAX_EPOCH_SECONDS:
                            break
                        scaled /= 1000
                    log_timestamp = datetime.fromtimestamp(scaled, tz=UTC)
                elif isinstance(timestamp_val, str):
                    # ISO format string; treat a naive value as UTC so the
                    # aware drift comparison below cannot raise TypeError.
                    log_timestamp = datetime.fromisoformat(timestamp_val)
                    if log_timestamp.tzinfo is None:
                        log_timestamp = log_timestamp.replace(tzinfo=UTC)
                else:
                    # No timestamp provided - use server time
                    log_timestamp = server_time
            except (ValueError, OverflowError, OSError):
                rejected_count += 1
                # Lazy %r: the hostile value must not be formatted when
                # debug logging is off, and a formatting error (e.g. an int
                # too large to repr) must not escape this handler.
                logger.debug(
                    "Rejected log with unparseable timestamp %r", timestamp_val
                )
                continue

            # Validate timestamp is within acceptable range
            if not validate_timestamp(log_timestamp, server_time):
                rejected_count += 1
                logger.debug(
                    f"Rejected log with timestamp {log_timestamp} "
                    f"(server time: {server_time}, drift > {MAX_TIMESTAMP_DRIFT})"
                )
                continue

            # Generate UUIDv7 from client timestamp
            # This embeds the timestamp in the id for efficient time-based queries
            log_id = UUID7Helper.from_datetime(log_timestamp)

            # Parse level
            level_str = log_item.get("level", "info").lower()
            level = LEVEL_MAP.get(level_str, LogLevel.INFO)

            # Parse trace_id if present (treat all-zero as NULL)
            trace_id_str = log_item.get("trace_id")
            trace_id = None
            if trace_id_str:
                try:
                    parsed = UUID(trace_id_str)
                    if parsed.int != 0:
                        trace_id = parsed
                except (ValueError, TypeError):
                    pass

            # Parse span_id (convert hex string to integer)
            span_id = parse_span_id(log_item.get("span_id"))

            # Get body and other fields. Postgres rejects NUL outright in
            # text columns, and a single such row fails the whole COPY.
            body = strip_nul(log_item.get("body", ""))
            severity_number = log_item.get("severity_number")
            # OTel severity fits smallint; an out-of-range value would fail
            # the row insert at the database and take the batch with it.
            if not isinstance(severity_number, int) or not (
                0 <= severity_number <= 32767
            ):
                severity_number = None

            service = strip_nul(log_item.get("service", ""))
            environment = strip_nul(log_item.get("environment", ""))
            host = strip_nul(log_item.get("host", ""))

            # Build data dict for any extra attributes
            data = {}
            excluded_keys = {
                "timestamp",
                "level",
                "body",
                "trace_id",
                "span_id",
                "severity_number",
                "service",
                "environment",
                "host",
            }
            for key, value in log_item.items():
                if key not in excluded_keys:
                    data[key] = value

            data_json = json_codec.dumps(data if data else {}).decode("utf-8")
            # jsonb rejects the unicode escape NUL serializes to; clean and
            # re-dump only when one is present. The substring check keeps
            # the common path to one scan and tolerates rare false
            # positives on literal backslash-u-0000 text.
            if "\\u0000" in data_json:
                data_json = json_codec.dumps(strip_nul(data)).decode("utf-8")

            log_rows.append(
                (
                    str(log_id),
                    str(trace_id) if trace_id else None,
                    organization_id,
                    project_id,
                    span_id,
                    level,
                    severity_number,
                    body,
                    service,
                    environment,
                    host,
                    data_json,
                )
            )

            # Track statistics - truncate to hour, group by project, level, service bucket, and environment bucket
            hour_received = log_timestamp.replace(minute=0, second=0, microsecond=0)
            service_bucket = compute_hash_bucket(service)
            environment_bucket = compute_hash_bucket(environment)
            stats_key = (project_id, level, service_bucket, environment_bucket)
            project_stats = project_hourly_stats[hour_received][stats_key]
            project_stats["count"] += 1
            project_stats["organization_id"] = organization_id

            # Track unique resources for lookup table
            if service:
                unique_resources.add((organization_id, service, "service"))
            if environment:
                unique_resources.add((organization_id, environment, "environment"))
            if host:
                unique_resources.add((organization_id, host, "host"))

    if rejected_count > 0:
        logger.warning(
            f"Rejected {rejected_count} logs with invalid timestamps "
            f"(unparseable or drift > {MAX_TIMESTAMP_DRIFT})"
        )

    if not log_rows:
        return 0

    # Log bodies and attributes can be large; stream the batch with COPY
    # so it never sits whole in the connection's wire buffer and the
    # server skips parsing a megabyte statement (see copy_rows). COPY
    # cannot express ON CONFLICT, so a duplicate id aborts the whole
    # batch — retry it through the conflict-tolerant INSERT below, which
    # no-ops the duplicates and keeps the rest. Only a genuine unique
    # violation takes that path; any other IntegrityError (e.g. a
    # missing partition — log ids embed the client timestamp, so a
    # partition-gap incident is the realistic member of this class)
    # would fail the INSERT identically, so it propagates at once.
    try:
        await copy_rows(
            "logs_logevent",
            [
                "id",
                "trace_id",
                "organization_id",
                "project_id",
                "span_id",
                "level",
                "severity_number",
                "body",
                "service",
                "environment",
                "host",
                "data",
            ],
            log_rows,
        )
    except IntegrityError as e:
        if not is_unique_violation(e):
            raise
        logger.info(
            "Log event COPY hit a unique violation; "
            "retrying with conflict-tolerant INSERT"
        )
        # Column-major UNNEST sidesteps the 65535 bind-param cap;
        # ``ON CONFLICT DO NOTHING`` tolerates duplicate ids.
        await execute_unnest(
            sql=(
                "INSERT INTO logs_logevent "
                "(id, trace_id, organization_id, project_id, span_id, level, "
                "severity_number, body, service, environment, host, data) "
                "SELECT * FROM unnest("
                "%s::uuid[], %s::uuid[], %s::bigint[], %s::bigint[], "
                "%s::bigint[], %s::smallint[], %s::smallint[], %s::text[], "
                "%s::text[], %s::text[], %s::text[], %s::jsonb[]"
                ") "
                "ON CONFLICT DO NOTHING"
            ),
            value_params=log_rows,
        )

    await update_log_statistics(project_hourly_stats)
    await update_resource_lookup(unique_resources)

    logger.info(f"Inserted {len(log_rows)} log events")
    return len(log_rows)
