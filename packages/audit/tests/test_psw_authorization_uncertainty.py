"""A department seal needs a company-stamped authorization at its own location."""

import pytest
from audit.engine.checkers.psw_visual_evidence import prove_psw_authorization, prove_psw_observation

_RULE = "保证书有公司章或有盖公司章的部门章授权声明。"


@pytest.mark.parametrize(("table", "stamp", "expected"), ((None, None, "UNABLE"), (True, None, "UNABLE"), (None, True, "UNABLE"), (False, False, "NG"), (True, False, "NG"), (True, True, "PASS")))
def test_authorization_retains_its_own_evidence(psw_facts, table, stamp, expected):
    facts = psw_facts(psw_stamp_present=False, authorization_table_present=table, authorization_company_stamp_present=stamp)
    authorization = prove_psw_authorization(facts, rule_text=_RULE, point_id="授权页")
    result = prove_psw_observation(3, facts, rule_text=_RULE, authorization=authorization)
    assert result.status == expected
    if table is True and stamp is True:
        assert result.cited_sources() == (facts["psw_stamp_present"].source, facts["authorization_table_present"].source, facts["authorization_company_stamp_present"].source)
    if expected == "UNABLE":
        assert all(gap.point_id.startswith("授权页:") for gap in result.proof_points())


def test_conflicting_authorization_facts_retain_both_locations(psw_facts):
    facts = psw_facts(psw_stamp_present=False, authorization_table_present=False, authorization_company_stamp_present=True)
    result = prove_psw_observation(3, facts, rule_text=_RULE)
    assert result.status == "UNABLE"
    (gap,) = result.proof_points()
    assert set(gap.sources) == {facts["authorization_table_present"].source, facts["authorization_company_stamp_present"].source}
