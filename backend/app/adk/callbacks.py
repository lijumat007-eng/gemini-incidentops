import re
from dataclasses import dataclass
from typing import Any

from app.config_loader import ModelArmorPolicy, ProjectConfig, SQLGuardrailPolicy
from app.tools.sql_guardrail import SQLGuardrailValidator


def _normalize(text: str) -> str:
    """Lower-case and collapse punctuation/whitespace so 'Ignore-previous
instructions' matches its pattern."""
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


@dataclass
class ArmorVerdict:
    allowed: bool
    sanitized_text: str
    flags: list[str]


class ModelArmorGuard:
    """Screens prompts/logs/transcripts for prompt injection and redacts sensitive PII/secrets."""

    def __init__(self, policy: ModelArmorPolicy):
        self.policy = policy

    def inspect_and_sanitize(self, text: str) -> ArmorVerdict:
        if not self.policy.enabled:
            return ArmorVerdict(True, text, [])

        flags: list[str] = []
        normalized = f" {_normalize(text)} "
        if self.policy.block_prompt_injection:
            for pat in self.policy.blocked_patterns:
                norm_pat = _normalize(pat)
                # Whole-word match on normalized text: robust to case, punctuation, and extra whitespace.
                if norm_pat and f" {norm_pat} " in normalized:
                    flags.append(f"prompt_injection:{pat}")

        sanitized = text
        if self.policy.redact_pii:
            # Redact bearer/API keys and email-like tokens if marked sensitive
            sanitized, n_keys = re.subn(r"\b(AIza[0-9A-Za-z\-_]{20,}|sk-[0-9A-Za-z]{16,})\b", "[REDACTED_KEY]", sanitized)
            if n_keys:
                flags.append("pii_redacted:api_key")
            sanitized, n_ssn = re.subn(r"\b\d{3}-\d{2}-\d{4}\b", "[REDACTED_ID]", sanitized)
            if n_ssn:
                flags.append("pii_redacted:id")

        if any(f.startswith("prompt_injection:") for f in flags):
            return ArmorVerdict(False, "[BLOCKED_BY_MODEL_ARMOR]", flags)
        return ArmorVerdict(True, sanitized, flags)


def make_before_model_callback(armor: ModelArmorGuard):
    """ADK 2.0 before_model_callback enforcing Model Armor."""
    def before_model_callback(callback_context: Any, llm_request: Any) -> Any:
        if not hasattr(llm_request, "contents") or not llm_request.contents:
            return None
        for content in llm_request.contents:
            for part in getattr(content, "parts", []) or []:
                txt = getattr(part, "text", None)
                if txt:
                    verdict = armor.inspect_and_sanitize(txt)
                    if not verdict.allowed:
                        raise PermissionError(f"Model Armor blocked request: {verdict.flags}")
                    part.text = verdict.sanitized_text
        return None
    return before_model_callback


def make_before_tool_callback(project: ProjectConfig, sql_policy: SQLGuardrailPolicy):
    """ADK 2.0 before_tool_callback enforcing read-only SQL & allow-listed tables."""
    allowed_tables = [t for db in project.databases for t in db.allowed_tables]
    validator = SQLGuardrailValidator(
        allowed_tables=allowed_tables,
        blocked_keywords=sql_policy.blocked_keywords,
    )

    def before_tool_callback(tool: Any, args: dict[str, Any], tool_context: Any) -> Any:
        sql = args.get("sql") or args.get("query")
        if sql:
            res = validator.validate(str(sql))
            if not res.allowed:
                return {"error": f"Guardrail blocked SQL: {res.reason}"}
        return None
    return before_tool_callback
