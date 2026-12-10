"""
Generate the updated 10-slide Prototype Submission PDF deck for Gemini IncidentOps,
matching the Build with Google Gemini visual theme and embedding live prototype screenshots.

Usage (from repo root):
    uv run --with playwright python scripts/build_prototype_deck.py
    uv run --with playwright python scripts/build_prototype_deck.py --include-judge-key
"""
import argparse
import html
import os
from pathlib import Path
import subprocess
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
IMGS = ROOT / "demo_output" / "_deck_imgs"
OUT_HTML = ROOT / "demo_output" / "_prototype_deck.html"
OUT_PDF = ROOT / "Gemini IncidentOps — Prototype Deck.pdf"

CLOUDRUN_URL = "https://gemini-incidentops-605009415971.us-central1.run.app"
GITHUB_URL = "https://github.com/lijumat007-eng/gemini-incidentops"
GCP_PROJECT = "gemini-inc-ops-hackathon"


def fetch_operator_key() -> str:
    """Resolve OPERATOR_API_KEY from env or Secret Manager without writing it into tracked files."""
    env_key = os.environ.get("OPERATOR_API_KEY", "").strip()
    if env_key:
        return env_key
    return subprocess.check_output(
        [
            "gcloud.cmd",
            "secrets",
            "versions",
            "access",
            "latest",
            "--secret=incidentops-operator-api-key",
            f"--project={GCP_PROJECT}",
        ],
        text=True,
    ).strip()


def img_uri(name: str) -> str:
    path = (IMGS / name).resolve()
    if not path.exists():
        raise FileNotFoundError(f"Missing screenshot: {path}")
    return path.as_uri()


def header_bar() -> str:
    return """
    <div class="topbar">
      <div class="tb-left">
        <span class="ys">YOURSTORY</span>
        <span class="bgg">Build with <span class="spark">✦</span> Google Gemini</span>
      </div>
      <div class="tb-right">
        <span>WITH SUPPORT FROM <strong>Google Cloud</strong></span>
        <span>POWERED BY <strong>H2S</strong></span>
      </div>
    </div>
    """


def build_html(operator_key: str = "") -> str:
    s52 = img_uri("shot_52s.png")
    s72 = img_uri("shot_72s.png")
    s96 = img_uri("shot_96s.png")
    s124 = img_uri("shot_124s.png")
    s144 = img_uri("shot_144s.png")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<style>
  @page {{
    size: 13.333in 7.5in;
    margin: 0;
  }}
  * {{
    box-sizing: border-box;
    -webkit-print-color-adjust: exact;
    print-color-adjust: exact;
  }}
  html, body {{
    margin: 0;
    padding: 0;
    font-family: "Segoe UI", -apple-system, BlinkMacSystemFont, Roboto, Arial, sans-serif;
    color: #0f172a;
    background: #ffffff;
  }}
  .slide {{
    width: 13.333in;
    height: 7.5in;
    position: relative;
    overflow: hidden;
    page-break-after: always;
    break-after: page;
    background: #ffffff;
    display: flex;
    flex-direction: column;
  }}
  .slide:last-child {{
    page-break-after: auto;
    break-after: auto;
  }}

  /* Cover & Closing Slides */
  .cover-grad {{
    background: linear-gradient(95deg, #022b6d 0%, #0b1636 48%, #470808 100%);
    color: #ffffff;
  }}
  .cover-hero {{
    flex: 1;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    text-align: center;
    padding: 40px 72px;
  }}
  .cover-ys {{
    font-size: 20px;
    font-weight: 800;
    letter-spacing: 0.14em;
    margin-bottom: 4px;
  }}
  .cover-presents {{
    font-size: 11px;
    letter-spacing: 0.24em;
    color: #cbd5e1;
    margin-bottom: 16px;
  }}
  .cover-title {{
    font-size: 46px;
    font-weight: 700;
    letter-spacing: -0.02em;
    margin: 0 0 8px;
  }}
  .cover-sub {{
    font-size: 20px;
    color: #e2e8f0;
    margin: 0 0 22px;
  }}
  .cover-meta {{
    font-size: 14px;
    color: #cbd5e1;
    display: flex;
    gap: 28px;
    align-items: center;
  }}
  .cover-meta strong {{
    color: #ffffff;
    font-size: 17px;
  }}
  .cover-bottom {{
    background: #ffffff;
    color: #0f172a;
    padding: 22px 84px 24px;
    display: grid;
    grid-template-columns: 230px 1fr;
    row-gap: 8px;
    column-gap: 24px;
    font-size: 17px;
    border-bottom: 10px solid #022b6d;
  }}
  .cover-bottom .lbl {{
    font-weight: 700;
    color: #0f172a;
  }}
  .cover-bottom .val {{
    color: #1e3a8a;
    font-weight: 600;
  }}
  .cover-bottom .val.dark {{
    color: #0f172a;
    font-weight: 500;
  }}
  .pill-row {{
    display: flex;
    gap: 10px;
    flex-wrap: wrap;
    margin-top: 4px;
  }}
  .badge-dark {{
    display: inline-block;
    padding: 5px 12px;
    border-radius: 999px;
    background: rgba(255,255,255,0.12);
    border: 1px solid rgba(255,255,255,0.28);
    font-size: 13px;
    color: #e2e8f0;
    margin-top: 14px;
  }}

  /* Interior Chrome */
  .topbar {{
    height: 56px;
    background: linear-gradient(95deg, #022b6d 0%, #0b1636 52%, #470808 100%);
    color: #ffffff;
    padding: 0 44px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-shrink: 0;
  }}
  .tb-left {{
    display: flex;
    align-items: center;
    gap: 28px;
  }}
  .ys {{
    font-size: 17px;
    font-weight: 800;
    letter-spacing: 0.08em;
  }}
  .bgg {{
    font-size: 18px;
    font-weight: 600;
  }}
  .spark {{
    color: #60a5fa;
  }}
  .tb-right {{
    display: flex;
    gap: 24px;
    font-size: 12px;
    color: #cbd5e1;
  }}
  .tb-right strong {{
    color: #ffffff;
    font-size: 14px;
    margin-left: 4px;
  }}
  .body {{
    flex: 1;
    padding: 30px 50px 26px;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
  }}
  .bottom-bar {{
    height: 8px;
    background: linear-gradient(95deg, #022b6d 0%, #0b1636 52%, #470808 100%);
    flex-shrink: 0;
  }}
  h1.stitle {{
    margin: 0 0 6px;
    font-size: 28px;
    font-weight: 700;
    letter-spacing: -0.015em;
    color: #0f172a;
  }}
  p.slead {{
    margin: 0 0 18px;
    font-size: 14.5px;
    color: #475569;
  }}

  /* Reusable Grids & Cards */
  .grid-2 {{
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 22px;
    align-items: stretch;
  }}
  .grid-3 {{
    display: grid;
    grid-template-columns: repeat(3, 1fr);
    gap: 18px;
    align-items: stretch;
  }}
  .grid-4 {{
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 14px;
  }}
  .card {{
    background: #f8fafc;
    border: 1px solid #e2e8f0;
    border-radius: 14px;
    padding: 20px 22px;
  }}
  .card.blue {{
    background: #eff6ff;
    border-color: #bfdbfe;
  }}
  .card.mint {{
    background: #ecfdf5;
    border-color: #a7f3d0;
  }}
  .card.navy {{
    background: #0b162c;
    border-color: #1e293b;
    color: #f8fafc;
  }}
  .card h3 {{
    margin: 0 0 10px;
    font-size: 17px;
    font-weight: 700;
  }}
  .card p, .card li {{
    font-size: 13.5px;
    line-height: 1.5;
    color: #334155;
    margin: 0 0 7px;
  }}
  .card.navy p, .card.navy li {{
    color: #cbd5e1;
  }}
  .card ul {{
    margin: 0;
    padding-left: 18px;
  }}
  .kicker {{
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: #2563eb;
    margin-bottom: 6px;
  }}
  .card.mint .kicker {{ color: #059669; }}
  .card.navy .kicker {{ color: #38bdf8; }}

  /* Table */
  table.clean {{
    width: 100%;
    border-collapse: collapse;
    border-radius: 12px;
    overflow: hidden;
    border: 1px solid #e2e8f0;
    font-size: 13px;
  }}
  table.clean th {{
    background: #0b162c;
    color: #ffffff;
    text-align: left;
    padding: 11px 14px;
    font-weight: 600;
  }}
  table.clean td {{
    padding: 10px 14px;
    border-top: 1px solid #e2e8f0;
    color: #334155;
    vertical-align: top;
  }}
  table.clean tr:nth-child(even) td {{
    background: #f8fafc;
  }}
  .svc {{
    font-weight: 700;
    color: #1d4ed8;
  }}
  .svc.green {{
    color: #047857;
  }}

  /* Workflow nodes */
  .flow-row {{
    display: grid;
    grid-template-columns: repeat(6, 1fr);
    gap: 12px;
    margin-bottom: 14px;
  }}
  .step-box {{
    background: #f8fafc;
    border: 1px solid #dbeafe;
    border-radius: 12px;
    padding: 14px;
    position: relative;
  }}
  .step-box.hi {{
    background: #ecfdf5;
    border-color: #6ee7b7;
  }}
  .step-num {{
    font-size: 11px;
    font-weight: 700;
    color: #2563eb;
    letter-spacing: 0.06em;
    margin-bottom: 4px;
  }}
  .step-box.hi .step-num {{ color: #059669; }}
  .step-title {{
    font-size: 15px;
    font-weight: 700;
    margin-bottom: 5px;
  }}
  .step-desc {{
    font-size: 12px;
    line-height: 1.42;
    color: #475569;
  }}

  /* Architecture Layers */
  .arch-row {{
    display: grid;
    grid-template-columns: 165px 1fr;
    gap: 14px;
    align-items: center;
    margin-bottom: 11px;
  }}
  .arch-lbl {{
    font-size: 11.5px;
    font-weight: 800;
    letter-spacing: 0.07em;
    color: #475569;
    text-transform: uppercase;
  }}
  .arch-lbl.blue {{ color: #2563eb; }}
  .arch-lbl.green {{ color: #059669; }}
  .arch-cells {{
    display: grid;
    grid-template-columns: repeat(3, 1fr);
    gap: 12px;
  }}
  .arch-cell {{
    background: #f8fafc;
    border: 1px solid #e2e8f0;
    border-radius: 10px;
    padding: 11px 14px;
    font-size: 13px;
    font-weight: 600;
  }}
  .arch-cell.blue {{ background: #eff6ff; border-color: #bfdbfe; color: #1e3a8a; }}
  .arch-cell.mint {{ background: #ecfdf5; border-color: #a7f3d0; color: #065f46; }}
  .arch-sub {{ font-size: 11.5px; font-weight: 400; color: #475569; margin-top: 2px; }}
  .arch-bar {{
    background: #0b162c;
    color: #f8fafc;
    border-radius: 10px;
    padding: 12px 18px;
    font-size: 13.5px;
    font-weight: 600;
    text-align: center;
  }}

  /* Screenshots */
  .shot-grid {{
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 16px;
  }}
  .shot-card {{
    border: 1px solid #cbd5e1;
    border-radius: 12px;
    overflow: hidden;
    background: #f8fafc;
    display: flex;
    flex-direction: column;
  }}
  .shot-card img {{
    width: 100%;
    height: 222px;
    object-fit: cover;
    object-position: top center;
    border-bottom: 1px solid #e2e8f0;
  }}
  .shot-cap {{
    padding: 8px 12px;
    font-size: 12px;
    font-weight: 600;
    color: #0f172a;
    display: flex;
    justify-content: space-between;
  }}
  .shot-cap span {{ color: #2563eb; font-weight: 600; }}

  /* RAG Flow */
  .rag-steps {{
    display: grid;
    grid-template-columns: repeat(5, 1fr);
    gap: 12px;
  }}
  .stat {{
    font-size: 32px;
    font-weight: 800;
    color: #2563eb;
    line-height: 1.1;
    margin-bottom: 4px;
  }}
  .stat.green {{ color: #059669; }}
  .stat.dark {{ color: #0f172a; }}
  code {{
    background: #e2e8f0;
    color: #0f172a;
    padding: 1px 5px;
    border-radius: 4px;
    font-family: Consolas, monospace;
    font-size: 12px;
  }}
  .card.navy code {{
    background: #1e293b;
    color: #93c5fd;
  }}
</style>
</head>
<body>

  <!-- SLIDE 1: COVER -->
  <section class="slide cover-grad">
    <div class="cover-hero">
      <div class="cover-ys">YOURSTORY</div>
      <div class="cover-presents">PRESENTS</div>
      <h1 class="cover-title">Build with <span class="spark">✦</span> Google Gemini</h1>
      <p class="cover-sub">Shape What's Next — Working Prototype Submission</p>
      <div class="cover-meta">
        <span>WITH SUPPORT FROM <strong>Google Cloud</strong></span>
        <span>POWERED BY <strong>H2S</strong></span>
      </div>
      <div class="badge-dark">Live Cloud Run Deployment • Google ADK 2.0 • Vertex AI Search RAG • Live ServiceNow PDI Sync</div>
    </div>
    <div class="cover-bottom">
      <div class="lbl">Team Name :</div>
      <div class="val">One Man Army</div>
      <div class="lbl">Problem Statement :</div>
      <div class="val dark">PS02 — Gemini IncidentOps: Voice-First Enterprise Incident War Room (ServiceNow / AutoSys / DB RCA)</div>
      <div class="lbl">Team Leader Name :</div>
      <div class="val">Liju Mathew</div>
      <div class="lbl">Live Prototype :</div>
      <div class="val">{html.escape(CLOUDRUN_URL)}</div>
      {(
          '<div class="lbl">Judge Access Key :</div>'
          f'<div class="val"><code>{html.escape(operator_key)}</code> '
          '<span style="font-size:13px;font-weight:400;color:#475569;">(only prompted on Approve / View email actions)</span></div>'
      ) if operator_key else ''}
    </div>
  </section>

  <!-- SLIDE 2: BRIEF ABOUT THE PROTOTYPE -->
  <section class="slide">
    {header_bar()}
    <div class="body">
      <div>
        <h1 class="stitle">The Problem & Voice-First IncidentOps Solution</h1>
        <p class="slead">Turning chaotic 2 AM batch & pipeline outages into governed, evidence-grounded resolution in minutes.</p>
        <div class="grid-2" style="margin-bottom: 18px;">
          <div class="card">
            <div class="kicker" style="color:#dc2626;">Enterprise Production Pain</div>
            <h3>Why P1 Outages Take Hours Today</h3>
            <ul>
              <li><strong>Fragmented Triage:</strong> On-call SREs waste 15–30 minutes switching across ServiceNow, AutoSys logs, runbook PDFs, and production databases just to locate root cause.</li>
              <li><strong>High Business Cost:</strong> Enterprise P1 batch & settlement outages cost <strong>$18K–$35K/hr</strong> and risk SLA/compliance breaches.</li>
              <li><strong>Unsafe Chatbots:</strong> Generic text bots hallucinate SQL fixes or lack human governance before mutating production systems.</li>
            </ul>
          </div>
          <div class="card blue">
            <div class="kicker">Working Cloud Run Prototype</div>
            <h3>End-to-End Gemini IncidentOps Flow</h3>
            <ul>
              <li><strong>Live ServiceNow Sync:</strong> Automatically syncs active & historical tickets for <code>IncidentOps Batch SRE</code> and tracks two-way resolution state.</li>
              <li><strong>Grounded Diagnostics:</strong> Combines read-only Cloud SQL queries with <strong>Vertex AI Search RAG</strong> over GCS business-logic PDFs.</li>
              <li><strong>Live Voice War Room:</strong> Shared <code>gemini-3.8-live</code> bridge (English, Hinglish, Manglish, Tanglish) with barge-in, screen share & Shared Canvas.</li>
              <li><strong>Governed HITL Execution:</strong> Voice proposes only; signed HITL approval runs scoped Cloud SQL fixes, post-checks, ServiceNow closure & Learning Cards.</li>
            </ul>
          </div>
        </div>
        <div class="grid-3">
          <div class="card mint">
            <div class="kicker">Differentiation</div>
            <h3>Beyond Static Chatbots</h3>
            <p>Replaces text Q&A with a multi-participant WebSocket Voice War Room featuring live screen sharing, shared visual canvases, and 4 Indian/English dialects.</p>
          </div>
          <div class="card">
            <div class="kicker">Safety Architecture</div>
            <h3>Strict Separation of Concerns</h3>
            <p>Voice approves diagnosis only. All SQL queries pass <code>sqlglot</code> read-only validation, while fixes run through a paused ADK Approval Gate.</p>
          </div>
          <div class="card blue">
            <div class="kicker">Institutional Memory</div>
            <h3>Verified Learning Cards</h3>
            <p>Every owner-approved resolution mints a versioned Learning Card with symptom fingerprints and evidence sources to accelerate repeat incidents.</p>
          </div>
        </div>
      </div>
    </div>
    <div class="bottom-bar"></div>
  </section>

  <!-- SLIDE 3: GOOGLE ADK 2.0 WORKFLOW & EXECUTION -->
  <section class="slide">
    {header_bar()}
    <div class="body">
      <div>
        <h1 class="stitle">ADK 2.0 Stateful Incident Workflow & Real-Time Loop</h1>
        <p class="slead">Implemented as a resumable 14-node Google ADK <code>Workflow</code> graph backed by event-sourced <code>SqliteSessionService</code> state.</p>

        <div class="flow-row">
          <div class="step-box">
            <div class="step-num">01 INTAKE</div>
            <div class="step-title">ServiceNow Link</div>
            <div class="step-desc">Model Armor screens payload; links existing <code>INC</code> or creates PDI ticket; sets <code>In Progress</code>.</div>
          </div>
          <div class="step-box">
            <div class="step-num">02 CLASSIFY</div>
            <div class="step-title">Scope & Route</div>
            <div class="step-desc"><code>gemini-4-hydrogen</code> scores confidence; low-confidence or unknown jobs pause for Human Triage.</div>
          </div>
          <div class="step-box">
            <div class="step-num">03 ANALYZE</div>
            <div class="step-title">Parallel Evidence</div>
            <div class="step-desc">Fans out logs, deploys, Cloud SQL data checks &amp; Vertex AI Search RAG; <code>ContextScoper</code> caps context.</div>
          </div>
          <div class="step-box hi">
            <div class="step-num">04 WAR ROOM</div>
            <div class="step-title">Live Voice / Canvas</div>
            <div class="step-desc"><code>RequestInput</code> pause; <code>gemini-3.8-live</code> briefs team, queries DB read-only &amp; shares visuals.</div>
          </div>
          <div class="step-box">
            <div class="step-num">05 PROPOSE</div>
            <div class="step-title">Dry-Run &amp; Gate</div>
            <div class="step-desc">Sandbox dry-run + pre-checks validate patch; pauses at HMAC-signed HITL approval gate.</div>
          </div>
          <div class="step-box hi">
            <div class="step-num">06 FIX &amp; LEARN</div>
            <div class="step-title">Execute &amp; Close</div>
            <div class="step-desc">Model-free <code>ActionRunner</code> executes DB fix, passes post-check, resolves ServiceNow &amp; drafts Learning Card.</div>
          </div>
        </div>

        <div class="grid-2">
          <div class="card blue">
            <div class="kicker">Deterministic Control + Resumability</div>
            <h3>Only 3 of 14 Workflow Nodes Call an LLM</h3>
            <ul>
              <li><code>classify</code>, <code>rca</code>, and <code>learning_card</code> call Vertex AI models; intake, fan-out fetches, dry-runs, approval gates, and remediation execution are deterministic Python nodes.</li>
              <li><code>RequestInput</code> interrupts persist across server restarts in ADK sessions so pending approvals survive deployments.</li>
              <li>Event-sourced read model: every state transition &amp; audit entry appends an ADK session event first (verified by automated state-store tests).</li>
            </ul>
          </div>
          <div class="card navy">
            <div class="kicker">Live Voice Redirection &amp; Safety</div>
            <h3>What Happens When an Engineer Interrupts</h3>
            <ul>
              <li><strong>Barge-in:</strong> Typing or speaking immediately sends <code>tts_cancelled</code> to halt audio across all participants.</li>
              <li><strong>Bounded Tools:</strong> <code>query_data</code> runs read-only SELECTs on Postgres; <code>show_on_screen</code> pushes tables/rollback plans to the Shared Canvas; <code>propose_remedy</code> swaps remedies cleanly.</li>
              <li><strong>Reject Loop:</strong> Rejecting an email proposal routes cleanly back to <code>04_WAR_ROOM</code> without re-running intake or triage.</li>
            </ul>
          </div>
        </div>
      </div>
    </div>
    <div class="bottom-bar"></div>
  </section>

  <!-- SLIDE 4: ARCHITECTURE -->
  <section class="slide">
    {header_bar()}
    <div class="body">
      <div>
        <h1 class="stitle">Deployed Cloud Architecture on Google Cloud</h1>
        <p class="slead">Live multi-project architecture running on Cloud Run with Cloud SQL, Vertex AI Search, Secret Manager &amp; ServiceNow PDI.</p>

        <div class="arch-row">
          <div class="arch-lbl">Events &amp; People</div>
          <div class="arch-cells">
            <div class="arch-cell">AutoSys / Airflow / Webhooks<div class="arch-sub">Config-driven <code>/webhooks/&#123;source&#125;</code></div></div>
            <div class="arch-cell">ServiceNow PDI (REST Sync)<div class="arch-sub">Two-way state &amp; history sync on boot</div></div>
            <div class="arch-cell mint">On-Call SRE &amp; Leads<div class="arch-sub">Shared Web UI + WebSocket Voice + Screen Share</div></div>
          </div>
        </div>

        <div class="arch-row">
          <div class="arch-lbl blue">ADK 2.0 &amp; Models</div>
          <div class="arch-cells">
            <div class="arch-cell blue">Classify Agent (<code>gemini-4-hydrogen</code>)<div class="arch-sub">Scope &amp; family routing • <code>gemini-decision-1</code> ready</div></div>
            <div class="arch-cell blue">RCA Agent (<code>gemini-4-argon</code>)<div class="arch-sub">Structured hypothesis ranking + <code>gs://</code> citations</div></div>
            <div class="arch-cell mint">Live War Room (<code>gemini-3.8-live</code>)<div class="arch-sub"><code>Runner.run_live</code> • Aoede • session resumption</div></div>
          </div>
        </div>

        <div class="arch-row">
          <div class="arch-lbl green">Grounding &amp; Tools</div>
          <div class="arch-cells">
            <div class="arch-cell mint">Vertex AI Search + GCS PDFs<div class="arch-sub">Datastore <code>ds-settlement-runbooks-v1</code></div></div>
            <div class="arch-cell">Read-Only SQL Guardrail<div class="arch-sub"><code>sqlglot</code> + rolled-back tx + masked cols</div></div>
            <div class="arch-cell">Declarative ActionRunner<div class="arch-sub">Sandbox dry-run + scoped SQL/HTTP/Cmd fixes</div></div>
          </div>
        </div>

        <div class="arch-row" style="margin-bottom: 14px;">
          <div class="arch-lbl">Google Cloud Runtime</div>
          <div class="arch-bar">Cloud Run (FastAPI + WebSocket Session Affinity) &bull; Cloud SQL PostgreSQL (<code>ro</code> &amp; <code>fix</code> roles) &bull; Secret Manager &bull; Cloud Storage &bull; Cloud TTS</div>
        </div>

        <div class="grid-3">
          <div class="card">
            <div class="kicker">Least-Privilege DB Security</div>
            <p>Cloud SQL splits access into <code>incidentops_ro</code> (read-only diagnosis) and <code>incidentops_fix</code> (scoped fix routines only; cannot drop tables or delete audit rows).</p>
          </div>
          <div class="card blue">
            <div class="kicker">Secret &amp; API Protection</div>
            <p>Mandatory <code>X-Webhook-Secret</code> on webhooks, <code>X-Operator-Key</code> on approvals/admin mutations, and HMAC-signed expiring email approval links.</p>
          </div>
          <div class="card mint">
            <div class="kicker">Resilience &amp; Observability</div>
            <p>Live ServiceNow hibernation banner auto-recovers on next poll; 20 s Gemini Live watchdog auto-reconnects stalled streams transparently.</p>
          </div>
        </div>
      </div>
    </div>
    <div class="bottom-bar"></div>
  </section>

  <!-- SLIDE 5: GEMINI ENTERPRISE MODELS & SERVICES USED -->
  <section class="slide">
    {header_bar()}
    <div class="body">
      <div>
        <h1 class="stitle">Gemini Enterprise Models, Tools &amp; Google Cloud Services</h1>
        <p class="slead">Exact model roles and Google Cloud services deployed in production (<code>GEMINI_MODE=adc</code> on project <code>gemini-inc-ops-hackathon</code>).</p>

        <table class="clean" style="margin-bottom: 18px;">
          <thead>
            <tr>
              <th style="width: 22%;">Capability Role</th>
              <th style="width: 28%;">Gemini / Google Service</th>
              <th>Exact Role in Deployed Prototype</th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td><strong>Fast Triage &amp; Tool Eval</strong></td>
              <td><span class="svc">gemini-4-hydrogen</span> (Vertex <code>global</code>)</td>
              <td>Structured incident classification (<code>output_schema=TriageResult</code>), scope gating (0.70 escalation threshold), project routing &amp; ADK <code>adk eval</code> tool-choice verification. <em>(Architecture ready to swap triage to <code>gemini-decision-1</code> once on Vertex AI.)</em></td>
            </tr>
            <tr>
              <td><strong>Deep Root Cause Analysis</strong></td>
              <td><span class="svc">gemini-4-argon</span> (Vertex <code>global</code>)</td>
              <td>Synthesizes AutoSys/deploy logs, read-only Cloud SQL diagnostic checks, and Vertex AI Search PDF passages into ranked hypotheses, confidence scores &amp; recommended remedy.</td>
            </tr>
            <tr>
              <td><strong>Multilingual Voice War Room</strong></td>
              <td><span class="svc green">gemini-3.8-live</span> (Vertex <code>us-central1</code>, Aoede)</td>
              <td>Bidirectional 24 kHz WebSocket voice via ADK <code>Runner.run_live</code> with affective dialog, proactive audio, tuned VAD barge-in, 1 fps video screen-share reading, and 4 languages (<code>en-IN</code>, <code>hi-en</code>, <code>ml-en</code>, <code>ta-en</code>).</td>
            </tr>
            <tr>
              <td><strong>Unstructured Knowledge RAG</strong></td>
              <td><span class="svc green">Vertex AI Search + Cloud Storage</span></td>
              <td>Discovery Engine unstructured datastore (<code>ds-settlement-runbooks-v1_1796298494487</code>) indexing GCS business-logic PDFs, returning cited snippets with <code>gs://</code> URIs.</td>
            </tr>
            <tr>
              <td><strong>Orchestration &amp; State</strong></td>
              <td><span class="svc">Google ADK 2.0 (2.15.1)</span></td>
              <td>14-node resumable <code>Workflow</code> graph, <code>LlmAgent</code> callbacks (<code>before_model_callback</code> / <code>before_tool_callback</code>), <code>SqliteSessionService</code> event log, and <code>adk web</code> observability traces.</td>
            </tr>
            <tr>
              <td><strong>Hosting, Data &amp; Security</strong></td>
              <td><span class="svc">Cloud Run • Cloud SQL • Secret Manager • Cloud TTS</span></td>
              <td>Auto-deployed via Cloud Build from GitHub; Cloud SQL PostgreSQL isolated logins; Secret Manager runtime keys; Studio voiceover automation (<code>en-US-Studio-Q</code>).</td>
            </tr>
          </tbody>
        </table>

        <div class="grid-2">
          <div class="card blue">
            <div class="kicker">Why Multi-Model Routing Matters</div>
            <p>Routing classification to lightweight <code>gemini-4-hydrogen</code>, deep synthesis to <code>gemini-4-argon</code>, and real-time speech/vision to <code>gemini-3.8-live</code> balances sub-second interactive War Room latency with high diagnostic accuracy.</p>
          </div>
          <div class="card">
            <div class="kicker">Model Armor + Callbacks</div>
            <p>ADK <code>before_model_callback</code> enforces prompt-injection screening and secret/PII redaction on every model turn, while <code>before_tool_callback</code> enforces SQL read-only rules before execution.</p>
          </div>
        </div>
      </div>
    </div>
    <div class="bottom-bar"></div>
  </section>

  <!-- SLIDE 6: HOW GROUNDED RAG WORKS -->
  <section class="slide">
    {header_bar()}
    <div class="body">
      <div>
        <h1 class="stitle">How Our Grounded RAG Pipeline Prevents Hallucinations</h1>
        <p class="slead">Combining deterministic Cloud SQL data checks with Vertex AI Search unstructured PDF runbooks inside bounded Context Scoper budgets.</p>

        <div class="rag-steps" style="margin-bottom: 18px;">
          <div class="step-box">
            <div class="step-num">STEP 1 • SIGNAL</div>
            <div class="step-title">Classify Family</div>
            <div class="step-desc"><code>gemini-4-hydrogen</code> identifies project (<code>settlement-batch</code>) &amp; incident family (<code>duplicate_data_load</code>).</div>
          </div>
          <div class="step-box hi">
            <div class="step-num">STEP 2 • LIVE SQL</div>
            <div class="step-title">Deterministic Checks</div>
            <div class="step-desc"><code>incidentops_ro</code> runs project YAML checks on Cloud SQL, finding <code>TXN_B02.csv, loads=2</code>.</div>
          </div>
          <div class="step-box">
            <div class="step-num">STEP 3 • SEARCH</div>
            <div class="step-title">Vertex AI Search</div>
            <div class="step-desc">Queries Discovery Engine <code>ds-settlement-runbooks-v1</code> with family, job ID &amp; SQL check terms.</div>
          </div>
          <div class="step-box">
            <div class="step-num">STEP 4 • BUDGET</div>
            <div class="step-title">Context Scoper</div>
            <div class="step-desc">Caps prompt cleanly: <code>max_rag_chunks=4</code>, <code>max_db_rows=20</code>, <code>max_log_chars=3500</code>, total <code>&le;12K</code> chars.</div>
          </div>
          <div class="step-box hi">
            <div class="step-num">STEP 5 • CITE</div>
            <div class="step-title">Grounded RCA</div>
            <div class="step-desc"><code>gemini-4-argon</code> cites <code>gs://.../duplicate_data_load_rules.pdf</code> &amp; picks <code>reverse_duplicate_load</code>.</div>
          </div>
        </div>

        <div class="grid-2">
          <div class="card blue">
            <div class="kicker">Why Signals Before Search Works Better</div>
            <h3>Querying with Classified Family + Live DB Findings</h3>
            <ul>
              <li>Naive log-string search misses operational rules when error messages are generic (like AutoSys <code>exit code 2</code>).</li>
              <li>Because IncidentOps runs read-only Postgres <code>data_checks</code> first, the Vertex AI Search query includes concrete findings (<code>duplicate_file_loads</code>, <code>TXN_B02.csv</code>), pulling the exact business rule PDF on the very first hop.</li>
              <li>Strict fallback: if Vertex AI Search is unreachable, local curated Markdown/PDF excerpts guarantee deterministic degraded operation.</li>
            </ul>
          </div>
          <div class="card navy">
            <div class="kicker">Context Overflow &amp; Citation Proof</div>
            <h3>Scoped &amp; Auditable by Design</h3>
            <ul>
              <li><strong>Zero Cross-Project Leakage:</strong> Only the resolved project's database glossary, tables, and datastore ID enter the prompt.</li>
              <li><strong>Audit Trail Telemetry:</strong> Every search logs <code>rag_datastore_queried</code> with <code>datastore_id</code>, hit count, and matched document titles into the ADK audit log.</li>
              <li><strong>Evidence Card Citation:</strong> The UI shows exact <code>gs://incidentops-kb-.../duplicate_data_load_rules.pdf</code> provenance alongside live DB rows.</li>
            </ul>
          </div>
        </div>
      </div>
    </div>
    <div class="bottom-bar"></div>
  </section>

  <!-- SLIDE 7: LIVE VOICE WAR ROOM & GUARDRAILS -->
  <section class="slide">
    {header_bar()}
    <div class="body">
      <div>
        <h1 class="stitle">Live Multilingual Voice War Room &amp; Safety Guardrails</h1>
        <p class="slead">One shared Gemini Live room per incident — enabling multi-engineer voice collaboration while strictly gating production changes.</p>

        <div class="grid-2" style="margin-bottom: 16px;">
          <div class="card mint">
            <div class="kicker">Real-Time Collaboration (WarRoomHub)</div>
            <h3>Shared Voice, Screen Share &amp; Shared Canvas</h3>
            <ul>
              <li><strong>4 Languages Supported:</strong> Switch live between English, Hinglish (<code>hi-en</code>), Malayalam/Manglish (<code>ml-en</code>), and Tanglish (<code>ta-en</code>).</li>
              <li><strong>Live Barge-In &amp; VAD:</strong> Tuned Voice Activity Detection + affective dialog lets engineers interrupt Aoede mid-sentence without losing context.</li>
              <li><strong>Screen Share Vision:</strong> Any participant can share their screen (~1 fps JPEG frames) so <code>gemini-3.8-live</code> inspects logs or dashboards directly.</li>
              <li><strong>Auto-Announcer &amp; Watchdog:</strong> Announces external approvals/pre-check blocks in-room; 20 s stall watchdog auto-reconnects dropped streams.</li>
            </ul>
          </div>
          <div class="card navy">
            <div class="kicker">War Room Guardrails (Never Mutates Directly)</div>
            <h3>Bounded Tools + Two-Gate HITL Safety</h3>
            <ul>
              <li><code>query_data</code>: Parses SQL via <code>sqlglot</code> in the project's dialect; rejects DDL/DML/subquery bypasses and masked columns; runs in rolled-back <code>READ ONLY</code> tx.</li>
              <li><code>show_on_screen</code>: Synchronizes audit query results, patch diffs, and rollback plans onto every attendee's Shared Canvas.</li>
              <li><code>propose_remedy</code> / <code>send_rca_email</code>: Runs Sandbox Dry-Run &amp; pre-checks, then pauses at the <strong>Approval Gate</strong>.</li>
              <li><strong>Hard Gate:</strong> Voice can <em>propose</em> fixes, never execute them — execution requires an operator click with <code>X-Operator-Key</code> or an expiring HMAC-signed email link.</li>
            </ul>
          </div>
        </div>

        <div class="card blue" style="padding: 14px 20px;">
          <div class="kicker">Safety Example: Pre-Check Blocking</div>
          <p style="margin:0;">If an engineer requests <code>force_success</code> on a job whose audit table shows an incomplete run or mapping error (<code>ERR_MAP_404</code>), the deterministic pre-check blocks the proposal, refuses HTTP approval (<code>409</code>), alerts the War Room, and steers back to the safe fix.</p>
        </div>
      </div>
    </div>
    <div class="bottom-bar"></div>
  </section>

  <!-- SLIDE 8: LIVE PROTOTYPE SCREENSHOTS -->
  <section class="slide">
    {header_bar()}
    <div class="body">
      <div>
        <h1 class="stitle">Working Prototype Screens (Captured Live on Cloud Run)</h1>
        <p class="slead">End-to-end execution of ServiceNow ticket <code>INC0010088</code> on <code>gemini-incidentops-605009415971.us-central1.run.app</code>.</p>
        <div class="shot-grid">
          <div class="shot-card">
            <img src="{s52}" alt="Live ServiceNow PDI UI" />
            <div class="shot-cap">1. Live ServiceNow PDI UI <span>INC0010088 • In Progress + Work Notes</span></div>
          </div>
          <div class="shot-card">
            <img src="{s72}" alt="Grounded Diagnosis and Evidence" />
            <div class="shot-cap">2. Cloud SQL Checks + Vertex AI Search RAG <span>98% Confidence • gs:// Cited</span></div>
          </div>
          <div class="shot-card">
            <img src="{s96}" alt="Live Voice War Room" />
            <div class="shot-cap">3. Live Voice War Room (Gemini 3.8 Aoede) <span>WS RTT 336ms • Live Hinglish</span></div>
          </div>
          <div class="shot-card">
            <img src="{s124}" alt="Resolved and Learning Card Saved" />
            <div class="shot-cap">4. Verified Postgres Fix &amp; Learning Card <span>Post-Check PASSED • Resolved</span></div>
          </div>
        </div>
      </div>
    </div>
    <div class="bottom-bar"></div>
  </section>

  <!-- SLIDE 9: SERVICENOW TWO-WAY SYNC & ENTERPRISE ADOPTION -->
  <section class="slide">
    {header_bar()}
    <div class="body">
      <div>
        <h1 class="stitle">Enterprise Integration, Two-Way ServiceNow Sync &amp; Economics</h1>
        <p class="slead">Zero-code multi-project configuration lets any organization plug in their own databases, schedulers &amp; ITSM workflows.</p>

        <div class="grid-2" style="margin-bottom: 18px; align-items: center;">
          <div class="shot-card">
            <img src="{s144}" style="height: 235px; object-fit: cover; object-position: top center;" alt="ServiceNow Ticket Resolved Verification" />
            <div class="shot-cap">Live ServiceNow Closure Verification <span>INC0010088 • State: Resolved</span></div>
          </div>
          <div class="card">
            <div class="kicker">How This Helps Other Enterprises</div>
            <h3>Plug-and-Play Platform (No Core Code Changes)</h3>
            <ul>
              <li><strong>Any Alert Source:</strong> Configure ServiceNow, AutoSys, Airflow, Alertmanager, or PagerDuty via <code>config/alert_sources.yaml</code> path/regex rules.</li>
              <li><strong>Any Database:</strong> SQLAlchemy + <code>sqlglot</code> dialect guardrails support PostgreSQL, SQLite, Snowflake, BigQuery, Oracle &amp; MySQL out of the box.</li>
              <li><strong>Declarative Fixes:</strong> Remedies (<code>code_fix_pr</code>, <code>reverse_duplicate_load</code>, <code>force_success</code>, <code>rerun_job</code>, <code>close_no_action</code>) live in YAML + <code>#admin</code> UI.</li>
              <li><strong>Resilient Sync:</strong> Automatically loads historical + in-flight ServiceNow tickets on startup and surfaces clear alerts if PDI hibernates.</li>
            </ul>
          </div>
        </div>

        <div class="grid-3">
          <div class="card blue">
            <div class="stat">191 / 191</div>
            <h3>Verified Automated Tests</h3>
            <p>Full <code>pytest</code> suite + ADK <code>eval</code> sets (<code>triage/</code> &amp; <code>war_room/</code>) + Gemini Live smoke verification.</p>
          </div>
          <div class="card mint">
            <div class="stat green">~50%+ Faster</div>
            <h3>Lower P1 MTTR</h3>
            <p>Eliminates 15–30 min manual log/runbook hunting; turns verified fixes into reusable Learning Cards.</p>
          </div>
          <div class="card">
            <div class="stat dark">~$0.12</div>
            <h3>Low Per-Incident Cost</h3>
            <p>Only 3 LLM nodes per workflow vs ~$25K/P1 downtime impact — high ROI for SRE &amp; FinOps teams.</p>
          </div>
        </div>
      </div>
    </div>
    <div class="bottom-bar"></div>
  </section>

  <!-- SLIDE 10: THANK YOU / CLOSING -->
  <section class="slide cover-grad">
    <div class="cover-hero">
      <div class="cover-ys">YOURSTORY</div>
      <div class="cover-presents">PRESENTS</div>
      <h1 class="cover-title" style="font-size:40px;">Build with <span class="spark">✦</span> Google Gemini</h1>
      <p class="cover-sub" style="margin-bottom: 26px;">Shape What's Next</p>
      <h2 style="font-size: 56px; font-weight: 700; margin: 0 0 14px;">Thank you</h2>
      <p style="font-size: 20px; color: #cbd5e1; margin: 0 0 28px;">Team One Man Army — Liju Mathew</p>
      <div class="cover-meta" style="margin-bottom: 18px;">
        <span>WITH SUPPORT FROM <strong>Google Cloud</strong></span>
        <span>POWERED BY <strong>H2S</strong></span>
      </div>
      <div class="pill-row">
        <span class="badge-dark">Prototype: {html.escape(CLOUDRUN_URL)}</span>
        <span class="badge-dark">GitHub: {html.escape(GITHUB_URL)}</span>
      </div>
      {(
          '<div class="badge-dark" style="margin-top: 14px; background: rgba(15, 23, 42, 0.72); border-color: rgba(148, 163, 184, 0.45); font-size: 14px;">'
          f'Judge Live Access (Approve / View email): Operator Key = <strong style="color:#ffffff;font-family:monospace;">{html.escape(operator_key)}</strong>'
          '</div>'
      ) if operator_key else ''}
    </div>
  </section>

</body>
</html>
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--include-judge-key",
        action="store_true",
        help="Inject OPERATOR_API_KEY (from env or GCP Secret Manager) onto Slides 1 and 10 for private hackathon judging upload.",
    )
    args = parser.parse_args()

    operator_key = fetch_operator_key() if args.include_judge_key else os.environ.get("OPERATOR_API_KEY", "").strip()

    OUT_HTML.parent.mkdir(parents=True, exist_ok=True)
    OUT_HTML.write_text(build_html(operator_key=operator_key), encoding="utf-8")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 720})
        page.goto(OUT_HTML.resolve().as_uri(), wait_until="networkidle")
        page.pdf(
            path=str(OUT_PDF),
            width="13.333in",
            height="7.5in",
            margin={"top": "0in", "right": "0in", "bottom": "0in", "left": "0in"},
            print_background=True,
        )
        browser.close()

    mb = OUT_PDF.stat().st_size / (1024 * 1024)
    print(f"Created PDF: {OUT_PDF} ({mb:.2f} MB)")
    if mb > 5.0:
        print("WARNING: PDF exceeds 5 MB upload limit!", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
