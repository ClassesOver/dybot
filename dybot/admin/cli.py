import argparse
import os

from dybot.runtime.store import Store


def main():
    parser = argparse.ArgumentParser(description="Manage dybot's local deployment")
    commands = parser.add_subparsers(dest="command", required=True)
    from dybot.admin import access, artifacts, mcp, plugins, research, workspace
    access.register_commands(commands)
    mcp.register_commands(commands)
    artifacts.register_commands(commands)
    research.register_commands(commands)
    plugins.register_scope_commands(commands)
    workspace.register_commands(commands)
    plugins.register_release_commands(commands)
    args = parser.parse_args()
    if research.execute_preview(args, parser):
        return
    store = Store(os.environ["DYBOT_DATABASE_URL"])
    for handler in (access.execute, mcp.execute, plugins.execute, workspace.execute,
                    research.execute, artifacts.execute):
        if handler(args, store, parser):
            return
    parser.error("Unknown command")


if __name__ == "__main__":
    main()
