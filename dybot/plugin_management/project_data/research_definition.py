"""Validate and render a research template definition."""

from datetime import datetime
from io import BytesIO
from typing import Annotated, Literal
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from openpyxl import Workbook, load_workbook
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.writer.excel import ExcelWriter
from pydantic import BaseModel, ConfigDict, Field, model_validator

from dybot.testbot.reports import canonical

Key = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")]
Text = Annotated[str, Field(min_length=1, max_length=4000)]
FORMATS = {"xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
           "json": "application/json", "txt": "text/plain"}
GENERATOR_VERSION = "1"


class Definition(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class Question(Definition):
    id: Key
    number: Text
    text: Text
    config_path: str = Field(default="", max_length=1000)
    guidance: str = Field(default="", max_length=4000)
    attachment: Key | None = None
    attachment_required: bool = False
    reuse: Key | None = None


class AttachmentField(Definition):
    key: Key
    label: Text
    type: Literal["text", "integer", "decimal", "date"] = "text"
    required: bool = False
    example: str = Field(default="", max_length=4000)


class AttachmentSheet(Definition):
    key: Key
    name: str = Field(min_length=1, max_length=31, pattern=r"^[^\\/?*\[\]:]+$")
    fields: tuple[AttachmentField, ...] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def validate_fields(self):
        if len({field.key for field in self.fields}) != len(self.fields):
            raise ValueError("Attachment field keys must be unique within a sheet")
        return self


class TemplateDefinition(Definition):
    title: Text
    format_version: Literal[1] = 1
    questions: tuple[Question, ...] = Field(min_length=1, max_length=1000)
    attachments: tuple[AttachmentSheet, ...] = Field(default=(), max_length=50)

    @model_validator(mode="after")
    def validate_references(self):
        questions = {question.id: question for question in self.questions}
        if len(questions) != len(self.questions) or len({q.number for q in self.questions}) != len(self.questions):
            raise ValueError("Question IDs and numbers must be unique")
        sheets = {sheet.key for sheet in self.attachments}
        names = {sheet.name.casefold() for sheet in self.attachments}
        if len(sheets) != len(self.attachments) or len(names) != len(sheets) or "问题" in names:
            raise ValueError("Attachment sheet keys and names must be unique")
        checked = set()
        for question in self.questions:
            if question.attachment not in sheets and (question.attachment or question.attachment_required):
                raise ValueError(f"Question {question.id} requires a known attachment sheet")
            path = set()
            current = question
            while current.id not in checked:
                if current.id in path:
                    raise ValueError("Question reuse references must be acyclic")
                path.add(current.id)
                if current.reuse is None:
                    break
                if current.reuse not in questions:
                    raise ValueError(f"Question {current.id} reuses an unknown question")
                current = questions[current.reuse]
            checked.update(path)
        return self


def write_row(sheet, row, values):
    for column, value in enumerate(values, 1):
        if value:
            cell = sheet.cell(row, column, value)
            cell.data_type = "s"


def render(definition):
    wb = Workbook()
    wb.properties.created = wb.properties.modified = datetime(2000, 1, 1)
    questions = wb.active
    questions.title = "问题"
    questions.freeze_panes = "C2"
    write_row(questions, 1, ("题号", "题目", "回答", "题目 ID", "附件页", "附件必填"))
    questions.column_dimensions["B"].width = 48
    questions.column_dimensions["C"].width = 36
    attachments = {sheet.key: sheet.name for sheet in definition.attachments}
    guide = [definition.title]
    for row, question in enumerate(definition.questions, 2):
        sheet_name = attachments.get(question.attachment, "")
        write_row(questions, row, (question.number, question.text, "", question.id, sheet_name,
                                   "是" if question.attachment_required else ""))
        guide.extend(("", f"{question.number} {question.text}", question.guidance))
        if sheet_name:
            guide.append(f"附件 {'必填' if question.attachment_required else '选填'} {sheet_name}")
    questions.auto_filter.ref = questions.dimensions
    for attachment in definition.attachments:
        sheet = wb.create_sheet(attachment.name)
        sheet.freeze_panes = "A4"
        write_row(sheet, 1, (field.label for field in attachment.fields))
        write_row(sheet, 2, (field.key for field in attachment.fields))
        write_row(sheet, 3, (field.example for field in attachment.fields))
        sheet.row_dimensions[2].hidden = True
        sheet.cell(3, len(attachment.fields) + 1, "示例")
        for col, field in enumerate(attachment.fields, 1):
            letter = sheet.cell(1, col).column_letter
            sheet.column_dimensions[letter].width = 22
            if field.required or field.type != "text":
                cell = f"{letter}4"
                condition = {"text": f'LEN({cell})>0', "integer": f'AND(ISNUMBER({cell}),MOD({cell},1)=0)',
                             "decimal": f'ISNUMBER({cell})', "date": f'AND(ISNUMBER({cell}),{cell}>0,MOD({cell},1)=0)'}
                formula = condition[field.type]
                if not field.required:
                    formula = f'OR(ISBLANK({cell}),{formula})'
                rule = DataValidation(type="custom", formula1=formula, allow_blank=not field.required,
                                      showErrorMessage=True, errorTitle="字段格式无效", error="请检查字段类型和必填规则。")
                sheet.add_data_validation(rule)
                rule.add(f"{cell}:{letter}1048576")
            if field.type == "date":
                sheet.column_dimensions[letter].number_format = "yyyy-mm-dd"
    raw, output = BytesIO(), BytesIO()
    # Write the OOXML package with fixed metadata so the same revision rebuilds identically.
    with ZipFile(raw, "w") as archive:
        ExcelWriter(wb, archive).write_data()
    with ZipFile(raw) as source, ZipFile(output, "w", compression=ZIP_STORED) as target:
        for name in sorted(source.namelist()):
            target.writestr(ZipInfo(name), source.read(name))
    xlsx = output.getvalue()
    with ZipFile(BytesIO(xlsx)) as archive:
        if archive.testzip() is not None:
            raise ValueError("Rendered workbook failed ZIP validation")
    checked = load_workbook(BytesIO(xlsx), read_only=True)
    try:
        if checked.sheetnames != wb.sheetnames or checked["问题"]["B2"].value != definition.questions[0].text:
            raise ValueError("Rendered workbook failed readback")
    finally:
        checked.close()
    return {"xlsx": xlsx, "json": canonical(definition.model_dump(mode="json")).encode(),
            "txt": ("\n".join(guide).strip() + "\n").encode()}
