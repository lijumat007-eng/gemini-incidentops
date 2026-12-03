# ServiceNow PDI setup for the IncidentOps demo

You raise an incident in your ServiceNow PDI. IncidentOps then:
1. picks it up and marks it In Progress;
2. diagnoses the problem against the local Postgres "company system" and runs the War Room;
3. after your approval, fixes Postgres and verifies the fix;
4. resolves the ticket, with resolution notes saying what was done.

**No tables, no app, no custom fields in ServiceNow.** IncidentOps uses the standard `incident` table. If App Engine Studio is open, close it (✕, then Cancel).

---

## Part A: in the PDI (about 10 minutes, once)

Use the classic UI: open your instance URL, then use the **All** menu (top left) and its filter box.

### 1. Assignment group
IncidentOps only picks up tickets assigned to this group, so other tickets in the PDI are never touched.

1. **All → User Administration → Groups → New**
2. Name: **`IncidentOps Batch SRE`** (exactly this; it's in `config/alert_sources.yaml`)
3. Description: `Incidents handled by Gemini IncidentOps`
4. **Submit**

### 2. Integration user
IncidentOps signs in as this user, never as admin.

1. **All → User Administration → Users → New**
2. Fill in the form:
   - User ID: **`incidentops.integration`**
   - First name `IncidentOps`, Last name `Integration`
   - Tick **Web service access only** (it can't log in to the UI)
   - Leave **Active** ticked
3. **Submit**, then reopen the user.
4. Click **Set Password**, choose a strong password, and copy it into your own notes. **Don't paste it into chat.** If "Password needs reset" is ticked, untick it and **Update**.
5. **Roles** tab → **Edit…** → add **`itil`** → **Save**. This lets it read and update incidents and create change requests.
   - If calls later fail with HTTP 403, also add **`snc_platform_rest_api_access`**.

### 3. Check the resolution codes (1 minute)
Open any incident, go to the **Resolution Information** tab and open the **Resolution code** list.

IncidentOps uses these codes:

| When the incident is fixed by | Resolution code |
|---|---|
| A no-code fix | **Solution provided** |
| A code-fix PR | **Resolved by change** |
| Closing it with no change | **No resolution provided** |

If your list uses different wording, set `close_code:` on that remedy in the project YAML.

---

## Part B: on your laptop (once)

### 4. Credentials in `backend/.env`
Edit the file yourself:
```
SERVICENOW_MODE=pdi
SERVICENOW_INSTANCE_URL=https://dev403416.service-now.com
SERVICENOW_USER=incidentops.integration
SERVICENOW_PASSWORD=<the password from step 2>
```

### 5. Start the app and test the connection
From `backend/`, start the app:
```powershell
uv run uvicorn app.main:app --port 8000
```
In a second PowerShell window, ask it to poll:
```powershell
Invoke-RestMethod -Method Post http://localhost:8000/api/servicenow/poll
```
- **`picked_up` is empty:** the connection works, and there are no tickets yet.
- **HTTP 502:** check the URL, user, password and role (step 2).
- **HTTP 409:** `SERVICENOW_MODE` isn't `pdi`. Restart the app after editing `.env`.

---

## Part C: each demo run

### 6. Break the Postgres data to match the story
From `backend/` (without `--open`: here the ticket is the alert):
```powershell
uv run python scripts/pg_setup.py seed
```
```powershell
uv run python scripts/pg_setup.py scenario agent_restart
```

### 7. Raise the ticket in the PDI
1. **All → Incident → Create New**
2. Fill in the form:
   - **Caller:** any user, e.g. yourself
   - **Short description / Description:** see the table below. Put the job name in UPPER_SNAKE_CASE and the date as `YYYY-MM-DD` (today's date).
   - **Impact** and **Urgency:** 1 or 2. This sets the priority, which becomes P1/P2.
   - **Assignment group:** **IncidentOps Batch SRE**
3. **Submit**. The ticket starts in state **New**.

Replace `YYYY-MM-DD` with **today's date**: the scenarios in step 6 break today's data, and a different date finds nothing to check. You can also leave the date out; the alert mapping then uses today.

| Scenario (step 6) | Short description | Description (use today's date) | What IncidentOps should do |
|---|---|---|---|
| `agent_restart` | AutoSys Fail: AUTOSYS_FX_RECON status FAILURE (exit -656) | AutoSys marked AUTOSYS_FX_RECON FAILURE (exit -656): the agent on fxbatch-02 restarted during a network blip right after the job finished writing its output. Business date YYYY-MM-DD *(today)*. | **Force success**, straight to approval (no War Room) |
| `network_blip` | AutoSys Fail: AUTOSYS_EOD_GL_POSTING exited with code 1 | AUTOSYS_EOD_GL_POSTING failed: connection reset by peer during a network blip at 41% of postings; the partial batch was rolled back. The network has since recovered. Business date YYYY-MM-DD *(today)*. | **Re-run**. Force success would be blocked. |
| `missing_mapping` | AutoSys P1 Batch Fail: AUTOSYS_EOD_SETTLEMENT exited with code 127 | Job AUTOSYS_EOD_SETTLEMENT failed with exit code 127 after release v2.14.0: stage 2 could not resolve the target_table handle. Business date YYYY-MM-DD *(today)*. | **Config fix (DB)**, or the code-fix PR, discussed in the War Room |
| `duplicate_file` | AutoSys P1 Batch Fail: AUTOSYS_EOD_SETTLEMENT exited with code 2 | Job AUTOSYS_EOD_SETTLEMENT failed with exit code 2: control total mismatch, the settlement total does not match the upstream manifest. Business date YYYY-MM-DD *(today)*. | The data check finds the duplicate file, then **Reverse duplicate load** |

### 8. Watch it happen
- **Within about 30 s** (or straight away with `Invoke-RestMethod -Method Post http://localhost:8000/api/servicenow/poll`), the ticket moves to **In Progress** with an IncidentOps work note.
- **In IncidentOps** (http://localhost:8000), the incident appears with the ServiceNow number. Follow it: diagnosis, War Room, approval.
- **After you approve:** IncidentOps fixes Postgres and re-checks the data. The ticket goes to **Resolved**, with the resolution code and notes saying what was done and what the post-check confirmed.
- **Code-fix PR:** a **Change Request** is also created in the PDI.

### Notes
- **Which tickets it loads and polls:** On startup, IncidentOps syncs all tickets assigned to `IncidentOps Batch SRE` (`New`, `In Progress`, and historical `Resolved`/`Closed`/`Canceled` tickets). Ongoing 30 s polls pick up `New` tickets (moving them to `In Progress`) and sync external resolutions or group transfers back into IncidentOps.
- **No job name in the ticket:** it still becomes an IncidentOps incident, sent to a person (project "unassigned"). It never goes to a guessed project.
- **The ticket's Correlation ID** (a standard field) can also hold the job name, if a monitoring tool fills it.
- **PDIs hibernate after about 10 days of no use.** Wake yours at developer.servicenow.com before a demo; if the PDI is asleep, IncidentOps displays a warning banner with a link to wake it and retries automatically every 30 s.
