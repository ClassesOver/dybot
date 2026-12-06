"""原生 Zoekt 完整源码检索及独立标记的历史业务摘要；不解析业务依赖。"""
from __future__ import annotations
import ast
import base64
from functools import lru_cache
import hashlib
import io
import json
import os
import platform
import re
import textwrap
import tokenize
from pathlib import Path, PurePosixPath
from typing import Any

from .zoekt_service import ZoektService
from .semantic import RemoteEmbedder, SemanticIndex, SemanticUnavailable, rrf_merge

INDEX_DIR = Path(__file__).parent / 'data' / 'zoekt'
BINARY_PATH = Path(__file__).parent / 'data' / 'bin' / 'linux-amd64' / 'zoekt-webserver'
RUNTIME_ROOT = None
SEMANTIC_INDEX_PATH = Path(__file__).parent / 'data' / 'semantic.sqlite3'
SEMANTIC_MODEL_DIR = Path(__file__).parent / 'data' / 'semantic-model'
LIMITATIONS = '源码按文件策略收录，存在排除项；无结果不证明不存在。不自动解析模型、字段或版本，不证明线上安装状态或工作流；自定义字段、定制 addon 与线上版本须通过 dy_odoo_* 核验。'

MODULES: dict[str, dict[str, Any]] = {
    # ---- 费用巡检域（源码仓库 dy-expense / dy-acc-center / dy-budget / dy-hrfm） ----
    "dy_expense": {
        "name": "费用管理",
        "aliases": ["费用", "报销", "差旅", "借款", "还款", "费用单据"],
        "models": [
            "dy.expense.requisition", "dy.expense.payment.requisition", "dy.expense.repayment.requisition",
            "dy.expense.document.type", "dy.expense.document.type.sequence",
            "dy.expense.item", "dy.expense.application.item", "dy.expense.city.season",
            "dy.expense.permission.configuration", "dy.expense.approval.task",
            "dy.expense.credit.score.config", "dy.expense.detail.report",
            "dy.expense.report", "dy.expense.report.payment",
            "dy.expense.policy", "dy.expense.policy.line",
        ],
        "workflow": "申请 → 借款/报销 → 审批 → 付款/核销；单据类型、编号和权限由 dy.expense.document.type 与 dy.expense.permission.configuration 配置",
        "model_notes": {
            "dy.expense.document.type": "公司范围为 company_ids（Many2many），启用字段为 is_active；主表没有独立 code 字段，不要套用 company_id/active/code",
            "dy.expense.document.type.sequence": "编号分配用 company_id/doc_type_id/doc_sequence_id 核对",
            "dy.expense.city.season": "low_season_ids/peak_season_ids/active；本模型无独立公司和有效期字段，季节关联本身不能证明月份与政策覆盖",
            "dy.expense.policy": "公司范围可同时有 company_id 与 company_ids；明细 dy.expense.policy.line 用 city_id/season_type/effective_date/start_date/end_date/expiry_date/control_level 等核对适用政策",
        },
        "depends": ["dy_fin_mdm"],
        "source_repo": "dy-expense",
    },
    "ocr_expense": {
        "name": "OCR&费用管理集成",
        "aliases": ["OCR", "发票识别", "费用OCR"],
        "models": ["dy.ocr.expense.item.rule", "dy.expense.book", "dy.expense.report"],
        "workflow": "源码含 OCR 费用规则、费用台账和报销单扩展；实际识别与审批流程须在目标账套核验",
        "depends": ["ocr_base", "dy_mobile_base", "mobile_app_approval", "dy_expense", "mobile_app_fill", "mobile_expense"],
        "source_repo": "dy-mobile-service",
    },
    "dy_bank_base": {
        "name": "银医基础平台",
        "aliases": ["银医", "银企", "银行接口", "银行付款"],
        "models": ["dy.bank.payment.order", "dy.bank.payment.order.line"],
        "workflow": "源码提供银医付款单模型；银行开通、支付能力和线上流程须在目标账套核验",
        "depends": ["dy_base", "dy_fin_mdm"],
        "source_repo": "dy-bank-payment",
    },
    "dy_bank_expense": {
        "name": "银医平台&费用报销集成",
        "aliases": ["银医", "银企费用", "费用银行付款"],
        "models": ["dy.bank.payment.order", "dy.expense.report", "dy.expense.report.payment"],
        "workflow": "源码扩展银医付款单、费用报销单与付款单；模块依赖不证明线上付款链路已启用",
        "depends": ["dy_bank_base", "dy_expense"],
        "source_repo": "dy-bank-payment",
    },
    "mobile_expense": {
        "name": "移动端费用个性化",
        "aliases": ["移动费用", "移动端费用", "移动报销"],
        "models": ["dy.expense.report.mobile.iface", "dy.expense.payment.requisition.mobile.iface"],
        "workflow": "源码含费用报销与借款申请移动接口；实际移动入口与审批配置须在目标账套核验",
        "depends": ["dy_mobile_base", "mobile_app_fill", "mobile_app_approval", "dy_expense"],
        "source_repo": "dy-mobile-service",
    },
    "dy_purchase": {
        "name": "鼎医采购管理",
        "aliases": ["鼎医采购", "HRP采购", "采购管理", "采购申请"],
        "models": ["dy.purchase.requisition.order", "dy.purchase.requisition.order.line", "purchase.order"],
        "workflow": "源码定义采购申请并扩展采购订单；实际采购流程须在目标账套核验",
        "depends": ["dy_scm_mdm"],
        "source_repo": "dy-scm",
    },
    "dy_fin_expense_pf": {
        "name": "费用财务会计平台（会计平台-费用）",
        "aliases": ["费用制证", "会计平台费用", "费用凭证"],
        "models": ["dy.fin.expense.pf"],
        "workflow": "按 dy.fin.pf.account.move.generation.rule 生成规则把费用单据生成财务凭证",
        "depends": ["dy_expense", "dy_fin_pf"],
        "source_repo": "dy-acc-center",
    },
    "dy_fin_budget_expense_pf": {
        "name": "费用管理预算会计平台（仅公立医院）",
        "aliases": ["费用预算会计", "预算会计平台费用"],
        "models": [],
        "workflow": "在费用财务会计平台之上叠加预算会计记账（平行记账）；自身无新模型，扩展费用单据与预算凭证衔接",
        "depends": ["dy_fin_expense_pf", "dy_fin_budget_pf"],
        "source_repo": "dy-acc-center",
    },
    "dy_budget_control_expense": {
        "name": "预算控制&费用报销集成",
        "aliases": ["费用预算控制", "预算占用", "预算扣减"],
        "models": ["dy.budget.control.execution.rule", "dy.budget.control.rule.expense.item.line", "dy.budget.control.exp.app.line"],
        "workflow": "费用预算控制主规则在 dy_budget_control；费用集成提供费用项目控制行。须按 source_doc、company_id、date_from/date_to、is_active_flag、effective_node 及 expense_item_ids 组合核对",
        "depends": ["dy_budget_control", "dy_expense"],
        "source_repo": "dy-budget",
    },
    "dy_hrfm": {
        "name": "科研管理（专项经费）",
        "aliases": ["科研", "专项经费", "经费", "课题"],
        "models": [
            "dy.hrfm.funds.application", "dy.hrfm.budget.project", "dy.hrfm.funds.account",
            "dy.hrfm.expense.execute.rule", "dy.hrfm.budget.adjust",
        ],
        "workflow": "科研项目立项 → 经费预算 → 经费申请/认领 → 费用执行 → 结题",
        "depends": ["dy_base", "dy_base_data", "dy_fin_mdm"],
        "source_repo": "dy-hrfm",
    },
    "dy_hrfm_expense": {
        "name": "科研管理&费用管理集成",
        "aliases": ["专项经费管理&费用管理集成", "科研费用集成", "经费费用衔接"],
        "models": ["dy.hrfm.expense.execute.rule"],
        "workflow": "集成模块扩展科研与费用衔接；执行规则模型由基础模块 dy_hrfm 定义，基础模块已安装不代表集成已安装",
        "depends": ["dy_hrfm", "dy_expense"],
        "source_repo": "dy-hrfm",
    },
    # ---- 总账巡检域（源码仓库 dy-finance / dy-acc-center） ----
    "dy_fin_mdm": {
        "name": "总账主数据（财务会计-基础）",
        "aliases": ["主数据", "科目", "会计期间", "辅助核算", "现金流映射", "科目权限"],
        "models": [
            "dy.fin.account.structure", "dy.fin.account.type", "dy.fin.account.period",
            "dy.fin.account.period.open.and.done", "dy.fin.account.period.template",
            "dy.fin.account.analytic.plan", "dy.fin.cash.flow.mapping",
            "dy.account.permissions.settings", "dy.account.permissions.account",
        ],
        "workflow": "科目结构/类型 → 会计期间模板与公司分配 → 期间开关 → 辅助核算与现金流映射",
        "model_notes": {
            "dy.fin.account.period": "持久模型；以 company_id/date_from/date_to/account_structure_id 限定范围，state/state_show/cashier_period_state 为状态线索",
            "dy.fin.account.period.open.and.done": "TransientModel 操作向导，不是期间状态事实源；只读巡检不得创建向导或调用开关账方法",
        },
        "depends": ["dy_base", "account_accountant", "dy_base_data"],
        "source_repo": "dy-finance",
    },
    "dy_fin_acc": {
        "name": "总账-凭证管理",
        "aliases": ["凭证", "总账凭证", "过账", "结转", "账簿"],
        "models": [
            "account.move", "account.move.line", "dy.fin.acc.account.periodicity.voucher",
            "account.move.generate", "dy.fin.acc.account.move.summary",
            "dy.fin.acc.account.move.discrete.number",
        ],
        "workflow": "凭证：草稿 → 审核签字 → 过账 → 反过账/作废；期末结转通过结转项目、模板和执行记录生成财务或预算凭证，周期凭证模板用于经常性凭证",
        "depends": ["dy_fin_mdm"],
        "source_repo": "dy-finance",
    },
    "dy_fin_gaap": {
        "name": "总账-预算会计",
        "aliases": ["预算会计", "平行记账", "预算凭证", "预算科目映射", "收支表"],
        "models": [
            "account.mapping", "budget.account.move", "budget.account.move.line",
            "budget.account.balance.sheet", "budget.statement.of.income.and.expenditure",
            "budget.move.paralleled.wizard",
        ],
        "workflow": "财务/预算科目映射（account.mapping）→ 预算凭证平行记账 → 预算报表与结转",
        "depends": ["dy_fin_acc"],
        "source_repo": "dy-finance",
    },
    "dy_fin_pf": {
        "name": "财务会计平台-基础",
        "aliases": ["会计平台", "凭证生成规则", "凭证分类"],
        "models": [
            "dy.fin.pf.account.class.define", "dy.fin.pf.account.move.generation.rule",
            "dy.fin.pf.condition.source.mapping", "dy.fin.pf.influence.factor.setting",
            "dy.fin.voucher.generate.program",
        ],
        "workflow": "凭证分类定义 → 生成规则与条件映射 → 影响因素 → 按业务单据生成凭证",
        "depends": ["dy_fin_acc"],
        "source_repo": "dy-acc-center",
    },
    "dy_fin_budget_pf": {
        "name": "预算会计平台-基础（仅公立医院）",
        "aliases": ["预算会计平台", "预算平台基础"],
        "models": [],
        "workflow": "在财务会计平台与预算会计之上提供预算凭证生成通道；自身无新模型",
        "depends": ["dy_fin_pf", "dy_fin_gaap"],
        "source_repo": "dy-acc-center",
    },
    # ---- Odoo 12 标准基座（概念摘要，非源码仓库内容） ----
    "account": {"name": "财务会计（Odoo 12 标准模块）", "aliases": ["财务", "会计", "总账", "发票"], "models": ["account.move", "account.move.line", "account.journal", "account.account"], "workflow": "会计分录：草稿 → 已过账；付款与核销需单独验证", "depends": ["base"]},
    "hr": {"name": "人力资源", "aliases": ["人事", "员工", "HR"], "models": ["hr.employee", "hr.department", "hr.job"], "workflow": "员工主数据维护", "depends": ["base"]},
    "purchase": {"name": "采购", "aliases": ["采购", "供应商", "采购订单"], "models": ["purchase.order", "purchase.order.line"], "workflow": "询价单 → 采购订单 → 收货 → 开票", "depends": ["account"]},
}


@lru_cache(maxsize=4)
def _load_service(index: Path, binary: Path, runtime_root: Path | None) -> ZoektService:
    if platform.system() != 'Linux' or platform.machine() not in {'x86_64', 'amd64'}:
        raise ValueError('当前 Zoekt 预编译程序仅支持 Linux x86_64，不在安装时编译')
    try:
        manifest = json.loads((index / 'bundle.json').read_text(encoding='utf-8'))
        with binary.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if manifest['status'] != 'verified' or manifest['format'] != 1 or digest != manifest['server_sha256']:
            raise ValueError('Zoekt 索引或程序校验不符')
        if not (index / 'SHA256SUMS').is_file():
            raise ValueError('Zoekt 索引缺少校验清单')
        return ZoektService(index, binary, runtime_root=runtime_root)
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError('Zoekt 程序或源码索引未正确打包，不能检索源码') from exc


def _source_service() -> ZoektService:
    return _load_service(INDEX_DIR, BINARY_PATH, RUNTIME_ROOT)


@lru_cache(maxsize=1)
def _semantic_service() -> SemanticIndex:
    """按环境选择远程服务或预置本地模型；运行时不下载模型。"""
    endpoint = os.environ.get('EMBEDDING_URL', os.environ.get('DY_KNOWLEDGE_EMBEDDING_URL', '')).strip()
    provider = os.environ.get('DY_KNOWLEDGE_EMBEDDING_PROVIDER', 'remote' if endpoint else 'local').strip().lower()
    if provider == 'remote':
        token = os.environ.get('EMBEDDING_TOKEN', os.environ.get('DY_KNOWLEDGE_EMBEDDING_TOKEN', ''))
        model = os.environ.get('EMBEDDING_MODEL', os.environ.get('DY_KNOWLEDGE_EMBEDDING_MODEL', '')).strip()
        if not endpoint or not model:
            raise SemanticUnavailable('远程 embedding 配置不完整')
        try:
            return SemanticIndex(SEMANTIC_INDEX_PATH,
                                 embedder=RemoteEmbedder(endpoint, token, model, timeout=10.0),
                                 bundle_id=_source_service().bundle_id, model_name=model)
        except SemanticUnavailable:
            raise
        except Exception as exc:
            raise SemanticUnavailable('远程 embedding 初始化失败') from exc
    if provider != 'local':
        raise SemanticUnavailable('embedding provider 仅支持 local 或 remote')
    if not SEMANTIC_MODEL_DIR.is_dir():
        raise SemanticUnavailable('本地语义模型未安装')
    try:
        from fastembed import TextEmbedding
        # FastEmbed 不同版本对 local_files_only 的签名不同；离线环境变量保证不会静默下载。
        os.environ.setdefault('HF_HUB_OFFLINE', '1')
        os.environ.setdefault('FASTEMBED_CACHE_PATH', str(SEMANTIC_MODEL_DIR))
        embedder = TextEmbedding(model_name='BAAI/bge-small-zh-v1.5', cache_dir=str(SEMANTIC_MODEL_DIR))
    except Exception as exc:
        raise SemanticUnavailable('本地语义模型加载失败') from exc
    return SemanticIndex(SEMANTIC_INDEX_PATH, embedder=embedder)


def _quote(pattern: str) -> str:
    return json.dumps(pattern, ensure_ascii=False)


def _literal(text: str) -> str:
    # Go regexp.QuoteMeta：不使用会额外转义空格的 Python re.escape。
    return re.sub(r'([\\.+*?()|\[\]{}^$])', r'\\\1', text)


def _query_result(service: ZoektService, expression: str, limit: int, *, whole=False) -> dict:
    reply = service.request('/api/search', {'Q': 'case:no repo:"^hrp$" ' + expression,
        'Opts': {'MaxDocDisplayCount': limit, 'MaxMatchDisplayCount': 1000,
                 'ShardMaxMatchCount': 20000, 'TotalMaxMatchCount': 20000,
                 'MaxWallTime': 2000000000, 'Whole': whole}})
    result = reply.get('Result')
    if not isinstance(result, dict) or result.get('Crashes'):
        raise ValueError('源码检索未成功，不能据此认定无结果')
    return result


def _coverage(service: ZoektService) -> dict:
    return {'backend': 'zoekt', 'status': 'policy_filtered', 'bundle_id': service.bundle_id,
            'version_match': 'not_checked', 'limitations': LIMITATIONS}


def _public_source(service: ZoektService, row: dict) -> dict:
    path = row['FileName']
    payload = base64.urlsafe_b64encode(json.dumps(['hrp', path], ensure_ascii=False,
                                                separators=(',', ':')).encode()).decode().rstrip('=')
    lines = row.get('LineMatches') or []
    line = lines[0] if lines else {}
    snippet = base64.b64decode(line.get('Line') or '').decode('utf-8')
    parts = PurePosixPath(path).parts
    return {'module': parts[1] if len(parts) > 2 else None, 'name': path, 'path': path,
            'models': [], 'knowledge_type': 'source', 'fact_type': 'source_text', 'namespace': 'hrp',
            'symbol': PurePosixPath(path).name, 'line': line.get('LineNumber'),
            'summary': (snippet.strip() or path)[:240],
            'reference': f'zoekt:{service.bundle_id}:{payload}'}


def _public_semantic(service: ZoektService, row: dict) -> dict:
    path = row['path']
    payload = base64.urlsafe_b64encode(json.dumps(['hrp', path], ensure_ascii=False,
                                                separators=(',', ':')).encode()).decode().rstrip('=')
    parts = PurePosixPath(path).parts
    return {'module': row.get('module') or (parts[1] if len(parts) > 2 else None),
            'name': path, 'path': path, 'models': [], 'knowledge_type': 'source',
            'fact_type': 'source_text', 'namespace': 'hrp', 'symbol': PurePosixPath(path).name,
            'line': row.get('line'), 'line_end': row.get('line_end'),
            'snippet': row.get('snippet'), 'summary': row.get('summary') or path,
            'semantic_score': row.get('semantic_score'),
            'reference': f'zoekt:{service.bundle_id}:{payload}'}


_LIVE_ALLOWED_SUFFIXES = {'.py', '.xml', '.js', '.json', '.csv', '.ts', '.tsx', '.jsx', '.vue', '.md'}
_LIVE_MAX_BYTES = 2 * 1024 * 1024


def _live_scan_sources(query: str, module: str | None, limit: int) -> list[dict[str, Any]]:
    """显式授权源码根目录的只读兜底扫描；未配置时完全禁用。"""
    configured = os.environ.get('DY_HRP_SOURCE_ROOT', '').strip()
    if not configured:
        return []
    root = Path(configured).expanduser().resolve()
    if not root.is_dir():
        return []
    terms = [term.casefold() for term in _question_terms(query, limit=None)]
    terms += [term.casefold() for term in re.findall(r'[A-Za-z_][A-Za-z0-9_.-]{2,}', query)]
    terms += [phrase.casefold() for phrase in _translation_phrases(query)]
    terms = list(dict.fromkeys(terms)) or [query.casefold()]
    candidates = []
    for path in root.rglob('*'):
        if path.is_symlink() or not path.is_file() or path.suffix.lower() not in _LIVE_ALLOWED_SUFFIXES:
            continue
        try:
            if not path.resolve().is_relative_to(root):
                continue
        except OSError:
            continue
        relative = path.relative_to(root).as_posix()
        parts = relative.split('/')
        if module and module not in parts:
            continue
        try:
            if path.stat().st_size > _LIVE_MAX_BYTES:
                continue
            content = path.read_text(encoding='utf-8')
        except (OSError, UnicodeDecodeError):
            continue
        lowered = content.casefold()
        matched = [term for term in terms if term in lowered]
        if not matched:
            continue
        score = sum(len(term) for term in matched)
        digest = hashlib.sha256(content.encode('utf-8')).hexdigest()
        candidates.append((score, relative, path, content, matched, digest))
    candidates.sort(key=lambda item: (-item[0], item[1]))
    rows = []
    for score, relative, path, content, matched, digest in candidates[:limit]:
        lines = content.splitlines(keepends=True)
        line = next((i + 1 for i, value in enumerate(lines)
                     if any(term in value.casefold() for term in matched)), 1)
        payload = base64.urlsafe_b64encode(json.dumps(relative, ensure_ascii=False).encode()).decode().rstrip('=')
        rows.append({'module': module, 'name': relative, 'path': relative,
                     'knowledge_type': 'source', 'fact_type': 'source_text',
                     'namespace': 'hrp', 'symbol': path.name, 'line': line,
                     'line_end': min(len(lines), line + 59),
                     'snippet': ''.join(lines[max(0, line - 1):min(len(lines), line + 59)]),
                     'summary': relative, 'reference': f'live:{digest}:{payload}',
                     'source_mode': 'live_scan', 'source_root_sha256': hashlib.sha256(
                         str(root).encode()).hexdigest(), 'sha256': digest,
                     'live_match_terms': matched, 'live_score': score})
    return rows


def _rank_sources(service, rows, terms):
    """仅重排有限候选；综合所有命中行，保留 Zoekt 同分顺序。"""
    terms = [term.lower() for term in terms]

    def text(line):
        return base64.b64decode(line.get('Line') or '').decode('utf-8')

    def score(row):
        path = row['FileName'].lower()
        content = path + ' ' + ' '.join(text(line) for line in row.get('LineMatches') or []).lower()
        return ('/i18n/' not in path and not path.endswith(('.po', '.pot')),
                sum(term in content for term in terms),
                path.endswith(('.py', '.xml', '.js')))

    sources = []
    for row in sorted(rows, key=score, reverse=True):
        lines = row.get('LineMatches') or []
        if lines:
            best = max(lines, key=lambda line: sum(term in text(line).lower() for term in terms))
            row = row | {'LineMatches': [best]}
        sources.append(_public_source(service, row))
    return sources


def module_info(module: str) -> dict[str, Any]:
    if not isinstance(module, str) or not re.fullmatch(r'[A-Za-z0-9_]+', module):
        raise ValueError('module 必须是模块技术名')
    service = _source_service()
    result = _query_result(service, 'file:' + _quote('(^|/)' + _literal(module) + '/__manifest__\\.py$'), 10)
    if result.get('FilesSkipped') or result.get('ShardsSkipped'):
        raise ValueError('模块源码检索不完整，不能确认模块是否存在，请重试')
    references = [_public_source(service, row) for row in result.get('Files') or []]
    info = MODULES.get(module)
    response = {'found': bool(info or references), 'module': module, 'references': references,
                'coverage': _coverage(service), 'version_match': 'not_checked',
                'odoo_version': 'unknown', 'limitations': LIMITATIONS,
                'semantic_indexing': False, 'indexed_models': None, 'declared_dependencies': None,
                'indexed_versions': None, 'indexed_odoo_versions': None}
    if info:
        response.update(info)
        response.update(fact_type='curated_interpretation', summary_odoo_version='12.0',
                        interpretation_fields=list(info))
        if 'source_repo' not in info:
            response['source'] = 'Odoo 12 标准模块概念摘要'
            response.update(odoo_version='12.0', odoo_version_scope='summary')
    elif references:
        response.update(name=module, models=[], depends=[], fact_type='source_text')
    else:
        response['available'] = sorted(MODULES)
    return response


def _question_terms(query, *, limit=12):
    if (not re.search(r'[\u4e00-\u9fff]', query)
            or (not re.search(r'问[：:]|如何|哪些|是否|什么|怎么|怎样|[？?]', query)
                and not re.fullmatch(r'[\u4e00-\u9fffA-Za-z0-9\s，。！、；：（）“”‘’,!;()\-]+', query))):
        return []
    import jieba
    jieba.setLogLevel(40)
    stop = {'如何', '哪些', '是否', '什么', '怎么', '进行', '设置', '公司', '各', '的', '和', '与',
            '需要', '目前', '现在', '是否有', '使用', '管理', '相关', '支持', '可以', '通过', '以及'}
    return list(dict.fromkeys(word.strip() for word in jieba.cut(query, HMM=True)
                             if len(word.strip()) >= 2 and word not in stop
                             and re.search(r'[\w\u4e00-\u9fff]', word)))[:limit]


def _translation_phrases(query):
    """在整段问题中取连续中文短语；不维护业务词表。"""
    if not re.search(r'[\u4e00-\u9fff]', query):
        return []
    import jieba
    jieba.setLogLevel(40)
    tokens = list(jieba.tokenize(query))
    phrases = []
    for start in range(len(tokens)):
        for width in (1, 2, 3):
            run = tokens[start:start + width]
            if len(run) != width or any(a[2] != b[1] for a, b in zip(run, run[1:])):
                continue
            phrase = ''.join(word for word, _, _ in run)
            if 4 <= len(phrase) <= 16 and re.fullmatch(r'[\u4e00-\u9fff]+', phrase):
                phrases.append(phrase)
    phrases = list(dict.fromkeys(phrases))
    if len(phrases) > 32:
        phrases = [phrases[i * (len(phrases) - 1) // 31] for i in range(32)]
    return phrases


def _translation_aliases(query, catalogs):
    """只接受原问题中实际出现的完整译名；忽略模糊、复数及损坏条目。"""
    aliases = []
    for catalog in catalogs:
        for entry in re.split(r'\n\s*\n', catalog):
            if re.search(r'^#,.*\bfuzzy\b|^msgid_plural\b', entry, re.M):
                continue
            fields, current = {}, None
            try:
                for line in entry.splitlines():
                    match = re.match(r'^(msgid|msgstr) (".*")$', line)
                    if match:
                        current = match[1]
                        fields[current] = json.loads(match[2])
                    elif line.startswith('"') and current:
                        fields[current] += json.loads(line)
                label, alias = fields.get('msgstr', ''), fields.get('msgid', '')
                if (4 <= len(label) <= 64 and label in query
                        and re.search(r'[\u4e00-\u9fff]', label)
                        and re.fullmatch(r'[A-Za-z][A-Za-z0-9 _.\-]{1,79}', alias)):
                    aliases.append((label, alias))
            except (ValueError, TypeError):
                continue
    return sorted(set(aliases), key=lambda pair: (-len(pair[0]), pair[0],
                                                 pair[1].casefold(), pair[1]))[:8]


def _translated_sources(service, query, module):
    phrases = _translation_phrases(query)
    if not phrases:
        return [], []
    scope = ' file:' + _quote('(^|/)' + _literal(module) + '/') if module else ''
    expression = '(' + ' or '.join(_quote(_literal(p)) for p in phrases) + ')'
    catalogs = _query_result(service, expression + ' file:"/i18n/.*\\.po$"' + scope, 4, whole=True)
    aliases = _translation_aliases(query, [
        base64.b64decode(row.get('Content') or '').decode('utf-8')
        for row in catalogs.get('Files') or []])
    if not aliases:
        return [], []
    patterns = ['[_. \\-]+'.join(_literal(word) for word in re.findall(r'[A-Za-z0-9]+', alias))
                for _, alias in aliases]
    expression = '(' + ' or '.join(_quote(p) for p in patterns) + ')'
    raw = _query_result(service, expression + ' -file:"/i18n/"' + scope, 100)
    terms = [term for pair in aliases for term in pair]
    # 同分时按路径稳定打破平局，仅影响扩展路，不改默认字面排名。
    candidates = sorted(raw.get('Files') or [], key=lambda row: row['FileName'])
    rows = _rank_sources(service, candidates, terms)
    # 译名与文件名相符时提高优先级，不代表已验证定义或依赖关系。
    normalized = lambda text: ' '.join(re.findall(r'[a-z0-9]+', text.lower()))
    rows.sort(key=lambda row: any(normalized(alias) in normalized(PurePosixPath(row['path']).stem)
                                 for _, alias in aliases), reverse=True)
    return rows, [{'label': label, 'alias': alias} for label, alias in aliases]


def _document_references(query, rows):
    """只取命中片段内与问题相关的路径，不读取整份导航文档。"""
    terms = list(dict.fromkeys(_question_terms(query) + _translation_phrases(query)))
    terms = [term.casefold() for term in terms]
    if not terms:
        return []
    path_pattern = r'(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.(?:py|xml|js|json|csv|ts|tsx|jsx|vue)'
    markup = r'`(' + path_pattern + r')`|\[[^\]\n]*\]\((' + path_pattern + r')\)'
    candidates = {}
    documents = [row for row in rows if row['path'].endswith('.md')][:3]
    for rank, row in enumerate(documents):
        repository = row['path'].split('/')[0]
        lines = (row.get('snippet') or row.get('summary') or '').splitlines()
        for index, line in enumerate(lines):
            links = list(re.finditer(markup, line))
            for position, match in enumerate(links):
                # 多引用行只接受各自后随描述；共享前缀不能证明每个文件都相关。
                context = line if len(links) == 1 else line[match.start():
                    links[position + 1].start() if position + 1 < len(links) else len(line)]
                if len(links) == 1:
                    for following in lines[index + 1:index + 3]:
                        if re.search(markup, following) or re.match(r'\s*#', following):
                            break
                        context += '\n' + following
                matched = [term for term in terms if term in context.casefold()]
                if len(matched) < 2 and not any(len(term) >= 4 for term in matched):
                    continue
                path = match[1] or match[2]
                if any(part in {'.', '..'} for part in path.split('/')):
                    continue
                key = repository, path
                priority = (-sum(map(len, matched)), rank, repository, path)
                candidates[key] = min(candidates.get(key, priority), priority)
    return [key for key in sorted(candidates, key=candidates.get)[:6]]


def _bounded_snippet(lines, start, stop, maximum, kind):
    end = min(start + maximum, stop)
    text = ''.join(lines[start:end])
    snippet = text.encode('utf-8')[:4096].decode('utf-8', errors='ignore')
    return {'snippet': snippet, 'line': start + 1,
            'line_end': start + len(snippet.splitlines(keepends=True)),
            'snippet_kind': kind, 'snippet_truncated': end < stop or snippet != text}


def _referenced_snippet(path, lines, query, terms):
    """只解析源码结构，保留连续原文及真实行号；不执行或导入源码。"""
    nonempty = [i for i, line in enumerate(lines) if line.strip()]
    if not nonempty:
        return None
    start = max(nonempty, key=lambda i: (sum(term in lines[i].casefold() for term in terms),
                bool(re.match(r'\s*_name\s*=', lines[i])), -i))
    stop, maximum, kind = len(lines), 20, 'text_fallback'
    if path.endswith('.py'):
        try:
            tree = ast.parse(''.join(lines))
        except (SyntaxError, ValueError):
            tree = None
        if tree is not None:
            functions = [node for node in ast.walk(tree)
                         if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
            classes = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]
            identifiers = set(re.findall(r'[A-Za-z_][A-Za-z0-9_]*', query))
            explicit = [node for node in functions if node.name in identifiers]
            models = [node for node in classes if any(
                isinstance(child, ast.Assign) and any(
                    isinstance(target, ast.Name) and target.id == '_name' for target in child.targets)
                for child in node.body)]
            candidates = explicit or models or classes or functions

            def declaration_start(node):
                return min([node.lineno, *(d.lineno for d in node.decorator_list)]) - 1

            def score(node):
                # 类内字段和注释参与相关性，方法体碰词不能冒充模型定义。
                excluded = {i for child in ast.walk(node)
                            if child is not node and isinstance(node, ast.ClassDef) and isinstance(
                                child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                            for i in range(declaration_start(child), child.end_lineno)}
                text = ''.join(lines[i] for i in range(declaration_start(node), node.end_lineno)
                               if i not in excluded).casefold()
                return sum(term in text for term in terms), -node.lineno

            if candidates:
                node = max(candidates, key=score)
                start, stop, maximum = declaration_start(node), node.end_lineno, 60
                kind = 'python_class' if isinstance(node, ast.ClassDef) else 'python_function'
    return _bounded_snippet(lines, start, stop, maximum, kind)


def _referenced_sources(service, query, module, rows):
    """同仓库内唯一解析引用；返回目标源码原文，不把文档描述当源码。"""
    scope = ' file:' + _quote('(^|/)' + _literal(module) + '/') if module else ''
    terms = [term.casefold() for term in _question_terms(query)]
    sources, seen = [], set()
    for repository, reference in _document_references(query, rows):
        expression = ('file:' + _quote('^' + _literal(repository) + '/')
                      + ' file:' + _quote('(^|/)' + _literal(reference) + '$') + scope)
        found = _query_result(service, expression, 2)
        if (found.get('FileCount') != 1 or found.get('FilesSkipped') or found.get('ShardsSkipped')
                or len(found.get('Files') or []) != 1):
            continue
        path = found['Files'][0]['FileName']
        if path in seen:
            continue
        seen.add(path)
        content = _query_result(service, 'file:' + _quote('^' + _literal(path) + '$') + scope, 2, whole=True)
        files = content.get('Files') or []
        if (content.get('FilesSkipped') or content.get('ShardsSkipped')
                or len(files) != 1 or files[0]['FileName'] != path):
            continue
        lines = base64.b64decode(files[0].get('Content') or '').decode('utf-8').splitlines(keepends=True)
        snippet = _referenced_snippet(path, lines, query, terms)
        if snippet is None:
            continue
        source = _public_source(service, {'FileName': path, 'LineMatches': [{
            'Line': base64.b64encode(lines[snippet['line'] - 1].encode()).decode(),
            'LineNumber': snippet['line']}]})
        sources.append(source | snippet)
    return sources


def _model_references(rows, *, limit=12, seen=()):
    """仅识别实际命中Python片段中的静态引用；注释、字符串及动态名称不追踪。"""
    seen, references = set(seen), []
    visible = []
    for row in rows[:10]:
        visible.append(row)
        visible.extend(row | {'snippet': section['snippet'], 'line': section['line']}
                       for section in row.get('snippet_sections', []))
    for row in visible:
        if not row.get('path', '').endswith('.py'):
            continue
        # 去缩进只用于分词，兼容从语句中间开始的片段；不改返回的源码原文。
        text = '\n'.join(line.lstrip() for line in (
            row.get('snippet') or row.get('summary') or '').splitlines())
        for attempt in range(2):
            tokens = []
            try:
                for token in tokenize.generate_tokens(io.StringIO(text).readline):
                    if token.type in (tokenize.NAME, tokenize.OP, tokenize.STRING):
                        tokens.append(token.string)
                break
            except tokenize.TokenError as exc:
                # 索引片段首行可能从单引号中间开始；只丢弃该残行重试一次。
                # 未闭合多行说明不能按代码重试，避免追踪文档字符串里的示例。
                if (attempt == 0 and exc.args[1][0] == 1
                        and str(exc.args[0]).startswith('unterminated string literal')):
                    text = text.partition('\n')[2]
                    continue
                break
            except IndentationError:
                break
        for index, token in enumerate(tokens):
            prefix = tokens[max(0, index - 4):index]
            is_env = prefix[-2:] == ['env', '['] and tokens[index + 1:index + 2] == [']']
            is_field = prefix[-2:] == ['comodel_name', '='] or (
                len(prefix) == 4 and prefix[:2] == ['fields', '.']
                and prefix[2] in {'Many2one', 'One2many', 'Many2many'} and prefix[3] == '(')
            is_field = is_field and tokens[index + 1:index + 2] in ([','], [')'])
            if not (is_env or is_field):
                continue
            try:
                model = ast.literal_eval(token)
            except (SyntaxError, ValueError):
                continue
            if not isinstance(model, str) or len(model) > 128 or not re.fullmatch(
                    r'[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+', model):
                continue
            key = row['path'].split('/')[0], model
            if key not in seen:
                seen.add(key)
                references.append((row, model))
                if len(references) == limit:
                    return references
    return references


def _matching_relation_terms(text, terms):
    text = text.casefold()
    normalized = ' ' + re.sub(r'[_\W]+', ' ', text) + ' '
    matched = [term for term in terms if (term in text if re.search(r'[\u4e00-\u9fff]', term)
               else ' ' + re.sub(r'[_\W]+', ' ', term) + ' ' in normalized)]
    # 一个普通双字词不足以支持第二跳；英文技术名和索引翻译别名仍可独立命中。
    meaningful = [term for term in matched if not any(term != other and term in other for other in matched)]
    accepted = len(meaningful) >= 2 or any(
        re.search(r'[A-Za-z_]', term) or re.search(r'[\u4e00-\u9fff]{4,}', term) for term in matched)
    return matched, sum(map(len, meaningful)) if accepted else 0


def _evidence_text(source):
    return '\n'.join([source.get('snippet') or source.get('summary') or '',
                      *(section['snippet'] for section in source.get('snippet_sections', []))])


def _structured_class_snippet(lines, node, terms, method=None):
    """各段均为连续原文；旧片段和附加片段共享 4 KiB 正文预算。"""
    start = min([node.lineno, *(d.lineno for d in node.decorator_list)]) - 1
    legacy = _bounded_snippet(lines, start, node.end_lineno, 60, 'python_class')
    if len(legacy['snippet'].encode()) > 3072:
        end = min(start + 60, node.end_lineno)
        while end > start and len(''.join(lines[start:end]).encode()) > 3072:
            end -= 1
        if end > start:
            legacy = _bounded_snippet(lines, start, node.end_lineno, end - start, 'python_class')
    remaining = 4096 - len(legacy['snippet'].encode())
    sections = []
    declaration_end = min(node.end_lineno, start + 8)
    for child in node.body:
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            declaration_end = min(declaration_end, child.lineno - 1)
            break
    candidates = [(start, declaration_end, 'declaration', 0)]
    for child in node.body:
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            kind = 'methods'
        elif isinstance(child, (ast.Assign, ast.AnnAssign)) and isinstance(child.value, ast.Call):
            function = child.value.func
            if not (isinstance(function, ast.Attribute) and isinstance(function.value, ast.Name)
                    and function.value.id == 'fields'):
                continue
            kind = 'fields'
        else:
            continue
        child_start = min([child.lineno, *(d.lineno for d in getattr(child, 'decorator_list', []))]) - 1
        _, score = _matching_relation_terms(''.join(lines[child_start:child.end_lineno]), terms)
        if score or child is method:
            priority = score + (10000 if child is method else 0)
            candidates.append((child_start, child.end_lineno, kind, priority))
            if kind == 'methods' and child.end_lineno > child_start + 24:
                prefix_score = _matching_relation_terms(''.join(lines[child_start:child_start + 24]), terms)[1]
                if not prefix_score:
                    anchor = max(range(child_start + 24, child.end_lineno), key=lambda i:
                                 sum(map(len, _matching_relation_terms(lines[i], terms)[0])))
                    if _matching_relation_terms(lines[anchor], terms)[0]:
                        candidates.append((max(child_start + 24, anchor - 2), child.end_lineno,
                                           'related_context', priority - .5))
    candidates = candidates[:1] + sorted(candidates[1:], key=lambda row: (-row[3], row[0]))[:2]
    for begin, stop, kind, _ in candidates:
        end = min(stop, begin + 24)
        while end > begin and len(''.join(lines[begin:end]).encode()) > remaining:
            end -= 1
        if end <= begin:
            continue
        snippet = ''.join(lines[begin:end])
        sections.append({'kind': kind, 'snippet': snippet, 'line': begin + 1,
                         'line_end': end, 'truncated': end < stop})
        remaining -= len(snippet.encode())
    return legacy | {'snippet_sections': sections}


def _static_model_attributes(node):
    attributes = {}
    for child in node.body:
        targets = child.targets if isinstance(child, ast.Assign) else [child.target] if isinstance(child, ast.AnnAssign) else []
        names = [target.id for target in targets if isinstance(target, ast.Name) and target.id in {'_name', '_inherit'}]
        if not names:
            continue
        try:
            value = ast.literal_eval(child.value)
        except (ValueError, SyntaxError):
            value = None
        attributes.update(dict.fromkeys(names, value))
    return attributes


def _model_definition_source(service, scope, origin, model, terms=()):
    """只返回同仓库、指定模块内的唯一直接声明，不执行源码。"""
    repository = origin['path'].split('/')[0]
    pattern = r'\b_name\s*=\s*[\x27\x22]' + _literal(model) + r'[\x27\x22]'
    expression = ('file:' + _quote('^' + _literal(repository) + '/')
                  + ' file:' + _quote(r'\.py$') + scope + ' ' + _quote(pattern))
    raw = _query_result(service, expression, 2, whole=True)
    files = raw.get('Files') or []
    if (raw.get('FileCount') != 1 or raw.get('FilesSkipped') or raw.get('ShardsSkipped')
            or len(files) != 1):
        return None
    text = base64.b64decode(files[0].get('Content') or '').decode('utf-8')
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    definitions = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)
                   and _static_model_attributes(node).get('_name') == model]
    if len(definitions) != 1:
        return None
    node = definitions[0]
    lines = text.splitlines(keepends=True)
    start = min([node.lineno, *(d.lineno for d in node.decorator_list)]) - 1
    source = _public_source(service, {'FileName': files[0]['FileName'], 'LineMatches': [{
        'Line': base64.b64encode(lines[start].encode()).decode(), 'LineNumber': start + 1}]})
    return source | _structured_class_snippet(lines, node, terms) | {
        'relation_kind': 'model_definition', 'symbol': node.name,
        'model_reference': model, 'origin_path': origin['path'],
        'origin_reference': origin['reference'], 'origin_line': origin.get('line')}


def _inherit_extension_sources(service, scope, origin, model, terms, *, method_name=None):
    """静态继承只说明扩展关系；多个候选分别标记，不能推断加载顺序。"""
    repository = origin['path'].split('/')[0]
    pattern = (r'\bdef\s+' + _literal(method_name) + r'\s*\(' if method_name else
               r'[\x27\x22]' + _literal(model) + r'[\x27\x22]')
    expression = ('file:' + _quote('^' + _literal(repository) + '/')
                  + ' file:' + _quote(r'\.py$') + scope + ' ' + _quote(r'\b_inherit\s*=')
                  + ' ' + _quote(pattern))
    raw = _query_result(service, expression, 13, whole=True)
    files = raw.get('Files') or []
    if (raw.get('FilesSkipped') or raw.get('ShardsSkipped') or raw.get('FileCount', 0) > 12
            or len(files) > 12):
        return [], True
    sources = []
    for file in files:
        text = base64.b64decode(file.get('Content') or '').decode('utf-8')
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            continue
        lines = text.splitlines(keepends=True)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            attributes = _static_model_attributes(node)
            inherit = attributes.get('_inherit')
            target_model = model
            if method_name:
                inherited = [inherit] if isinstance(inherit, str) else inherit
                if not (isinstance(inherited, (list, tuple)) and len(inherited) == 1
                        and isinstance(inherited[0], str) and re.fullmatch(
                            r'[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+', inherited[0])):
                    continue
                target_model = inherited[0]
            if (inherit != target_model and not (isinstance(inherit, (list, tuple)) and target_model in inherit)
                    or ('_name' in attributes and attributes.get('_name') != target_model)):
                continue
            methods = [child for child in node.body if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))]
            if method_name:
                methods = [child for child in methods if child.name == method_name]
            ranked = [(child, _matching_relation_terms(''.join(lines[child.lineno - 1:child.end_lineno]), terms)[1])
                      for child in methods]
            ranked = sorted((item for item in ranked if item[1]), key=lambda item: (-item[1], item[0].lineno))
            for method, _ in ranked[:2]:
                snippet = _structured_class_snippet(lines, node, terms, method)
                matched, score = _matching_relation_terms(_evidence_text(snippet), terms)
                if not score:
                    continue
                source = _public_source(service, {'FileName': file['FileName'], 'LineMatches': [{
                    'Line': base64.b64encode(lines[node.lineno - 1].encode()).decode(), 'LineNumber': node.lineno}]})
                sources.append(source | snippet | {'relation_kind': 'inherit_extension',
                    'symbol': node.name + '.' + method.name, 'model_reference': target_model,
                    'origin_path': origin['path'], 'origin_reference': origin['reference'],
                    'origin_line': origin.get('line'), 'relation_query_terms': matched, 'relation_score': score,
                    **({'method_reference': method_name, 'relation_basis': 'method_name',
                        'relation_limitations': '仅为实际调用中同名方法的静态扩展线索，无法确认动态接收者绑定或执行顺序。'}
                       if method_name else {'relation_basis': 'model_reference'})})
    for source in sources:
        source['extension_candidates'] = len(sources)
    return sources, False


def _method_references(rows, seen=()):
    seen, references = set(seen), []
    generic_methods = {
        'create', 'write', 'unlink', 'read', 'search', 'browse', 'copy',
        'exists', 'name_get', 'name_search', 'default_get', 'fields_get',
    }
    for row in rows[:10]:
        if not row.get('path', '').endswith('.py'):
            continue
        fragments = [(row.get('snippet') or row.get('summary') or '', row.get('line'))]
        fragments += [(s['snippet'], s['line']) for s in row.get('snippet_sections', [])]
        for snippet, line in fragments:
            normalized_lines = [part.lstrip() + '\n' for part in snippet.splitlines()]
            tokens = []
            try:
                for token in tokenize.generate_tokens(io.StringIO(''.join(normalized_lines)).readline):
                    if token.type not in (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE,
                                          tokenize.INDENT, tokenize.DEDENT, tokenize.ENDMARKER):
                        tokens.append(token)
            except (tokenize.TokenError, IndentationError):
                pass
            for index, token in enumerate(tokens):
                # 只解析完整的简单接收者调用表达式，不把字符串或动态 getattr 当代码。
                prefix = tokens[index:index + 4]
                if (len(prefix) < 4 or token.type != tokenize.NAME or token.string == 'fields'
                        or prefix[1].string != '.' or prefix[2].type != tokenize.NAME
                        or prefix[3].string != '(' or (index and tokens[index - 1].string == '.')):
                    continue
                balance, end = 1, index + 4
                while end < len(tokens) and balance:
                    if tokens[end].string == '(':
                        balance += 1
                    elif tokens[end].string == ')':
                        balance -= 1
                    end += 1
                if balance:
                    continue
                begin_line, begin_column = token.start
                end_line, end_column = tokens[end - 1].end
                expression = ''.join(normalized_lines[begin_line - 1:end_line])
                # 保留原始换行及标点，不能把两个语句的 token 拼成伪调用。
                trailing = len(normalized_lines[end_line - 1]) - end_column
                expression = expression[begin_column:len(expression) - trailing]
                try:
                    node = ast.parse(expression, mode='eval').body
                except (SyntaxError, ValueError):
                    continue
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                    continue
                method = node.func.attr
                if method in generic_methods:
                    continue
                key = row['path'].split('/')[0], method
                if key not in seen:
                    seen.add(key)
                    references.append((row | {'line': line}, method))
                    if len(references) == 13:
                        return references
    return references


def _relation_query_terms(query, expansions):
    # 不沿用字面召回的12词上限，保留完整问题；不另设业务词表。
    terms = [term for sentence in re.split(r'[，。；：？！,;:?!\n]+', query)
             for term in _question_terms(sentence, limit=None)]
    terms += _translation_phrases(query) + re.findall(r'[A-Za-z_][A-Za-z0-9_.-]+', query)
    terms += [row['alias'] for row in expansions]
    return list(dict.fromkeys(term.casefold() for term in terms))


def _declared_model_keys(rows, *, include_inherit=False):
    """仅把主片段内可解析的直接模型声明用于第二跳防回环。"""
    models = set()
    for row in rows[:10]:
        if not row.get('path', '').endswith('.py'):
            continue
        try:
            tree = ast.parse(textwrap.dedent(row.get('snippet') or row.get('summary') or ''))
        except (SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                attributes = _static_model_attributes(node)
                values = [attributes.get('_name')]
                if include_inherit and '_name' not in attributes:
                    inherit = attributes.get('_inherit')
                    values.extend(inherit if isinstance(inherit, (list, tuple)) else [inherit])
                for value in values:
                    if isinstance(value, str) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+', value):
                        models.add((row['path'].split('/')[0], value))
    return models


def _model_definition_sources(service, module, rows, query='', expansions=()):
    """有限两跳补充声明；第二跳按实际返回片段的词面关联筛选，不改主排名。"""
    scope = ' file:' + _quote('(^|/)' + _literal(module) + '/') if module else ''
    sources, seen, truncated = [], set(), False
    extension_seen = set()
    method_seen = set()
    displayed_symbols = set()
    for row in rows:
        try:
            tree = ast.parse(textwrap.dedent(row.get('snippet') or row.get('summary') or ''))
        except (SyntaxError, ValueError):
            continue
        displayed_symbols.update((row.get('path'), node.name + '.' + method.name)
            for node in ast.walk(tree) if isinstance(node, ast.ClassDef)
            for method in node.body if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)))
    terms = _relation_query_terms(query, expansions)
    frontier = rows
    for depth, maximum in ((1, 6), (2, 2)):
        if depth == 2:
            seen.update(_declared_model_keys(rows))
        references = _model_references(frontier, limit=13, seen=seen)
        truncated |= len(references) > 12
        candidates, lookups = [], 0
        model_lookup_budget = 16
        for index, (origin, model) in enumerate(references[:12]):
            if lookups >= model_lookup_budget:
                truncated = True
                break
            seen.add((origin['path'].split('/')[0], model))
            lookups += 1
            source = _model_definition_source(service, scope, origin, model, terms)
            if source is None:
                continue
            chain = origin.get('reference_chain') or [{
                'path': origin['path'], 'reference': origin['reference'], 'line': origin.get('line')}]
            source.update(relation_depth=depth, reference_chain=chain + [{
                'path': source['path'], 'reference': source['reference'],
                'line': source['line'], 'model_reference': model}])
            if depth == 2:
                matched, score = _matching_relation_terms(_evidence_text(source), terms)
                if not score:
                    continue
                source['relation_query_terms'] = matched
                source['relation_score'] = score
            candidates.append(source)
            if depth == 1 and len(candidates) == maximum:
                truncated |= index + 1 < len(references)
                break
        # 定义始终优先；扩展只使用本深度剩余查询预算，不挤掉既有第一跳。
        extension_origins = list(references[:12])
        for origin in frontier[:10]:
            for repository, model in sorted(_declared_model_keys([origin], include_inherit=True)):
                extension_origins.append((origin, model))
        for origin, model in extension_origins:
            key = origin['path'].split('/')[0], model
            if key in extension_seen:
                continue
            if lookups >= model_lookup_budget or (depth == 1 and len(candidates) >= maximum):
                truncated = True
                break
            extension_seen.add(key)
            lookups += 1
            extensions, incomplete = _inherit_extension_sources(service, scope, origin, model, terms)
            truncated |= incomplete
            for source in extensions:
                identity = source['path'], source['symbol']
                if identity in displayed_symbols:
                    continue
                displayed_symbols.add(identity)
                chain = origin.get('reference_chain') or [{
                    'path': origin['path'], 'reference': origin['reference'], 'line': origin.get('line')}]
                source.update(relation_depth=depth, reference_chain=chain + [{
                    'path': source['path'], 'reference': source['reference'], 'line': source['line'],
                    'model_reference': model, 'symbol': source['symbol']}])
                candidates.append(source)
        method_lookups = 0
        for origin, method in _method_references(frontier, method_seen):
            if method_lookups >= 8:
                truncated = True
                break
            method_seen.add((origin['path'].split('/')[0], method))
            method_lookups += 1
            lookups += 1
            extensions, incomplete = _inherit_extension_sources(
                service, scope, origin, None, terms if depth == 2 else [method.casefold()], method_name=method)
            truncated |= incomplete
            for source in extensions:
                identity = source['path'], source['symbol']
                if identity in displayed_symbols:
                    continue
                displayed_symbols.add(identity)
                chain = origin.get('reference_chain') or [{
                    'path': origin['path'], 'reference': origin['reference'], 'line': origin.get('line')}]
                source.update(relation_depth=depth, reference_chain=chain + [{
                    'path': source['path'], 'reference': source['reference'], 'line': source['line'],
                    'model_reference': source['model_reference'], 'symbol': source['symbol']}])
                candidates.append(source)
        if depth == 2:
            candidates.sort(key=lambda row: -row['relation_score'])
        truncated |= len(candidates) > maximum
        frontier = candidates[:maximum]
        sources.extend(frontier)
    # 只报告尚有静态引用，不查第三跳，也不声称其目标一定存在或相关。
    truncated |= bool(_model_references(frontier, limit=1, seen=seen))
    return sources, truncated


def _inspection_hints(rows):
    """仅从已展示且可解析的 AST 生成只读核验入口，不访问 Odoo。"""
    hints = {}
    for row in rows:
        if not row.get('path', '').endswith('.py'):
            continue
        fragments = [row.get('snippet') or row.get('summary') or '']
        # 方法体上下文可能含局部字段对象或嵌套函数，不能视为类直属声明。
        fragments += [s['snippet'] for s in row.get('snippet_sections', [])
                      if s['kind'] != 'related_context']
        trees = []
        for fragment in fragments:
            try:
                trees.append(ast.parse(textwrap.dedent(fragment)))
            except (SyntaxError, ValueError):
                continue
        models = set()
        for tree in trees:
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef):
                    attributes = _static_model_attributes(node)
                    value = attributes.get('_name') if '_name' in attributes else attributes.get('_inherit')
                    models.update([value] if isinstance(value, str) else
                                  [v for v in value if isinstance(v, str)] if isinstance(value, (list, tuple)) else [])
        # 一个截取片段含多个声明时不猜字段所属模型，回读后再核验。
        if len(models) != 1:
            continue
        for model in sorted(models):
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+', model):
                continue
            key = row.get('module'), model
            if key not in hints and len(hints) >= 12:
                continue
            hint = hints.setdefault(key, {'model': model, 'module': row.get('module'),
                'fields': [], 'methods': [], 'sources': [], 'suggested_tools': [
                    'dy_odoo_model_fields', 'dy_odoo_record_search_read', 'dy_odoo_record_read'],
                'limitations': '仅为已展示源码的静态线索，须只读核验线上模型、权限及配置；不代表安装状态或执行顺序。'})
            declarations = []
            for tree in trees:
                for node in tree.body:
                    if isinstance(node, ast.ClassDef):
                        attributes = _static_model_attributes(node)
                        value = attributes.get('_name') if '_name' in attributes else attributes.get('_inherit')
                        if value == model or value == [model] or value == (model,):
                            declarations.extend(node.body)
                    elif row.get('model_reference') == model:
                        # 独立字段/方法段由同条证据的已展示模型声明限定归属。
                        declarations.append(node)
            for node in declarations:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name not in hint['methods']:
                    hint['methods'].append(node.name)
                if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                    func = node.value.func
                    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == 'fields':
                        for target in node.targets:
                            if isinstance(target, ast.Name) and target.id not in hint['fields']:
                                hint['fields'].append(target.id)
            evidence = {'reference': row['reference'], 'path': row['path'], 'line': row.get('line'),
                        'section_lines': [s['line'] for s in row.get('snippet_sections', [])]}
            if evidence not in hint['sources']:
                hint['sources'].append(evidence)
    return list(hints.values())


def search(query: str, module: str | None = None, model: str | None = None,
           knowledge_type: str | None = None, limit: int = 20,
           retrieval_mode: str = 'hybrid', context: str | None = None,
           config_path: str | None = None) -> dict[str, Any]:
    if not isinstance(query, str) or not query.strip() or len(query) > 1024:
        raise ValueError('query 必须为 1 到 1024 字符的非空文本')
    if module is not None and (not isinstance(module, str) or not re.fullmatch(r'[A-Za-z0-9_]+', module)):
        raise ValueError('module 必须是模块技术名')
    if model is not None or knowledge_type not in (None, 'source', 'summary'):
        raise ValueError('不再支持模型/字段等语义过滤；请将技术名作为 query，knowledge_type 仅支持 source 或 summary')
    if retrieval_mode not in ('lexical', 'hybrid'):
        raise ValueError('retrieval_mode 仅支持 lexical 或 hybrid')
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError('limit 必须是 1 到 50 的整数')
    query = query.strip()
    if context is not None and (not isinstance(context, str) or not context.strip() or len(context) > 512):
        raise ValueError('context 必须为 1 到 512 字符的非空文本')
    if config_path is not None and (not isinstance(config_path, str) or not config_path.strip() or len(config_path) > 512):
        raise ValueError('config_path 必须为 1 到 512 字符的非空文本')
    display_query = query
    retrieval_parts = [query]
    if context:
        retrieval_parts.append(context.strip())
    if config_path:
        retrieval_parts.append(config_path.strip())
    retrieval_query = '\n'.join(retrieval_parts)
    query = retrieval_query
    results = []
    terms, strategy = [query], 'literal'
    relaxed = False
    source_count = 0
    if knowledge_type != 'source':
        for key, info in MODULES.items():
            haystack = ' '.join([key, info['name'], *info['aliases'], *info['models']]).lower()
            if query.lower() in haystack and (module is None or module == key):
                results.append({'module': key, 'name': info['name'], 'models': info['models'],
                                'knowledge_type': 'summary', 'fact_type': 'curated_interpretation',
                                'reference': f'summary:{key}', 'summary': info['workflow'][:240],
                                'symbol': key, 'namespace': 'hrp' if 'source_repo' in info else 'standard_concept'})
    literal_summary_count = len(results)
    total, known = len(results), True
    coverage = {'backend': 'curated_summary', 'status': 'summary_only', 'limitations': LIMITATIONS}
    if knowledge_type != 'summary':
        service = _source_service()
        expression = _quote(_literal(query))
        if module is not None:
            expression += ' file:' + _quote('(^|/)' + _literal(module) + '/')
        raw = _query_result(service, expression, min(200, limit * 6 + 1))
        coverage = _coverage(service)
        total += raw.get('FileCount', 0)
        known = not (raw.get('FilesSkipped') or raw.get('ShardsSkipped'))
        source_count = raw.get('FileCount', 0)
        results.extend(_rank_sources(service, raw.get('Files') or [], terms))
    fallback = _question_terms(query) if known and (
        not results or (knowledge_type != 'summary' and not source_count)) else []
    if fallback:
        terms, strategy = fallback, 'keywords'
        literal_summary_count = len(results)
        if knowledge_type != 'source':
            for key, info in MODULES.items():
                haystack = ' '.join([key, info['name'], *info['aliases'], *info['models']]).lower()
                if (module is None or module == key) and any(term.lower() in haystack for term in terms) and not any(
                        row['reference'] == f'summary:{key}' for row in results):
                    results.append({'module': key, 'name': info['name'], 'models': info['models'],
                                    'knowledge_type': 'summary', 'fact_type': 'curated_interpretation',
                                    'reference': f'summary:{key}', 'summary': info['workflow'][:240],
                                    'symbol': key, 'namespace': 'hrp' if 'source_repo' in info else 'standard_concept'})
        total = len(results)
        if knowledge_type != 'summary':
            expression = '(' + ' '.join(_quote(_literal(term)) for term in terms) + ')'
            if module is not None:
                expression += ' file:' + _quote('(^|/)' + _literal(module) + '/')
            raw = _query_result(service, expression, min(200, limit * 6 + 1))
            if len(terms) > 1 and not raw.get('FileCount') and not (
                    raw.get('FilesSkipped') or raw.get('ShardsSkipped')):
                relaxed = True
                expression = '(' + ' or '.join(_quote(_literal(term)) for term in terms) + ')'
                if module is not None:
                    expression += ' file:' + _quote('(^|/)' + _literal(module) + '/')
                raw = _query_result(service, expression, min(200, limit * 6 + 1))
            total += raw.get('FileCount', 0)
            known = not (raw.get('FilesSkipped') or raw.get('ShardsSkipped'))
            # 关键词泛匹配的摘要置于源码之后；原始短语直接命中的摘要保留。
            results = (results[:literal_summary_count]
                       + _rank_sources(service, raw.get('Files') or [], terms)
                       + results[literal_summary_count:])
    query_expansions = []
    semantic_status = {'status': 'skipped', 'reason': '仅摘要或字面模式'}
    if retrieval_mode == 'hybrid' and knowledge_type != 'summary':
        expanded_rows, query_expansions = _translated_sources(service, query, module)
        semantic_status = {'status': 'degraded', 'reason': '未执行'}
        try:
            semantic_index = _semantic_service()
            windows = semantic_index.query_windows(query)
            semantic_rows = []
            for window in windows:
                semantic_rows.extend(semantic_index.search(window, module=module, limit=100))
            # 多窗口只保留每个文件最高分，避免同一文件占满候选。
            best_by_path = {}
            for row in semantic_rows:
                if row['path'] not in best_by_path or row.get('semantic_score', -1) > best_by_path[row['path']].get('semantic_score', -1):
                    best_by_path[row['path']] = row
            semantic_rows = sorted(best_by_path.values(), key=lambda row: (-row.get('semantic_score', -1), row['path']))[:100]
            semantic_rows = [_public_semantic(service, row) for row in semantic_rows]
            lexical_rows = [row for row in results if row.get('knowledge_type') == 'source'][:100]
            if expanded_rows:
                original_rows = {row['path']: row for row in lexical_rows}
                # 两路均为字面命中，不能套用语义片段的字段覆盖而拆散摘要和行号。
                lexical_rows = [original_rows.get(row['path'], row)
                                for row in rrf_merge(lexical_rows, expanded_rows, 100)]
            direct_summaries = [row for row in results[:literal_summary_count] if row.get('knowledge_type') == 'summary']
            broad_summaries = [row for row in results[literal_summary_count:] if row.get('knowledge_type') == 'summary']
            merged = rrf_merge(lexical_rows, semantic_rows, limit)
            results = direct_summaries + merged + broad_summaries
            semantic_status = {'status': 'ok', 'reason': None, 'vector_count': len(semantic_rows),
                'index_coverage': semantic_index.metadata.get('coverage', 'unknown'),
                'model': semantic_index.metadata.get('model_name')}
        except SemanticUnavailable as exc:
            semantic_status = {'status': 'degraded', 'reason': str(exc)}
        except Exception as exc:
            semantic_status = {'status': 'degraded', 'reason': f'语义检索失败：{type(exc).__name__}'}
        if semantic_status['status'] == 'ok':
            referenced_rows = _referenced_sources(service, query, module, merged)
            if referenced_rows:
                # 引用属于字面线索，不能在最终混合排名上另加一票。
                evidence = {row['path']: row for row in referenced_rows}
                original = {row['path']: row for row in lexical_rows}
                lexical_rows = [evidence.get(row['path'], original.get(row['path'], row))
                                for row in rrf_merge(lexical_rows, referenced_rows, 100)]
                merged = rrf_merge(lexical_rows, semantic_rows, limit)
                # 整行替换证据，避免新片段带上旧向量分数或摘要。
                merged = [evidence.get(row['path'], row)
                          for row in merged]
                results = direct_summaries + merged + broad_summaries
        total = None
        known = False
    if knowledge_type != 'summary' and retrieval_mode in ('lexical', 'hybrid'):
        live_rows = _live_scan_sources(query, module, min(20, limit * 2))
        if live_rows and len(results) < limit:
            existing = {row.get('path'): row for row in results if row.get('path')}
            for row in live_rows:
                existing.setdefault(row['path'], row)
            results = list(existing.values())
            response_live_mode = 'live_scan'
        else:
            response_live_mode = None
    else:
        response_live_mode = None
    results = results[:limit]
    truncated = not known or total > len(results) if total is not None else True
    response = {'query': display_query, 'results': results, 'count': len(results), 'total_known': known,
                'total_count': total if known else None, 'truncated': truncated,
                'coverage': coverage, 'limitations': LIMITATIONS,
                'search_strategy': strategy, 'search_terms': terms, 'query_relaxed': relaxed,
                'retrieval_mode': retrieval_mode,
                'actual_retrieval_mode': 'hybrid' if semantic_status['status'] == 'ok' else 'lexical',
                'lexical': {'status': 'skipped' if knowledge_type == 'summary' else 'ok'},
                'semantic': semantic_status}
    if context:
        response['search_context'] = context.strip()
    if config_path:
        response['config_path'] = config_path.strip()
    if response_live_mode:
        response['source_mode'] = response_live_mode
    if query_expansions:
        response['query_expansions'] = query_expansions
    while len(json.dumps(response, ensure_ascii=False).encode()) > 65536 and results:
        results.pop()
        response.update(count=len(results), truncated=True)
    if semantic_status['status'] == 'ok':
        related, related_truncated = _model_definition_sources(service, module, results, query, query_expansions)
        hints = _inspection_hints(results + related)
        if hints:
            response['inspection_hints'] = hints
        if related or related_truncated:
            response.update(related_sources=related, related_sources_truncated=related_truncated)
        if len(json.dumps(response, ensure_ascii=False).encode()) > 65536:
            response.pop('inspection_hints', None)
            # 先删重复展示；支持关联判断的额外原文与该证据一起保留或删除。
            for row in reversed(related):
                row['snippet_sections'] = [s for s in row.get('snippet_sections', [])
                                           if s['snippet'] not in row['snippet']]
        if related or related_truncated:
            while len(json.dumps(response, ensure_ascii=False).encode()) > 65536 and related:
                related.pop()
                response['related_sources_truncated'] = True
            if not related:
                response.pop('related_sources')
                if len(json.dumps(response, ensure_ascii=False).encode()) > 65536:
                    response.pop('related_sources_truncated')
    return response


def read(reference: str, offset: int = 0, limit: int = 4000) -> dict:
    """只通过索引读取完整源码；引用中的名字从不作为本地文件路径打开。"""
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 16000:
        raise ValueError('offset 必须非负，limit 必须为 1 到 16000 的整数')
    if not isinstance(reference, str) or len(reference) > 2048:
        raise ValueError('reference 必须是知识引用')
    stale = {'found': False, 'reference': reference, 'limitations': '引用不存在或索引版本已变化，请重新检索。'}
    if reference.startswith('summary:') and reference[8:] in MODULES:
        content = json.dumps(MODULES[reference[8:]], ensure_ascii=False, indent=2)
        metadata = {'fact_type': 'curated_interpretation', 'namespace': 'summary'}
    elif re.fullmatch(r'src:[0-9a-f]{32}', reference):
        return stale
    elif reference.startswith('live:'):
        try:
            _, digest, payload = reference.split(':', 2)
            if not re.fullmatch(r'[0-9a-f]{64}', digest):
                return stale
            relative = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
            if (not isinstance(relative, str) or not relative or '\x00' in relative or '\\' in relative
                    or PurePosixPath(relative).is_absolute()
                    or any(part in {'', '.', '..'} for part in relative.split('/'))):
                return stale
            root_value = os.environ.get('DY_HRP_SOURCE_ROOT', '').strip()
            root = Path(root_value).expanduser().resolve() if root_value else None
            if not root or not root.is_dir():
                return stale
            current = root
            for part in relative.split('/'):
                current = current / part
                if current.is_symlink():
                    return stale
            path = current.resolve()
            if (root not in path.parents or not path.is_file()
                    or path.suffix.lower() not in _LIVE_ALLOWED_SUFFIXES
                    or path.stat().st_size > _LIVE_MAX_BYTES):
                return stale
            content = path.read_text(encoding='utf-8')
            if hashlib.sha256(content.encode('utf-8')).hexdigest() != digest:
                return stale
            metadata = {'path': relative, 'name': relative, 'source_mode': 'live_scan',
                        'sha256': digest, 'reference': reference, 'knowledge_type': 'source'}
        except (ValueError, TypeError, OSError, UnicodeError):
            return stale
    elif re.fullmatch(r'zoekt:[0-9a-f]{24}:[A-Za-z0-9_-]+', reference):
        _, version, payload = reference.split(':')
        try:
            repo, path = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
            if repo != 'hrp' or not isinstance(path, str) or not path or path.startswith('/') or any(
                    part in {'', '.', '..'} for part in path.split('/')) or '\x00' in path:
                raise ValueError('无效源码引用')
        except (ValueError, TypeError, UnicodeError) as exc:
            raise ValueError('无效源码引用') from exc
        service = _source_service()
        if version != service.bundle_id:
            return stale
        result = _query_result(service, 'file:' + _quote('^' + _literal(path) + '$'), 2, whole=True)
        if result.get('FilesSkipped') or result.get('ShardsSkipped'):
            raise ValueError('源码读取不完整，请重试；不能认定引用不存在')
        files = result.get('Files') or []
        if len(files) != 1 or files[0]['FileName'] != path:
            return stale
        content = base64.b64decode(files[0].get('Content') or '').decode('utf-8')
        metadata = _public_source(service, files[0]) | {'coverage': _coverage(service), 'source_dependency': False}
    else:
        raise ValueError('reference 仅接受检索返回的 zoekt: 或 summary: 引用')
    end = min(offset + limit, len(content))
    return metadata | {'found': True, 'reference': reference, 'offset': offset, 'content': content[offset:end],
                       'total_length': len(content), 'complete': end == len(content),
                       'next_offset': end if end < len(content) else None, 'limitations': LIMITATIONS}
