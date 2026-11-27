"""Import test plans and verified outcomes from the trusted execution host."""

import argparse
import json
import os
from pathlib import Path

from dybot.store import Store
from dybot.testbot.batches import Batches, Completion, ODOO_CHECK, ODOO_CHECK_REVISION, cases_schema

MAX_INPUT_BYTES = 8 * 1024 * 1024


def read_document(path):
    with path.open("rb") as source:
        content = source.read(MAX_INPUT_BYTES + 1)
    if len(content) > MAX_INPUT_BYTES:
        raise ValueError("Testbot input cannot exceed 8 MiB")
    return content


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    register = commands.add_parser("register")
    for name in ("script_id", "revision", "sha256"):
        register.add_argument(name)
    register.add_argument("case_plan", type=Path)
    commands.add_parser("register-odoo-check")
    complete = commands.add_parser("complete")
    complete.add_argument("run_id")
    complete.add_argument("outcome", type=Path)
    args = parser.parse_args()
    batches = Batches(Store(os.environ["DYBOT_DATABASE_URL"]).engine)
    try:
        if args.action == "register":
            cases = cases_schema.validate_json(read_document(args.case_plan))
            batches.register_script(args.script_id, args.revision, args.sha256, cases)
        elif args.action == "register-odoo-check":
            batches.register_odoo_check()
            print(f"{ODOO_CHECK} {ODOO_CHECK_REVISION}")
        else:
            completion = Completion.model_validate_json(read_document(args.outcome))
            print(json.dumps(batches.complete(args.run_id, completion), ensure_ascii=False))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
