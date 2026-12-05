import pytest
import mobile.deeplink as mod

CASES = [
    ("dlk_path_params", (1,)),
    ("dlk_notice_match", (1,)),
    ("dlk_unread_state", (1,)),
    ("dlk_dedupe", (1,)),
    ("dlk_stack_fill", (1,)),
    ("dlk_coldstart_queue", (1,)),
    ("load_deeplink", (1,)),
    ("build_deeplink", (1,)),
    ("render_deeplink", (1,)),
    ("validate_deeplink", (1,)),
    ("metrics_deeplink", (1,)),
    ("audit_deeplink", (1,)),
    ("fallback_deeplink", (1,)),
    ("determinism_deeplink", (1,)),
    ("replay_deeplink", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
