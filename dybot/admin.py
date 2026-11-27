import argparse
import os
from getpass import getpass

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
    else:
        store.grant_environment(args.username, args.environment_id)


if __name__ == "__main__":
    main()
