"""Project scope, research, answer, and project memory routes."""

from urllib.parse import quote

from fastapi import Depends, HTTPException, Request, Response, Path as PathParam, Query
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse

from dybot.artifacts import ArtifactIntegrityError
from dybot.project_data.project_memory import MemoryChange, MemoryConflict
from dybot.project_data.research_answers import AnswerChange, AnswerConflict
from dybot.project_data.research_definition import FORMATS, Key, TemplateDefinition
from dybot.project_data.research_templates import TemplateConflict, TemplateForbidden

class TemplatePublication(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project: Key
    module: Key
    expected_revision: int = Field(strict=True, ge=0, lt=2147483647)
    definition: TemplateDefinition

class TemplateActivation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(strict=True, ge=1, le=2147483647)
    expected_sequence: int = Field(strict=True, ge=0, lt=2147483647)

def register(app, mcp, *, templates, answers, workbooks, memory, web_user, web_write,
             file_user, mcp_user, bound_environment, mcp_data_scope):
    def require_data_scope(scope_id):
        bound_scope = mcp_data_scope.get()
        if bound_scope is None:
            raise ValueError("Select a data scope when connecting to MCP")
        if scope_id != bound_scope:
            raise ValueError("Data scope does not match connection binding")

    @app.exception_handler(TemplateForbidden)
    async def template_forbidden(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=403)

    @app.get("/api/research-templates")
    def research_template_catalog(credential=Depends(web_user)):
        return templates.catalog(credential.username)

    @app.get("/api/research-templates/{template_id}")
    def research_template_editor(template_id: Key, credential=Depends(web_user)):
        item = templates.editor_snapshot(credential.username, template_id)
        if item is None:
            raise HTTPException(404, "Template not found")
        return item

    @app.post("/api/research-templates/preview/{project}/{kind}")
    def research_template_preview(project: Key, kind: str, definition: TemplateDefinition,
                                  credential=Depends(web_write)):
        if kind not in FORMATS:
            raise HTTPException(404, "Template format not found")
        try:
            content = templates.preview(credential.username, project, definition)[kind]
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return Response(content, media_type=FORMATS[kind], headers={"Cache-Control": "no-store"})

    @app.post("/api/research-templates/{template_id}/publish")
    def research_template_publish(template_id: Key, data: TemplatePublication, credential=Depends(web_write)):
        try:
            revision = templates.publish(template_id, data.project, data.module, data.expected_revision,
                                         data.definition, username=credential.username)
        except TemplateConflict as exc:
            raise HTTPException(409, "模板已更新或标识已被占用，请核对当前修订。") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"revision": revision}

    @app.post("/api/research-templates/{template_id}/activate/{environment_id}")
    def research_template_activate(template_id: Key, environment_id: str, data: TemplateActivation,
                                   credential=Depends(web_write)):
        try:
            sequence = templates.activate(environment_id, template_id, data.revision, data.expected_sequence,
                                          username=credential.username)
        except TemplateConflict as exc:
            raise HTTPException(409, "该环境的生效修订已变更，请重新读取。") from exc
        except ValueError as exc:
            raise HTTPException(422, "指定的模板修订不存在。") from exc
        return {"sequence": sequence, "revision": data.revision}

    @app.get("/api/environments/{environment_id}/research-templates/{template_id}")
    def web_research_template(environment_id: str, template_id: str,
                              revision: int | None = Query(default=None, ge=1, le=2147483647),
                              credential=Depends(web_user)):
        item = templates.read(credential.username, environment_id, template_id, revision)
        if item is None:
            raise HTTPException(404, "Template not found")
        return item

    @app.get("/api/environments/{environment_id}/research-templates/{template_id}/{revision}/{kind}")
    def web_research_artifact(environment_id: str, template_id: Key,
                              revision: int = PathParam(ge=1, le=2147483647), kind: str = PathParam(),
                              credential=Depends(web_user)):
        try:
            content = templates.read(credential.username, environment_id, template_id, revision, kind=kind)
        except ArtifactIntegrityError as exc:
            raise HTTPException(409, str(exc)) from exc
        if content is None or kind not in FORMATS:
            raise HTTPException(404, "Template artifact not found")
        return Response(content, media_type=FORMATS[kind], headers={
            "Cache-Control": "no-store", "Content-Disposition": f'attachment; filename="{template_id}-r{revision}.{kind}"',
        })

    @mcp.tool()
    def research_template_get(environment_id: str, template_id: str, revision: int | None = None) -> dict[str, object]:
        """Get an authorized research template revision and its artifact resources."""
        if bound_environment() not in (None, environment_id):
            raise ValueError("Environment does not match connection binding")
        item = templates.read(mcp_user.get(), environment_id, template_id, revision)
        if item is None:
            raise ValueError("Template not found")
        base = f'dybot://research-templates/{quote(environment_id, safe="")}/{template_id}/{item["revision"]}'
        return {**item, "resources": {kind: f"{base}/{kind}" for kind in FORMATS}}

    @mcp.resource("dybot://research-templates/{environment_id}/{template_id}/{revision}/{kind}",
                  mime_type="application/octet-stream")
    def research_template_resource(environment_id: str, template_id: str, revision: str, kind: str) -> bytes:
        if bound_environment() not in (None, environment_id):
            raise ValueError("Environment does not match connection binding")
        try:
            parsed_revision = int(revision, 10)
        except ValueError as exc:
            raise ValueError("Invalid template revision") from exc
        if not 1 <= parsed_revision <= 2147483647:
            raise ValueError("Invalid template revision")
        content = templates.read(mcp_user.get(), environment_id, template_id, parsed_revision, kind=kind)
        if content is None:
            raise ValueError("Template artifact not found")
        return content

    @app.get("/api/plugin-scopes/{scope_id}/answers")
    def web_research_answers(scope_id: str, response: Response, credential=Depends(web_user)):
        items = answers.list(credential.username, scope_id)
        if items is None:
            raise HTTPException(404, "Data scope not found")
        response.headers["Cache-Control"] = "private, no-store"
        return items

    @app.get("/api/plugin-scopes/{scope_id}/answers/{answer_id}/revisions")
    def web_research_answer_history(scope_id: str, answer_id: str, response: Response,
                                    credential=Depends(web_user)):
        items = answers.history(credential.username, scope_id, answer_id)
        if items is None:
            raise HTTPException(404, "Data scope not found")
        response.headers["Cache-Control"] = "private, no-store"
        return items

    @app.get("/api/plugin-scopes/{scope_id}/answers/{answer_id}")
    def web_research_answer(scope_id: str, answer_id: str, response: Response,
                            revision: int | None = Query(default=None, ge=1, le=2147483647),
                            credential=Depends(web_user)):
        item = answers.read(credential.username, scope_id, answer_id, revision)
        if item is None:
            raise HTTPException(404, "Answer not found")
        response.headers["Cache-Control"] = "private, no-store"
        return item

    @app.post("/api/plugin-scopes/{scope_id}/answers/{answer_id}")
    def web_research_save(scope_id: str, answer_id: str, change: AnswerChange, confirm: bool = False,
                          credential=Depends(web_write)):
        try:
            item = answers.save(credential.username, scope_id, answer_id, change, confirm=confirm)
        except (AnswerConflict, ArtifactIntegrityError) as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if item is None:
            raise HTTPException(404, "Data scope not found")
        return item

    @app.post("/api/plugin-scopes/{scope_id}/answers/{answer_id}/workbook")
    def export_answer_workbook(scope_id: str, answer_id: str, request: Request):
        credential = file_user(request, write=True)
        try:
            result = workbooks.export(credential.username, scope_id, answer_id, environment_id=credential.environment_id)
        except ArtifactIntegrityError as exc:
            raise HTTPException(409, "Attachment failed integrity verification") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if result is None:
            raise HTTPException(404, "Answer not found")
        export_id, content = result
        return Response(content, media_type=FORMATS["xlsx"], headers={
            "Content-Disposition": f'attachment; filename="answer-{export_id}.xlsx"',
            "X-Workbook-Export-Id": export_id, "Cache-Control": "private, no-store",
        })

    @mcp.tool()
    def research_workbook_stage(scope_id: str, export_id: str, artifact_id: str, request_id: str) -> dict[str, object]:
        """Stage a filled workbook from an authorized upload as an answer draft."""
        require_data_scope(scope_id)
        item = workbooks.stage(mcp_user.get(), scope_id, export_id, artifact_id, request_id,
                               environment_id=bound_environment())
        if item is None:
            raise ValueError("Workbook export or upload not found")
        return item

    @mcp.tool()
    def research_answer_get(scope_id: str, answer_id: str, revision: int | None = None) -> dict[str, object]:
        """Read a research answer revision in an authorized project data scope."""
        require_data_scope(scope_id)
        item = answers.read(mcp_user.get(), scope_id, answer_id, revision, environment_id=bound_environment())
        if item is None:
            raise ValueError("Answer not found")
        return item

    @mcp.tool()
    def research_answer_save(scope_id: str, answer_id: str, change: AnswerChange,
                             confirm: bool = False) -> dict[str, object]:
        """Save a draft or confirm its current revision with an idempotent request ID."""
        require_data_scope(scope_id)
        item = answers.save(mcp_user.get(), scope_id, answer_id, change, confirm=confirm,
                            environment_id=bound_environment())
        if item is None:
            raise ValueError("Data scope not found")
        return item

    @app.get("/api/plugin-scopes/{scope_id}/memory")
    def web_project_memory_files(scope_id: str, response: Response, credential=Depends(web_user)):
        items = memory.list_files(credential.username, scope_id)
        if items is None:
            raise HTTPException(404, "Data scope not found")
        response.headers["Cache-Control"] = "private, no-store"
        return items

    @app.get("/api/plugin-scopes/{scope_id}/memory/{filename}")
    def web_project_memory(scope_id: str, filename: str, response: Response,
                           revision: int | None = Query(default=None, ge=1, le=2147483647),
                           credential=Depends(web_user)):
        item = memory.read(credential.username, scope_id, filename, revision)
        if item is None:
            raise HTTPException(404, "Memory revision not found")
        response.headers["Cache-Control"] = "private, no-store"
        return item

    @app.post("/api/plugin-scopes/{scope_id}/memory/{filename}")
    def web_project_memory_save(scope_id: str, filename: str, change: MemoryChange, credential=Depends(web_write)):
        try:
            item = memory.save(credential.username, scope_id, filename, change)
        except MemoryConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if item is None:
            raise HTTPException(404, "Data scope not found")
        return item

    @mcp.tool()
    def project_memory_get(scope_id: str, filename: str, revision: int | None = None) -> dict[str, object]:
        """Read the current or a historical revision of an authorized project memory file."""
        require_data_scope(scope_id)
        item = memory.read(mcp_user.get(), scope_id, filename, revision, environment_id=bound_environment())
        if item is None:
            raise ValueError("Memory revision not found")
        return item

    @mcp.tool()
    def project_memory_save(scope_id: str, filename: str, change: MemoryChange) -> dict[str, object]:
        """Save confirmed project memory by comparing both the base revision and its original text."""
        require_data_scope(scope_id)
        item = memory.save(mcp_user.get(), scope_id, filename, change, environment_id=bound_environment())
        if item is None:
            raise ValueError("Data scope not found")
        return item

    @mcp.tool()
    def project_memory_changes(scope_id: str, after: int = 0, limit: int = 10) -> dict[str, object]:
        """Read committed project memory revisions after the last acknowledged cursor."""
        require_data_scope(scope_id)
        if after < 0 or not 1 <= limit <= 20:
            raise ValueError("Expected a nonnegative cursor and a page size from 1 to 20")
        item = memory.changes(mcp_user.get(), scope_id, after, limit, environment_id=bound_environment())
        if item is None:
            raise ValueError("Data scope not found")
        return item
