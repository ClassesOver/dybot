"""Bind trusted plugin test evidence and releases to immutable candidate bytes."""

from hashlib import sha256
from io import BytesIO
from xml.etree import ElementTree
from zipfile import ZipFile, ZipInfo

from sqlalchemy import Boolean, ForeignKey, ForeignKeyConstraint, LargeBinary, String, select, update
from sqlalchemy.orm import Mapped, Session, mapped_column

from dybot.artifacts import MAX_ARTIFACT_BYTES, ArtifactIntegrityError
from dybot.plugin_management.drafts import (
    PluginBaseline, PluginDraft, PluginDraftConflict, PluginDraftReleaseBase,
    PluginDraftRevision, package_path, validate_files,
)
from dybot.plugin_management.project_data.research_answers import DataScope, ResearchAnswers
from dybot.plugin_management.project_data.research_templates import keys
from dybot.runtime.store import Base
from dybot.testbot.batches import fingerprint

RELEASE_CHECKS = ("git_diff", "marketplace_pytest", "mcp_pytest", "marketplace_install",
                  "native_http", "authorized_odoo")


class PluginTestReport(Base):
    __tablename__ = "plugin_test_reports"
    __table_args__ = (ForeignKeyConstraint(
        ["draft_id", "revision"], ["plugin_draft_revisions.draft_id", "plugin_draft_revisions.revision"],
    ),)
    draft_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    candidate_sha256: Mapped[str] = mapped_column(String(64))
    passed: Mapped[bool] = mapped_column(Boolean)
    junit: Mapped[bytes] = mapped_column(LargeBinary)


class PluginRelease(Base):
    __tablename__ = "plugin_releases"
    __table_args__ = (ForeignKeyConstraint(
        ["draft_id", "revision"], ["plugin_test_reports.draft_id", "plugin_test_reports.revision"],
    ),)
    scope_id: Mapped[str] = mapped_column(ForeignKey("plugin_data_scopes.id"), primary_key=True)
    version: Mapped[str] = mapped_column(String(80), primary_key=True)
    draft_id: Mapped[str] = mapped_column(String(32))
    revision: Mapped[int]
    sha256: Mapped[str] = mapped_column(String(64))
    content: Mapped[bytes] = mapped_column(LargeBinary)


class PluginReleaseCheck(Base):
    __tablename__ = "plugin_release_checks"
    __table_args__ = (ForeignKeyConstraint(
        ["draft_id", "revision"], ["plugin_draft_revisions.draft_id", "plugin_draft_revisions.revision"],
    ),)
    draft_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    check: Mapped[str] = mapped_column(String(32), primary_key=True)
    candidate_sha256: Mapped[str] = mapped_column(String(64))
    passed: Mapped[bool]
    junit: Mapped[bytes] = mapped_column(LargeBinary)


def candidate_zip(files):
    validate_files(files)
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        for name, content in sorted(files.items()):
            archive.writestr(ZipInfo(package_path(name)), content.encode("utf-8"))
    content = stream.getvalue()
    if not files or len(content) > MAX_ARTIFACT_BYTES:
        raise ValueError("Candidate package is empty or exceeds 8 MiB")
    return content


def junit_passed(data):
    if len(data) > MAX_ARTIFACT_BYTES or b"\0" in data or b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise ValueError("Expected a JUnit report without document declarations, up to 8 MiB")
    try:
        root = ElementTree.fromstring(data.decode("utf-8"))
    except (UnicodeError, ElementTree.ParseError) as exc:
        raise ValueError("Invalid JUnit report") from exc
    if root.tag not in ("testsuite", "testsuites"):
        raise ValueError("Expected a JUnit test suite")
    cases = root.findall(".//testcase")
    return bool(cases) and all(
        all(case.find(tag) is None for tag in ("failure", "error", "skipped")) for case in cases
    ) and all(
        suite.get(field, "0") == "0" for suite in root.iter("testsuite") for field in ("failures", "errors", "skipped")
    )


class PluginReleases:
    def __init__(self, engine):
        self.engine = engine

    @staticmethod
    def _candidate(db, scope_id, draft_id, revision):
        draft = db.get(PluginDraft, draft_id)
        if draft is None or draft.scope_id != scope_id:
            raise ValueError("Draft revision not found")
        snapshot = db.get(PluginDraftRevision, (draft_id, revision))
        if snapshot is None:
            raise ValueError("Draft revision not found")
        content = candidate_zip(snapshot.files)
        return content, sha256(content).hexdigest()

    @staticmethod
    def _lock_scope(db, scope_id):
        if db.scalar(update(DataScope).where(DataScope.id == scope_id).values(
            project=DataScope.project,
        ).returning(DataScope.id)) is None:
            raise ValueError("Data scope not found")

    def export_candidate(self, scope_id, draft_id, revision):
        with Session(self.engine) as db:
            return self._candidate(db, scope_id, draft_id, revision)

    def record_test(self, scope_id, draft_id, revision, candidate_sha256, junit, exit_code):
        passed = junit_passed(junit) and exit_code == 0
        with Session(self.engine) as db, db.begin():
            self._lock_scope(db, scope_id)
            _, digest = self._candidate(db, scope_id, draft_id, revision)
            if digest != candidate_sha256:
                raise PluginDraftConflict("Test report does not match the candidate archive")
            previous = db.get(PluginTestReport, (draft_id, revision))
            if previous is None:
                db.add(PluginTestReport(draft_id=draft_id, revision=revision, candidate_sha256=digest,
                                        junit=junit, passed=passed))
            elif previous.junit != junit or previous.passed != passed:
                raise PluginDraftConflict("Draft revision already has a different test report")
            return {"candidate_sha256": digest, "passed": passed}

    def publish(self, scope_id, draft_id, revision, version):
        keys.validate_python(version)
        with Session(self.engine) as db, db.begin():
            self._lock_scope(db, scope_id)
            content, digest = self._candidate(db, scope_id, draft_id, revision)
            report = db.get(PluginTestReport, (draft_id, revision))
            if report is None or not report.passed or report.candidate_sha256 != digest:
                raise PluginDraftConflict("Candidate needs a passing test report for this archive")
            existing = db.get(PluginRelease, (scope_id, version))
            if existing is None:
                checks = db.scalars(select(PluginReleaseCheck).where(
                    PluginReleaseCheck.draft_id == draft_id, PluginReleaseCheck.revision == revision,
                    PluginReleaseCheck.candidate_sha256 == digest, PluginReleaseCheck.passed.is_(True),
                ))
                missing = set(RELEASE_CHECKS) - {item.check for item in checks}
                if missing:
                    raise PluginDraftConflict("Candidate is missing passing release checks: " + ", ".join(sorted(missing)))
                db.add(PluginRelease(scope_id=scope_id, version=version, draft_id=draft_id,
                                     revision=revision, sha256=digest, content=content))
            elif (existing.draft_id, existing.revision, existing.sha256) != (draft_id, revision, digest):
                raise PluginDraftConflict("Release version already points to another candidate")
            return {"version": version, "draft_id": draft_id, "revision": revision, "sha256": digest}

    def record_release_check(self, scope_id, draft_id, revision, check, candidate_sha256, junit, exit_code):
        if check not in RELEASE_CHECKS:
            raise ValueError("Unknown plugin release check")
        passed = junit_passed(junit) and exit_code == 0
        with Session(self.engine) as db, db.begin():
            self._lock_scope(db, scope_id)
            _, digest = self._candidate(db, scope_id, draft_id, revision)
            if digest != candidate_sha256:
                raise PluginDraftConflict("Release check does not match the candidate archive")
            item = db.get(PluginReleaseCheck, (draft_id, revision, check))
            if item is None:
                item = PluginReleaseCheck(draft_id=draft_id, revision=revision, check=check, candidate_sha256=digest)
                db.add(item)
            elif item.passed and (not passed or item.junit != junit):
                raise PluginDraftConflict("A passing release check has already been recorded")
            item.passed = passed
            item.junit = junit
            return {"check": check, "candidate_sha256": digest, "passed": passed}

    def review(self, username, scope_id, draft_id, revision):
        with Session(self.engine) as db:
            if ResearchAnswers._access(db, scope_id, username, None) is None:
                return None
            draft = db.get(PluginDraft, draft_id)
            if draft is None or draft.scope_id != scope_id or db.get(PluginDraftRevision, (draft_id, revision)) is None:
                return None
            _, digest = self._candidate(db, scope_id, draft_id, revision)
            report = db.execute(select(PluginTestReport.candidate_sha256, PluginTestReport.passed).where(
                PluginTestReport.draft_id == draft_id, PluginTestReport.revision == revision,
            )).one_or_none()
            checks = {name: (candidate, passed) for name, candidate, passed in db.execute(select(
                PluginReleaseCheck.check, PluginReleaseCheck.candidate_sha256, PluginReleaseCheck.passed,
            ).where(PluginReleaseCheck.draft_id == draft_id, PluginReleaseCheck.revision == revision))}
            evidence = []
            for name in ("candidate_pytest", *RELEASE_CHECKS):
                row = report if name == "candidate_pytest" else checks.get(name)
                status = "pending" if row is None else (
                    "passed" if row[0] == digest and row[1] else "failed"
                )
                evidence.append({"check": name, "status": status, "has_report": row is not None})
            return {"revision": revision, "candidate_sha256": digest, "checks": evidence,
                    "ready": all(item["status"] == "passed" for item in evidence)}

    def report(self, username, scope_id, draft_id, revision, check="candidate_pytest"):
        with Session(self.engine) as db:
            if ResearchAnswers._access(db, scope_id, username, None) is None:
                return None
            draft = db.get(PluginDraft, draft_id)
            if draft is None or draft.scope_id != scope_id:
                return None
            if check == "candidate_pytest":
                item = db.get(PluginTestReport, (draft_id, revision))
            elif check in RELEASE_CHECKS:
                item = db.get(PluginReleaseCheck, (draft_id, revision, check))
            else:
                return None
            return item.junit if item else None

    def download(self, username, scope_id, version):
        with Session(self.engine) as db:
            if ResearchAnswers._access(db, scope_id, username, None) is None:
                return None
            item = db.get(PluginRelease, (scope_id, version))
            if item is None:
                return None
            if sha256(item.content).hexdigest() != item.sha256:
                raise ArtifactIntegrityError("Plugin release failed digest verification")
            return item.content

    def versions(self, username, scope_id, *, environment_id=None):
        with Session(self.engine) as db:
            scope = ResearchAnswers._access(db, scope_id, username, environment_id)
            if scope is None:
                return None
            baseline_rows = db.scalars(
                select(PluginBaseline).where(PluginBaseline.scope_id == scope_id).order_by(PluginBaseline.commit)
            ).all()
            baselines = [{
                "commit": row.commit, "sha256": fingerprint(row.files), "files": len(row.files),
            } for row in baseline_rows]
            draft_rows = db.execute(
                select(PluginDraft, PluginDraftRevision, PluginDraftReleaseBase.version)
                .join(PluginDraftRevision, (PluginDraftRevision.draft_id == PluginDraft.id)
                      & (PluginDraftRevision.revision == PluginDraft.latest))
                .outerjoin(PluginDraftReleaseBase, PluginDraftReleaseBase.draft_id == PluginDraft.id)
                .where(PluginDraft.scope_id == scope_id)
                .order_by(PluginDraft.id)
            ).all()
            drafts = [{
                "id": draft.id, "commit": draft.commit, "revision": draft.latest,
                "username": revision.username, "sha256": revision.sha256,
                **({"base_release": base_version} if base_version is not None else {}),
            } for draft, revision, base_version in draft_rows]
            release_rows = db.execute(
                select(PluginRelease, PluginDraft.commit)
                .join(PluginDraft, PluginDraft.id == PluginRelease.draft_id)
                .where(PluginRelease.scope_id == scope_id)
                .order_by(PluginRelease.version)
            ).all()
            releases = [{
                "version": release.version, "draft_id": release.draft_id,
                "revision": release.revision, "commit": commit, "sha256": release.sha256,
            } for release, commit in release_rows]
            return {
                "scope_id": scope.id, "project": scope.project, "environment_id": scope.environment_id,
                "baselines": baselines, "drafts": drafts, "releases": releases,
            }
