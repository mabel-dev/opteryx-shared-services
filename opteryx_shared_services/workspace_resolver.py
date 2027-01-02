"""Workspace -> metastore: how to read the workspace a query names.

A metastore says how tables are stored and where. The catalog says which metastores
there are. There is one catalog and Opteryx runs it; a workspace is its link to one
metastore: Opteryx's own, an Iceberg one (Iceberg calls its metastore a catalog; it is
not one here) or a PostgreSQL database.

So nothing here chooses a catalog. `resolve_workspace` looks the workspace up in the
catalog and returns the connector, and the metastore, its tables are read through.

Installed with `opteryx.connectors.set_workspace_resolver` and
`set_workspace_settings_resolver`. Without them every workspace is read through
Opteryx's own metastore, and one linked to another answers every query with no rows
and no error, because ours holds only a listing of its tables.

Needs the `resolver` extra: the mapping is from a name to opteryx-core's connectors
and opteryx-iceberg's metastore.

Security boundary: a request chooses WHICH workspace, never what a workspace
means. `kind` is a name looked up in KINDS, so a malformed binding cannot make
this process load arbitrary code. Errors and log lines carry the workspace name
and kind only, never config or auth values.
"""

from __future__ import annotations

import copy
import os
import re

from google.cloud import firestore
from opteryx.connectors import OpteryxConnector
from opteryx.connectors import Resolution
from opteryx.connectors.mabel_connector import create_gcs_mabel_connector
from opteryx.connectors.postgres_connector import PostgresConnector
from opteryx_catalog import OpteryxCatalog
from opteryx_catalog.binding import read_catalog_binding
from opteryx_iceberg import IcebergMetastore

from opteryx_shared_services import regions
from opteryx_shared_services.config import get_config
from opteryx_shared_services.logging import get_logger

logger = get_logger()


class WorkspaceResolutionError(Exception):
    """A workspace's link to its metastore could not be resolved.

    Propagates out of `connector_factory` and fails the request - by design,
    never a fallback. Messages carry the workspace name and kind only.
    """


class WrongRegionError(WorkspaceResolutionError):
    """The workspace is in another region. The message says where to read it, and is
    safe to return to the caller."""


# The code-side allowlist: binding `kind` -> (connector, metastore). The only
# place a registry value becomes code. Grows one deliberate line at a time.
#
# `None` means the connector is handed no metastore object, not that there is no
# metastore: PostgresConnector asks the database itself.
KINDS = {
    "iceberg": (OpteryxConnector, IcebergMetastore),
    "mabel": (create_gcs_mabel_connector, None),
    "postgres": (PostgresConnector, None),
}

# Mirrors opteryx_catalog.binding.RESERVED_CONFIG_KEYS (validated there at
# write time; re-checked here because this process must not trust that every
# document in the registry went through that writer).
_RESERVED_CONFIG_KEYS = ("workspace", "connector", "prefix")

# opteryx-core only consults the resolver for identifier-shaped segments, so
# this is defense in depth, not a reachable path in normal operation.
_WORKSPACE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_clients: dict = {}


def project_id() -> str:
    """The GCP project, from configuration or the environment."""
    return get_config("GCP_PROJECT_ID") or os.environ.get("GCP_PROJECT_ID")


def _catalog_firestore():
    project = project_id()
    database = get_config("FIRESTORE_DATABASE")
    key = (project, database)
    client = _clients.get(key)
    if client is None:
        client = firestore.Client(project=project, database=database)
        _clients[key] = client
    return client


def _native_resolution() -> Resolution:
    """Opteryx's own metastore, with configuration resolved NOW.

    version is left None so opteryx-core versions this by config fingerprint:
    a changed FIRESTORE_DATABASE/GCS_BUCKET rotates the cached connector on the
    next lookup.
    """
    return Resolution(
        OpteryxConnector,
        {
            # The engine's keyword for a metastore. OpteryxCatalog is both: the one
            # catalog, and the metastore of the tables Opteryx stores.
            "catalog": OpteryxCatalog,
            "firestore_project": project_id(),
            "firestore_database": get_config("FIRESTORE_DATABASE"),
            "gcs_bucket": get_config("GCS_BUCKET"),
        },
    )


def _inject(config: dict, dotted_path: str, value: str, workspace: str) -> None:
    """Place a decrypted credential at `dotted_path` inside `config`.

    "token" lands at config["token"]; "auth.credential" lands at
    config["auth"]["credential"], creating the intermediate mapping if the
    binding didn't carry one. A path segment that collides with a non-mapping
    config value is an error - silently overwriting it would mask a
    misconfigured binding.
    """
    parts = dotted_path.split(".")
    node = config
    for part in parts[:-1]:
        step = node.get(part)
        if step is None:
            step = {}
            node[part] = step
        if not isinstance(step, dict):
            raise WorkspaceResolutionError(
                f"workspace {workspace!r}: inject-as path does not name a config mapping"
            )
        node = step
    node[parts[-1]] = value


def resolve_workspace(workspace: str) -> Resolution:
    """One workspace name in, one Resolution out - or WorkspaceResolutionError."""
    if not _WORKSPACE_NAME.match(workspace or ""):
        raise WorkspaceResolutionError(f"workspace name {workspace!r} is not resolvable")

    try:
        binding = read_catalog_binding(_catalog_firestore(), workspace)
    except Exception as exc:
        raise WorkspaceResolutionError(
            f"workspace {workspace!r} could not be looked up in the catalog; failing the "
            "request rather than guessing its metastore"
        ) from exc

    # Before the credential is decrypted: this service reads only its own region. A
    # workspace with no binding is in the default one.
    elsewhere = regions.refusal(f"workspace {workspace!r}", binding.region if binding else None)
    if elsewhere:
        raise WrongRegionError(elsewhere)

    if binding is None:
        return _native_resolution()

    kind_entry = KINDS.get(binding.kind)
    if kind_entry is None:
        raise WorkspaceResolutionError(
            f"workspace {workspace!r} is linked to unknown metastore kind {binding.kind!r}"
        )
    connector, metastore = kind_entry

    # All the way down: a secret injected into a nested mapping must not reach the binding.
    config = copy.deepcopy(dict(binding.config))
    reserved = [key for key in _RESERVED_CONFIG_KEYS if key in config]
    if reserved:
        raise WorkspaceResolutionError(
            f"workspace {workspace!r}: binding config carries reserved key(s) {reserved}"
        )
    # `catalog` is the engine's keyword for a metastore. A kind whose entry carries
    # None is not given one, because its connector takes no such kwarg and
    # passing one would be a TypeError at construction rather than a clear
    # configuration error here.
    if metastore is not None:
        config["catalog"] = metastore
    # Where this DEPLOYMENT keeps workspace metadata - the same bucket
    # `_native_resolution` hands a native workspace. Deliberately NOT part of
    # the customer's binding: they say which server to read, the deployment says
    # where its own metadata lives. The connector reads a statistics manifest
    # from there, and plans without one when it is unset.
    if binding.kind == "postgres":
        config["gcs_bucket"] = get_config("GCS_BUCKET")
    # Not for Iceberg: OpteryxConnector hands its config to the metastore, which
    # has no use for it, and opteryx-iceberg (0.2.0) refuses any property
    # outside its allow-list - so passing it would fail every query.
    if binding.preserve_sql_case and binding.kind != "iceberg":
        config["preserve_sql_case"] = True

    if binding.auth_mode == "stored":
        # Lazy: only deployments that actually serve a stored-credential
        # binding need the kms extra installed.
        from opteryx_catalog.security.kms import decrypt_secret

        try:
            plaintext = decrypt_secret(binding.ciphertext, binding.kms_key)
        except Exception as exc:
            # decrypt_secret's own message is already material-free; keep this
            # one the same way.
            raise WorkspaceResolutionError(
                f"stored credential for workspace {workspace!r} "
                f"(kind {binding.kind!r}) could not be decrypted"
            ) from exc
        _inject(config, binding.inject_as, plaintext.decode("utf-8"), workspace)

    version = binding.version
    # The workspace's own Google account, as control recorded it. Set always, None included,
    # and after the secret, whose place in the config the customer chose: one they named
    # would open whatever its owner was granted. Part of the version, as the record does
    # not move the binding's.
    if binding.kind == "iceberg":
        config["google_service_account"] = binding.google_service_account
        version = f"{version}:{binding.google_service_account}"

    logger.debug(
        "resolved workspace %s to metastore kind %s (binding version %s)",
        workspace,
        binding.kind,
        version,
    )
    return Resolution(connector, config, version=version)


def resolve_workspace_settings(workspace: str) -> Resolution:
    """Where `workspace`'s settings and lifecycle are: the catalog, always.

    There is one, whichever metastore the workspace's DATA is read through: a
    workspace's properties and lifecycle live on its `$properties` document in
    this Firestore database, and an external binding does not move them - it is
    itself a `catalog` BLOCK INSIDE that same document.

    Reads no binding and decrypts nothing, deliberately: a workspace whose stored
    credential has gone bad must still be repairable.
    """
    if not _WORKSPACE_NAME.match(workspace or ""):
        raise WorkspaceResolutionError(f"workspace name {workspace!r} is not resolvable")
    return _native_resolution()
