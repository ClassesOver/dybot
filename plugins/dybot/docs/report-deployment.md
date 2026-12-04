# V2.5 巡检报告部署

报告使用插件内 references/系统模块巡检报告模板_V2.5.docx。环境需要锁定 uv 依赖、LibreOffice Writer、支持 UNO 的 Python 解释器和中文字体（推荐微软雅黑 Microsoft YaHei）。Python 业务依赖继续由 uv run --frozen 提供；UNO 子进程仅执行受控的本地目录刷新和 PDF 导出。

部署 Linux 时安装 LibreOffice Writer、python3-uno 及 fontconfig，并按需自行安装已获授权的微软雅黑字体；不在仓库分发字体。缺少微软雅黑时明确记录实际替代族并继续转换，系统需具备可显示中文的字体（如 fonts-noto-cjk）。默认自动查找 PATH 中的 libreoffice、soffice；UNO 解释器依次尝试 MCP 当前 Python、/usr/bin/python3、PATH 中的 python3 和 python，每个候选通过实际导入 uno 及 com.sun.star.beans 验证，重复路径只探测一次。uv 的独立 Python 不能导入系统 UNO 时，会继续使用可用的系统解释器。

一般无需配置报告环境变量；需要指定特定安装时，可选覆盖：

```dotenv
DY_REPORT_LIBREOFFICE=/usr/bin/libreoffice
DY_REPORT_UNO_PYTHON=/usr/bin/python3
```

路径须为本机受信任可执行文件，LibreOffice 覆盖值须为绝对路径。变量可通过宿主 MCP 环境或当前项目 .env 提供；显式指定的路径无效或解释器不能导入 UNO 时直接报错，不切换到其他候选。单个解释器探测最多等待 10 秒。缺失依赖、目录刷新失败、超时或 PDF 无效会明确失败，不能退回 Markdown 或其他 PDF 渲染器。每次转换使用独立 LibreOffice profile 和本地 pipe；刷新目录及页码后保存交付 Word，再从该 Word 导出 PDF。

Debian 镜像同时安装系统 Python 与 uv Python 时，UNO 通常由系统包 python3-uno 提供。使用 --no-install-recommends 安装 libreoffice 时，应在镜像构建步骤中显式加入 python3-uno；自动探测只使用已安装依赖，不自动安装软件。

保存入口 dy_inspection_report_save 的 report 或 reports 二选一。所有模块及多模块汇总结果校验后直接保存，无需 confirmed。显式 confirmed:false 不保存。project_name 可省略，默认使用宿主注入的 FEISHU_CODEX_BOT_NAME；显式传入时优先。未取得默认名称时报告宿主注入或 MCP 透传配置问题，不追加项目名称确认。名称统一用于正文、Word/PDF 文件名及各模块附录。插件通过 .mcp.json 的 env_vars 透传机器人名称，不从工作区 .env 加载该身份信息。每模块保留完整 basis/expected_checks/records，汇总同环境，范围与正式答卷逐模块校验。基本信息中的“巡检环境”显示保存时的 APP_URL，“数据库”显示 DB_NAME，并将展示值登记于汇总快照；不使用内部 basis.environment 替代连接地址。不输出凭据、技术追踪标识和原始 JSON。

报告时间默认采用 Asia/Shanghai，封面、基本信息及统计截止时间不显示“北京时间”字样。模块负责人按宿主注入的 FEISHU_CODEX_BOT_ID 查询唯一项目及该项目的模块负责人关系，按模块写入基本信息；bot_id 未注入或某模块未配置负责人时留空，bot_id 未匹配唯一项目时拒绝保存并报告原因。待办表中的负责人不填“待明确”占位。

报告目录为当前工作区 .dy_superpowers/reports/模块或system/北京时间日期/报告主文件名/。同目录交付同名 Word/PDF 及各模块 A/B；内部 snapshot.json、summary.json 用于回读、版本核对和重导。附件 A 沿用正式答卷登记；无正式答卷时生成可导入的空白清单并标明尚未确认。B 清除答卷身份，导入入口明确拒绝。

同一项目、模块和北京时间日期的命名范围串行分配序号并生成暂存文件，不同模块或项目可并行生成和转换。全局发布锁不覆盖 Word/PDF 生成阶段；最终先取得全局发布锁，再按固定顺序取得各模块发布锁，复核当前依据与产物，登记完成后通过同文件系统目录重命名一次发布。失败清理本批文件和新增登记；重试不消耗序号，历史报告及附件不覆盖。PDF 重导以保存 Word 副本进行，重新校验当前依据，不改写历史 Word。

单次保存的初次校验、取证缺口、附录及正文统计共用本次读取的正式答卷快照，不跨保存调用缓存。最终发布前重新读取当前答卷并完整校验版本、附件摘要与证据，不能以复用快照替代发布复核。

配置附件输入、分页证明和未知／空结果边界见 [巡检通用流程](../references/inspection-workflow.md)。返回行仅在附录及内部报告快照中保存，trace 只记录行摘要、分页和安全上下文，不记录系统配置行正文。

已有其他范围的正式答卷时，本次明确的新范围仍可输出空白 A/B：prepare 传入 scope 并省略 scope_id，报告依据保留 scope_id:null、answer_version:null，所有题目标为未检查。同范围已有正式版本或已登记 scope_id 失效时拒绝绕过版本校验。

首次 PDF 与 Word、附录及摘要一并记录文件摘要；重导 PDF 的新摘要写入独立的追加登记，并绑定原快照。回读和重导均检查摘要，替换为其他合法 PDF 也会拒绝；重导不修改历史快照和摘要文件。

巡检正式保存不因公司范围、权限、名单或存在性缺口中断；具体缺口随正文、快照及保存结果保留，未核实配置不写入附件、不计覆盖或完成。模板结构、依据版本、文件完整性和原子发布校验继续执行，不改变原巡检事实结论。机器人名称由飞书服务为每次任务注入；普通终端未启动飞书任务时没有该变量是正常现象。更新宿主注入代码后需重新构建并重启服务，更新插件后需让新任务重新启动 MCP；已有进程的环境不会随 ZIP 文件生成或源码提交而改变。

新保存的 snapshot.json 和 summary.json 均标识 `dy-inspection-report-v25`。读取及 PDF 重导先检查版本；旧版及无新版标识明确拒绝，需重新巡检，不迁移或删除历史文件。正文不包含附录章节、附件清单和附件引用，各文件的发送条件见[巡检通用流程](../references/inspection-workflow.md#简洁流程)。

## Word 与 PDF 排版复核

仅使用八表，列数为2、4、6、4、8、4、6、4，第五表必须保留两层合并表头。封面保留原位置、空段、间距和分页，只换项目名与日期；品牌13.5磅、标题及项目名20磅、日期10磅，颜色及字重沿模板。正文10磅，统计说明及其续段统一专用样式9磅、#666666、不加粗；进展与小结标题独立加粗段落，与后续不加粗正文同页。Word 标题、正文、表格、目录、页眉页脚统一微软雅黑（Microsoft YaHei），正文及表内段落使用 1.5 倍行距。目录刷新和PDF转换后复核字体、封面和统计说明；字体缺失明确披露实际替代并视觉验收。
