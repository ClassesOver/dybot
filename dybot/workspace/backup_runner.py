"""Download, verify, and acknowledge workspace backup entries over HTTPS."""

import argparse
import json
import os
import time
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from dybot.project_data.research_templates import keys
from dybot.runtime.runner import CheckError, odoo_base_url
from dybot.workspace.backup import SignedEntry


def write_atomic(path, content):
    if path.is_symlink():
        raise ValueError("Cannot write backup file through a symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    target = NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(target.name)
    try:
        with target:
            target.write(content)
            target.flush()
            os.fsync(target.fileno())
        if os.name == "nt":
            for attempt in range(8):
                try:
                    temporary.replace(path)
                    break
                except PermissionError:
                    if attempt == 7:
                        raise
                    time.sleep(0.015)
        else:
            temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def sync_next(client, root, scope_id, runner_id, public_key):
    keys.validate_python(scope_id)
    keys.validate_python(runner_id)
    base = f"/api/workspace-backups/{scope_id}"
    response = client.get(f"{base}/next")
    response.raise_for_status()
    reply = response.json()
    entry = reply["entry"]
    if entry is None:
        return None
    signed = SignedEntry.model_validate(entry)
    signed.verify(public_key)
    manifest = signed.manifest
    sequence = reply["acknowledged"] + 1
    if (manifest["scope_id"], manifest["runner_id"], manifest["sequence"], manifest["format"]) != (
        scope_id, runner_id, sequence, 1,
    ):
        raise ValueError("Workspace backup manifest identity mismatch")

    workspace = root / runner_id / scope_id
    if root.is_symlink() or (root / runner_id).is_symlink() or workspace.is_symlink():
        raise ValueError("Backup workspace directory cannot be a symlink")
    blobs = workspace / "blobs"
    if blobs.is_symlink():
        raise ValueError("Backup blobs directory cannot be a symlink")
    blobs.mkdir(parents=True, exist_ok=True)
    for item in manifest["attachments"].values():
        digest = item["sha256"]
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise ValueError("Invalid backup attachment digest")
        target = blobs / digest
        if target.is_symlink():
            raise ValueError("Backup attachment target cannot be a symlink")
        content = target.read_bytes() if target.is_file() else None
        if content is None or len(content) != item["size"] or sha256(content).hexdigest() != digest:
            downloaded = client.get(f"{base}/{sequence}/blobs/{digest}")
            downloaded.raise_for_status()
            content = downloaded.content
            if len(content) != item["size"] or sha256(content).hexdigest() != digest:
                raise ValueError("Backup attachment failed integrity verification")
            write_atomic(target, content)

    entry_path = workspace / f"{sequence:012d}.json"
    if entry_path.is_symlink():
        raise ValueError("Backup entry file cannot be a symlink")
    write_atomic(entry_path, json.dumps(entry, ensure_ascii=False).encode("utf-8"))
    acknowledged = client.post(f"{base}/{sequence}/ack", json={"sha256": entry["sha256"]})
    acknowledged.raise_for_status()
    return sequence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("endpoint")
    parser.add_argument("scope_id")
    parser.add_argument("runner_id")
    parser.add_argument("workspace", type=Path)
    parser.add_argument("token_ref")
    parser.add_argument("public_key", help="Hex-encoded Ed25519 public key")
    args = parser.parse_args()
    try:
        token = os.environ[args.token_ref]
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(args.public_key))
        with httpx.Client(base_url=odoo_base_url(args.endpoint), timeout=30, trust_env=False,
                          headers={"Authorization": f"Bearer {token}"}) as client:
            while (sequence := sync_next(client, args.workspace, args.scope_id, args.runner_id, key)) is not None:
                print(sequence, flush=True)
    except (CheckError, KeyError, OSError, ValueError, httpx.HTTPError) as exc:
        parser.error(str(exc) or type(exc).__name__)


if __name__ == "__main__":
    main()
