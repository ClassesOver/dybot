"""Shared route dependencies for workspace and Trace endpoints."""

from fastapi import HTTPException, Request


def backup_token(request: Request):
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, "Runner bearer token required")
    return token
