"""Register HTTP routes for plugin management components."""

from dybot.plugin_management.routes import plugins, project_data, tracing, workspace
from dybot.plugin_management.deployments import PluginDeployments
from dybot.plugin_management.drafts import PluginDrafts
from dybot.plugin_management.releases import PluginReleases
from dybot.plugin_management.project_data.project_memory import ProjectMemory
from dybot.plugin_management.project_data.research_answers import ResearchAnswers
from dybot.plugin_management.project_data.research_templates import ResearchTemplates
from dybot.plugin_management.project_data.research_workbooks import ResearchWorkbooks
from dybot.plugin_management.tracing.remote_trace import RemoteTrace
from dybot.plugin_management.workspace.backup import WorkspaceBackups
from dybot.plugin_management.workspace.restore import WorkspaceRestore


def register_plugin_routes(
    app, mcp, *, templates: ResearchTemplates, answers: ResearchAnswers, workbooks: ResearchWorkbooks,
    memory: ProjectMemory, backups: WorkspaceBackups, restores: WorkspaceRestore, trace: RemoteTrace,
    plugin_drafts: PluginDrafts, plugin_releases: PluginReleases, plugin_deployments: PluginDeployments,
    web_user, web_write, file_user, mcp_user, bound_environment, mcp_data_scope,
):
    project_data.register(
        app, mcp, templates=templates, answers=answers, workbooks=workbooks, memory=memory,
        web_user=web_user, web_write=web_write, file_user=file_user, mcp_user=mcp_user,
        bound_environment=bound_environment, mcp_data_scope=mcp_data_scope,
    )
    plugins.register(
        app, mcp, answers=answers, plugin_releases=plugin_releases, plugin_drafts=plugin_drafts,
        plugin_deployments=plugin_deployments, web_user=web_user, web_write=web_write, file_user=file_user,
        mcp_user=mcp_user, bound_environment=bound_environment, mcp_data_scope=mcp_data_scope,
    )
    workspace.register(app, backups=backups, restores=restores, web_user=web_user, web_write=web_write)
    tracing.register(app, mcp, trace=trace, web_user=web_user, mcp_user=mcp_user,
                     bound_environment=bound_environment)
