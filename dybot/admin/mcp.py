"""Mcp administration commands."""

import argparse
import json

from sqlalchemy.exc import IntegrityError

from dybot.tools.catalog import Catalog


def _positive_int32(raw: str) -> int:
    try:
        value = int(raw, 10)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid int value: {raw!r}") from exc
    if value < 1 or value > 2_147_483_647:
        raise argparse.ArgumentTypeError("expected_revision must be between 1 and 2147483647")
    return value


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
    update_upstream.add_argument("expected_revision", type=_positive_int32)
    for name in ("endpoint", "token_ref"):
        update_upstream.add_argument(name)
    contract = commands.add_parser("refresh-mcp-upstream-contract")
    contract.add_argument("binding_id")
    contract.add_argument("username")
    contract.add_argument("expected_revision", type=_positive_int32)
    collection = commands.add_parser("set-mcp-tool-collection")
    collection.add_argument("binding_id")
    collection.add_argument("username")
    collection.add_argument("expected_revision", type=_positive_int32)
    collection.add_argument("tool")
    collection.add_argument("fields", nargs="*")
    resource_collection = commands.add_parser("set-mcp-resource-collection")
    for name in ("binding_id", "username", "expected_revision", "resource_uri"):
        resource_collection.add_argument(name, type=_positive_int32 if name == "expected_revision" else str)
    resource_collection.add_argument("fields", nargs="*")
    state.add_argument("id")
    state.add_argument("state", choices=("enabled", "disabled"))
    state.add_argument("expected_revision", type=_positive_int32)
    move = commands.add_parser("move-mcp-service")
    move.add_argument("service_id")
    move.add_argument("category_id")


def execute(args, store, parser):
    if args.command == 'bind-mcp':
        try:
            Catalog(store.engine).bind(args.id, args.service_id, args.environment_id)
        except IntegrityError:
            parser.error("Binding already registered")
        except ValueError as exc:
            parser.error(str(exc))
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
            )
        except ValueError as exc:
            parser.error(str(exc))
        print(json.dumps(snapshot))
        return True

    if args.command == 'set-mcp-tool-collection':
        try:
            revision = Catalog(store.engine).configure_collection(
                args.binding_id, args.username, args.expected_revision, args.tool, args.fields,
            )
        except ValueError as exc:
            parser.error(str(exc))
        print(json.dumps({"binding_id": args.binding_id, "revision": revision}))
        return True

    if args.command == 'set-mcp-resource-collection':
        try:
            revision = Catalog(store.engine).configure_resource_collection(
                args.binding_id, args.username, args.expected_revision, args.resource_uri, args.fields,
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
        try:
            Catalog(store.engine).move_service(args.service_id, args.category_id)
        except ValueError as exc:
            parser.error(str(exc))
        return True
    return False
