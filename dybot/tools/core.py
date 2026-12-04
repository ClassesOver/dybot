"""Protocol-independent definitions, authorization and execution for function calls."""

import asyncio
import json
import logging
import math
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from time import monotonic
from uuid import uuid4

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from referencing import Registry
from referencing.exceptions import Unresolvable

logger = logging.getLogger(__name__)
SCHEMA_REGISTRY = Registry()


class FunctionCallError(Exception):
    """A stable error code safe to return across transport boundaries."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _schema_json(schema):
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise ValueError("Function schemas must describe a JSON object")
    draft = Draft202012Validator.META_SCHEMA["$id"]
    if schema.get("$schema", draft) not in (draft, draft + "#"):
        raise ValueError("Function schemas must use JSON Schema Draft 2020-12")
    try:
        Draft202012Validator.check_schema(schema)
        return json.dumps(schema, allow_nan=False, sort_keys=True)
    except (SchemaError, TypeError, ValueError) as exc:
        raise ValueError("Invalid function schema") from exc


@dataclass(frozen=True, slots=True, init=False)
class FunctionDefinition:
    name: str
    description: str
    version: str
    permissions: frozenset[str]
    publish: bool
    source: str
    upstream_name: str | None
    _input_json: str = field(repr=False)
    _output_json: str | None = field(repr=False)

    def __init__(self, name: str, description: str, input_schema: dict, *, output_schema: dict | None = None,
                 version: str = "1", permissions: Iterable[str] = (), publish: bool = False,
                 source: str = "local", upstream_name: str | None = None):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
            raise ValueError("Invalid function name")
        if not description.strip() or not version.strip() or not source.strip():
            raise ValueError("Function description, version and source are required")
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "description", description)
        object.__setattr__(self, "version", version)
        object.__setattr__(self, "permissions", frozenset(permissions))
        object.__setattr__(self, "publish", publish)
        object.__setattr__(self, "source", source)
        object.__setattr__(self, "upstream_name", upstream_name)
        object.__setattr__(self, "_input_json", _schema_json(input_schema))
        object.__setattr__(self, "_output_json", _schema_json(output_schema) if output_schema is not None else None)

    @property
    def input_schema(self) -> dict:
        return json.loads(self._input_json)

    @property
    def output_schema(self) -> dict | None:
        return json.loads(self._output_json) if self._output_json is not None else None

    def as_function_schema(self) -> dict:
        return {"name": self.name, "description": self.description, "parameters": self.input_schema}


@dataclass(frozen=True, slots=True)
class FunctionContext:
    subject: str
    permissions: frozenset[str] = frozenset()
    environment_id: str | None = None
    binding_id: str | None = None
    data_scope_id: str | None = None
    request_id: str = field(default_factory=lambda: uuid4().hex)
    trace_id: str | None = None


@dataclass(frozen=True, slots=True)
class FunctionResult:
    structured_content: dict | None = None
    content: tuple[dict, ...] = ()


Handler = Callable[[dict, FunctionContext], Awaitable[dict | FunctionResult]]
AuthorizationPolicy = Callable[[FunctionDefinition, FunctionContext, dict | None], Awaitable[bool]]


@dataclass(frozen=True, slots=True)
class _Registration:
    definition: FunctionDefinition
    handler: Handler
    input_validator: Draft202012Validator
    output_validator: Draft202012Validator | None


class FunctionRegistry:
    def __init__(self):
        self._entries: dict[str, _Registration] = {}

    def register(self, definition: FunctionDefinition, handler: Handler) -> None:
        self.register_all([(definition, handler)])

    def register_all(self, functions: Iterable[tuple[FunctionDefinition, Handler]]) -> None:
        entries = {}
        for definition, handler in functions:
            name = definition.name
            if name in self._entries or name in entries:
                raise ValueError(f"Function already registered: {name}")
            output = definition.output_schema
            entries[name] = _Registration(
                definition, handler, Draft202012Validator(definition.input_schema, registry=SCHEMA_REGISTRY),
                Draft202012Validator(output, registry=SCHEMA_REGISTRY) if output is not None else None,
            )
        self._entries.update(entries)

    def definitions(self) -> tuple[FunctionDefinition, ...]:
        return tuple(entry.definition for entry in self._entries.values())


class FunctionCallingService:
    def __init__(self, registry: FunctionRegistry, *, authorize: AuthorizationPolicy | None = None,
                 timeout: float = 30, max_concurrency: int = 16):
        if not math.isfinite(timeout) or timeout <= 0 or max_concurrency < 1:
            raise ValueError("Function timeout and concurrency must be positive")
        self.registry = registry
        self.authorize = authorize
        self.timeout = timeout
        self._slots = asyncio.Semaphore(max_concurrency)

    async def _allowed(self, definition, context, arguments=None):
        if not context.subject:
            return False
        if self.authorize is not None:
            try:
                return await self.authorize(definition, context, arguments)
            except TimeoutError:
                raise
            except Exception:
                raise FunctionCallError("authorization_failed") from None
        return definition.permissions.issubset(context.permissions)

    async def list_functions(self, context: FunctionContext, *,
                             published_only: bool = False) -> tuple[FunctionDefinition, ...]:
        try:
            async with asyncio.timeout(self.timeout):
                return tuple([
                    definition for definition in self.registry.definitions()
                    if (not published_only or definition.publish) and await self._allowed(definition, context)
                ])
        except TimeoutError:
            raise FunctionCallError("timeout") from None

    async def invoke(self, name: str, arguments: dict, context: FunctionContext, *,
                     published_only: bool = False) -> FunctionResult:
        started = monotonic()
        entry = self.registry._entries.get(name)
        outcome = "cancelled"
        try:
            async with asyncio.timeout(self.timeout):
                if entry is None or (published_only and not entry.definition.publish):
                    raise FunctionCallError("function_not_found")
                async with self._slots:
                    arguments = _validated_object(arguments, "invalid_arguments")
                    if not await self._allowed(entry.definition, context, arguments):
                        raise FunctionCallError("forbidden")
                    _validate_schema(arguments, entry.input_validator, "invalid_arguments")
                    result = await entry.handler(arguments, context)
                if not isinstance(result, FunctionResult):
                    if not isinstance(result, dict):
                        raise FunctionCallError("invalid_result")
                    result = FunctionResult(result)
                data = result.structured_content
                if data is not None:
                    data = _validated_object(data, "invalid_result")
                content = tuple(_validated_object(block, "invalid_result") for block in result.content)
                if entry.output_validator is not None:
                    _validate_schema(data, entry.output_validator, "invalid_result")
                outcome = "ok"
                return FunctionResult(data, content)
        except TimeoutError:
            outcome = "timeout"
            raise FunctionCallError(outcome) from None
        except FunctionCallError as exc:
            outcome = exc.code
            raise
        except Exception:
            outcome = "execution_failed"
            raise FunctionCallError(outcome) from None
        finally:
            logger.info("function_call", extra={
                "function_name": name, "function_source": entry.definition.source if entry else None,
                "request_id": context.request_id, "trace_id": context.trace_id, "subject": context.subject,
                "outcome": outcome, "duration_ms": round((monotonic() - started) * 1000),
            })


def _validated_object(value, error):
    try:
        if isinstance(value, dict):
            return json.loads(json.dumps(value, allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        pass
    raise FunctionCallError(error)


def _validate_schema(value, validator, error):
    try:
        if validator.is_valid(value):
            return
    except (RecursionError, Unresolvable):
        pass
    raise FunctionCallError(error)
