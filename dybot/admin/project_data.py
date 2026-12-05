"""Project scope administration commands."""

from dybot.project_data.research_answers import ResearchAnswers


def register_commands(commands):
    scope = commands.add_parser("register-plugin-scope")
    for name in ("scope_id", "project", "environment_id"):
        scope.add_argument(name)
    member = commands.add_parser("grant-plugin-scope")
    member.add_argument("scope_id")
    member.add_argument("username")
    member.add_argument("level", choices=("read", "write", "restore"))


def execute(args, store, parser):
    if args.command not in ("grant-plugin-scope", "register-plugin-scope"):
        return False
    answers = ResearchAnswers(store.engine)
    try:
        if args.command == "register-plugin-scope":
            answers.register_scope(args.scope_id, args.project, args.environment_id)
        else:
            answers.grant(args.scope_id, args.username, args.level != "read", can_restore=args.level == "restore")
    except ValueError as exc:
        parser.error(str(exc))
    return True
