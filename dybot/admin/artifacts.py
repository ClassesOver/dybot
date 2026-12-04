"""Artifacts administration commands."""

from pathlib import Path

from dybot.artifacts import MAX_ARTIFACT_BYTES, ArtifactService


def register_commands(commands):
    artifact = commands.add_parser("publish-run-artifact")
    artifact.add_argument("run_id")
    artifact.add_argument("file", type=Path)


def execute(args, store, parser):
    if args.command == "publish-run-artifact":
        try:
            with args.file.open("rb") as source:
                item = ArtifactService(store.engine).publish(
                    args.run_id, args.file.name, source.read(MAX_ARTIFACT_BYTES + 1),
                )
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        print(item["uri"])
        return True
    return False
