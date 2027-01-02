"""Job results: where they are stored, and who may read them.

Three services touch a job's results: the worker writes them, and the jobs API
and the OData service read them. This module is the one statement of the
layout they share and of the rule that decides whether a caller may read a job.

Layout
------
A job's results live under one prefix in the results bucket, laid out as a
single-snapshot dataset so a reader can plan over them exactly as it plans
over a catalog dataset::

    gs://{bucket}/{job_id}/data/part-NNNN.parquet   the rows
    gs://{bucket}/{job_id}/manifest.parquet         file list and statistics
    gs://{bucket}/{job_id}/catalog.json             schema and snapshot record
    gs://{bucket}/{job_id}/trace.spans.bin          execution trace, when one was armed
    gs://{bucket}/{job_id}/trace.symbols.json       the trace's symbol tables

The bucket is never named here. It comes from the caller, which reads it from
configuration: a plain name is a Google bucket, ``s3://name`` one in S3, where
every path above starts ``s3://`` instead.

Access
------
``check_access`` reads the job document and decides. A job that does not exist
and a job somebody else submitted get the SAME answer, ``NOT_FOUND``, after the
same single document read, so the answer and its timing say nothing about
whether the id is in use. Storage is never touched to decide: a reader asks
storage for the results only once this has said ``READY``, so a missing file
cannot reveal anything about somebody else's job either.

Pure rules plus one Firestore read. Every Firestore call takes a client factory
from the caller, so this module never chooses a project or database.
"""

from __future__ import annotations

import datetime
import enum
import hmac
import re
from dataclasses import dataclass
from typing import Any
from typing import Callable
from typing import Optional

# --- layout ------------------------------------------------------------------

DATA_DIRECTORY = "data"
MANIFEST_FILE = "manifest.parquet"
CATALOG_FILE = "catalog.json"
TRACE_SPANS_FILE = "trace.spans.bin"
TRACE_SYMBOLS_FILE = "trace.symbols.json"


_BUCKET_PATTERN = re.compile(r"(?:s3://)?[^/:\s]+\Z")


def result_prefix(bucket: str, job_id: str) -> str:
    """``gs://{bucket}/{job_id}``: the prefix every file of one job's results is under.

    A ``bucket`` of ``s3://{name}`` gives ``s3://{name}/{job_id}``.
    """
    if not bucket:
        raise ValueError("a results bucket is required; read it from configuration")
    if not _BUCKET_PATTERN.match(bucket):
        raise ValueError(f"not a results bucket: {bucket!r}; give a name, or s3:// and a name")
    if not is_valid_job_id(job_id):
        raise ValueError(f"not a job id: {job_id!r}")
    root = bucket if bucket.startswith("s3://") else f"gs://{bucket}"
    return f"{root}/{job_id}"


def data_path(bucket: str, job_id: str, part_index: int) -> str:
    """The path of one data file of a job's results."""
    return f"{result_prefix(bucket, job_id)}/{DATA_DIRECTORY}/part-{part_index:04d}.parquet"


def manifest_path(bucket: str, job_id: str) -> str:
    return f"{result_prefix(bucket, job_id)}/{MANIFEST_FILE}"


def catalog_path(bucket: str, job_id: str) -> str:
    return f"{result_prefix(bucket, job_id)}/{CATALOG_FILE}"


def trace_spans_path(bucket: str, job_id: str) -> str:
    return f"{result_prefix(bucket, job_id)}/{TRACE_SPANS_FILE}"


def trace_symbols_path(bucket: str, job_id: str) -> str:
    return f"{result_prefix(bucket, job_id)}/{TRACE_SYMBOLS_FILE}"


# --- job ids -----------------------------------------------------------------

# Wider than the ids issued today (``YYYYMMDDHHMMSS-`` and 16 lowercase
# alphanumerics) so older ids still resolve, but narrow enough that an id can
# never address anything except one document and one storage prefix: no ``/``,
# no ``.`` or ``..``, nothing Firestore reserves (a leading ``__``).
# ``\Z``, not ``$``: ``$`` also matches before a trailing newline.
_JOB_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")


def is_valid_job_id(job_id: Any) -> bool:
    """True if ``job_id`` has the shape of a job id. Says nothing about whether it exists."""
    return isinstance(job_id, str) and _JOB_ID_PATTERN.match(job_id) is not None


# --- lifetime ----------------------------------------------------------------

# How long a job, its record and its results live. One number: the record, the
# data and the willingness to serve them all expire together. Storage and
# document TTLs remove the bytes eventually, but asynchronously; checking the
# age on read is what makes the answer change exactly on time.
RESULT_RETENTION_DAYS = 10

# A job that has not finished within this long is reported as failed.
MAX_RUNTIME = datetime.timedelta(minutes=20)

TERMINAL_STATUSES = frozenset({"COMPLETED", "FAILED", "CANCELLED", "THROTTLED"})

TIMED_OUT_MESSAGE = (
    f"job exceeded the maximum runtime of {int(MAX_RUNTIME.total_seconds() // 60)} minutes"
)
EXPIRED_MESSAGE = (
    f"results for this job have expired; results are retained for {RESULT_RETENTION_DAYS} days"
)


def _as_datetime(value: Any) -> Optional[datetime.datetime]:
    """A timezone-aware datetime from a stored timestamp, or None."""
    if value is None:
        return None
    if hasattr(value, "to_datetime") and not isinstance(value, datetime.datetime):
        value = value.to_datetime()
    if isinstance(value, str):
        try:
            value = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime.datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=datetime.timezone.utc)
    return value


def started_at(job: dict) -> Optional[datetime.datetime]:
    """When a job started: ``started_at``, else ``created_at``, else None."""
    return _as_datetime(job.get("started_at")) or _as_datetime(job.get("created_at"))


def timed_out(job: dict, now: Optional[datetime.datetime] = None) -> bool:
    """True if an unfinished job has been running longer than ``MAX_RUNTIME``."""
    if job.get("status") in TERMINAL_STATUSES:
        return False
    started = started_at(job)
    if started is None:
        return False
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return now - started > MAX_RUNTIME


def results_expired(job: dict, now: Optional[datetime.datetime] = None) -> bool:
    """True once a job is past ``RESULT_RETENTION_DAYS``.

    A job with no usable start time counts as expired: it cannot be shown to be
    inside the window, so its results are not served.
    """
    started = started_at(job)
    if started is None:
        return True
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return started <= now - datetime.timedelta(days=RESULT_RETENTION_DAYS)


# --- access ------------------------------------------------------------------


class Outcome(str, enum.Enum):
    """What a caller asking for a job's results is told."""

    READY = "ready"  # finished, theirs, inside retention: read the results
    NOT_FOUND = "not_found"  # no such job, or not the caller's: indistinguishable
    PENDING = "pending"  # theirs, still queued or running
    FAILED = "failed"  # theirs, ended without results (failed, cancelled, throttled)
    EXPIRED = "expired"  # theirs, finished, past retention


@dataclass(frozen=True)
class Access:
    """The decision for one request.

    ``job`` is the job document, and ``message`` an explanation fit to show the
    caller; both are None for ``NOT_FOUND``, which must carry nothing about the
    job it refused.
    """

    outcome: Outcome
    job: Optional[dict] = None
    message: Optional[str] = None


_NOT_FOUND = Access(Outcome.NOT_FOUND)


def _same_principal(a: str, b: str) -> bool:
    """Constant-time equality, so the comparison's timing does not hint at the owner."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def decide(
    job: Optional[dict], identity: Optional[str], now: Optional[datetime.datetime] = None
) -> Access:
    """Whether ``identity`` may read the results of ``job``. Pure.

    ``job`` is the job document, or None if there is none. Only the job's
    submitter may read its results.
    """
    if not identity or not isinstance(job, dict):
        return _NOT_FOUND
    owner = job.get("submitted_by")
    if not isinstance(owner, str) or not _same_principal(owner, identity):
        return _NOT_FOUND

    status = job.get("status")
    if timed_out(job, now):
        return Access(Outcome.FAILED, job, job.get("error") or TIMED_OUT_MESSAGE)
    if status not in TERMINAL_STATUSES:
        return Access(Outcome.PENDING, job, "the job has not finished yet")
    if status != "COMPLETED":
        message = job.get("error") or f"the job ended without results ({str(status).lower()})"
        return Access(Outcome.FAILED, job, message)
    if results_expired(job, now):
        return Access(Outcome.EXPIRED, job, EXPIRED_MESSAGE)
    return Access(Outcome.READY, job)


def read_job(job_id: str, client_factory: Callable) -> Optional[dict]:
    """The ``jobs/{job_id}`` document, or None if there is none.

    ``client_factory`` returns a Firestore client for the jobs database. Raises
    if the read itself fails: an unreadable document is an outage to report,
    not a job that does not exist.
    """
    db = client_factory()
    snap = db.collection("jobs").document(job_id).get()
    return snap.to_dict() if snap.exists else None


def check_access(
    job_id: str,
    identity: Optional[str],
    client_factory: Callable,
    now: Optional[datetime.datetime] = None,
) -> Access:
    """Read the job document and decide whether ``identity`` may read its results.

    A malformed id is ``NOT_FOUND`` without a read: its shape is public, so
    answering it faster reveals nothing about any real job.
    """
    if not is_valid_job_id(job_id):
        return _NOT_FOUND
    return decide(read_job(job_id, client_factory), identity, now)
