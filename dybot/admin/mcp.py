"""Mcp administration commands."""

import json

from sqlalchemy.exc import IntegrityError

from dybot.tools.catalog import Catalog


def register_commands(commands):
    bind = commands.add_parser("bind-mcp")
    for name in ("id", "service_id", "environment_id"):
        bind.add_argument(name)
    state = commands.add_parser("set-mcp-binding")
    upstream = commands.add_parser("bind-mcp-upstream")
    for name in ("id", "service_id", "environment_id", "username", "endpoint", "token_ref"):
        upstream.add_argument(name)
    update_upstream = commands.add_parser("update-mcp-upstream")
    for name in ("binding_id", "username"):
        update_upstream.add_argument(name)
    update_upstream.add_argument("expected_revision", type=int)
    for name in ("endpoint", "token_ref"):
        update_upstream.add_argument(name)
    contract = commands.add_parser("refresh-mcp-upstream-contract")
    contract.add_argument("binding_id")
    contract.add_argument("username")
    contract.add_argument("expected_revision", type=int)
    contract.add_argument("--expected-selection", type=int)
    collection = commands.add_parser("set-mcp-tool-collection")
    collection.add_argument("binding_id")
    collection.add_argument("username")
    collection.add_argument("expected_revision", type=int)
    collection.add_argument("tool")
    collection.add_argument("fields", nargs="*")
    collection.add_argument("--expected-selection", type=int)
    resource_collection = commands.add_parser("set-mcp-resource-collection")
    for name in ("binding_id", "username", "expected_revision", "resource_uri"):
        resource_collection.add_argument(name, type=int if name == "expected_revision" else str)
    resource_collection.add_argument("fields", nargs="*")
    resource_collection.add_argument("--expected-selection", type=int)
    state.add_argument("id")
    state.add_argument("state", choices=("enabled", "disabled"))
    state.add_argument("expected_revision", type=int)
    move = commands.add_parser("move-mcp-service")
    move.add_argument("service_id")
    move.add_argument("category_id")


def execute(args, store, parser):
    if args.command == 'bind-mcp':
        Catalog(store.engine).bind(args.id, args.service_id, args.environment_id)
        return True

    if args.command == 'bind-mcp-upstream':
        try:
            Catalog(store.engine).bind_upstream(args.id, args.service_id, args.environment_id,
                                               args.username, args.endpoint, args.token_ref)
        except IntegrityError:
            parser.error("Private endpoint or binding already registered")
        except ValueError as exc:
            parser.error(str(exc))
        return True

    if args.command == 'update-mcp-upstream':
        try:
            revision = Catalog(store.engine).update_upstream(
                args.binding_id, args.username, args.expected_revision, args.endpoint, args.token_ref,
            )
        except ValueError as exc:
            parser.error(str(exc))
        if revision is False:
            parser.error("Binding revision conflict")
        print(json.dumps({"binding_id": args.binding_id, "revision": revision}))
        return True

    if args.command == 'refresh-mcp-upstream-contract':
        try:
            snapshot = Catalog(store.engine).refresh_upstream_contract(
                args.binding_id, args.username, args.expected_revision,
                expected_selection=args.expected_selection,
            )
        except ValueError as exc:
            parser.error(str(exc))
        print(json.dumps(snapshot))
        return True

    if args.command == 'set-mcp-tool-collection':
        try:
            revision = Catalog(store.engine).configure_collection(
                args.binding_id, args.username, args.expected_revision, args.tool, args.fields,
                expected_selection=args.expected_selection,
            )
        except ValueError as exc:
            parser.error(str(exc))
        print(json.dumps({"binding_id": args.binding_id, "revision": revision}))
        return True

    if args.command == 'set-mcp-resource-collection':
        try:
            revision = Catalog(store.engine).configure_resource_collection(
                args.binding_id, args.username, args.expected_revision, args.resource_uri, args.fields,
                expected_selection=args.expected_selection,
            )
        except ValueError as exc:
            parser.error(str(exc))
        print(json.dumps({"binding_id": args.binding_id, "revision": revision}))
        return True

    if args.command == 'set-mcp-binding':
        updated = Catalog(store.engine).set_binding_enabled(
            args.id, args.state == "enabled", args.expected_revision,
        )
        if not updated:
            parser.error("Binding not found or revision conflict")
        return True

    if args.command == 'move-mcp-service':
        Catalog(store.engine).move_service(args.service_id, args.category_id)
        return True
    return False
