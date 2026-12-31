"""Which workspaces are free to read.

Every service that opens an engine session passes this set as
``opteryx.session(unbilled_workspaces=...)``. A scan of a dataset in one of
these workspaces then bills zero, and a statement that reads only these bills
zero. The engine applies the rule; this module is the one place it is decided,
so the query front doors and the submit-time estimate cannot disagree about
what is charged.

- ``public`` -- curated open data, free to read.
- ``samples`` -- sample data (TPC-H), free to read like ``public``.
- ``job`` -- a job's own results, read back by the person who ran it. The
  statement that produced them was billed when it ran; reading its output again
  is not new work on anyone's data.

Pure: no I/O. Workspace names are compared lower-cased by the engine.
"""

from __future__ import annotations

PUBLIC_WORKSPACE = "public"
SAMPLES_WORKSPACE = "samples"
JOB_RESULTS_WORKSPACE = "job"

UNBILLED_WORKSPACES: frozenset[str] = frozenset(
    {PUBLIC_WORKSPACE, SAMPLES_WORKSPACE, JOB_RESULTS_WORKSPACE}
)


def unbilled_workspaces() -> frozenset[str]:
    """The workspaces whose data is free to read, for ``opteryx.session(unbilled_workspaces=...)``."""
    return UNBILLED_WORKSPACES


def is_unbilled_workspace(workspace: str | None) -> bool:
    """True if reading ``workspace`` is free. Case-insensitive, like the engine."""
    return bool(workspace) and workspace.lower() in UNBILLED_WORKSPACES
