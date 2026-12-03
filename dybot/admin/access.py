"""Access administration commands."""

from getpass import getpass
from pathlib import Path

from sqlalchemy.orm import Session

from dybot.envs_management.service import EnvironmentManagement
from dybot.runtime.store import EnvironmentGrant
from dybot.wkfbot.drafts import Drafts, WorkflowNotFound
from dybot.wkfbot.odoo import ReadSettings


def register_commands(commands):
    user = commands.add_parser("add-user")
    user.add_argument("username")
    disable = commands.add_parser("disable-user")
    disable.add_argument("username")
    environment_admin = commands.add_parser("set-environment-admin")
    environment_admin.add_argument("username")
    environment_admin.add_argument("state", choices=("enabled", "disabled"))
    environment = commands.add_parser("add-environment")
    for name in ("id", "name", "url", "database", "login"):
        environment.add_argument(name)
    grant = commands.add_parser("grant-environment")
    grant.add_argument("username")
    grant.add_argument("environment_id")
    revoke = commands.add_parser("revoke-environment", help="Revoke environment access and its MCP codes")
    revoke.add_argument("username")
    revoke.add_argument("environment_id")
    approval = commands.add_parser("grant-approval")
    approval.add_argument("username")
    approval.add_argument("environment_id")
    approval.add_argument("level", choices=("read", "edit", "none"))
    publisher = commands.add_parser("set-approval-publish")
    publisher.add_argument("username")
    publisher.add_argument("environment_id")
    publisher.add_argument("state", choices=("enabled", "disabled"))
    case_editor = commands.add_parser("set-test-case-edit")
    case_editor.add_argument("username")
    case_editor.add_argument("environment_id")
    case_editor.add_argument("state", choices=("enabled", "disabled"))
    approval_read = commands.add_parser("register-approval-read")
    approval_read.add_argument("environment_id")
    approval_read.add_argument("model_name")
    approval_read.add_argument("settings", type=Path)


def execute(args, store, parser):
    if args.command == 'add-user':
        password = getpass("Password: ")
        if len(password) < 12 or password != getpass("Confirm password: "):
            parser.error("Use a matching password of at least 12 characters")
        store.add_user(args.username, password)
        return True

    if args.command == 'disable-user':
        if not store.disable_user(args.username):
            parser.error("Unknown user")
        return True

    if args.command == 'set-environment-admin':
        if not store.set_environment_admin(args.username, args.state == "enabled"):
            parser.error("Unknown user")
        return True

    if args.command == 'add-environment':
        password = getpass("Odoo password: ")
        if not 1 <= len(password) <= 1024:
            parser.error("Odoo password must contain 1 to 1024 characters")
        EnvironmentManagement(store.engine).create({
            "id": args.id, "name": args.name, "url": args.url,
            "database": args.database, "login": args.login, "password": password,
        })
        return True

    if args.command == 'grant-environment':
        store.grant_environment(args.username, args.environment_id)
        return True

    if args.command == 'revoke-environment':
        store.revoke_environment(args.username, args.environment_id)
        return True

    if args.command == 'grant-approval':
        try:
            Drafts(store.engine).grant(args.username, args.environment_id, args.level)
        except WorkflowNotFound as exc:
            parser.error(str(exc))
        return True

    if args.command == 'register-approval-read':
        try:
            settings = ReadSettings.model_validate_json(args.settings.read_text(encoding="utf-8-sig"))
            Drafts(store.engine).register_read_contract(args.environment_id, args.model_name, settings)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        return True

    if args.command == 'set-approval-publish':
        try:
            Drafts(store.engine).grant_publication(args.username, args.environment_id, args.state == "enabled")
        except WorkflowNotFound as exc:
            parser.error(str(exc))
        return True

    if args.command == 'set-test-case-edit':
        with Session(store.engine) as db, db.begin():
            grant = db.get(EnvironmentGrant, (args.username, args.environment_id))
            if grant is None:
                parser.error("Environment grant required")
            grant.test_case_edit = args.state == "enabled"
        return True
    return False
