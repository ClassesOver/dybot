from dybot.superpowers.engine.odoo_comparison import compare_records


def test_equal_integer_and_float_values_match_without_equating_booleans():
    spec = {'expected_count': 1, 'expected_values': {'rounding': 1}}
    assert compare_records(spec, [{'rounding': 1.0}])['comparison_status'] == 'passed'
    assert compare_records(spec, [{'rounding': True}])['comparison_status'] == 'mismatch'
    assert compare_records(spec, [{'rounding': 1.5}])['comparison_status'] == 'mismatch'
