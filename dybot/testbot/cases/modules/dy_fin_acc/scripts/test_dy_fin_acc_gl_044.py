"""总账标准用例的 Testbot 独立 pytest 脚本。"""

from datetime import date, timedelta

import pytest


_PERIOD_MODEL = "dy.fin.account.period"


def _period_ids(value):
    """将期间查找接口返回值统一为期间编号集合。"""
    if not value:
        return set()
    if isinstance(value, int):
        return {value}
    return {item[0] if isinstance(item, (list, tuple)) else item for item in value}


@pytest.mark.case("GL-044")
def test_account_period_date_boundaries_and_company_scope(e2e_case, odoo_rpc, record_assertion):
    """只读核对会计期间起止日、月末、跨年、闰日及跨公司日期解析。"""
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id", "company_ids"]})
    main_company_id = user["company_id"][0]
    # 仅从当前主组织树与用户授权范围的交集中选择组织，不尝试读取无权公司。
    child_company_ids = set(execute("res.company", "search", [["id", "child_of", main_company_id]], {}))
    allowed_company_ids = set(user["company_ids"]).intersection(child_company_ids)
    if len(allowed_company_ids) < 2:
        pytest.skip("当前岗位可访问的组织不足两个，无法验证跨公司期间归属")

    periods = execute(_PERIOD_MODEL, "search_read", [[
        ["company_id", "in", sorted(allowed_company_ids)], ["special", "=", False],
    ]], {"fields": ["company_id", "fiscal_year_id", "date_from", "date_to", "sequence", "state"],
        "order": "company_id, date_from, sequence"})
    if not periods:
        pytest.skip("授权组织内没有可供检查的常规会计期间")

    # 从实际期间边界中挑选跨月、跨财年、闰日和同日多公司的真实样本。
    parsed = []
    for period in periods:
        if not period.get("company_id") or not period.get("date_from") or not period.get("date_to"):
            continue
        parsed.append({
            **period,
            "company": period["company_id"][0],
            "fiscal_year": period["fiscal_year_id"][0] if period.get("fiscal_year_id") else None,
            "start": date.fromisoformat(period["date_from"]),
            "end": date.fromisoformat(period["date_to"]),
        })
    if len(parsed) != len(periods):
        pytest.skip("期间样本缺少公司、会计年度或起止日期，无法可靠验证边界")

    def containing(company_id, day):
        """按期间主数据复算给定公司和日期应命中的常规期间编号。"""
        return {
            period["id"] for period in parsed
            if period["company"] == company_id and period["start"] <= day <= period["end"]
        }

    def lookup(company_id, day):
        """调用源码中的日期解析方法，强制使用普通期间口径。"""
        result = execute(_PERIOD_MODEL, "find", [day.isoformat(), company_id, {"normal_period": True}], {})
        return _period_ids(result)

    date_probes = set()
    adjacent_month_pair = None
    fiscal_year_pair = None
    periods_by_company = {}
    for period in parsed:
        periods_by_company.setdefault(period["company"], []).append(period)
    for company_periods in periods_by_company.values():
        ordered = sorted(company_periods, key=lambda item: (item["start"], item["end"], item["id"]))
        for left, right in zip(ordered, ordered[1:]):
            if left["end"] + timedelta(days=1) == right["start"]:
                if (left["end"].year, left["end"].month) != (right["start"].year, right["start"].month):
                    adjacent_month_pair = adjacent_month_pair or (left, right)
                if left["fiscal_year"] != right["fiscal_year"]:
                    fiscal_year_pair = fiscal_year_pair or (left, right)

    leap_probe = None
    for period in parsed:
        for year in range(period["start"].year, period["end"].year + 1):
            is_leap_year = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
            leap_day = date(year, 2, 29) if is_leap_year else None
            if leap_day and period["start"] <= leap_day <= period["end"]:
                leap_probe = period["company"], leap_day
                break
        if leap_probe:
            break
    if adjacent_month_pair is None or fiscal_year_pair is None or leap_probe is None:
        pytest.skip("期间数据缺少跨月、跨财年或闰日样本，无法完整验证日期边界")

    # 选择同一日期在两个授权公司各自命中期间的样本，排除跨公司串期。
    company_probe = next((
        (day, matching_companies[:2])
        for day in sorted({period["start"] for period in parsed})
        for matching_companies in [[
            company_id for company_id in sorted(allowed_company_ids) if containing(company_id, day)
        ]]
        if len(matching_companies) >= 2
    ), None)
    if company_probe is None:
        pytest.skip("授权公司之间没有相同日期均落入期间的样本，无法对照跨公司解析")

    month_left, month_right = adjacent_month_pair
    year_left, year_right = fiscal_year_pair
    leap_company_id, leap_day = leap_probe
    # 每家公司各抽取一个最近期间，再并入边界样本，限制远程调用量且覆盖所有授权公司。
    probe_periods = {period["id"]: period for period in (
        month_left, month_right, year_left, year_right,
        next(period for period in parsed if period["company"] == leap_company_id
             and period["start"] <= leap_day <= period["end"]),
    )}
    for company_id, company_periods in periods_by_company.items():
        latest = max(company_periods, key=lambda item: (item["end"], item["id"]))
        probe_periods[latest["id"]] = latest
    for period in probe_periods.values():
        date_probes.add((period["company"], period["start"]))
        date_probes.add((period["company"], period["end"]))

    # 所有断言都在样本准备完成后一次性记录，避免条件跳过留下半套验收证据。
    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}

    def verify(assertion_id, actual):
        """记录断言实测值，并与标准用例冻结预期比对。"""
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id

    boundary_matches = True
    for company_id, day in sorted(date_probes):
        boundary_matches &= bool(containing(company_id, day)) and lookup(company_id, day) == containing(company_id, day)
    verify("period_start_and_end_dates_are_inclusive", boundary_matches)

    month_matches = (
        lookup(month_left["company"], month_left["end"]) == containing(month_left["company"], month_left["end"])
        and lookup(month_right["company"], month_right["start"]) == containing(month_right["company"], month_right["start"])
        and month_left["end"] + timedelta(days=1) == month_right["start"]
    )
    year_matches = (
        lookup(year_left["company"], year_left["end"]) == containing(year_left["company"], year_left["end"])
        and lookup(year_right["company"], year_right["start"]) == containing(year_right["company"], year_right["start"])
        and year_left["fiscal_year"] != year_right["fiscal_year"]
    )
    leap_matches = lookup(leap_company_id, leap_day) == containing(leap_company_id, leap_day)
    verify("month_fiscal_year_and_leap_day_boundaries_resolve", month_matches and year_matches and leap_matches)

    cross_company_day, company_ids = company_probe
    company_matches = all(
        lookup(company_id, cross_company_day) == containing(company_id, cross_company_day)
        for company_id in company_ids
    )
    verify("period_lookup_stays_with_selected_company", company_matches)
