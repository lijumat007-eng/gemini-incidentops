import tempfile
from pathlib import Path
import yaml


class SandboxDryRunTool:
    """
    Validates proposed YAML/config remediation patches inside an isolated temporary
    sandbox directory before presenting the PR for human HITL approval.
    """

    def validate_registry_patch(
        self, job_id: str, values: dict, registry_file: str = "registry.yaml",
    ) -> tuple[bool, str]:
        """Render the registry entry the fix would add (job_id -> the remedy's dry_run_params values) into a
        temporary YAML file and check it parses back to exactly those values. The values come from the remedy's
        config; with none configured the dry-run fails rather than testing made-up defaults."""
        registry_file = str((values or {}).get("registry_file") or registry_file)
        values = {k: v for k, v in (values or {}).items() if k != "registry_file"}
        if not values:
            return False, "Dry-run not possible: the remedy's dry_run_params has no registry values to validate."
        with tempfile.TemporaryDirectory(prefix="incidentops_sandbox_") as tmpdir:
            sandbox_file = Path(tmpdir) / Path(registry_file).name
            sandbox_file.write_text(yaml.safe_dump({job_id: values}, sort_keys=False), encoding="utf-8")
            parsed = yaml.safe_load(sandbox_file.read_text(encoding="utf-8"))
            if not isinstance(parsed, dict) or job_id not in parsed:
                return False, "Sandbox YAML validation failed: missing job_id key."
            wrong = [k for k, v in values.items() if parsed[job_id].get(k) != v]
            if wrong:
                return False, f"Sandbox YAML validation failed: {', '.join(wrong)} did not round-trip."
            shown = ", ".join(f"{k}={v}" for k, v in values.items())
            return True, f"Sandbox Dry-Run PASSED: {sandbox_file.name} parsed cleanly for {job_id} ({shown})."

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
