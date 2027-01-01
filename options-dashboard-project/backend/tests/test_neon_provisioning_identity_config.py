"""Neon provisioning-role names are project-specific but membership checks stay exact."""

from app import _migration_lease as lease
from app.config import settings


def test_staging_provisioning_role_uses_configured_exact_membership(monkeypatch):
    monkeypatch.setattr(
        settings, "STRIKENOVA_NEON_PROVISIONING_ROLE", "strikenova_staging_owner"
    )
    valid = lease.IncomingMembership(
        member="strikenova_staging_owner",
        grantor="cloud_admin",
        inherit=False,
        set=False,
        admin=True,
    )
    invalid_grantor = lease.IncomingMembership(
        member="strikenova_staging_owner",
        grantor="unexpected_grantor",
        inherit=False,
        set=False,
        admin=True,
    )
    invalid_options = lease.IncomingMembership(
        member="strikenova_staging_owner",
        grantor="cloud_admin",
        inherit=True,
        set=False,
        admin=True,
    )
    assert lease._is_neon_bootstrap_membership(valid)
    assert not lease._is_neon_bootstrap_membership(invalid_grantor)
    assert not lease._is_neon_bootstrap_membership(invalid_options)

    system = lease.IncomingMembership(
        member="strikenova_staging_owner",
        grantor="cloud_admin",
        inherit=True,
        set=True,
        admin=False,
    )
    assert lease._is_neon_provisioning_system_membership(
        system, target="neon_superuser"
    )
    assert not lease._is_neon_provisioning_system_membership(
        system, target="pg_read_all_data"
    )
