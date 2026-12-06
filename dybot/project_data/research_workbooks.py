"""Export a registered answer workbook and stage an authorized upload."""

import json
from io import BytesIO
from uuid import uuid4
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from defusedxml.common import DefusedXmlException
from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from sqlalchemy import ForeignKeyConstraint, String
from sqlalchemy.orm import Mapped, Session, mapped_column

from dybot.artifacts import MAX_ARTIFACT_BYTES
from dybot.project_data.research_answers import AnswerChange, AnswerRevision, ResearchAnswers
from dybot.project_data.research_templates import ResearchRevision
from dybot.runtime.store import Base
from dybot.workspace.backup import queue_backup


class WorkbookExport(Base):
    __tablename__ = "research_workbook_exports"
    __table_args__ = (ForeignKeyConstraint(
        ["scope_id", "answer_id", "revision"],
        ["research_answer_revisions.scope_id", "research_answer_revisions.answer_id", "research_answer_revisions.revision"],
    ),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    scope_id: Mapped[str] = mapped_column(String(80))
    answer_id: Mapped[str] = mapped_column(String(80))
    revision: Mapped[int]

    def backup_record(self):
        return {"id": self.id, "answer_id": self.answer_id, "revision": self.revision}


HEADERS = ("Question ID", "Number", "Question", "Answer (JSON)", "Attachment IDs (JSON)")


def _cell_text(sheet, row, column, value):
    if len(value) > 32767:
        raise ValueError("Answer or attachment list exceeds the Excel cell limit")
    sheet.cell(row, column, value).data_type = "s"


def render_workbook(export_id, answer, questions):
    book = Workbook()
    sheet = book.active
    sheet.title = "Answers"
    sheet.append(HEADERS)
    sheet.freeze_panes = "D2"
    for row, question in enumerate(questions, 2):
        identifier = question["id"]
        item = answer.items.get(identifier, {})
        values = (identifier, question["number"], question["text"],
                  json.dumps(item["value"], ensure_ascii=False) if item.get("value") is not None else "",
                  json.dumps(item["attachments"]) if item.get("attachments") else "")
        for column, value in enumerate(values, 1):
            _cell_text(sheet, row, column, value)
    metadata = book.create_sheet("Export")
    metadata.append([export_id])
    metadata.sheet_state = "veryHidden"
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def read_workbook(content, export_id, questions):
    try:
        with ZipFile(BytesIO(content)) as archive:
            infos = archive.infolist()
            if len(infos) > 200:
                raise ValueError("Workbook contains too many archive entries")
            if sum(part.file_size for part in infos) > 4 * MAX_ARTIFACT_BYTES:
                raise ValueError("Expanded workbook exceeds 32 MiB")
        book = load_workbook(BytesIO(content), read_only=True, keep_links=False)
    except (BadZipFile, InvalidFileException, KeyError, ParseError, DefusedXmlException, OSError) as exc:
        raise ValueError("Invalid answer workbook") from exc
    try:
        if (set(book.sheetnames) != {"Answers", "Export"} or book["Export"]["A1"].value != export_id):
            raise ValueError("Workbook does not match its export registration")
        sheet = book["Answers"]
        if sheet.max_row != len(questions) + 1 or sheet.max_column != len(HEADERS):
            raise ValueError("Workbook rows or columns changed")
        rows = sheet.iter_rows(max_row=len(questions) + 1, max_col=len(HEADERS))
        if tuple(cell.value for cell in next(rows)) != HEADERS:
            raise ValueError("Workbook headers changed")
        planned = {question["id"]: (question["number"], question["text"]) for question in questions}
        items = {}
        seen = set()
        for identifier, number, question, value, attachments in rows:
            key = identifier.value
            if key not in planned or key in seen or (number.value, question.value) != planned[key]:
                raise ValueError("Workbook question identifiers or text changed")
            seen.add(key)
            if any(cell.data_type == "f" for cell in (identifier, number, question, value, attachments)):
                raise ValueError("Formulas are not supported in answer workbooks")
            def _reject_constant(token):
                raise ValueError(f"Non-standard JSON constant: {token}")

            raw_value = value.value
            raw_attachments = attachments.value
            if isinstance(raw_value, str) and not raw_value.strip():
                raw_value = None
            if isinstance(raw_attachments, str) and not raw_attachments.strip():
                raw_attachments = None
            if raw_value is not None or raw_attachments is not None:
                if raw_attachments is not None and not isinstance(raw_attachments, str):
                    raise ValueError("Attachment IDs must be a JSON array")
                parsed_value = (
                    json.loads(raw_value, parse_constant=_reject_constant)
                    if isinstance(raw_value, str) else raw_value
                )
                parsed_attachments = (
                    json.loads(raw_attachments, parse_constant=_reject_constant)
                    if isinstance(raw_attachments, str) else []
                )
                items[key] = {
                    "value": parsed_value,
                    "attachments": parsed_attachments,
                }
        if seen != planned.keys():
            raise ValueError("Workbook question identifiers changed")
        return items
    except (ParseError, DefusedXmlException) as exc:
        raise ValueError("Invalid answer workbook") from exc
    finally:
        book.close()


class ResearchWorkbooks:
    def __init__(self, engine):
        self.engine = engine
        self.answers = ResearchAnswers(engine)

    def export(self, username, scope_id, answer_id, *, environment_id=None):
        if "\x00" in scope_id or "\x00" in answer_id or (environment_id is not None and "\x00" in environment_id):
            return None
        with Session(self.engine) as db, db.begin():
            scope = self.answers._access(db, scope_id, username, environment_id, write=True, lock=True)
            if scope is None:
                return None
            answer = self.answers._revision(db, scope_id, answer_id)
            if answer is None:
                return None
            template = db.get(ResearchRevision, (answer.template_id, answer.template_revision))
            export_id = uuid4().hex
            content = render_workbook(export_id, answer, template.definition["questions"])
            if len(content) > MAX_ARTIFACT_BYTES:
                raise ValueError("Answer workbook exceeds 8 MiB")
            export = WorkbookExport(id=export_id, scope_id=scope_id, answer_id=answer_id, revision=answer.revision)
            db.add(export)
            queue_backup(db, scope, "workbook_export", export.backup_record())
            return export_id, content

    def stage(self, username, scope_id, export_id, artifact_id, request_id, *, environment_id=None):
        if (
            "\x00" in scope_id
            or "\x00" in export_id
            or "\x00" in artifact_id
            or (environment_id is not None and "\x00" in environment_id)
        ):
            return None
        if "\x00" in request_id:
            raise ValueError("Request ID must not contain NUL characters")
        with Session(self.engine) as db:
            if self.answers._access(db, scope_id, username, environment_id, write=True) is None:
                return None
            export = db.get(WorkbookExport, export_id)
            if export is None or export.scope_id != scope_id:
                return None
            artifact = self.answers._artifact(db, scope_id, artifact_id)
            if artifact is None:
                return None
            answer = db.get(AnswerRevision, (scope_id, export.answer_id, export.revision))
            template = db.get(ResearchRevision, (answer.template_id, answer.template_revision))
            items = read_workbook(artifact[1], export_id, template.definition["questions"])
            change = AnswerChange(request_id=request_id, expected_revision=export.revision,
                                  template_id=answer.template_id, items=items)
            answer_id = answer.answer_id
        return self.answers.save(username, scope_id, answer_id, change, environment_id=environment_id)
