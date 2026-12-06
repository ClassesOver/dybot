"""Import and retrieve environment-scoped Testbot case revisions."""

from io import BytesIO
import json
from typing import Literal
from zipfile import BadZipFile, ZipFile
from xml.etree.ElementTree import ParseError

from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator
from pydantic.json_schema import SkipJsonSchema
from sqlalchemy import ForeignKey, String, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column
from sqlalchemy.types import JSON

from dybot.runtime.store import Base, Environment, EnvironmentGrant, User
from dybot.testbot.reports import AssertionPlan


PRE_PRIORITY_COLUMNS = (
    "case_id", "expected_revision", "module", "preconditions", "steps", "expected", "assertions",
)
PRE_PRIORITY_LEGACY_COLUMNS = (
    "case_id", "expected_revision", "module", "role", "preconditions", "steps", "expected", "assertions",
)
COLUMNS = (*PRE_PRIORITY_COLUMNS, "priority")
LEGACY_COLUMNS = (*PRE_PRIORITY_LEGACY_COLUMNS, "priority")
DEFAULT_E2E_ASSERTIONS = (AssertionPlan(id="e2e_passed", expected=True),)
MAX_UPLOAD = 2 * 1024 * 1024
MAX_ROWS = 1000
MAX_REVISION = 2147483647
assertions_schema = TypeAdapter(tuple[AssertionPlan, ...])
CaseStatus = Literal["ready", "needs_expectations", "deleted"]


def _validate_unique_assertions(assertions: tuple[AssertionPlan, ...]):
    if len({item.id for item in assertions}) != len(assertions):
        raise ValueError("Assertion IDs must be unique within a case revision")
    return assertions


def _validate_no_nul(model, fields: tuple[str, ...]):
    for field in fields:
        value = getattr(model, field)
        if isinstance(value, str) and "\x00" in value:
            raise ValueError(f"{field} must not contain NUL characters")


class CaseInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False, str_strip_whitespace=True)
    id: str = Field(min_length=1, max_length=80)
    expected_revision: int = Field(strict=True, ge=0, lt=MAX_REVISION,
                                   description="0 for a new case, otherwise its current revision.")
    module: str = Field(min_length=1, max_length=120)
    role: SkipJsonSchema[str | None] = Field(default=None, exclude=True)
    priority: Literal["P0", "P1", "P2"] | None = None
    preconditions: str = ""
    steps: str = Field(min_length=1)
    expected: str = ""
    assertions: tuple[AssertionPlan, ...] = DEFAULT_E2E_ASSERTIONS

    @model_validator(mode="after")
    def unique_assertions(self):
        _validate_no_nul(self, ("id", "module", "role", "preconditions", "steps", "expected"))
        _validate_unique_assertions(self.assertions)
        return self


class CaseUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False, str_strip_whitespace=True)
    expected_revision: int = Field(strict=True, ge=1, lt=MAX_REVISION)
    module: str | None = Field(default=None, min_length=1, max_length=120)
    role: SkipJsonSchema[str | None] = Field(default=None, exclude=True)
    priority: Literal["P0", "P1", "P2"] | None = None
    preconditions: str | None = None
    steps: str | None = Field(default=None, min_length=1)
    expected: str | None = None
    assertions: tuple[AssertionPlan, ...] | None = None

    @model_validator(mode="after")
    def unique_assertions(self):
        _validate_no_nul(self, ("module", "role", "preconditions", "steps", "expected"))
        if all(
            getattr(self, field) is None
            for field in ("module", "role", "priority", "preconditions", "steps", "expected", "assertions")
        ):
            raise ValueError("Provide at least one field to update")
        if self.assertions is not None:
            _validate_unique_assertions(self.assertions)
        return self


class CaseSaveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cases: list[CaseInput] = Field(min_length=1, max_length=MAX_ROWS)


class CaseDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=1, lt=MAX_REVISION)


class CaseRestoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_revision: int = Field(strict=True, ge=1, lt=MAX_REVISION)
    expected_revision: int = Field(strict=True, ge=1, lt=MAX_REVISION)


class CaseRevision(Base):
    __tablename__ = "test_case_revisions"

    environment_id: Mapped[str] = mapped_column(ForeignKey("environments.id"), primary_key=True)
    case_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(ForeignKey("users.username"))
    content: Mapped[dict] = mapped_column(JSON)

    def public(self):
        if self.content.get("deleted"):
            return {"id": self.case_id, "environment_id": self.environment_id,
                    "revision": self.revision, "username": self.username,
                    "status": "deleted", "deleted": True}
        return {**self.content, "id": self.case_id, "environment_id": self.environment_id,
                "revision": self.revision, "username": self.username,
                "status": "ready" if self.content["assertions"] else "needs_expectations"}


class CaseImportError(ValueError):
    def __init__(self, row, field, message):
        self.row, self.field = row, field
        super().__init__(message)


class CaseConflict(CaseImportError):
    pass


def case_template():
    book = Workbook()
    book.active.title = "Testbot"
    book.active.append(COLUMNS)
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def render_cases_workbook(items):
    book = Workbook()
    sheet = book.active
    sheet.title = "Testbot"
    sheet.append(COLUMNS)
    for row_index, item in enumerate(items, 2):
        values = (
            item["id"],
            item["revision"],
            item.get("module", ""),
            item.get("preconditions", ""),
            item.get("steps", ""),
            item.get("expected", ""),
            json.dumps(item.get("assertions", []), ensure_ascii=False, separators=(",", ":")),
            item.get("priority") or None,
        )
        for col_index, value in enumerate(values, 1):
            cell = sheet.cell(row=row_index, column=col_index)
            cell.value = value
            if isinstance(value, str):
                cell.data_type = "s"
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def parse_cases(content):
    try:
        with ZipFile(BytesIO(content)) as archive:
            entries = archive.infolist()
            if len(entries) > 100 or sum(info.file_size for info in entries) > 16 * 1024 * 1024:
                raise CaseImportError(1, "file", "Workbook exceeds the unpacked size limit")
        book = load_workbook(BytesIO(content), read_only=True, keep_links=False)
    except (BadZipFile, InvalidFileException, KeyError, ParseError, OSError) as exc:
        raise CaseImportError(1, "file", "Invalid XLSX workbook") from exc
    try:
        sheet = book.active
        sheet.reset_dimensions()
        rows = sheet.iter_rows()
        header = tuple(cell.value for cell in next(rows, ()))
        supported_headers = (COLUMNS, LEGACY_COLUMNS, PRE_PRIORITY_COLUMNS, PRE_PRIORITY_LEGACY_COLUMNS)
        if header not in supported_headers:
            raise CaseImportError(1, "header", "Use the Testbot workbook template")
        columns = header
        cases = []
        seen = set()
        for number, cells in enumerate(rows, 2):
            if number > MAX_ROWS + 1:
                raise CaseImportError(number, "row", "Workbook exceeds the row limit")
            if not any(cell.value is not None for cell in cells):
                continue
            def _looks_like_current_row() -> bool:
                if len(cells) != len(COLUMNS):
                    return False
                col6 = cells[6].value.strip() if isinstance(cells[6].value, str) else ""
                col7 = cells[7].value.strip() if isinstance(cells[7].value, str) else ""
                return col6.startswith("[") or col7 in ("P0", "P1", "P2")

            if header == PRE_PRIORITY_COLUMNS:
                legacy_shape = (
                    len(cells) == 6
                    and bool(cells[3].value)
                    and cells[4].value in (None, "")
                )
                row_columns = (
                    PRE_PRIORITY_LEGACY_COLUMNS
                    if legacy_shape or len(cells) >= len(PRE_PRIORITY_LEGACY_COLUMNS)
                    else columns
                )
            elif header == COLUMNS:
                if len(cells) >= len(LEGACY_COLUMNS):
                    row_columns = LEGACY_COLUMNS
                elif (
                    (len(cells) == 6 or len(cells) == len(PRE_PRIORITY_LEGACY_COLUMNS))
                    and bool(cells[3].value)
                    and cells[4].value in (None, "")
                    and not _looks_like_current_row()
                ):
                    row_columns = PRE_PRIORITY_LEGACY_COLUMNS
                else:
                    row_columns = columns
            else:
                row_columns = columns
            if any(cell.value is not None for cell in cells[len(row_columns):]):
                raise CaseImportError(number, "row", "Unexpected column")
            data = {}
            for column, cell in zip(row_columns, cells):
                if cell.data_type in ("f", "e"):
                    raise CaseImportError(number, column, "Use a literal value")
                if cell.value is not None:
                    cleaned = cell.value.strip() if isinstance(cell.value, str) else cell.value
                    if cleaned == "" and column in ("priority", "assertions"):
                        continue
                    data[column] = cleaned
            if "assertions" in data:
                try:
                    data["assertions"] = assertions_schema.validate_json(data["assertions"])
                except ValidationError as exc:
                    raise CaseImportError(number, "assertions", "Invalid JSON assertion array") from exc
            else:
                data["assertions"] = ()
            data["id"] = data.pop("case_id", None)
            try:
                case = CaseInput.model_validate(data)
            except ValidationError as exc:
                error = exc.errors()[0]
                field = error["loc"][0] if error["loc"] else "assertions"
                raise CaseImportError(number, "case_id" if field == "id" else field, error["msg"]) from exc
            if case.id in seen:
                raise CaseImportError(number, "case_id", "Duplicate case ID in workbook")
            seen.add(case.id)
            cases.append((number, case))
        if not cases:
            raise CaseImportError(2, "row", "Workbook has no cases")
        return cases
    except (ParseError, ValueError) as exc:
        if isinstance(exc, CaseImportError):
            raise
        raise CaseImportError(1, "file", "Invalid worksheet") from exc
    finally:
        book.close()


class Cases:
    def __init__(self, engine):
        self.engine = engine

    def _grant(self, db, username, environment_id):
        return db.scalar(select(EnvironmentGrant).join(User).where(
            EnvironmentGrant.username == username, EnvironmentGrant.environment_id == environment_id,
            User.active.is_(True),
        ))

    def list(self, username, environment_id, bound_environment=None, *,
             module=None, status=None, query=None, include_deleted=False):
        if bound_environment is not None and bound_environment != environment_id:
            return None
        with Session(self.engine) as db:
            if not self._grant(db, username, environment_id):
                return None
            latest = select(CaseRevision.case_id, func.max(CaseRevision.revision).label("revision")).where(
                CaseRevision.environment_id == environment_id,
            ).group_by(CaseRevision.case_id).subquery()
            rows = db.scalars(select(CaseRevision).join(latest,
                (CaseRevision.case_id == latest.c.case_id) & (CaseRevision.revision == latest.c.revision),
            ).where(CaseRevision.environment_id == environment_id).order_by(CaseRevision.case_id))
            items = [row.public() for row in rows]
            if not include_deleted and status != "deleted":
                items = [item for item in items if not item.get("deleted")]
            if module:
                module_needle = module.strip().lower()
                items = [item for item in items if (item.get("module") or "").lower() == module_needle]
            if status:
                items = [item for item in items if item.get("status") == status]
            if query:
                needle = query.strip().lower()
                if needle:
                    items = [
                        item for item in items
                        if any(
                            needle in str(item.get(field) or "").lower()
                            for field in ("id", "module", "priority", "preconditions", "steps", "expected")
                        )
                    ]
            return items

    def get(self, username, environment_id, case_id, revision=None, bound_environment=None, *,
            include_deleted=False):
        if bound_environment is not None and bound_environment != environment_id:
            return None
        if "\x00" in environment_id or "\x00" in case_id:
            return None
        if revision is not None and not 1 <= revision <= MAX_REVISION:
            return None
        with Session(self.engine) as db:
            if not self._grant(db, username, environment_id):
                return None
            if revision is None:
                latest_revision = db.scalar(select(func.max(CaseRevision.revision)).where(
                    CaseRevision.environment_id == environment_id, CaseRevision.case_id == case_id,
                ))
                if latest_revision is None:
                    return None
                item = db.get(CaseRevision, (environment_id, case_id, latest_revision))
                if item is None or (item.content.get("deleted") and not include_deleted):
                    return None
                return item.public()
            item = db.get(CaseRevision, (environment_id, case_id, revision))
            return item.public() if item else None

    def history(self, username, environment_id, case_id, bound_environment=None, *, before=None, limit=20):
        if bound_environment is not None and bound_environment != environment_id:
            return None
        if "\x00" in environment_id or "\x00" in case_id:
            return None
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if before is not None and not 1 <= before <= MAX_REVISION:
            raise ValueError("before must be a positive revision")
        with Session(self.engine) as db:
            if not self._grant(db, username, environment_id):
                return None
            query = select(CaseRevision).where(
                CaseRevision.environment_id == environment_id, CaseRevision.case_id == case_id,
            )
            if before is not None:
                query = query.where(CaseRevision.revision < before)
            rows = list(db.scalars(query.order_by(CaseRevision.revision.desc()).limit(limit + 1)))
            if not rows:
                exists = db.scalar(select(func.max(CaseRevision.revision)).where(
                    CaseRevision.environment_id == environment_id, CaseRevision.case_id == case_id,
                ))
                if exists is None:
                    return None
            has_more = len(rows) > limit
            page = rows[:limit]
            return {
                "environment_id": environment_id,
                "case_id": case_id,
                "revisions": [row.public() for row in page],
                "next_before": page[-1].revision if has_more and page else None,
            }

    def _save_numbered(self, db, username, environment_id, numbered_cases):
        saved = []
        # Every successor uses the same unique key when starting from the same revision.
        for number, case in sorted(numbered_cases, key=lambda item: item[1].id):
            current = db.scalar(select(func.max(CaseRevision.revision)).where(
                CaseRevision.environment_id == environment_id, CaseRevision.case_id == case.id,
            )) or 0
            if current != case.expected_revision:
                detail = f"Current revision is {current}"
                if current > 0:
                    latest = db.get(CaseRevision, (environment_id, case.id, current))
                    if latest is not None and latest.content.get("deleted"):
                        detail = (f"Current revision is {current} (deleted); "
                                  f"restore a prior revision or save with expected_revision={current}")
                raise CaseConflict(number, "expected_revision", detail)
            content = case.model_dump(mode="json", exclude={"id", "expected_revision"})
            if case.role:
                content["role"] = case.role
            row = CaseRevision(environment_id=environment_id, case_id=case.id, revision=current + 1,
                               username=username, content=content)
            db.add(row)
            try:
                db.flush()
            except IntegrityError as exc:
                raise CaseConflict(number, "expected_revision", "Case changed concurrently") from exc
            saved.append((number, row.public()))
        return [item for _, item in sorted(saved)]

    def save(self, username, environment_id, items, bound_environment=None):
        if bound_environment is not None and bound_environment != environment_id:
            return None
        if not 1 <= len(items) <= MAX_ROWS:
            raise CaseImportError(1, "cases", f"Provide between 1 and {MAX_ROWS} cases")
        seen = set()
        numbered = []
        for index, case in enumerate(items, 1):
            if case.id in seen:
                raise CaseImportError(index, "id", f"Duplicate case ID: {case.id}")
            seen.add(case.id)
            numbered.append((index, case))
        with Session(self.engine) as db, db.begin():
            grant = self._grant(db, username, environment_id)
            environment = db.get(Environment, environment_id)
            if grant is None or environment is None or not environment.active:
                return None
            if not grant.test_case_edit:
                raise PermissionError("Test case editing permission required")
            return self._save_numbered(db, username, environment_id, numbered)

    def create(self, username, environment_id, item: CaseInput, bound_environment=None):
        if item.expected_revision != 0:
            raise CaseImportError(1, "expected_revision", "expected_revision must be 0 when creating a new case")
        saved = self.save(username, environment_id, [item], bound_environment)
        return saved[0] if saved else None

    def update(self, username, environment_id, case_id, data: CaseUpdateRequest, bound_environment=None):
        if bound_environment is not None and bound_environment != environment_id:
            return None
        if "\x00" in environment_id or "\x00" in case_id:
            return None
        with Session(self.engine) as db, db.begin():
            grant = self._grant(db, username, environment_id)
            environment = db.get(Environment, environment_id)
            if grant is None or environment is None or not environment.active:
                return None
            if not grant.test_case_edit:
                raise PermissionError("Test case editing permission required")
            current_revision = db.scalar(select(func.max(CaseRevision.revision)).where(
                CaseRevision.environment_id == environment_id, CaseRevision.case_id == case_id,
            )) or 0
            if current_revision == 0:
                return None
            current = db.get(CaseRevision, (environment_id, case_id, current_revision))
            if current.content.get("deleted"):
                raise CaseConflict(
                    1, "expected_revision",
                    f"Case {case_id} is deleted at revision {current_revision}; restore it before updating",
                )
            if current_revision != data.expected_revision:
                raise CaseConflict(1, "expected_revision", f"Current revision is {current_revision}")
            merged = CaseInput(
                id=case_id,
                expected_revision=current_revision,
                module=data.module if data.module is not None else current.content["module"],
                role=data.role if data.role is not None else current.content.get("role"),
                priority=data.priority if data.priority is not None else current.content.get("priority"),
                preconditions=data.preconditions if data.preconditions is not None else current.content["preconditions"],
                steps=data.steps if data.steps is not None else current.content["steps"],
                expected=data.expected if data.expected is not None else current.content["expected"],
                assertions=(
                    data.assertions if data.assertions is not None
                    else assertions_schema.validate_python(current.content["assertions"])
                ),
            )
            return self._save_numbered(db, username, environment_id, [(1, merged)])[0]

    def restore(self, username, environment_id, case_id, source_revision, expected_revision, bound_environment=None):
        if bound_environment is not None and bound_environment != environment_id:
            return None
        if "\x00" in environment_id or "\x00" in case_id:
            return None
        if type(source_revision) is not int or not 1 <= source_revision < MAX_REVISION:
            raise CaseImportError(1, "source_revision", "Invalid source revision")
        if type(expected_revision) is not int or not 1 <= expected_revision < MAX_REVISION:
            raise CaseImportError(1, "expected_revision", "Invalid expected revision")
        with Session(self.engine) as db, db.begin():
            grant = self._grant(db, username, environment_id)
            environment = db.get(Environment, environment_id)
            if grant is None or environment is None or not environment.active:
                return None
            if not grant.test_case_edit:
                raise PermissionError("Test case editing permission required")
            current_revision = db.scalar(select(func.max(CaseRevision.revision)).where(
                CaseRevision.environment_id == environment_id, CaseRevision.case_id == case_id,
            )) or 0
            if current_revision == 0:
                return None
            if current_revision != expected_revision:
                raise CaseConflict(1, "expected_revision", f"Current revision is {current_revision}")
            source = db.get(CaseRevision, (environment_id, case_id, source_revision))
            if source is None:
                return None
            if source.content.get("deleted"):
                raise CaseImportError(1, "source_revision", "Cannot restore a deleted revision")
            restored = CaseRevision(
                environment_id=environment_id,
                case_id=case_id,
                revision=current_revision + 1,
                username=username,
                content=dict(source.content),
            )
            db.add(restored)
            try:
                db.flush()
            except IntegrityError as exc:
                raise CaseConflict(1, "expected_revision", "Case changed concurrently") from exc
            return restored.public()

    def references(self, username, environment_id, case_id, bound_environment=None):
        """List scripts and workflows in an environment that reference any revision of case_id."""
        if bound_environment is not None and bound_environment != environment_id:
            return None
        if "\x00" in environment_id or "\x00" in case_id:
            return None
        from dybot.testbot.batches import RepositoryScript, Script, TestRepository, TestWorkflow
        with Session(self.engine) as db:
            if not self._grant(db, username, environment_id):
                return None
            latest_rev = db.scalar(select(func.max(CaseRevision.revision)).where(
                CaseRevision.environment_id == environment_id, CaseRevision.case_id == case_id,
            ))
            if latest_rev is None:
                return None
            latest_row = db.get(CaseRevision, (environment_id, case_id, latest_rev))
            latest_deleted = bool(latest_row and latest_row.content.get("deleted"))

            scripts = []
            repo_scripts = {
                row.id: (row, repository_active)
                for row, repository_active in db.execute(
                    select(RepositoryScript, TestRepository.active)
                    .join(TestRepository, TestRepository.id == RepositoryScript.repository_id)
                    .where(TestRepository.environment_id == environment_id)
                )
            }
            matching_keys = set()
            for script in db.scalars(
                select(Script).where(Script.environment_id == environment_id).order_by(Script.id, Script.revision)
            ):
                pinned = [
                    snap["revision"] for snap in (script.cases or ())
                    if isinstance(snap, dict) and snap.get("id") == case_id
                ]
                if not pinned:
                    continue
                pinned_rev = pinned[0]
                repository_entry = repo_scripts.get(script.id)
                repository_script, repository_active = repository_entry or (None, True)
                active = repository_active and (repository_script is None or repository_script.active)
                matching_keys.add((script.id, script.revision))
                scripts.append({
                    "script_id": script.id,
                    "script_revision": script.revision,
                    "executor": script.executor,
                    "case_revision": pinned_rev,
                    "stale": latest_deleted or pinned_rev != latest_rev,
                    "repository_id": repository_script.repository_id if repository_script else None,
                    "path": repository_script.path if repository_script else None,
                    **({"active": False} if not active else {}),
                })

            workflows = []
            for wf, repo in db.execute(
                select(TestWorkflow, TestRepository)
                .join(TestRepository, TestRepository.id == TestWorkflow.repository_id)
                .where(TestRepository.environment_id == environment_id)
                .order_by(TestWorkflow.name, TestWorkflow.id)
            ):
                hit_targets = [
                    {"script_id": t["script_id"], "revision": t["revision"]}
                    for t in (wf.targets or ())
                    if (t.get("script_id"), t.get("revision")) in matching_keys
                ]
                if hit_targets:
                    workflows.append({
                        "workflow_id": wf.id,
                        "workflow_name": wf.name,
                        "repository_id": repo.id,
                        "targets": hit_targets,
                        **({"active": False} if not repo.active else {}),
                    })

            return {
                "environment_id": environment_id,
                "case_id": case_id,
                "latest_revision": latest_rev,
                "latest_deleted": latest_deleted,
                "scripts": scripts,
                "workflows": workflows,
            }

    def delete(self, username, environment_id, case_id, expected_revision, bound_environment=None):
        if bound_environment is not None and bound_environment != environment_id:
            return None
        if "\x00" in environment_id or "\x00" in case_id:
            return None
        if type(expected_revision) is not int or not 1 <= expected_revision < MAX_REVISION:
            raise CaseImportError(1, "expected_revision", "Invalid expected revision")
        with Session(self.engine) as db, db.begin():
            grant = self._grant(db, username, environment_id)
            environment = db.get(Environment, environment_id)
            if grant is None or environment is None or not environment.active:
                return None
            if not grant.test_case_edit:
                raise PermissionError("Test case editing permission required")
            current_revision = db.scalar(select(func.max(CaseRevision.revision)).where(
                CaseRevision.environment_id == environment_id, CaseRevision.case_id == case_id,
            )) or 0
            if current_revision == 0:
                return None
            current = db.get(CaseRevision, (environment_id, case_id, current_revision))
            if current.content.get("deleted"):
                return None
            if current_revision != expected_revision:
                raise CaseConflict(1, "expected_revision", f"Current revision is {current_revision}")
            from dybot.testbot.batches import RepositoryScript, Script, TestRepository
            repository_heads = db.execute(
                select(RepositoryScript, TestRepository.active)
                .join(TestRepository, TestRepository.id == RepositoryScript.repository_id)
                .where(TestRepository.environment_id == environment_id, RepositoryScript.active.is_(True))
                .with_for_update(of=TestRepository)
            )
            for head, repository_active in repository_heads:
                if not repository_active:
                    continue
                script = db.get(Script, (head.id, f"r{head.current_revision}"))
                if script is None:
                    continue
                bound_case_ids = {
                    snapshot.get("id") for snapshot in (script.cases or ())
                    if isinstance(snapshot, dict) and snapshot.get("id")
                }
                if bound_case_ids == {case_id}:
                    head.active = False
            tombstone = CaseRevision(environment_id=environment_id, case_id=case_id,
                                     revision=current_revision + 1, username=username,
                                     content={"deleted": True})
            db.add(tombstone)
            try:
                db.flush()
            except IntegrityError as exc:
                raise CaseConflict(1, "expected_revision", "Case changed concurrently") from exc
            return tombstone.public()

    def export_workbook(self, username, environment_id, bound_environment=None, *,
                        module=None, status=None, query=None):
        items = self.list(
            username, environment_id, bound_environment,
            module=module, status=status, query=query, include_deleted=False,
        )
        if items is None:
            return None
        return render_cases_workbook(items)

    def import_workbook(self, username, environment_id, content):
        with Session(self.engine) as db, db.begin():
            grant = self._grant(db, username, environment_id)
            environment = db.get(Environment, environment_id)
            if grant is None or environment is None or not environment.active:
                return None
            if not grant.test_case_edit:
                raise PermissionError("Test case editing permission required")
            return self._save_numbered(db, username, environment_id, parse_cases(content))
