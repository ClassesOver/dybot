"""Regression tests for Round 56 Testbot role upsert refresh and atomic bootstrap/grant upserts."""

from uuid import uuid4

from dybot.testbot.batches import Batches, RoleSettings


def test_register_role_update_returns_fresh_values(migrated_store):
    batches = Batches(migrated_store.engine)
    env_id = f"role56-env-{uuid4().hex[:8]}"
    migrated_store.add_environment(env_id, "Role56 Env", "https://odoo.example", "db56", "admin", "secret")

    first = batches.register_role(env_id, RoleSettings(
        role="buyer", login="old_buyer@example.com", use_environment_password=True, company_id=1,
    ))
    assert first["login"] == "old_buyer@example.com"
    assert first["credential_mode"] == "environment"
    assert first["company_id"] == 1

    updated = batches.register_role(env_id, RoleSettings(
        role="buyer", login="new_buyer@example.com", password_ref="BUYER_PW", company_id=2,
    ))
    assert updated["login"] == "new_buyer@example.com"
    assert updated["password_ref"] == "BUYER_PW"
    assert updated["credential_mode"] == "env_var"
    assert updated["company_id"] == 2


def test_set_case_edit_grant_and_bootstrap_are_idempotent(migrated_store):
    batches = Batches(migrated_store.engine)
    user = f"boot56_u_{uuid4().hex[:8]}"
    env_id = f"boot56-env-{uuid4().hex[:8]}"
    migrated_store.add_user(user, "password123456")
    migrated_store.add_environment(env_id, "Boot56 Env", "https://odoo.example", "DB56", "admin", "secret")

    g1 = batches.set_case_edit_grant(env_id, user, False)
    assert g1 == {"username": user, "environment_id": env_id, "test_case_edit": False}
    g2 = batches.set_case_edit_grant(env_id, user, True)
    assert g2 == {"username": user, "environment_id": env_id, "test_case_edit": True}

    c1 = batches.bootstrap_environment_defaults(env_id)
    c2 = batches.bootstrap_environment_defaults(env_id)
    assert c1["write_database"] == "db56"
    assert c2["write_database"] == "db56"
    assert any(role["role"] == "default" and role["login"] == "admin" for role in c2["roles"])
