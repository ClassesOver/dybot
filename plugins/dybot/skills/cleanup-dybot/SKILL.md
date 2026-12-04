---
name: cleanup-dybot
description: Use when the user explicitly asks to clean old artifacts from a project's .dy_superpowers directory.
---

# 手动清理工作区产物

只在用户明确要求清理时启动本流程。本技能不由会话启动、普通对话、定时任务或后台事件触发。

清理目标是当前工作区的 `.dy_superpowers`。按“模块 + 业务范围 + 模板修订”分别保留最近 3 个正式答卷版本，并额外保留任一模板修订当前指针引用的版本。导入材料只有在超过 7 天、没有被工作区 JSON 引用且登记和文件摘要均通过校验时才可删除。损坏、缺失、格式未知或无法验证的材料一律跳过。

额外保留被工作区 JSON 或工作区内 XLSX 答卷引用的版本，以及被其他导入登记引用的源导入。无法读取 JSON 或 XLSX 以核对引用时停止清理。工作区外的答卷副本无法自动检查，若仍需使用该副本，应先将其放入工作区再生成清理预览。

先运行预览命令，把候选数量、规则和计划摘要展示给用户；等待用户明确确认该次计划后，才运行第二条命令。不得把“清理”“优化清理 Skill”等一般请求当成对具体删除清单的确认。

```bash
python3 <插件目录>/scripts/cleanup_dybot.py --workspace /path/to/project
python3 <插件目录>/scripts/cleanup_dybot.py --workspace /path/to/project --apply --plan-id <预览返回的计划摘要>
```

计划摘要由候选路径及其目录内全部文件的内容摘要生成。执行时脚本会重新扫描；候选、登记或任一文件内容发生变化，摘要便不匹配并拒绝删除，须重新预览。没有匹配的 `--plan-id` 时，即使传入 `--apply` 也不得删除。

向用户报告预览或删除的实际数量，以及保留规则。实际清理后更新项目 `.dy_superpowers` 外的清理审计记录。不得手工伪造登记、移动当前指针、删除当前版本或绕过摘要与引用检查。
