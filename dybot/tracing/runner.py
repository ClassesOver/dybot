"""Send metadata from a single registered JSONL generation over HTTPS."""

import argparse
import json
import os
import re
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from pydantic import ValidationError

from dybot.workspace.backup_runner import write_atomic
from dybot.tracing.remote_trace import TraceMetadata
from dybot.project_data.research_templates import keys
from dybot.runtime.runner import CheckError, odoo_base_url

MAX_LINE_BYTES = 1024 * 1024
MAX_ROTATION_STATE_ENTRIES = 500


def trace_base_url(url):
    parsed = urlsplit(url)
    try:
        _ = parsed.port
    except ValueError as exc:
        raise CheckError("invalid_endpoint") from exc
    if (parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
            and parsed.username is None and parsed.password is None
            and not parsed.query and not parsed.fragment):
        return url.rstrip("/")
    return odoo_base_url(url)


def trace_metadata(raw):
    try:
        record = json.loads(raw, parse_constant=lambda _: None)
    except (ValueError, UnicodeError):
        return None
    if not isinstance(record, dict):
        return None
    try:
        return TraceMetadata.model_validate({
            name: record[name] for name in TraceMetadata.model_fields if name in record
        }).model_dump(exclude_none=True)
    except ValidationError:
        return None


def sync_trace(client, source_id, path):
    if path.is_symlink():
        raise ValueError("Trace file cannot be a symlink")
    open_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, open_flags)
    with os.fdopen(fd, "rb") as log:
        return sync_open_trace(client, source_id, log)


def sync_open_trace(client, source_id, log):
    keys.validate_python(source_id)
    base = f"/api/trace-sources/{source_id}"
    response = client.get(f"{base}/cursor")
    response.raise_for_status()
    cursor = response.json()["cursor"]
    if cursor > log.seek(0, os.SEEK_END):
        raise ValueError("Source file is shorter than the committed cursor; check the file generation")
    log.seek(cursor)
    while True:
        lines = []
        for _ in range(200):
            offset = log.tell()
            raw = log.readline(MAX_LINE_BYTES + 1)
            if len(raw) > MAX_LINE_BYTES:
                raise ValueError(f"Trace line at offset {offset} exceeds 1 MiB")
            if not raw.endswith(b"\n"):
                break
            lines.append({"offset": offset, "end": log.tell(), "event": trace_metadata(raw)})
        if not lines:
            return cursor
        response = client.post(f"{base}/events", json={"lines": lines})
        response.raise_for_status()
        cursor = response.json()["cursor"]
        if cursor < lines[-1]["end"]:
            raise ValueError("Center did not acknowledge the submitted batch")
        log.seek(max(cursor, lines[-1]["end"]))


def sync_rotated_trace(client, source_id, path, state_path):
    """Scan a log family while keeping server cursors tied to open file identities."""
    keys.validate_python(source_id)
    if state_path.is_symlink():
        raise ValueError("Trace state file cannot be a symlink")
    base = f"/api/trace-sources/{source_id}"
    identity = {"source_id": source_id, "path": str(path.resolve())}
    state = json.loads(state_path.read_bytes()) if state_path.exists() else {**identity, "files": {}}
    if any(state.get(name) != value for name, value in identity.items()):
        raise ValueError("Trace state belongs to a different source or log path")
    files = state["files"]
    pattern = re.compile(
        rf"{re.escape(path.stem)}(?:[-_.]\d{{4}}-\d{{2}}-\d{{2}})?{re.escape(path.suffix)}(?:\.\d+)?"
    )
    seen = set()
    cursors = {}

    def registered_source(entry):
        if "source_id" not in entry:
            response = client.post(f"{base}/generations", json={"generation": entry["generation"]})
            response.raise_for_status()
            entry["source_id"] = response.json()["source_id"]
            write_atomic(state_path, json.dumps(state).encode())
        return entry["source_id"]

    open_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    for candidate in sorted(path.parent.iterdir()):
        if not pattern.fullmatch(candidate.name) or candidate.is_symlink() or not candidate.is_file():
            continue
        try:
            fd = os.open(candidate, open_flags)
            log = os.fdopen(fd, "rb")
        except (OSError, ValueError):
            continue
        with log:
            stat = os.fstat(log.fileno())
            if not stat.st_size:
                continue
            if not stat.st_ino:
                raise ValueError("The log filesystem does not expose stable file identities")
            file_id = f"{stat.st_dev}:{stat.st_ino}"
            prefix = log.read(4096)
            entry = files.get(file_id)
            if entry and len(prefix) >= entry["prefix_length"] and sha256(
                prefix[:entry["prefix_length"]]
            ).hexdigest() == entry["prefix_digest"] and stat.st_size >= entry["size"]:
                generation = entry["generation"]
                if len(prefix) > entry["prefix_length"]:
                    entry["prefix_length"] = len(prefix)
                    entry["prefix_digest"] = sha256(prefix).hexdigest()
            else:
                if entry:
                    files[f'{file_id}:{entry["generation"]}'] = entry
                generation = uuid4().hex
                entry = {"generation": generation, "prefix_length": len(prefix),
                         "prefix_digest": sha256(prefix).hexdigest(), "unavailable": False}
                files[file_id] = entry
            if generation in seen:
                continue
            seen.add(generation)
            entry["size"] = stat.st_size
            # Persist the request identity before sending it so an interrupted registration can be replayed.
            write_atomic(state_path, json.dumps(state).encode())
            remote_id = registered_source(entry)
            cursors[remote_id] = sync_open_trace(client, remote_id, log)
            if entry["unavailable"]:
                response = client.put(f"/api/trace-sources/{remote_id}/availability", json={"unavailable": False})
                response.raise_for_status()
                entry["unavailable"] = False
                write_atomic(state_path, json.dumps(state).encode())
    for entry in files.values():
        if entry["generation"] not in seen and not entry["unavailable"]:
            remote_id = registered_source(entry)
            response = client.put(f"/api/trace-sources/{remote_id}/availability", json={"unavailable": True})
            response.raise_for_status()
            entry["unavailable"] = True
            write_atomic(state_path, json.dumps(state).encode())
    if len(files) > MAX_ROTATION_STATE_ENTRIES:
        stale_keys = [
            key for key, item in files.items()
            if item.get("unavailable") and item.get("generation") not in seen
        ]
        overflow = len(files) - MAX_ROTATION_STATE_ENTRIES
        for key in stale_keys[:overflow]:
            files.pop(key, None)
        if stale_keys[:overflow]:
            write_atomic(state_path, json.dumps(state).encode())
    return cursors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("endpoint")
    parser.add_argument("source_id")
    parser.add_argument("file", type=Path)
    parser.add_argument("token_ref")
    parser.add_argument("--rotation-state", type=Path, help="Persist generation identities for this log family")
    args = parser.parse_args()
    try:
        token = os.environ[args.token_ref]
        with httpx.Client(base_url=trace_base_url(args.endpoint), timeout=30, trust_env=False,
                          headers={"Authorization": f"Bearer {token}"}) as client:
            if args.rotation_state:
                print(json.dumps(sync_rotated_trace(client, args.source_id, args.file, args.rotation_state)))
            else:
                print(sync_trace(client, args.source_id, args.file))
    except (CheckError, KeyError, OSError, ValueError, httpx.HTTPError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
