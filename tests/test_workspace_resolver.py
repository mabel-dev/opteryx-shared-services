"""workspace_resolver: each workspace is read through the metastore it links to."""

import inspect
from types import SimpleNamespace

import pytest
from opteryx.connectors import OpteryxConnector
from opteryx.connectors.postgres_connector import PostgresConnector
from opteryx_catalog import OpteryxCatalog
from opteryx_catalog.security import kms
from opteryx_iceberg import IcebergMetastore

from opteryx_shared_services import workspace_resolver
from opteryx_shared_services import regions


ACCOUNT = "ws-1@opteryx-workspaces.iam.gserviceaccount.com"
ANOTHERS = "ws-2@opteryx-workspaces.iam.gserviceaccount.com"


@pytest.fixture(autouse=True)
def _configured(monkeypatch):
    """Nothing here reads the real configuration document."""
    values = {
        "GCP_PROJECT_ID": "the-project",
        "FIRESTORE_DATABASE": "the-database",
        "GCS_BUCKET": "the-bucket",
    }
    monkeypatch.setattr(workspace_resolver, "get_config", values.get)
    monkeypatch.delenv(regions.REGION_VARIABLE, raising=False)


def _bind(monkeypatch, binding):
    monkeypatch.setattr(workspace_resolver, "_catalog_firestore", lambda: None)
    monkeypatch.setattr(workspace_resolver, "read_catalog_binding", lambda client, name: binding)


def test_a_workspace_with_no_binding_uses_opteryxs_own_metastore(monkeypatch):
    _bind(monkeypatch, None)
    resolution = workspace_resolver.resolve_workspace("samples")
    assert resolution.connector is OpteryxConnector
    assert resolution.config == {
        "catalog": OpteryxCatalog,
        "firestore_project": "the-project",
        "firestore_database": "the-database",
        "gcs_bucket": "the-bucket",
    }


def test_a_postgres_workspace_is_read_from_its_own_database(monkeypatch):
    _bind(
        monkeypatch,
        _binding(
            kind="postgres",
            config={"host": "db.example"},
            auth_mode="stored",
            ciphertext="envelope",
            kms_key="key",
            inject_as="password",
        ),
    )
    monkeypatch.setattr(kms, "decrypt_secret", lambda ciphertext, key: b"PLAINTEXT-SECRET")
    resolution = workspace_resolver.resolve_workspace("server")
    assert resolution.connector is PostgresConnector
    assert resolution.config == {
        "host": "db.example",
        "password": "PLAINTEXT-SECRET",
        "gcs_bucket": "the-bucket",
    }
    assert resolution.version == 7


@pytest.mark.parametrize("ours, theirs", [(None, "aws-us-east-1"), ("aws-us-east-1", None)])
def test_another_regions_workspace_is_refused_before_its_credential_is_opened(
    monkeypatch, ours, theirs
):
    if ours:
        monkeypatch.setenv(regions.REGION_VARIABLE, ours)
    opened = []
    monkeypatch.setattr(kms, "decrypt_secret", lambda *args: opened.append(args) or b"secret")
    _bind(
        monkeypatch,
        _binding(
            region=theirs,
            config={"uri": "https://metastore.example/api"},
            auth_mode="stored",
            ciphertext="envelope",
            kms_key="key",
            inject_as="token",
        ),
    )
    with pytest.raises(workspace_resolver.WrongRegionError) as refused:
        workspace_resolver.resolve_workspace("lake")
    assert str(refused.value) == regions.refusal("workspace 'lake'", theirs)
    assert opened == []


def test_a_workspace_with_no_binding_is_in_the_default_region(monkeypatch):
    monkeypatch.setenv(regions.REGION_VARIABLE, "aws-us-east-1")
    _bind(monkeypatch, None)
    with pytest.raises(workspace_resolver.WrongRegionError):
        workspace_resolver.resolve_workspace("samples")


def test_an_iceberg_workspace_is_read_through_its_own_metastore(monkeypatch):
    stored = {"uri": "https://metastore.example/api", "auth": {"scope": "all"}}
    _bind(
        monkeypatch,
        SimpleNamespace(
            kind="iceberg",
            config=stored,
            auth_mode="stored",
            ciphertext="envelope",
            kms_key="key",
            inject_as="auth.credential",
            preserve_sql_case=False,
            version=7,
            google_service_account=ACCOUNT,
            region=None,
        ),
    )
    monkeypatch.setattr(kms, "decrypt_secret", lambda ciphertext, key: b"PLAINTEXT-SECRET")
    resolution = workspace_resolver.resolve_workspace("lake")
    assert resolution.config["catalog"] is IcebergMetastore
    assert resolution.config["auth"] == {"scope": "all", "credential": "PLAINTEXT-SECRET"}
    assert resolution.config["google_service_account"] == ACCOUNT
    assert resolution.version == f"7:{ACCOUNT}"
    assert stored["auth"] == {"scope": "all"}
    # Its settings are in the catalog, as every workspace's are.
    settings = workspace_resolver.resolve_workspace_settings("lake")
    assert settings.config["catalog"] is OpteryxCatalog


def test_a_binding_that_cannot_be_read_is_an_error(monkeypatch):
    def unreadable(client, name):
        raise RuntimeError("no answer")

    monkeypatch.setattr(workspace_resolver, "_catalog_firestore", lambda: None)
    monkeypatch.setattr(workspace_resolver, "read_catalog_binding", unreadable)
    with pytest.raises(workspace_resolver.WorkspaceResolutionError):
        workspace_resolver.resolve_workspace("lake")
    _bind(monkeypatch, SimpleNamespace(kind="unheard_of", region=None))
    with pytest.raises(workspace_resolver.WorkspaceResolutionError):
        workspace_resolver.resolve_workspace("lake")


def _binding(**changes):
    fields = {
        "kind": "iceberg",
        "config": {},
        "auth_mode": "ambient",
        "preserve_sql_case": False,
        "version": 7,
        "google_service_account": None,
        "region": None,
    }
    return SimpleNamespace(**{**fields, **changes})


@pytest.mark.parametrize("recorded", [ACCOUNT, None])
def test_a_customer_cannot_name_the_google_account(monkeypatch, recorded):
    """Not in their config and not as their secret: another's would open another's metastore."""
    monkeypatch.setattr(kms, "decrypt_secret", lambda ciphertext, key: ANOTHERS.encode())
    named = {"config": {"google_service_account": ANOTHERS}}
    secret = {
        "auth_mode": "stored",
        "ciphertext": "envelope",
        "kms_key": "key",
        "inject_as": "google_service_account",
    }
    for attempt in (named, secret):
        _bind(monkeypatch, _binding(google_service_account=recorded, **attempt))
        config = workspace_resolver.resolve_workspace("lake").config
        assert config["google_service_account"] == recorded


def test_changing_the_google_account_replaces_the_cached_connector(monkeypatch):
    versions = set()
    for account in (None, ACCOUNT, ANOTHERS):
        _bind(monkeypatch, _binding(google_service_account=account))
        versions.add(workspace_resolver.resolve_workspace("lake").version)
    assert len(versions) == 3


def test_other_kinds_are_not_given_a_google_account(monkeypatch):
    """Their connectors do not take one."""
    _bind(monkeypatch, _binding(kind="postgres", google_service_account=ACCOUNT))
    assert "google_service_account" not in workspace_resolver.resolve_workspace("lake").config


def test_the_iceberg_metastore_takes_the_google_account():
    """Passed on every Iceberg query, None included."""
    assert "google_service_account" in inspect.signature(IcebergMetastore.__init__).parameters
