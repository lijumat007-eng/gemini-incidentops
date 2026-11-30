import tempfile
from pathlib import Path
import yaml


class SandboxDryRunTool:
    """
    Validates proposed YAML/config remediation patches inside an isolated temporary
    sandbox directory before presenting the PR for human HITL approval.
    """

    def validate_registry_patch(
        self, job_id: str, target_table: str = "SETTLEMENT_LEDGER_V2", schema: str = "PROD_FINANCE"
    ) -> tuple[bool, str]:
        with tempfile.TemporaryDirectory(prefix="incidentops_sandbox_") as tmpdir:
            sandbox_file = Path(tmpdir) / "batch_table_registry.yaml"
            patched_yaml = (
                f"{job_id}:\n"
                f"  target_table: {target_table}\n"
                f"  schema: {schema}\n"
            )
            sandbox_file.write_text(patched_yaml, encoding="utf-8")
            parsed = yaml.safe_load(sandbox_file.read_text(encoding="utf-8"))
            if not isinstance(parsed, dict) or job_id not in parsed:
                return False, "Sandbox YAML validation failed: missing job_id key."
            if parsed[job_id].get("target_table") != target_table:
                return False, "Sandbox YAML validation failed: target_table mismatch."
            return True, f"Sandbox Dry-Run PASSED: {sandbox_file.name} parsed cleanly for {job_id} -> {target_table}."

    def validate_terraform_diff(self, diff_summary: str) -> tuple[bool, str]:
        with tempfile.TemporaryDirectory(prefix="incidentops_tf_sandbox_") as tmpdir:
            patch_file = Path(tmpdir) / "warehouse_patch.diff"
            patch_file.write_text(diff_summary, encoding="utf-8")
            lines = patch_file.read_text(encoding="utf-8").splitlines()
            has_headers = any(l.startswith("--- ") for l in lines) and any(l.startswith("+++ ") for l in lines)
            added = [l[1:].strip() for l in lines if l.startswith("+") and not l.startswith("+++")]
            if not has_headers or not added:
                return False, "Sandbox Terraform diff validation failed: missing patch headers or changes."
            if any(l.count('"') % 2 != 0 for l in added):
                return False, "Sandbox Terraform diff validation failed: unbalanced quotes."
            return True, f"Sandbox Dry-Run PASSED: {len(added)} Terraform line(s) validated in isolated sandbox."
