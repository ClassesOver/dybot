"""Context-local Odoo connection identity for one Superpowers MCP call."""

from contextvars import ContextVar
from contextlib import contextmanager


_environment_settings = ContextVar("superpowers_environment_settings", default=None)


@contextmanager
def bind_environment_settings(settings):
    token = _environment_settings.set(settings)
    try:
        yield
    finally:
        _environment_settings.reset(token)


def environment_settings():
    return _environment_settings.get()
