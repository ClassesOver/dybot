"""Assemble Testbot Web routes and MCP tools on top of shared domain services."""

from inspect import getdoc
import os
from typing import Literal

from fastapi import Depends, HTTPException, Path, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from dybot.runtime.ratelimit import SlidingWindowLimiter
from dybot.testbot.batches import (
    BatchConflict, BatchRequest, Batches, CaseReference,
    Completion, RoleSettings, ScriptSubmission, Target,
)
from dybot.testbot.case_store import (
    DEFAULT_E2E_ASSERTIONS, MAX_UPLOAD, CaseConflict, CaseDeleteRequest, CaseImportError, CaseInput,
    CaseRestoreRequest, CaseSaveRequest, CaseStatus, CaseUpdateRequest, Cases, case_template,
)
from dybot.testbot.cases.catalog import get_module, list_modules
from dybot.testbot.notifications import WebhookSettings, list_webhook_deliveries, send_test_webhook
from dybot.testbot.reports import AssertionPlan
from dybot.testbot.repositories import (
    Dispatch, Repositories, RepositoryCreate, RepositoryScriptSave, RepositoryUpdate, Rerun, ScriptArchive,
    ScriptRestore, TriggerDispatch, WorkflowCreate, WorkflowSyncTargets, WorkflowUpdate,
)


class _DatabaseRegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    physical_database: str = Field(min_length=1, max_length=120)


class _RoleUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    login: str = Field(min_length=1, max_length=254)
    password: str | None = Field(default=None, min_length=1, max_length=1024)
    use_environment_password: bool = False
    password_ref: str | None = Field(default=None, max_length=128, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    company_id: int | None = Field(default=None, strict=True, ge=1, le=2147483647)


class _GrantUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    test_case_edit: bool


class McpTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    environment_id: str | None = Field(default=None, min_length=1, max_length=80)
    script_id: str = Field(min_length=1, max_length=80)
    revision: str = Field(min_length=1, max_length=80)
    stage: int = Field(default=1, strict=True, ge=1, le=16)


class McpRunTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    environment_id: str | None = Field(default=None, min_length=1, max_length=80)
    script_id: str = Field(min_length=1, max_length=80)
    revision: str = Field(min_length=1, max_length=80)
    stage: int = Field(default=1, strict=True, ge=1, le=16)
    odoo_user: str | None = Field(default=None, min_length=1, max_length=254)


class McpScriptSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    environment_id: str | None = Field(default=None, min_length=1, max_length=80)
    script_id: str = Field(min_length=1, max_length=80)
    revision: str = Field(min_length=1, max_length=80)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    cases: list[CaseReference] = Field(min_length=1, max_length=1000)


class McpWorkflowCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    targets: list[McpTarget] = Field(min_length=1, max_length=32)
    request_id: str = Field(min_length=1, max_length=120)
    schedule_interval_seconds: int | None = Field(default=None, strict=True, ge=300, le=604800)
    fail_fast: bool = False
    timeout_seconds: int | None = Field(default=None, strict=True, ge=10, le=1800)
    max_retries: int = Field(default=0, strict=True, ge=0, le=2)
    webhook: WebhookSettings | None = None


class McpWorkflowUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    targets: list[McpTarget] = Field(min_length=1, max_length=32)
    expected_revision: int = Field(strict=True, ge=1, lt=2147483647)
    schedule_interval_seconds: int | None = Field(default=None, strict=True, ge=300, le=604800)
    fail_fast: bool = False
    timeout_seconds: int | None = Field(default=None, strict=True, ge=10, le=1800)
    max_retries: int = Field(default=0, strict=True, ge=0, le=2)
    webhook: WebhookSettings | None = None


def register_testbot_routes(app, mcp, *, batches: Batches, cases: Cases,
                            web_user, web_write, mcp_user, mcp_binding, bound_environment,
                            environment_admin=None):
    tools = []

    def testbot_tool(function):
        registered = mcp.tool()(function)
        tools.append({"name": function.__name__, "description": getdoc(function) or ""})
        return registered

    @app.get("/api/mcp/testbot/tools")
    def list_testbot_tools(credential=Depends(web_user)):
        return sorted(tools, key=lambda tool: tool["name"])

    def bound_id():
        binding = mcp_binding.get()
        return binding[0] if binding else None

    def resolve_mcp_environment(environment_id: str | None) -> str:
        bound = bound_environment()
        target = environment_id if environment_id is not None else bound
        if not target:
            raise ValueError("Environment ID is required")
        if bound is not None and bound != target:
            raise ValueError("Environment not found")
        return target

    repositories = Repositories(batches)
    trigger_limiter = SlidingWindowLimiter(
        max_calls=max(1, int(os.getenv("DYBOT_TRIGGER_RATE_LIMIT", "30"))), window_seconds=60.0,
    )
    webhook_test_limiter = SlidingWindowLimiter(
        max_calls=max(1, int(os.getenv("DYBOT_WEBHOOK_TEST_RATE_LIMIT", "6"))), window_seconds=60.0,
    )
    trigger_bearer = HTTPBearer(auto_error=False)

    if environment_admin is not None:
        @app.get("/api/admin/environments/{environment_id}/testbot-config")
        def admin_get_testbot_config(environment_id: str, response: Response, credential=Depends(environment_admin)):
            config = batches.environment_testbot_config(environment_id)
            if config is None:
                raise HTTPException(404, "Environment not found")
            response.headers["Cache-Control"] = "private, no-store"
            return config

        @app.post("/api/admin/environments/{environment_id}/testbot-bootstrap")
        def admin_bootstrap_testbot_environment(environment_id: str, response: Response,
                                                _writer=Depends(web_write), credential=Depends(environment_admin)):
            config = batches.bootstrap_environment_defaults(environment_id)
            if config is None:
                raise HTTPException(404, "Environment not found")
            response.headers["Cache-Control"] = "private, no-store"
            return config

        @app.put("/api/admin/environments/{environment_id}/testbot-database")
        def admin_register_testbot_database(environment_id: str, data: _DatabaseRegisterRequest,
                                            _writer=Depends(web_write), credential=Depends(environment_admin)):
            try:
                batches.register_database(environment_id, data.physical_database)
            except BatchConflict as exc:
                raise HTTPException(409, str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(503, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(404 if str(exc) == "Environment not found" else 422, str(exc)) from exc
            return {"environment_id": environment_id, "physical_database": data.physical_database.strip().lower()}

        @app.put("/api/admin/environments/{environment_id}/testbot-roles/{role}")
        def admin_upsert_testbot_role(environment_id: str, role: str, data: _RoleUpsertRequest,
                                      _writer=Depends(web_write), credential=Depends(environment_admin)):
            try:
                settings = RoleSettings(
                    role=role,
                    login=data.login,
                    password=data.password,
                    use_environment_password=data.use_environment_password,
                    password_ref=data.password_ref,
                    company_id=data.company_id,
                )
                saved = batches.register_role(environment_id, settings)
            except RuntimeError as exc:
                raise HTTPException(503, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(404 if str(exc) == "Environment not found" else 422, str(exc)) from exc
            return {"environment_id": environment_id, **saved}

        @app.delete("/api/admin/environments/{environment_id}/testbot-roles/{role}", status_code=204)
        def admin_delete_testbot_role(environment_id: str, role: str,
                                      _writer=Depends(web_write), credential=Depends(environment_admin)):
            deleted = batches.delete_role(environment_id, role)
            if deleted is None:
                raise HTTPException(404, "Environment not found")
            if not deleted:
                raise HTTPException(404, "Role not found")
            return Response(status_code=204)

        @app.put("/api/admin/environments/{environment_id}/testbot-grants/{username}")
        def admin_update_testbot_grant(environment_id: str, username: str, data: _GrantUpdateRequest,
                                       _writer=Depends(web_write), credential=Depends(environment_admin)):
            updated = batches.set_case_edit_grant(environment_id, username, data.test_case_edit)
            if updated is None:
                raise HTTPException(404, "Environment or user not found")
            return updated

        @app.get("/api/admin/environments/{environment_id}/testbot-reconciliations")
        def admin_list_testbot_reconciliations(environment_id: str, response: Response,
                                               credential=Depends(environment_admin)):
            items = batches.list_reconciliations(environment_id)
            if items is None:
                raise HTTPException(404, "Environment not found")
            response.headers["Cache-Control"] = "private, no-store"
            return items

        @app.post("/api/admin/test-runs/{run_id}/reconcile")
        def admin_reconcile_test_run(run_id: str, data: Completion, response: Response,
                                     _writer=Depends(web_write), credential=Depends(environment_admin)):
            try:
                result = batches.admin_reconcile_run(run_id, data)
            except BatchConflict as exc:
                raise HTTPException(409, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            if result is None:
                raise HTTPException(404, "Test run not found")
            response.headers["Cache-Control"] = "private, no-store"
            return result

        @app.get("/api/admin/testbot/health")
        def admin_testbot_health(response: Response, credential=Depends(environment_admin)):
            response.headers["Cache-Control"] = "private, no-store"
            return batches.operational_health()

    def web_result(operation, *args, **kwargs):
        try:
            result = operation(*args, **kwargs)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if result is None:
            raise HTTPException(404, "Test repository resource not found")
        return result

    def mcp_result(operation, *args, **kwargs):
        result = operation(mcp_user.get(), *args, **kwargs)
        if result is None:
            raise ValueError("Test repository resource not found")
        return result

    @app.get("/api/environments/{environment_id}/test-repository")
    def environment_default_repository(environment_id: str, credential=Depends(web_user)):
        return web_result(
            repositories.ensure_default,
            credential.username,
            environment_id,
            include_permissions=True,
        )

    @app.get("/api/test-repositories")
    def repositories_list(include_archived: bool = False, include_permissions: bool = False, credential=Depends(web_user)):
        return repositories.list(credential.username, include_archived=include_archived, include_permissions=include_permissions)

    @app.post("/api/test-repositories", status_code=201)
    def repository_create(data: RepositoryCreate, credential=Depends(web_write)):
        return web_result(repositories.create, credential.username, data)

    @app.get("/api/test-repositories/{repository_id}")
    def repository_get(repository_id: str, credential=Depends(web_user)):
        return web_result(repositories.get, credential.username, repository_id)

    @app.put("/api/test-repositories/{repository_id}")
    def repository_update(repository_id: str, data: RepositoryUpdate, credential=Depends(web_write)):
        return web_result(repositories.update, credential.username, repository_id, data)

    @app.get("/api/test-repositories/{repository_id}/scripts")
    def repository_scripts(repository_id: str, include_archived: bool = False, credential=Depends(web_user)):
        return web_result(repositories.scripts, credential.username, repository_id, include_archived=include_archived)

    @app.get("/api/test-repositories/{repository_id}/script")
    def repository_script(repository_id: str, path: str, revision: int | None = Query(default=None, ge=1),
                          credential=Depends(web_user)):
        return web_result(repositories.script, credential.username, repository_id, path, revision)

    @app.get("/api/test-repositories/{repository_id}/script/history")
    def repository_script_history(repository_id: str, path: str, before: int | None = Query(None, ge=1),
                                  limit: int = Query(20, ge=1, le=50), credential=Depends(web_user)):
        return web_result(repositories.script_history, credential.username, repository_id, path, before=before, limit=limit)

    @app.put("/api/test-repositories/{repository_id}/script")
    def repository_script_save(repository_id: str, data: RepositoryScriptSave, credential=Depends(web_write)):
        return web_result(repositories.save_script, credential.username, repository_id, data)

    @app.post("/api/test-repositories/{repository_id}/script/archive")
    def repository_script_archive(repository_id: str, path: str, data: ScriptArchive, credential=Depends(web_write)):
        return web_result(repositories.archive_script, credential.username, repository_id, path, data)

    @app.post("/api/test-repositories/{repository_id}/script/restore", status_code=201)
    def repository_script_restore(repository_id: str, path: str, data: ScriptRestore, credential=Depends(web_write)):
        return web_result(repositories.restore_script, credential.username, repository_id, path, data)

    @app.get("/api/test-repositories/{repository_id}/workflows")
    def repository_workflows(repository_id: str, credential=Depends(web_user)):
        return web_result(repositories.workflows, credential.username, repository_id)

    @app.post("/api/test-repositories/{repository_id}/workflows", status_code=201)
    def repository_workflow_create(repository_id: str, data: WorkflowCreate, credential=Depends(web_write)):
        return web_result(repositories.create_workflow, credential.username, repository_id, data)

    @app.put("/api/test-workflows/{workflow_id}")
    def workflow_update(workflow_id: str, data: WorkflowUpdate, credential=Depends(web_write)):
        return web_result(repositories.update_workflow, credential.username, workflow_id, data)

    @app.get("/api/test-workflows/{workflow_id}/runs")
    def workflow_runs(workflow_id: str, limit: int = Query(default=20, ge=1, le=50), credential=Depends(web_user)):
        return web_result(repositories.history, credential.username, workflow_id, limit=limit)

    @app.get("/api/test-workflows/{workflow_id}/analytics")
    def workflow_analytics(workflow_id: str, response: Response,
                           limit: int = Query(default=30, ge=1, le=50), credential=Depends(web_user)):
        response.headers["Cache-Control"] = "private, no-store"
        return web_result(repositories.analytics, credential.username, workflow_id, limit=limit)

    @app.post("/api/test-workflows/{workflow_id}/runs", status_code=202)
    def workflow_dispatch(workflow_id: str, data: Dispatch, credential=Depends(web_write)):
        return web_result(repositories.dispatch, credential.username, workflow_id, data)

    @app.post("/api/test-workflows/{workflow_id}/runs/{batch_id}/rerun", status_code=202)
    def workflow_rerun(workflow_id: str, batch_id: str, data: Rerun, credential=Depends(web_write)):
        return web_result(repositories.rerun, credential.username, workflow_id, batch_id, data)

    @app.post("/api/test-workflows/{workflow_id}/runs/{batch_id}/cancel", status_code=202)
    def workflow_cancel(workflow_id: str, batch_id: str, credential=Depends(web_write)):
        return web_result(repositories.cancel, credential.username, workflow_id, batch_id)

    @app.post("/api/test-workflows/{workflow_id}/sync-targets")
    def workflow_sync_targets(workflow_id: str, data: WorkflowSyncTargets, credential=Depends(web_write)):
        return web_result(repositories.sync_targets, credential.username, workflow_id, data)

    @app.post("/api/test-workflows/{workflow_id}/trigger-token", status_code=201)
    def workflow_trigger_token_rotate(workflow_id: str, response: Response, credential=Depends(web_write)):
        response.headers["Cache-Control"] = "private, no-store"
        return web_result(repositories.rotate_trigger_token, credential.username, workflow_id)

    @app.delete("/api/test-workflows/{workflow_id}/trigger-token")
    def workflow_trigger_token_revoke(workflow_id: str, credential=Depends(web_write)):
        return web_result(repositories.revoke_trigger_token, credential.username, workflow_id)

    @app.post("/api/test-workflows/{workflow_id}/webhook/test")
    def workflow_webhook_test(workflow_id: str, response: Response, credential=Depends(web_write)):
        webhook_test_limiter.enforce(
            f"{credential.username}:{workflow_id}",
            detail="Too many webhook test requests; please wait a moment",
        )
        result = web_result(send_test_webhook, batches.engine, credential.username, workflow_id)
        response.headers["Cache-Control"] = "private, no-store"
        return result

    @app.get("/api/test-workflows/{workflow_id}/webhook/deliveries")
    def workflow_webhook_deliveries(workflow_id: str, response: Response,
                                    limit: int = Query(default=20, ge=1, le=100),
                                    credential=Depends(web_user)):
        result = web_result(list_webhook_deliveries, batches.engine, credential.username, workflow_id, limit=limit)
        response.headers["Cache-Control"] = "private, no-store"
        return result

    @app.post("/api/test-workflows/{workflow_id}/trigger", status_code=202)
    def workflow_trigger(
        data: TriggerDispatch,
        workflow_id: str = Path(pattern=r"^[0-9a-f]{32}$"),
        credentials: HTTPAuthorizationCredentials | None = Depends(trigger_bearer),
    ):
        trigger_limiter.enforce(workflow_id, detail="Too many workflow trigger requests; please retry later")
        if credentials is None:
            raise HTTPException(401, "Workflow trigger bearer token required",
                                headers={"WWW-Authenticate": "Bearer"})
        try:
            return repositories.accept_trigger(workflow_id, credentials.credentials, data)
        except PermissionError as exc:
            raise HTTPException(401, str(exc), headers={"WWW-Authenticate": "Bearer"}) from exc
        except BatchConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/environments/{environment_id}/test-runners")
    def environment_test_runners(environment_id: str, response: Response, credential=Depends(web_user)):
        queue_info = batches.environment_queue(credential.username, environment_id)
        if queue_info is None:
            raise HTTPException(404, "Environment not found")
        response.headers["Cache-Control"] = "private, no-store"
        return queue_info

    def resolve_mcp_repository(repository_id: str | None = None,
                               environment_id: str | None = None,
                               *,
                               write: bool = False) -> str:
        if repository_id:
            return repository_id
        env_id = resolve_mcp_environment(environment_id)
        repo = repositories.ensure_default(mcp_user.get(), env_id, bound_environment(), require_write=write)
        if repo is None:
            raise ValueError("Environment not found")
        return repo["id"]

    @testbot_tool
    def test_repository_list(include_archived: bool = False) -> list[dict[str, object]]:
        """List authorized Testbot repositories and their environment IDs. Automatically ensures the bound environment's default repository exists."""
        bound = bound_environment()
        if bound is not None:
            repositories.ensure_default(mcp_user.get(), bound, bound)
        return mcp_result(repositories.list, bound, include_archived=include_archived)

    @testbot_tool
    def test_repository_get(repository_id: str | None = None,
                            environment_id: str | None = None) -> dict[str, object]:
        """Read a Testbot repository and its configuration revision. Omit repository_id to auto-resolve the environment's default repository."""
        repo_id = resolve_mcp_repository(repository_id, environment_id)
        return mcp_result(repositories.get, repo_id, bound_environment())

    @testbot_tool
    def test_repository_create(data: RepositoryCreate) -> dict[str, object]:
        """Register an additional repository in an environment with Testbot case editing permission. Usually unnecessary because each environment has an automatic default repository."""
        return mcp_result(repositories.create, data, bound_environment())

    @testbot_tool
    def test_repository_update(data: RepositoryUpdate,
                               repository_id: str | None = None,
                               environment_id: str | None = None) -> dict[str, object]:
        """Update or disable a repository using its current configuration revision. Omit repository_id to target the environment's default repository."""
        repo_id = resolve_mcp_repository(repository_id, environment_id, write=True)
        return mcp_result(repositories.update, repo_id, data, bound_environment())

    @testbot_tool
    def test_repository_script_list(repository_id: str | None = None,
                                    include_archived: bool = False,
                                    environment_id: str | None = None) -> list[dict[str, object]]:
        """List the current script revisions and SHA-256 digests. Omit repository_id to auto-use the environment's default repository."""
        repo_id = resolve_mcp_repository(repository_id, environment_id)
        return mcp_result(repositories.scripts, repo_id, bound_environment(), include_archived=include_archived)

    @testbot_tool
    def test_repository_script_get(path: str,
                                   revision: int | None = None,
                                   repository_id: str | None = None,
                                   environment_id: str | None = None) -> dict[str, object]:
        """Read a script's UTF-8 source and frozen case assertions. Omit revision for latest; omit repository_id to auto-use the environment's default repository."""
        repo_id = resolve_mcp_repository(repository_id, environment_id)
        return mcp_result(repositories.script, repo_id, path, revision, bound_environment())

    @testbot_tool
    def test_repository_script_history(path: str,
                                       before: int | None = None,
                                       limit: int = 20,
                                       repository_id: str | None = None,
                                       environment_id: str | None = None) -> dict[str, object]:
        """List revision numbers and digests newest first. Omit repository_id to auto-use the environment's default repository."""
        repo_id = resolve_mcp_repository(repository_id, environment_id)
        return mcp_result(repositories.script_history, repo_id, path, bound_environment(), before=before, limit=limit)

    @testbot_tool
    def test_repository_script_save(data: RepositoryScriptSave,
                                    repository_id: str | None = None,
                                    environment_id: str | None = None) -> dict[str, object]:
        """Create a script or save a new immutable revision. Omit repository_id to auto-save in the environment's default repository."""
        repo_id = resolve_mcp_repository(repository_id, environment_id, write=True)
        return mcp_result(repositories.save_script, repo_id, data, bound_environment())

    @testbot_tool
    def test_repository_script_archive(path: str,
                                       data: ScriptArchive,
                                       repository_id: str | None = None,
                                       environment_id: str | None = None) -> dict[str, object]:
        """Archive a script using its current revision and preserve historical versions. Omit repository_id to auto-use the environment's default repository."""
        repo_id = resolve_mcp_repository(repository_id, environment_id, write=True)
        return mcp_result(repositories.archive_script, repo_id, path, data, bound_environment())

    @testbot_tool
    def test_repository_script_restore(path: str,
                                       data: ScriptRestore,
                                       repository_id: str | None = None,
                                       environment_id: str | None = None) -> dict[str, object]:
        """Publish a historical snapshot as a new active revision. Omit repository_id to auto-use the environment's default repository."""
        repo_id = resolve_mcp_repository(repository_id, environment_id, write=True)
        return mcp_result(repositories.restore_script, repo_id, path, data, bound_environment())

    @testbot_tool
    def test_workflow_list(repository_id: str | None = None,
                           environment_id: str | None = None) -> list[dict[str, object]]:
        """List saved workflow definitions and their pinned job targets. Omit repository_id to auto-use the environment's default repository."""
        repo_id = resolve_mcp_repository(repository_id, environment_id)
        return mcp_result(repositories.workflows, repo_id, bound_environment())

    @testbot_tool
    def test_workflow_create(data: McpWorkflowCreate,
                             repository_id: str | None = None,
                             environment_id: str | None = None) -> dict[str, object]:
        """Save a reusable workflow with pinned job targets. Omit repository_id and target environment_id to auto-use the bound environment's default repository."""
        repo_id = resolve_mcp_repository(repository_id, environment_id, write=True)
        resolved = WorkflowCreate(
            name=data.name,
            request_id=data.request_id,
            targets=[
                Target(
                    environment_id=resolve_mcp_environment(item.environment_id),
                    script_id=item.script_id,
                    revision=item.revision,
                    stage=item.stage,
                )
                for item in data.targets
            ],
            schedule_interval_seconds=data.schedule_interval_seconds,
            fail_fast=data.fail_fast,
            timeout_seconds=data.timeout_seconds,
            max_retries=data.max_retries,
            webhook=data.webhook,
        )
        return mcp_result(repositories.create_workflow, repo_id, resolved, bound_environment())

    @testbot_tool
    def test_workflow_update(workflow_id: str, data: McpWorkflowUpdate) -> dict[str, object]:
        """Update future runs using the workflow's current revision and pinned job targets. Omit target environment_id when using an environment-bound MCP token."""
        extra = {"webhook": data.webhook} if "webhook" in data.model_fields_set else {}
        resolved = WorkflowUpdate(
            name=data.name,
            expected_revision=data.expected_revision,
            targets=[
                Target(
                    environment_id=resolve_mcp_environment(item.environment_id),
                    script_id=item.script_id,
                    revision=item.revision,
                    stage=item.stage,
                )
                for item in data.targets
            ],
            schedule_interval_seconds=data.schedule_interval_seconds,
            fail_fast=data.fail_fast,
            timeout_seconds=data.timeout_seconds,
            max_retries=data.max_retries,
            **extra,
        )
        return mcp_result(repositories.update_workflow, workflow_id, resolved, bound_environment())

    @testbot_tool
    def test_workflow_dispatch(workflow_id: str, data: Dispatch) -> dict[str, object]:
        """Trigger a saved workflow, optionally recording the caller's Git ref and commit SHA."""
        return mcp_result(repositories.dispatch, workflow_id, data, bound_environment(), binding_id=bound_id())

    @testbot_tool
    def test_workflow_runs(workflow_id: str, limit: int = 20) -> list[dict[str, object]]:
        """List recent batches for a workflow, including source and rerun lineage."""
        return mcp_result(repositories.history, workflow_id, bound_environment(), limit=limit)

    @testbot_tool
    def test_workflow_analytics_get(workflow_id: str, limit: int = 30) -> dict[str, object]:
        """Summarize pass rate, duration and repeatedly changing test outcomes for a workflow."""
        return mcp_result(repositories.analytics, workflow_id, bound_environment(), limit=limit)

    @testbot_tool
    def test_workflow_rerun(workflow_id: str, batch_id: str, data: Rerun) -> dict[str, object]:
        """Rerun all or only unsuccessful jobs using the original script revisions and Git source."""
        return mcp_result(repositories.rerun, workflow_id, batch_id, data, bound_environment(), binding_id=bound_id())

    @testbot_tool
    def test_workflow_cancel(workflow_id: str, batch_id: str) -> dict[str, object]:
        """Cancel queued pytest jobs and request that Runners stop the active jobs in a workflow batch."""
        return mcp_result(repositories.cancel, workflow_id, batch_id, bound_environment())

    @testbot_tool
    def test_workflow_sync_targets(workflow_id: str, data: WorkflowSyncTargets) -> dict[str, object]:
        """Promote a workflow's repository scripts to their latest active revisions using expected_revision."""
        return mcp_result(repositories.sync_targets, workflow_id, data, bound_environment())

    @testbot_tool
    def test_workflow_trigger_token_rotate(workflow_id: str) -> dict[str, object]:
        """Issue or rotate a revocable CI trigger bearer token for unattended workflow dispatch."""
        return mcp_result(repositories.rotate_trigger_token, workflow_id, bound_environment())

    @testbot_tool
    def test_workflow_trigger_token_revoke(workflow_id: str) -> dict[str, object]:
        """Revoke a workflow's CI trigger bearer token immediately."""
        return mcp_result(repositories.revoke_trigger_token, workflow_id, bound_environment())

    @testbot_tool
    def test_workflow_webhook_deliveries_list(workflow_id: str, limit: int = 20) -> list[dict[str, object]]:
        """List recent CI webhook delivery attempts and HTTP statuses for a workflow."""
        result = list_webhook_deliveries(batches.engine, mcp_user.get(), workflow_id, bound_environment(), limit=limit)
        if result is None:
            raise ValueError("Test workflow not found")
        return result

    @testbot_tool
    def test_environment_roles_list(environment_id: str | None = None) -> list[dict[str, object]]:
        """List registered Odoo test role names and company IDs for an authorized environment (no secrets)."""
        env_id = resolve_mcp_environment(environment_id)
        roles = batches.list_environment_roles(mcp_user.get(), env_id, bound_environment())
        if roles is None:
            raise ValueError("Environment not found")
        return roles

    @testbot_tool
    def test_odoo_users_list(environment_id: str | None = None) -> list[dict[str, object]]:
        """List active Odoo users by ID, login and display name in an authorized environment for optional run-time user selection."""
        env_id = resolve_mcp_environment(environment_id)
        users = batches.list_odoo_users(mcp_user.get(), env_id, bound_environment())
        if users is None:
            raise ValueError("Environment not found")
        return users

    @testbot_tool
    def test_runner_list(environment_id: str | None = None) -> dict[str, object]:
        """List local test queue counts for an environment."""
        env_id = resolve_mcp_environment(environment_id)
        queue_info = batches.environment_queue(mcp_user.get(), env_id, bound_environment())
        if queue_info is None:
            raise ValueError("Environment not found")
        return queue_info

    @app.get("/api/test-cases/template")
    def download_case_template(credential=Depends(web_user)):
        return Response(case_template(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": 'attachment; filename="testbot-cases.xlsx"'})

    @app.get("/api/test-case-library")
    def read_standard_cases(response: Response, credential=Depends(web_user)):
        response.headers["Cache-Control"] = "private, no-store"
        return {
            "modules": [
                {**details, "case_count": len(details["cases"])}
                for module in (item["module"] for item in list_modules())
                if (details := get_module(module)) is not None
            ],
        }

    @app.get("/api/environments/{environment_id}/test-cases")
    def list_test_cases(environment_id: str,
                        module: str | None = None,
                        status: CaseStatus | None = None,
                        q: str | None = None,
                        include_deleted: bool = False,
                        credential=Depends(web_user)):
        items = cases.list(
            credential.username, environment_id,
            module=module, status=status, query=q, include_deleted=include_deleted,
        )
        if items is None:
            raise HTTPException(404, "Environment not found")
        return items

    @app.get("/api/environments/{environment_id}/test-cases/export")
    def export_test_cases(environment_id: str,
                          module: str | None = None,
                          status: CaseStatus | None = None,
                          q: str | None = None,
                          credential=Depends(web_user)):
        content = cases.export_workbook(
            credential.username, environment_id,
            module=module, status=status, query=q,
        )
        if content is None:
            raise HTTPException(404, "Environment not found")
        safe_env = "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "_" for ch in environment_id)
        return Response(
            content,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": f'attachment; filename="testbot-cases-{safe_env}.xlsx"',
                "Cache-Control": "private, no-store",
            },
        )

    @app.get("/api/environments/{environment_id}/test-cases/{case_id}/references")
    def get_test_case_references(environment_id: str, case_id: str, credential=Depends(web_user)):
        refs = cases.references(credential.username, environment_id, case_id)
        if refs is None:
            raise HTTPException(404, "Test case not found")
        return refs

    @app.get("/api/environments/{environment_id}/test-cases/{case_id}/history")
    def get_test_case_history(environment_id: str, case_id: str,
                              before: int | None = None,
                              limit: int = Query(default=20, ge=1, le=100),
                              credential=Depends(web_user)):
        try:
            history = cases.history(credential.username, environment_id, case_id, before=before, limit=limit)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if history is None:
            raise HTTPException(404, "Test case not found")
        return history

    @app.get("/api/environments/{environment_id}/test-cases/{case_id}")
    def get_test_case(environment_id: str, case_id: str,
                      revision: int | None = None,
                      include_deleted: bool = False,
                      credential=Depends(web_user)):
        item = cases.get(
            credential.username, environment_id, case_id, revision,
            include_deleted=include_deleted,
        )
        if item is None:
            raise HTTPException(404, "Test case revision not found")
        return item

    @app.get("/api/environments/{environment_id}/test-cases/{case_id}/{revision}/context")
    def get_test_case_context(environment_id: str, case_id: str, revision: int,
                              credential=Depends(web_user)):
        context = batches.case_context(credential.username, environment_id, case_id, revision)
        if context is None:
            raise HTTPException(404, "Test case revision not found")
        return context

    @app.get("/api/environments/{environment_id}/test-roles")
    def list_test_roles(environment_id: str, credential=Depends(web_user)):
        roles = batches.list_environment_roles(credential.username, environment_id)
        if roles is None:
            raise HTTPException(404, "Environment not found")
        return roles

    @app.get("/api/environments/{environment_id}/test-scripts")
    def list_test_scripts(environment_id: str, credential=Depends(web_user)):
        items = batches.list_scripts(credential.username, environment_id)
        if items is None:
            raise HTTPException(404, "Environment not found")
        return items

    @app.post("/api/environments/{environment_id}/test-cases", status_code=201)
    def save_test_cases(environment_id: str, data: CaseSaveRequest, credential=Depends(web_write)):
        try:
            items = cases.save(credential.username, environment_id, data.cases)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except CaseImportError as exc:
            return JSONResponse({"row": exc.row, "field": exc.field, "detail": str(exc)},
                                status_code=409 if isinstance(exc, CaseConflict) else 422)
        if items is None:
            raise HTTPException(404, "Environment not found")
        return items

    @app.patch("/api/environments/{environment_id}/test-cases/{case_id}")
    def update_test_case(environment_id: str, case_id: str, data: CaseUpdateRequest, credential=Depends(web_write)):
        try:
            item = cases.update(credential.username, environment_id, case_id, data)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except CaseImportError as exc:
            return JSONResponse({"row": exc.row, "field": exc.field, "detail": str(exc)},
                                status_code=409 if isinstance(exc, CaseConflict) else 422)
        if item is None:
            raise HTTPException(404, "Test case not found")
        return item

    @app.post("/api/environments/{environment_id}/test-cases/{case_id}/restore", status_code=201)
    def restore_test_case(environment_id: str, case_id: str, data: CaseRestoreRequest, credential=Depends(web_write)):
        try:
            item = cases.restore(
                credential.username, environment_id, case_id,
                data.source_revision, data.expected_revision,
            )
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except CaseImportError as exc:
            return JSONResponse({"row": exc.row, "field": exc.field, "detail": str(exc)},
                                status_code=409 if isinstance(exc, CaseConflict) else 422)
        if item is None:
            raise HTTPException(404, "Test case revision not found")
        return item

    @app.delete("/api/environments/{environment_id}/test-cases/{case_id}")
    def delete_test_case(environment_id: str, case_id: str, data: CaseDeleteRequest, credential=Depends(web_write)):
        try:
            item = cases.delete(credential.username, environment_id, case_id, data.expected_revision)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except CaseConflict as exc:
            return JSONResponse({"row": exc.row, "field": exc.field, "detail": str(exc)}, status_code=409)
        if item is None:
            raise HTTPException(404, "Test case not found")
        return item

    @app.post("/api/environments/{environment_id}/test-cases/import", status_code=201)
    async def import_test_cases(environment_id: str, request: Request, credential=Depends(web_write)):
        content = bytearray()
        async for chunk in request.stream():
            if len(content) + len(chunk) > MAX_UPLOAD:
                raise HTTPException(413, "Workbook exceeds 2 MiB")
            content.extend(chunk)
        try:
            items = await run_in_threadpool(cases.import_workbook, credential.username, environment_id, bytes(content))
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except CaseImportError as exc:
            return JSONResponse({"row": exc.row, "field": exc.field, "detail": str(exc)},
                                status_code=409 if isinstance(exc, CaseConflict) else 422)
        if items is None:
            raise HTTPException(404, "Environment not found")
        return items

    @testbot_tool
    def test_case_list(environment_id: str | None = None,
                       module: str | None = None,
                       status: CaseStatus | None = None,
                       query: str | None = None,
                       include_deleted: bool = False) -> list[dict[str, object]]:
        """List current Testbot case revisions in an authorized environment. Omit environment_id when using an environment-bound MCP token."""
        env_id = resolve_mcp_environment(environment_id)
        items = cases.list(
            mcp_user.get(), env_id, bound_environment(),
            module=module, status=status, query=query, include_deleted=include_deleted,
        )
        if items is None:
            raise ValueError("Environment not found")
        return items

    @testbot_tool
    def test_case_get(case_id: str,
                      revision: int | None = None,
                      environment_id: str | None = None,
                      include_deleted: bool = False) -> dict[str, object]:
        """Retrieve a Testbot case revision for script generation. Use its steps, preconditions, expected result and assertions as the test specification. In an Odoo E2E pytest script, bind the test with @pytest.mark.case(case_id), then read the injected e2e_case fixture as an object (for example e2e_case.steps), without calling e2e_case(). Omit revision for the latest active version; omit environment_id when using an environment-bound MCP token."""
        env_id = resolve_mcp_environment(environment_id)
        item = cases.get(
            mcp_user.get(), env_id, case_id, revision, bound_environment(),
            include_deleted=include_deleted,
        )
        if item is None:
            raise ValueError("Test case revision not found")
        return item

    @testbot_tool
    def test_case_history(case_id: str,
                          environment_id: str | None = None,
                          before: int | None = None,
                          limit: int = 20) -> dict[str, object]:
        """List immutable revisions of a Testbot case newest first, including deletions. Pass next_before as before to paginate."""
        env_id = resolve_mcp_environment(environment_id)
        history = cases.history(mcp_user.get(), env_id, case_id, bound_environment(), before=before, limit=limit)
        if history is None:
            raise ValueError("Test case not found")
        return history

    @testbot_tool
    def test_case_create(id: str,
                         steps: str,
                         module: str = "general",
                         role: str | None = None,
                         priority: Literal["P0", "P1", "P2"] | None = None,
                         expected: str = "",
                         preconditions: str = "",
                         assertions: list[AssertionPlan] | None = None,
                         environment_id: str | None = None) -> dict[str, object]:
        """Create a single new Testbot case (revision 1). Defaults to module='general' and e2e_passed=true assertion."""
        env_id = resolve_mcp_environment(environment_id)
        item = CaseInput(
            id=id,
            expected_revision=0,
            module=module,
            role=role,
            priority=priority,
            preconditions=preconditions,
            steps=steps,
            expected=expected,
            assertions=DEFAULT_E2E_ASSERTIONS if assertions is None else tuple(assertions),
        )
        created = cases.create(mcp_user.get(), env_id, item, bound_environment())
        if created is None:
            raise ValueError("Environment not found")
        return created

    @testbot_tool
    def test_case_update(case_id: str,
                         expected_revision: int,
                         module: str | None = None,
                         role: str | None = None,
                         priority: Literal["P0", "P1", "P2"] | None = None,
                         preconditions: str | None = None,
                         steps: str | None = None,
                         expected: str | None = None,
                         assertions: list[AssertionPlan] | None = None,
                         environment_id: str | None = None) -> dict[str, object]:
        """Partially update an active Testbot case using optimistic concurrency, producing revision expected_revision + 1."""
        env_id = resolve_mcp_environment(environment_id)
        patch = CaseUpdateRequest(
            expected_revision=expected_revision,
            module=module,
            role=role,
            priority=priority,
            preconditions=preconditions,
            steps=steps,
            expected=expected,
            assertions=None if assertions is None else tuple(assertions),
        )
        updated = cases.update(mcp_user.get(), env_id, case_id, patch, bound_environment())
        if updated is None:
            raise ValueError("Test case not found")
        return updated

    @testbot_tool
    def test_case_save(items: list[CaseInput],
                       environment_id: str | None = None) -> list[dict[str, object]]:
        """Batch create or update standardized Testbot cases in an authorized environment using expected_revision."""
        env_id = resolve_mcp_environment(environment_id)
        saved = cases.save(mcp_user.get(), env_id, items, bound_environment())
        if saved is None:
            raise ValueError("Environment not found")
        return saved

    @testbot_tool
    def test_case_delete(case_id: str,
                         expected_revision: int,
                         environment_id: str | None = None) -> dict[str, object]:
        """Delete the current Testbot case revision using optimistic concurrency. Older revisions remain readable and restorable."""
        env_id = resolve_mcp_environment(environment_id)
        request_data = CaseDeleteRequest(expected_revision=expected_revision)
        deleted = cases.delete(mcp_user.get(), env_id, case_id, request_data.expected_revision, bound_environment())
        if deleted is None:
            raise ValueError("Test case not found")
        return deleted

    @testbot_tool
    def test_case_restore(case_id: str,
                          source_revision: int,
                          expected_revision: int,
                          environment_id: str | None = None) -> dict[str, object]:
        """Restore a historical non-deleted Testbot case revision as a new active revision using expected_revision."""
        env_id = resolve_mcp_environment(environment_id)
        request_data = CaseRestoreRequest(source_revision=source_revision, expected_revision=expected_revision)
        restored = cases.restore(
            mcp_user.get(), env_id, case_id, request_data.source_revision, request_data.expected_revision,
            bound_environment(),
        )
        if restored is None:
            raise ValueError("Test case revision not found")
        return restored

    @testbot_tool
    def test_case_references_get(case_id: str,
                                 environment_id: str | None = None) -> dict[str, object]:
        """List scripts and workflows referencing any revision of a Testbot case and highlight stale pins."""
        env_id = resolve_mcp_environment(environment_id)
        refs = cases.references(mcp_user.get(), env_id, case_id, bound_environment())
        if refs is None:
            raise ValueError("Test case not found")
        return refs

    @testbot_tool
    def test_context_get(case_id: str,
                         revision: int | None = None,
                         environment_id: str | None = None) -> dict[str, object]:
        """Read a case revision, its environment settings and matching script revisions to guide test script generation. For Odoo E2E pytest, use @pytest.mark.case(case_id), then consume injected e2e_case as an object (e2e_case.steps, e2e_case.expected, e2e_case.assertions), never as e2e_case(). Call record_assertion(assertion_id, actual) for each frozen assertion. Omit revision for the latest active version."""
        env_id = resolve_mcp_environment(environment_id)
        context = batches.case_context(mcp_user.get(), env_id, case_id, revision, bound_environment())
        if context is None:
            raise ValueError("Test case revision not found")
        return context

    @testbot_tool
    def test_script_submit(data: McpScriptSubmission) -> dict[str, object]:
        """Register a script digest with the frozen assertions of selected case revisions."""
        env_id = resolve_mcp_environment(data.environment_id)
        submission = ScriptSubmission(
            environment_id=env_id,
            script_id=data.script_id,
            revision=data.revision,
            sha256=data.sha256,
            cases=data.cases,
        )
        result = batches.submit_script(mcp_user.get(), submission, bound_environment())
        if result is None:
            raise ValueError("Environment not found")
        return result

    @app.get("/api/test-batches")
    def list_test_batches(response: Response, limit: int = Query(default=20, ge=1, le=50),
                          offset: int = Query(default=0, ge=0, le=2147483647),
                          environment_id: str | None = Query(default=None, min_length=1, max_length=80),
                          credential=Depends(web_user)):
        response.headers["Cache-Control"] = "private, no-store"
        return batches.list_batches(credential.username, limit=limit, environment_id=environment_id,
                                    offset=offset)

    @app.post("/api/test-batches", status_code=202)
    def start_test_batch(data: BatchRequest, credential=Depends(web_write)):
        try:
            batch = batches.start(
                credential.username,
                data.targets,
                data.request_id,
                fail_fast=data.fail_fast,
                timeout_seconds=data.timeout_seconds,
                max_retries=data.max_retries,
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        if batch is None:
            raise HTTPException(404, "Batch target not found")
        return batch

    @app.get("/api/test-batches/{batch_id}")
    def get_test_batch(batch_id: str, response: Response, credential=Depends(web_user)):
        batch = batches.get(credential.username, batch_id)
        if batch is None:
            raise HTTPException(404, "Batch not found")
        response.headers["Cache-Control"] = "private, no-store"
        return batch

    @app.get("/api/test-batches/{batch_id}/trace")
    def get_test_batch_trace(batch_id: str, response: Response, credential=Depends(web_user)):
        trace = batches.get_trace(credential.username, batch_id)
        if trace is None:
            raise HTTPException(404, "Batch not found")
        response.headers["Cache-Control"] = "private, no-store"
        return trace

    @app.get("/api/test-batches/{batch_id}/diff")
    def get_test_batch_diff(batch_id: str, response: Response,
                            baseline_batch_id: str | None = None, credential=Depends(web_user)):
        result = web_result(batches.compare, credential.username, batch_id, baseline_batch_id)
        response.headers["Cache-Control"] = "private, no-store"
        return result

    @app.get("/api/test-runs/{run_id}")
    def get_test_run(run_id: str, response: Response, credential=Depends(web_user)):
        run = batches.get_run(credential.username, run_id)
        if run is None:
            raise HTTPException(404, "Test run not found")
        response.headers["Cache-Control"] = "private, no-store"
        return run

    @app.get("/api/test-runs/{run_id}/events")
    def get_test_run_events(run_id: str, response: Response, credential=Depends(web_user)):
        events = batches.get_events(credential.username, run_id)
        if events is None:
            raise HTTPException(404, "Test run not found")
        response.headers["Cache-Control"] = "private, no-store"
        return events

    @app.get("/api/test-runs/{run_id}/logs")
    def get_test_run_logs(run_id: str, response: Response,
                          after_sequence: int = Query(default=0, ge=0, le=2147483647),
                          credential=Depends(web_user)):
        logs = batches.get_run_logs(credential.username, run_id, after_sequence=after_sequence)
        if logs is None:
            raise HTTPException(404, "Test run not found")
        response.headers["Cache-Control"] = "private, no-store"
        return logs

    @app.get("/api/test-runs/{run_id}/report")
    def get_test_run_report(run_id: str, response: Response, credential=Depends(web_user)):
        report = batches.get_report(credential.username, run_id)
        if report is None:
            raise HTTPException(404, "Test run not found")
        response.headers["Cache-Control"] = "private, no-store"
        return report

    @testbot_tool
    def test_script_list(environment_id: str | None = None) -> list[dict[str, object]]:
        """List registered Testbot script revisions available in an authorized environment."""
        env_id = resolve_mcp_environment(environment_id)
        items = batches.list_scripts(mcp_user.get(), env_id, bound_environment())
        if items is None:
            raise ValueError("Environment not found")
        return items

    @testbot_tool
    def test_batch_list(limit: int = 20) -> list[dict[str, object]]:
        """List recent Testbot batches whose full environment scope is authorized."""
        return batches.list_batches(mcp_user.get(), bound_environment(), limit=limit)

    @testbot_tool
    def test_batch_start(targets: list[McpRunTarget], request_id: str) -> dict[str, object]:
        """Submit immutable script revisions in authorized environments. Omit target environment_id when using an environment-bound MCP token."""
        resolved_targets = []
        for item in targets:
            environment_id = resolve_mcp_environment(item.environment_id)
            selected = (batches.resolve_odoo_user(
                mcp_user.get(), environment_id, item.odoo_user, bound_environment(),
            ) if item.odoo_user is not None else None)
            if item.odoo_user is not None and selected is None:
                raise ValueError("Environment not found")
            resolved_targets.append(Target(
                environment_id=environment_id,
                script_id=item.script_id,
                revision=item.revision,
                stage=item.stage,
                **({
                    "odoo_user_uid": selected["id"],
                    "odoo_user_login": selected["login"],
                } if item.odoo_user is not None else {}),
            ))
        batch = batches.start(mcp_user.get(), resolved_targets, request_id, bound_environment(), binding_id=bound_id())
        if batch is None:
            raise ValueError("Batch target not found")
        return batch

    @testbot_tool
    def test_batch_get(batch_id: str) -> dict[str, object]:
        """Read a batch if its full environment scope is authorized."""
        batch = batches.get(mcp_user.get(), batch_id, bound_environment())
        if batch is None:
            raise ValueError("Batch not found")
        return batch

    @testbot_tool
    def test_batch_trace_get(batch_id: str) -> dict[str, object]:
        """Locate a batch's runs, Runner attempts, Odoo RPC timings, write claims, reports and evidence gaps."""
        trace = batches.get_trace(mcp_user.get(), batch_id, bound_environment())
        if trace is None:
            raise ValueError("Batch not found")
        return trace

    @testbot_tool
    def test_batch_diff_get(batch_id: str, baseline_batch_id: str | None = None) -> dict[str, object]:
        """Compare assertion outcomes with the prior passing batch in the same workflow."""
        result = batches.compare(mcp_user.get(), batch_id, baseline_batch_id, bound_environment())
        if result is None:
            raise ValueError("Batch not found")
        return result

    @testbot_tool
    def test_run_start(script_id: str, script_revision: str, request_id: str,
                       environment_id: str | None = None,
                       odoo_user: str | None = None) -> dict[str, object]:
        """Submit one test target using the same idempotency scope as a batch."""
        env_id = resolve_mcp_environment(environment_id)
        selected = (batches.resolve_odoo_user(mcp_user.get(), env_id, odoo_user, bound_environment())
                    if odoo_user is not None else None)
        if odoo_user is not None and selected is None:
            raise ValueError("Environment not found")
        target = Target(
            environment_id=env_id, script_id=script_id, revision=script_revision,
            **({"odoo_user_uid": selected["id"], "odoo_user_login": selected["login"]} if selected else {}),
        )
        started = batches.start(mcp_user.get(), [target], request_id,
                                    bound_environment(), binding_id=bound_id())
        if started is None:
            raise ValueError("Batch target not found")
        return {"run_id": started["runs"][0]["id"], "batch_id": started["id"]}

    @testbot_tool
    def test_run_get(run_id: str) -> dict[str, object]:
        """Read an authorized Testbot run and its frozen script revision."""
        run = batches.get_run(mcp_user.get(), run_id, bound_environment())
        if run is None:
            raise ValueError("Test run not found")
        return run

    @testbot_tool
    def test_run_events_get(run_id: str) -> dict[str, object]:
        """Read the ordered lifecycle events for an authorized Testbot run."""
        events = batches.get_events(mcp_user.get(), run_id, bound_environment())
        if events is None:
            raise ValueError("Test run not found")
        return events

    @testbot_tool
    def test_run_logs_get(run_id: str, after_sequence: int = 0) -> dict[str, object]:
        """Read live streamed log chunks for an authorized Testbot run. Pass next_sequence as after_sequence to poll."""
        logs = batches.get_run_logs(mcp_user.get(), run_id, bound_environment(), after_sequence=after_sequence)
        if logs is None:
            raise ValueError("Test run not found")
        return logs

    @testbot_tool
    def test_report_get(run_id: str) -> dict[str, object]:
        """Read the finalized Testbot result and links to the archived reports."""
        report = batches.get_report(mcp_user.get(), run_id, bound_environment())
        if report is None:
            raise ValueError("Test run not found")
        return report

