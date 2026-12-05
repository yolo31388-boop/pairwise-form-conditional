import pytest
import web.formcond as mod

CASES = [
    ("fmc_clear_on_hide", (1,)),
    ("fmc_validate_visible", (1,)),
    ("fmc_value_keep", (1,)),
    ("fmc_rule_bind", (1,)),
    ("fmc_option_ready", (1,)),
    ("fmc_submit_state", (1,)),
    ("load_formcond", (1,)),
    ("build_formcond", (1,)),
    ("render_formcond", (1,)),
    ("validate_formcond", (1,)),
    ("metrics_formcond", (1,)),
    ("audit_formcond", (1,)),
    ("fallback_formcond", (1,)),
    ("determinism_formcond", (1,)),
    ("replay_formcond", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
