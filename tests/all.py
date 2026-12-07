"""Run every test file in one command. Exit nonzero if any test fails."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests import (_seams, test_bounds, test_click, test_depaudit,  # noqa: E402
                   test_depaudit_bulletin, test_depaudit_intake, test_digest,
                   test_drift_carry_forward, test_fs_coil_cli,
                   test_hook_state, test_journal, test_light_gate,
                   test_llmsnitch, test_notify, test_notify_outlets,
                   test_scan_notify, test_navigation, test_recap, test_rules,
                   test_scan_scope, test_scan_waivers, test_signals,
                   test_tokens_by_model, test_transcript, test_witness,
                   test_witness_surfaces)

code = 0
for mod in (test_llmsnitch, test_notify, test_scan_notify,
            test_depaudit_intake, test_depaudit_bulletin, test_depaudit,
            test_notify_outlets, test_digest, test_fs_coil_cli,
            test_hook_state, test_scan_scope, test_drift_carry_forward,
            test_scan_waivers, test_light_gate, test_click,
            test_transcript, test_signals, test_navigation, test_rules,
            test_recap, test_witness, test_tokens_by_model,
            test_witness_surfaces, test_bounds, test_journal):
    print(f"== {mod.__name__.rpartition('.')[2]} ==")
    code |= _seams.run(vars(mod))
sys.exit(code)
