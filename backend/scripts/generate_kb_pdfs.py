"""
Generate valid, searchable business-logic PDFs for `docs/knowledge_base/settlement-batch/`
using pure Python (no external PDF library required) so they can be uploaded to a GCS bucket
and indexed by Vertex AI Search (Discovery Engine).

Usage (from backend/):
    uv run python scripts/generate_kb_pdfs.py
"""
from pathlib import Path
import textwrap


def _pdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def build_pdf_bytes(title: str, sections: list[tuple[str, list[str]]]) -> bytes:
    """Construct a clean single-page PDF 1.4 document with Helvetica headings and body text."""
    ops: list[str] = ["BT", "/F2 14 Tf", "50 760 Td", f"({_pdf_escape(title)}) Tj", "0 -24 Td"]

    y_used = 24
    for heading, paragraphs in sections:
        if y_used > 680:
            break
        ops.extend(["/F2 11 Tf", f"({_pdf_escape(heading)}) Tj", "0 -15 Td", "/F1 10 Tf"])
        y_used += 15
        for para in paragraphs:
            for line in textwrap.wrap(para, width=88):
                if y_used > 700:
                    break
                ops.append(f"({_pdf_escape(line)}) Tj")
                ops.append("0 -13 Td")
                y_used += 13
            ops.append("0 -5 Td")
            y_used += 5
        ops.append("0 -6 Td")
        y_used += 6
    ops.append("ET")

    stream_bytes = "\n".join(ops).encode("latin-1", errors="replace")

    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R /F2 5 0 R >> >> /Contents 6 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>\nendobj\n",
        f"6 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
        + stream_bytes
        + b"\nendstream\nendobj\n",
    ]

    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)

    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


DOCUMENTS: dict[str, tuple[str, list[tuple[str, list[str]]]]] = {
    "duplicate_data_load_rules.pdf": (
        "Settlement Batch Business Logic: Duplicate Data Load & Control Totals",
        [
            (
                "1. Scope & Incident Classification",
                [
                    "Applies to project settlement-batch (AUTOSYS_EOD_SETTLEMENT) when classified as "
                    "duplicate_data_load or batch_failure with exit code 2 (CTRL_TOTAL_MISMATCH) or "
                    "when data_check duplicate_file_loads detects duplicate ACTIVE rows in UPSTREAM_FILES.",
                ],
            ),
            (
                "2. Root-Cause Verification Rules (UPSTREAM_FILES & TRANSACTIONS)",
                [
                    "Query UPSTREAM_FILES grouped by file_name and checksum for the incident business_date "
                    "where status = 'ACTIVE'. A file loaded more than once inflates branch transaction totals "
                    "and trips the manifest control-total reconciliation check.",
                    "Confirm both the original and duplicate load_id have identical file_name, checksum, "
                    "and record_count, and verify associated rows exist in TRANSACTIONS with status POSTED.",
                ],
            ),
            (
                "3. Approved Remediation Business Rule (reverse_duplicate_load)",
                [
                    "NEVER delete ledger or transaction history directly and NEVER use force_success when "
                    "BATCH_RUN_AUDIT shows mapping_status = CONTROL_TOTAL_MISMATCH.",
                    "Keep the earliest chronological ingestion (lowest load_id / earliest received_at) "
                    "ACTIVE. Mark all subsequent duplicate load_id rows in UPSTREAM_FILES and their "
                    "corresponding TRANSACTIONS rows as status = 'REVERSED' with incident_id audit tag.",
                    "After reversing duplicate loads, trigger AUTOSYS_EOD_SETTLEMENT re-run via "
                    "simulate_job_run so settlement settles only valid ACTIVE rows into SETTLEMENT_LEDGER_V2.",
                ],
            ),
            (
                "4. Escalation & Post-Check Criteria",
                [
                    "Escalate to human DBA/Operations if duplicate rows have DIFFERENT checksums (partial/corrupt "
                    "retransmission rather than idempotent replay).",
                    "Mandatory post-check: AUTOSYS_JOB_STATUS = SUCCESS, BATCH_RUN_AUDIT mapping_status = OK, "
                    "and data_check duplicate_file_loads returns 0 rows.",
                ],
            ),
        ],
    ),
    "missing_table_mapping_rules.pdf": (
        "Settlement Batch Business Logic: Target Table Mapping & Registry Contracts",
        [
            (
                "1. Scope & Incident Classification",
                [
                    "Applies to project settlement-batch when classified as missing_table_mapping or "
                    "batch_failure with AutoSys exit code 127 and BATCH_RUN_AUDIT error_code = ERR_MAP_404.",
                ],
            ),
            (
                "2. Verification Rules (BATCH_TABLE_REGISTRY & Recent Deploys)",
                [
                    "Inspect BATCH_RUN_AUDIT for target_table and compare against BATCH_TABLE_REGISTRY "
                    "where job_id matches and enabled = TRUE.",
                    "Verify recent deployment history (e.g., release v2.14.0 migrating settlement target "
                    "from SETTLEMENT_LEDGER_V1 to PROD_FINANCE.SETTLEMENT_LEDGER_V2).",
                ],
            ),
            (
                "3. Approved Remediation Business Rule (db_config_fix vs code_fix_pr)",
                [
                    "When live Postgres scheduler mode is active and only the operational registry row is "
                    "missing or disabled, recommend db_config_fix after HITL approval to restore "
                    "BATCH_TABLE_REGISTRY (SETTLEMENT_LEDGER_V2, PROD_FINANCE, enabled = TRUE) and rerun.",
                    "When Git repository YAML config/batch_table_registry.yaml must also be updated or no "
                    "live DB write path exists, propose code_fix_pr with yaml_registry sandbox dry-run.",
                ],
            ),
            (
                "4. Post-Check Criteria",
                [
                    "Mandatory post-check: BATCH_TABLE_REGISTRY has an enabled row for job_id, rerun exits 0, "
                    "and BATCH_RUN_AUDIT shows mapping_status = OK with rows_loaded > 0.",
                ],
            ),
        ],
    ),
    "environmental_transient_rules.pdf": (
        "Settlement Batch Business Logic: Environmental Failures & Force Success",
        [
            (
                "1. Scope & Incident Classification",
                [
                    "Applies to project settlement-batch when classified as environmental_transient or "
                    "infra_alert (e.g., AutoSys agent restart exit -656 or transient NET_TIMEOUT reset).",
                ],
            ),
            (
                "2. Force Success vs Re-Run Decision Rule",
                [
                    "BEFORE recommending or approving force_success, check BATCH_RUN_AUDIT for job_id and "
                    "business_date. force_success is ONLY valid when mapping_status = 'OK' and error_code "
                    "IS NULL (proving the job completed all writes before agent heartbeat loss).",
                    "If BATCH_RUN_AUDIT shows FAILED, CONTROL_TOTAL_MISMATCH, NET_TIMEOUT, or partial rows, "
                    "force_success MUST BE BLOCKED so downstream jobs never consume incomplete data; use rerun_job.",
                ],
            ),
            (
                "3. Post-Check Criteria",
                [
                    "Confirm AUTOSYS_JOB_STATUS = SUCCESS and BATCH_RUN_AUDIT mapping_status = OK cleanly.",
                ],
            ),
        ],
    ),
}


def main() -> None:
    root = Path(__file__).resolve().parents[2]
    out_dir = root / "docs" / "knowledge_base" / "settlement-batch"
    out_dir.mkdir(parents=True, exist_ok=True)
    for filename, (title, sections) in DOCUMENTS.items():
        pdf = build_pdf_bytes(title, sections)
        target = out_dir / filename
        target.write_bytes(pdf)
        print(f"Wrote {target} ({len(pdf)} bytes)")


if __name__ == "__main__":
    main()
