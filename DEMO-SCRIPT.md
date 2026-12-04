# Demo script — CASE dashboard + workflow module (9:30)

One screen: a terminal and a browser on **http://localhost:4174**. The dashboard
is the only UI; `template-module` serves `/api` and nothing else.

---

## Before the room (not timed)

```bash
docker compose up -d                     # Postgres 16 on 127.0.0.1:5433, db template_module
docker compose exec postgres createdb -U postgres template_module

cd template-module/api
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt   # macOS/Linux: .venv/bin/python
cp .env.example .env                      # DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:5433/template_module
.venv/Scripts/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
echo "API on :8000 — terminal window 1 (migrations run on startup)"

cd ../../dashboard
npm ci && npm run build && npm run preview   # http://localhost:4174 — window 2
```

`npm run preview` serves the built bundle **and** proxies `/api` to `:8000`, so
there is no CORS entry to set and no `VITE_API_BASE`. The API is the FastAPI
service in `template-module/api`; the old Express server in
`template-module/server` still exists for side-by-side comparison but is not
part of the demo.

Have ready: a PDF or phone photo for the intake beat (`samples/invoice.pdf`), and
one approved template + one paused run as fallback.

Checklist: `curl http://127.0.0.1:8000/api/health` → `{"status":"ok"}`; dashboard
loads at `http://localhost:4174` (use `localhost`, not `127.0.0.1` — the preview
binds IPv6 only); signed in as `aisyah@workspace.local`.

---

## 0:00 — Launch (40 s)

**Do:** terminal, then the browser on the dashboard.

```bash
curl http://127.0.0.1:8000/api/health
```

**Say:** "One FastAPI process on :8000 talking to PostgreSQL on 5433, and one built
console on :4174. No dev server — this is the bundle that would ship, and it
proxies /api so the browser sees a single origin."

## 0:40 — Sign-in is a whitelist (40 s)

**Do:** profile menu → sign out → sign in as `aisyah@workspace.local` (admin).
Point at the hint that the email must belong to an invited member.

**Say:** "Access is a whitelist, not a password form: an admin invites an email,
and only those addresses can act. The identity travels as an operator header,
which the API validates on every request."

## 1:20 — Workflows list (40 s)

**Do:** open **Workflows**. Show the status columns: PENDING vs APPROVED,
inactive vs active, and the `AI DRAFTED` badge.

**Say:** "A template is a list of ordered steps: review, validation, approval,
intake, document, notification. Two independent facts about it — how it was made
(manual or AI-drafted) and whether a human approved it. Only the second decides
whether it can run."

## 2:00 — Build one by hand, and get refused (60 s)

**Do:** New workflow → name "Pothole complaint" → add review → validation →
approval. Then add a second approval **before** the validation step and save.

**Say:** "Rules are enforced server-side." *(error appears)* "It refuses rather
than storing something incoherent." Fix the order, save.

**Say:** "Saved as PENDING and inactive. Nothing runs until a human approves it."

## 3:00 — The same thing from a sentence (70 s)

**Do:** **Generate with AI** → prompt: `make a workflow for complaints`.

**Say:** "This is where a naive system invents five steps and calls it done." The
answer is **one clarifying question**, with nothing saved and no audit row.

**Do:** answer in one prompt: *"Complaint about a pothole; a clerk checks the
report is complete, the supervisor approves, the resident uploads a photo for the
AI to read, and a reply letter is produced."*

**Say:** "Now it drafts — labelled AI DRAFTED, still PENDING. The model proposes;
it cannot approve or activate."

## 4:10 — Approval (40 s)

**Do:** open the draft → Approve. Badge flips to APPROVED and active.

**Say:** "Only a permitted human can do that, and the approval is written to the
audit trail with the operator id."

## 4:50 — Run it (50 s)

**Do:** **Runs** → Start run → pick the approved template, fill two case fields
(subject, address). The run pauses at the first gate.

**Say:** "A run is a LangGraph state machine checkpointed in Postgres, so a paused
run survives a restart. It is waiting for a person, not looping."

## 5:40 — The AI reads an upload (60 s)

**Do:** in the run detail, the paused **intake** step shows an upload control.
Choose `samples/invoice.pdf` → upload. The extracted text appears and the run
moves on.

**Say:** "PDF text layer when there is one, otherwise the page images are OCR'd —
greyscale, upscaled, then Tesseract — and the model returns the fields the step
asked for. A corrupt file is refused with a clear error instead of killing the
process."

## 6:40 — Document out (40 s)

**Do:** approve the next gate; when the document step completes, click the
document link.

**Say:** "The document step writes a real file into a contained output directory
and records the path on the step, so the artifact is auditable."

## 7:20 — Audit trail (50 s)

**Do:** open **Audit Trail** → **Verify**.

**Say:** "Every event's hash covers its own payload and the previous hash, so the
chain is tamper-evident: change one row in the database and this check fails."
Point at the event list: actor, action, target.

## 8:10 — Roles are enforced, not decorated (60 s)

**Do:** sign out → sign in as `chong@workspace.local` (auditor): approve/reject
and Start run are gone, Employees disappears from the sidebar. Then force the
call:

```bash
curl -s -o /dev/null -w "%{http_code}\n" -X POST \
  -H "x-operator-id: chong@workspace.local" -H "content-type: application/json" \
  -d '{"approved":true}' http://127.0.0.1:8000/api/instances/<RUN_ID>/respond
```

**Say:** "403 — the server is the boundary; the UI is a courtesy."

## 9:10 — Close (20 s)

**Say:** "Templates with human approval, runs that pause for people, a verifiable
audit chain, and AI that asks before it guesses — all driven from one console."

---

## If something stalls

- **AI step fails** — on an engine-only build `/generate` returns
  `502 AI_GENERATION_FAILED` by design; the adapters live in `feature/ai-intent`
  and need Ollama. Fall back to the prepared template.
- **Run already finished** — use the pre-started run paused at its gate.
- **Upload rejected** — the gate must be an `intake` step and the file type must
  be in its `acceptedFileTypes`.
- **Dashboard blank or 401s** — check uvicorn is on :8000 and the preview is on
  :4174 (`npm run preview`), which proxies `/api`; opening `dist/index.html`
  directly will not.

## Reset between rehearsals

```bash
docker compose down -v && docker compose up -d
docker compose exec postgres createdb -U postgres template_module
npm run migrate -w server
```
