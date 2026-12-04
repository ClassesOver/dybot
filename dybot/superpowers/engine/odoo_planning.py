"""静态校验 HRP 核对计划。"""


def validate(plan, validator_for):
    """validator_for(name) 返回当前可调用工具的校验器，不可用工具返回 None。"""
    errors, warnings = [], []
    phases = plan.get('phases')
    if not isinstance(phases, list) or not phases:
        return {'valid': False, 'errors': ['计划必须包含阶段'], 'execution_authorized': False}
    ids = [p.get('phase') for p in phases if isinstance(p, dict)]
    if len(ids) != len(phases) or any(type(i) is not int or i < 1 for i in ids) or len(set(ids)) != len(ids):
        return {'valid': False, 'errors': ['阶段编号必须唯一且为正整数'], 'execution_authorized': False}
    for phase in phases:
        deps = phase.get('depends_on', [])
        if not isinstance(deps, list) or any(type(d) is not int or d not in ids or d >= phase['phase'] for d in deps):
            errors.append('依赖缺失、循环或顺序无效')
        steps = phase.get('steps')
        if not isinstance(steps, list):
            errors.append('步骤必须为列表')
            continue
        for step in steps:
            validator = validator_for(step.get('tool')) if isinstance(step, dict) else None
            if validator is None:
                errors.append('计划包含未接入或未启用的工具')
                continue
            params = step.get('params', {})
            if not isinstance(params, dict) or next(validator.iter_errors({'trace_id': 'plan-validation', **params}), None):
                errors.append('步骤参数不符合实际工具合同')
            if any(s in step['tool'] for s in ('install', 'upgrade', 'uninstall', 'create', 'update', 'execute', 'delete')):
                warnings.append('包含潜在变更；执行前仍须独立预览、环境核对及用户授权')
    if plan.get('blockers'):
        warnings.append('计划有未解决阻塞项，只可用于核对，不表示可以实施')
    return {'valid': not errors, 'errors': errors, 'warnings': warnings, 'execution_authorized': False,
            'implementation_ready': False,
            'limitations': '静态结构校验不证明部署版本、权限、依赖完整或业务验收通过。'}
