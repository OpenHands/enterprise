"""Seed the Azure DevOps login IDP on trajectory pilot databases."""

from importlib import import_module

revision = '237'
down_revision = '236'


def upgrade() -> None:
    import_module('migrations.versions.232_seed_azure_devops_login_idp').upgrade()


def downgrade() -> None:
    """Leave the shared login row for revision 232 to remove."""
