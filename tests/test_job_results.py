"""Job results: the shared layout and the read-access rule."""

import datetime

import pytest

from opteryx_shared_services import job_results as jr

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
JOB_ID = "20261210115900-abcdefgh01234567"
BUCKET = "test-results-bucket"


def _job(**overrides):
    job = {
        "submitted_by": "alice",
        "status": "COMPLETED",
        "started_at": NOW - datetime.timedelta(hours=1),
    }
    job.update(overrides)
    return job


class _Snap:
    def __init__(self, doc):
        self._doc = doc
        self.exists = doc is not None

    def to_dict(self):
        return dict(self._doc)


class _FakeFirestore:
    """Path-keyed documents; records every document read."""

    def __init__(self, docs=None):
        self.docs = docs or {}
        self.reads = []

    def collection(self, name):
        db = self

        class _Collection:
            def document(self, doc_id):
                class _Doc:
                    def get(self):
                        db.reads.append(f"{name}/{doc_id}")
                        return _Snap(db.docs.get(f"{name}/{doc_id}"))

                return _Doc()

        return _Collection()


# --- layout ------------------------------------------------------------------


@pytest.mark.parametrize("bucket, root", [(BUCKET, f"gs://{BUCKET}"), (f"s3://{BUCKET}",) * 2])
def test_layout_paths(bucket, root):
    prefix = f"{root}/{JOB_ID}"
    assert jr.result_prefix(bucket, JOB_ID) == prefix
    assert jr.data_path(bucket, JOB_ID, 3) == f"{prefix}/data/part-0003.parquet"
    assert jr.manifest_path(bucket, JOB_ID) == f"{prefix}/manifest.parquet"
    assert jr.catalog_path(bucket, JOB_ID) == f"{prefix}/catalog.json"
    assert jr.trace_spans_path(bucket, JOB_ID) == f"{prefix}/trace.spans.bin"
    assert jr.trace_symbols_path(bucket, JOB_ID) == f"{prefix}/trace.symbols.json"


@pytest.mark.parametrize("bad", ["s3://", "s3://b/", "s3://b/folder", "b/folder", "gs://b", "http://b"])
def test_layout_refuses_a_bucket_it_cannot_place(bad):
    with pytest.raises(ValueError, match="not a results bucket"):
        jr.result_prefix(bad, JOB_ID)


def test_layout_needs_a_bucket():
    with pytest.raises(ValueError, match="configuration"):
        jr.result_prefix("", JOB_ID)


@pytest.mark.parametrize("bad", ["", "../x", "a/b", ".", "..", "__x", "a\n", "a" * 129, None, 7])
def test_layout_refuses_an_id_that_could_escape_its_prefix(bad):
    with pytest.raises(ValueError):
        jr.result_prefix(BUCKET, bad)


@pytest.mark.parametrize(
    "job_id, valid",
    [
        (JOB_ID, True),
        ("0f8fad5b-d9cb-469f-a165-70867728950e", True),
        ("x", True),
        ("a" * 128, True),
        ("a" * 129, False),
        ("a/b", False),
        ("a.b", False),
        ("-a", False),
        ("_a", False),
        ("a b", False),
        ("a\n", False),
        ("", False),
        (None, False),
    ],
)
def test_is_valid_job_id(job_id, valid):
    assert jr.is_valid_job_id(job_id) is valid


# --- lifetime ----------------------------------------------------------------


def test_started_at_prefers_started_then_created_and_reads_strings():
    created = NOW - datetime.timedelta(hours=2)
    assert jr.started_at({"created_at": created}) == created
    assert jr.started_at({"started_at": NOW, "created_at": created}) == NOW
    assert jr.started_at({"created_at": "2026-12-10T12:00:00Z"}) == NOW
    assert jr.started_at({"created_at": "not a time"}) is None
    naive = datetime.datetime(2026, 12, 10, 12, 0)
    assert jr.started_at({"started_at": naive}) == NOW


def test_started_at_reads_a_timestamp_object():
    class _Timestamp:
        def to_datetime(self):
            return NOW

    assert jr.started_at({"started_at": _Timestamp()}) == NOW


def test_results_expire_exactly_at_retention():
    retention = datetime.timedelta(days=jr.RESULT_RETENTION_DAYS)
    assert not jr.results_expired(_job(started_at=NOW - retention + datetime.timedelta(seconds=1)), NOW)
    assert jr.results_expired(_job(started_at=NOW - retention), NOW)
    assert jr.results_expired({"status": "COMPLETED"}, NOW)


def test_timed_out_only_applies_to_unfinished_jobs():
    old = NOW - jr.MAX_RUNTIME - datetime.timedelta(seconds=1)
    assert jr.timed_out(_job(status="EXECUTING", started_at=old), NOW)
    assert not jr.timed_out(_job(status="EXECUTING", started_at=NOW), NOW)
    assert not jr.timed_out(_job(status="COMPLETED", started_at=old), NOW)
    assert not jr.timed_out({"status": "EXECUTING"}, NOW)


# --- decide ------------------------------------------------------------------


def test_ready_for_the_submitter():
    job = _job()
    access = jr.decide(job, "alice", NOW)
    assert access.outcome is jr.Outcome.READY
    assert access.job == job
    assert access.message is None


@pytest.mark.parametrize(
    "job, identity",
    [
        (None, "alice"),
        (_job(), "bob"),
        (_job(), None),
        (_job(), ""),
        (_job(submitted_by=None), "alice"),
        (_job(submitted_by=""), ""),
        (_job(), "Alice"),
        # Somebody else's job reads as missing whatever state it is in: the
        # state is part of what must not leak.
        (_job(status="EXECUTING"), "bob"),
        (_job(status="FAILED", error="boom"), "bob"),
        (_job(started_at=NOW - datetime.timedelta(days=30)), "bob"),
    ],
)
def test_missing_and_not_yours_are_the_same_answer(job, identity):
    access = jr.decide(job, identity, NOW)
    assert access == jr.Access(jr.Outcome.NOT_FOUND)
    assert access.job is None and access.message is None


@pytest.mark.parametrize("status", ["SUBMITTED", "EXECUTING", "QUEUED", None])
def test_pending_while_unfinished(status):
    access = jr.decide(_job(status=status, started_at=NOW), "alice", NOW)
    assert access.outcome is jr.Outcome.PENDING


def test_a_stuck_job_is_failed_with_the_timeout_message():
    old = NOW - jr.MAX_RUNTIME - datetime.timedelta(minutes=1)
    access = jr.decide(_job(status="EXECUTING", started_at=old), "alice", NOW)
    assert access.outcome is jr.Outcome.FAILED
    assert access.message == jr.TIMED_OUT_MESSAGE


@pytest.mark.parametrize("status", ["FAILED", "CANCELLED", "THROTTLED"])
def test_ended_without_results(status):
    access = jr.decide(_job(status=status), "alice", NOW)
    assert access.outcome is jr.Outcome.FAILED
    assert status.lower() in access.message


def test_failed_carries_the_jobs_own_error():
    access = jr.decide(_job(status="FAILED", error="no such table"), "alice", NOW)
    assert access.message == "no such table"


def test_expired_results():
    old = NOW - datetime.timedelta(days=jr.RESULT_RETENTION_DAYS + 1)
    access = jr.decide(_job(started_at=old), "alice", NOW)
    assert access.outcome is jr.Outcome.EXPIRED
    assert access.message == jr.EXPIRED_MESSAGE


# --- check_access ------------------------------------------------------------


def test_check_access_reads_the_job_document_once():
    db = _FakeFirestore({f"jobs/{JOB_ID}": _job()})
    access = jr.check_access(JOB_ID, "alice", lambda: db, NOW)
    assert access.outcome is jr.Outcome.READY
    assert db.reads == [f"jobs/{JOB_ID}"]


def test_missing_and_not_yours_cost_the_same_read():
    db = _FakeFirestore({f"jobs/{JOB_ID}": _job()})
    other = "20261210115900-zzzzzzzzzzzzzzzz"
    assert jr.check_access(other, "alice", lambda: db, NOW).outcome is jr.Outcome.NOT_FOUND
    assert jr.check_access(JOB_ID, "bob", lambda: db, NOW).outcome is jr.Outcome.NOT_FOUND
    assert db.reads == [f"jobs/{other}", f"jobs/{JOB_ID}"]


@pytest.mark.parametrize("bad", ["a/b", "../jobs", "__name__", ""])
def test_a_malformed_id_is_not_found_without_a_read(bad):
    db = _FakeFirestore()
    assert jr.check_access(bad, "alice", lambda: db, NOW).outcome is jr.Outcome.NOT_FOUND
    assert db.reads == []


def test_a_failed_read_raises_rather_than_reading_as_missing():
    def _broken():
        raise RuntimeError("firestore unavailable")

    with pytest.raises(RuntimeError):
        jr.check_access(JOB_ID, "alice", _broken, NOW)
