import argparse
import os
from getpass import getpass
from pathlib import Path

from dybot.artifacts import MAX_ARTIFACT_BYTES, ArtifactService

from dybot.catalog import Catalog
from dybot.store import Store


def main():
    parser = argparse.ArgumentParser(description="Manage dybot's local deployment")
    commands = parser.add_subparsers(dest="command", required=True)
    user = commands.add_parser("add-user")
    user.add_argument("username")
    disable = commands.add_parser("disable-user")
    disable.add_argument("username")
    environment = commands.add_parser("add-environment")
    for name in ("id", "name", "url", "database", "login", "password_ref"):
        environment.add_argument(name)
    grant = commands.add_parser("grant-environment")
    grant.add_argument("username")
    grant.add_argument("environment_id")
    bind = commands.add_parser("bind-mcp")
    for name in ("id", "service_id", "environment_id"):
        bind.add_argument(name)
    state = commands.add_parser("set-mcp-binding")
    state.add_argument("id")
    state.add_argument("state", choices=("enabled", "disabled"))
    state.add_argument("expected_revision", type=int)
    move = commands.add_parser("move-mcp-service")
    move.add_argument("service_id")
    move.add_argument("category_id")
    artifact = commands.add_parser("publish-run-artifact")
    artifact.add_argument("run_id")
    artifact.add_argument("file", type=Path)
    args = parser.parse_args()
    store = Store(os.environ["DYBOT_DATABASE_URL"])

    if args.command == "add-user":
        password = getpass("Password: ")
        if len(password) < 12 or password != getpass("Confirm password: "):
            parser.error("Use a matching password of at least 12 characters")
        store.add_user(args.username, password)
    elif args.command == "disable-user":
        if not store.disable_user(args.username):
            parser.error("Unknown user")
    elif args.command == "add-environment":
        store.add_environment(args.id, args.name, args.url, args.database,
                              args.login, args.password_ref)
    elif args.command == "grant-environment":
        store.grant_environment(args.username, args.environment_id)
    elif args.command == "bind-mcp":
        Catalog(store.engine).bind(args.id, args.service_id, args.environment_id)
    elif args.command == "set-mcp-binding":
        updated = Catalog(store.engine).set_binding_enabled(
            args.id, args.state == "enabled", args.expected_revision,
        )
        if not updated:
            parser.error("Binding not found or revision conflict")
    elif args.command == "move-mcp-service":
        Catalog(store.engine).move_service(args.service_id, args.category_id)
    else:
        try:
            with args.file.open("rb") as source:
                item = ArtifactService(store.engine).publish(
                    args.run_id, args.file.name, source.read(MAX_ARTIFACT_BYTES + 1),
                )
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        print(item["uri"])


if __name__ == "__main__":
    main()
