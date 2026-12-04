# Demo script — CASE dashboard + workflow module (9:30)

One screen: a terminal and a browser on **http://localhost:5174**. The dashboard
is the only UI, and the single FastAPI app in `backend/` serves every route under
`/api` — there is no second server and no auth gateway.

---

## Before the room (not timed)

```bash
./start-dev.sh                     # Windows: .\start-dev.ps1
```

One command creates `backend/.env` (generating `AUTH_JWT_SECRET` and
`VAULT_MASTER_KEY`), runs `npm ci` when `dashboard/node_modules` is missing,
starts PostgreSQL on `127.0.0.1:5433` and waits for it to be healthy, applies
migrations `001`–`014`, then runs FastAPI on `:8000` with reload and Vite on
`:5174` with HMR.

Then finish the two things an empty database cannot generate for itself:

1. sign in with the first Google account — it becomes the root admin and lands on
   `/setup`. Set the workspace name, point Ollama at `http://127.0.0.1:11434`
   (**Test connection** fills the model list), then either seal the SMTP mailbox
   or choose **Skip for now**;
2. invite the demo operators from Settings → Members, and sign each one in once so
   the roster is populated.

Have ready: a PDF or phone photo for the intake beat (`samples/invoice.pdf`), and
one approved template + one paused run as fallback.

Checklist: `curl http://127.0.0.1:8000/health` →
`{"status":"ok","database":true,"workflow":true}`; the dashboard loads at
`http://localhost:5174`.

For the built bundle instead of the dev server, in a second terminal:

```bash
cd dashboard && npm run build && npm run preview   # http://localhost:4174
```

`npm run preview` serves the built bundle **and** proxies `/api` to `:8000`, so
the browser still sees a single origin and there is no CORS entry to set.

---

## 0:00 — Launch (40 s)

**Do:** terminal, then the browser on the dashboard.

```bash
curl http://127.0.0.1:8000/health
```

**Say:** "One FastAPI process on :8000 talking to PostgreSQL on 5433, and one React
console on :5174. Every route the browser calls is `/api` on that same backend —
one process, one database, one audit chain."

## 0:40 — Sign-in is an invite list (40 s)

**Do:** profile menu → sign out → sign in with Google as the invited admin. Point
at the login screen: there is no password form and no self-service sign-up.

**Say:** "Identity is Google OAuth and the session lives in an HttpOnly cookie, so
the token never reaches JavaScript. Access is still a whitelist: the first account
on an empty database becomes root admin, and after that only invited addresses get
in — anyone else is bounced with INVITATION_REQUIRED."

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

**Do:** sign out → sign in as the auditor account: approve/reject and Start run are
gone, Employees disappears from the sidebar. Then force the call. In DevTools →
Application → Cookies copy the `case_session` value and replay the request with it:

```bash
curl -s -o /dev/null -w "%{http_code}\n" -X POST \
  -H "Cookie: case_session=<paste-value>" -H "content-type: application/json" \
  -d '{"approved":true}' http://127.0.0.1:8000/api/instances/<RUN_ID>/respond
```

**Say:** "403 — the server is the boundary; the UI is a courtesy."

## 9:10 — Close (20 s)

**Say:** "Templates with human approval, runs that pause for people, a verifiable
audit chain, and AI that asks before it guesses — all driven from one console."

---

## If something stalls

- **AI step fails** — the AI steps need Ollama. Check Settings → Workspace &
  System Settings (or re-run `/setup`) and that `OLLAMA_MODEL` is pulled. The rest
  of CASE still runs without it.
- **Sign-in fails with `GOOGLE_NOT_CONFIGURED`** — `GOOGLE_CLIENT_ID` /
  `GOOGLE_CLIENT_SECRET` are missing from `backend/.env`, or the console redirect
  URI is not exactly `http://localhost:5174/api/auth/google/callback`.
- **Run already finished** — use the pre-started run paused at its gate.
- **Upload rejected** — the gate must be an `intake` step and the file type must
  be in its `acceptedFileTypes`.
- **Dashboard blank or 401s** — check FastAPI is on :8000 and open the console via
  `npm run dev` (:5174) or `npm run preview` (:4174); both proxy `/api`. Opening
  `dist/index.html` directly will not.

## Reset between rehearsals

```bash
docker compose down -v && docker compose up -d postgres
cd backend && python -m src.storage.migrate && python -m src.storage.checkpoint_setup
```

Then sign in again: with no active admin, the first Google sign-in becomes root
admin and `/setup` runs from a clean slate.
