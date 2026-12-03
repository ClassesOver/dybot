"""Research administration commands."""

from pathlib import Path

from sqlalchemy.exc import IntegrityError

from dybot.plugin_management.project_data.research_definition import TemplateDefinition, render
from dybot.plugin_management.project_data.research_templates import ResearchTemplates


def execute_preview(args, parser):
    if args.command == "preview-research-template":
        try:
            definition = TemplateDefinition.model_validate_json(args.definition.read_text(encoding="utf-8-sig"))
            outputs = render(definition)
            args.output.mkdir()
            for kind, content in outputs.items():
                (args.output / f"template.{kind}").write_bytes(content)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        return True
    return False


def register_commands(commands):
    preview = commands.add_parser("preview-research-template")
    preview.add_argument("definition", type=Path)
    preview.add_argument("output", type=Path)
    publish = commands.add_parser("publish-research-template")
    for name in ("template_id", "project", "module"):
        publish.add_argument(name)
    publish.add_argument("expected_revision", type=int)
    publish.add_argument("definition", type=Path)
    activation = commands.add_parser("activate-research-template")
    activation.add_argument("environment_id")
    activation.add_argument("template_id")
    activation.add_argument("revision", type=int)
    activation.add_argument("expected_sequence", type=int)
    for command, target in (("set-research-template-editor", "project"),
                            ("set-research-template-activator", "environment_id")):
        grant = commands.add_parser(command)
        grant.add_argument("username")
        grant.add_argument(target)
        grant.add_argument("state", choices=("enabled", "disabled"))


def execute(args, store, parser):
    if args.command in ('set-research-template-activator', 'set-research-template-editor'):
        templates = ResearchTemplates(store.engine)
        try:
            if args.command == "set-research-template-editor":
                templates.set_editor(args.username, args.project, args.state == "enabled")
            else:
                templates.set_activator(args.username, args.environment_id, args.state == "enabled")
        except IntegrityError:
            parser.error("Unknown user")
        except ValueError as exc:
            parser.error(str(exc))
        return True

    if args.command in ('activate-research-template', 'publish-research-template'):
        templates = ResearchTemplates(store.engine)
        try:
            if args.command == "publish-research-template":
                definition = TemplateDefinition.model_validate_json(args.definition.read_text(encoding="utf-8-sig"))
                print(templates.publish(args.template_id, args.project, args.module, args.expected_revision, definition))
            else:
                print(templates.activate(args.environment_id, args.template_id, args.revision, args.expected_sequence))
        except IntegrityError:
            parser.error("Project and module already belong to a template")
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        return True
    return False
