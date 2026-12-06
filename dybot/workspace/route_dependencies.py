"""Shared route dependencies for workspace and Trace endpoints."""

from fastapi import HTTPException, Request

from dybot.net import parse_bearer_token


def backup_token(request: Request):
    token = parse_bearer_token(request.headers)
    if token is None:
        raise HTTPException(401, "Runner bearer token required")
    return token
