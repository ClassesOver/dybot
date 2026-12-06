"""Regression tests for Round 57 Odoo user listing and selector resolution."""

from contextlib import contextmanager
from unittest.mock import patch
from uuid import uuid4

import pytest

from dybot.testbot.batches import Batches


def test_list_odoo_users_normalizes_false_name_and_skips_non_string_login(migrated_store):
    store = migrated_store
    batches = Batches(store.engine)
    user = f"ou57_u_{uuid4().hex[:8]}"
    env_id = f"ou57-env-{uuid4().hex[:8]}"
    store.add_user(user, "password123456")
    store.add_environment(env_id, "OU57 Env", "https://odoo.example", "db57", "admin", "secret")
    store.grant_environment(user, env_id)

    @contextmanager
    def fake_odoo_rpc(environment, *, login):
        def execute(model, method, args, kwargs):
            assert model == "res.users"
            return [
                {"id": 2, "login": "admin", "name": False},
                {"id": 3, "login": True, "name": "Bad Login"},
                {"id": 4, "login": "   ", "name": "Blank Login"},
                {"id": 6, "login": "buyer", "name": "Buyer One"},
            ]
        yield 2, execute

    with patch("dybot.runtime.runner.odoo_rpc", side_effect=fake_odoo_rpc):
        users = batches.list_odoo_users(user, env_id)
    assert users == [
        {"id": 2, "login": "admin", "name": ""},
        {"id": 6, "login": "buyer", "name": "Buyer One"},
    ]


def test_resolve_odoo_user_handles_false_name_and_rejects_blank_selector(migrated_store):
    batches = Batches(migrated_store.engine)
    fake_users = [
        {"id": 2, "login": "admin", "name": False},
        {"id": 3, "login": "empty", "name": ""},
        {"id": 6, "login": "buyer", "name": "Buyer One"},
    ]
    with patch.object(Batches, "list_odoo_users", return_value=fake_users):
        assert batches.resolve_odoo_user("u1", "env1", "Buyer One") == {
            "id": 6, "login": "buyer", "name": "Buyer One",
        }
        assert batches.resolve_odoo_user("u1", "env1", "ADMIN") == {
            "id": 2, "login": "admin", "name": False,
        }
        with pytest.raises(ValueError, match="non-empty"):
            batches.resolve_odoo_user("u1", "env1", "   ")
        with pytest.raises(ValueError, match="non-empty"):
            batches.resolve_odoo_user("u1", "env1", "")
