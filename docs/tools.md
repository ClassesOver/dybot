# Tools 接入说明

`dybot.tools` 统一管理本地函数和外部 MCP 工具。调用方使用同一个服务发现和调用函数。应用可以将选定函数直接发布到 dybot 的 Streamable HTTP `/mcp`。

外部 MCP 的环境绑定、会话转发和证据采集也由该包提供。目录维护绑定和工具契约，代理处理绑定连接的 MCP 会话，采集按已批准的字段和契约归档结果。函数适配和采集共用上游契约发现。

`MCPGateway` 负责 `/mcp` 的鉴权、绑定解析和会话生命周期。应用注入身份、插件和数据范围的解析函数，再向网关注册各自的 MCP 工具。

## 注册、调用与发布

```python
import asyncio

import uvicorn

from dybot.api import create_app
from dybot.tools import (
    FunctionCallingService, FunctionContext, FunctionDefinition, FunctionRegistry,
)
from dybot.tools.mcp_client import McpClientAdapter

schema = {
    "type": "object",
    "properties": {"message": {"type": "string"}},
    "required": ["message"],
    "additionalProperties": False,
}


async def echo(arguments, context):
    return {"message": arguments["message"]}


async def compose():
    registry = FunctionRegistry()
    registry.register(
        FunctionDefinition("echo", "返回消息", schema, output_schema=schema, publish=True),
        echo,
    )
    upstream = McpClientAdapter("partner", "https://tools.example.com/mcp", "PARTNER_MCP_TOKEN")
    await upstream.register_tools(registry, {"lookup": "partner_lookup"})

    async def authorize(definition, context, arguments):
        # 发现时 arguments 为 None。调用时可结合参数和可信的授权范围判断。
        if definition.source == "partner":
            return context.subject == "integration-user" and context.environment_id == "test"
        return True

    service = FunctionCallingService(registry, authorize=authorize)
    return service, create_app(function_calling=service)


async def invoke(service):
    context = FunctionContext(subject="integration-user", environment_id="test")
    definitions = await service.list_functions(context)
    model_tools = [definition.as_function_schema() for definition in definitions]
    result = await service.invoke("echo", {"message": "你好"}, context)
    return model_tools, result.structured_content


async def main():
    _, app = await compose()
    await uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8000)).serve()


if __name__ == "__main__":
    asyncio.run(main())
```

异步启动代码先完成注册，再将服务交给 `create_app`。公开工具名单在创建应用时固定。内置 MCP 工具的同名冲突会中止启动。外部客户端使用「环境管理」签发的 Bearer 授权码连接 `/mcp`，每个授权码对应一个 HRP 环境。按需指定的 `binding_id`、`data_scope_id` 或 `environment_id` 须与授权码的环境一致。启用 `publish=True` 可同时对外发布导入的工具。

授权码只有签发时显示明文。已签发的旧令牌可在到期前继续使用，也可由原账号通过 `POST /api/tokens/revoke` 撤销。旧令牌调用发布到工具运行时的函数时，应通过 `environment_id`、环境绑定或数据范围指定目标环境。

管理员停用环境或修改 HRP 地址、数据库后，该环境的授权码全部撤销。恢复使用时需重新签发。

管理员可用 `uv run --locked python -m dybot.admin revoke-environment USER ENVIRONMENT_ID` 撤销账号的环境权限和该账号在此环境的授权码。重新授权后需重新签发，并按需重新分配 WKF 或 Testbot 的环境权限。

## 调用契约

- 名称由字母、数字、下划线或连字符组成，最长 64 字符。函数定义保留版本、来源和上游工具名。按名称调用，破坏性契约变更需注册新名称，例如 `echo_v2`。输入和可选的结构化输出使用 Draft 2020-12 的对象 Schema。可使用文档内部引用，校验器不联网获取 Schema。
- 调用上下文由可信应用构造。默认策略要求调用者具备函数声明的权限。注入策略后，策略负责判断可见性和执行权，可使用调用者、绑定环境、数据范围、权限和参数。参数传给策略前已转成 JSON 对象，Schema 校验在授权后执行。
- 上游由部署方指定 HTTPS 地址和 Bearer 凭据环境变量。允许回环地址使用 HTTP 进行本地测试。注册时按清单选择工具并指定别名，每次调用前复核该工具的输入和输出 Schema。上游的结构化结果和文本等内容块可以一同返回。
- 调用默认限时 30 秒，每个服务实例最多同时运行 16 个 handler。应用为每个事件循环创建一个服务实例。默认执行一次。对明确可以重复调用的上游工具，可用 `retry_safe` 按上游名称开启一次传输故障重试，两次尝试共用调用时限。超时可能发生在上游开始执行之后。
- logger `dybot.tools.core` 在 INFO 级别记录函数、来源、调用者、请求 ID、追踪 ID、耗时和结果状态。日志字段不记录参数、结果正文或凭据。MCP 调用结果通过 `_meta["dybot/request_id"]` 提供对应请求 ID。

Testbot 和 Wkfbot 后续可在应用组装时注入同一个服务。现阶段的注册和调用示例使用独立函数与示例上游。

## 验证

```sh
uv run --locked --extra testbot python -m pytest -q tests/test_tools.py
```
