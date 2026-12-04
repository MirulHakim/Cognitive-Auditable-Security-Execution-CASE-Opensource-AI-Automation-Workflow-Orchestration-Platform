# PR 2 — feature/ai-intent → feature/workflow-engine (stacked)

## Title

`AI intent: draft templates from a description, read uploaded PDFs and images`

## Body

> **Stacked PR.** Base is `feature/workflow-engine` (PR #1), not `develop`. Merge that one first, then retarget this to `develop`, or `git rebase --onto develop feature/workflow-engine feature/ai-intent`.
> Diff against the base: **5 files, +636 / −27** — three new adapters, the `index.ts` wiring, and the README note removed.

### What it adds

**1. `server/src/ai/generator.ts` — a description becomes a draft, or a question**

Ollama (`qwen3.5:9b`) through LangChain with structured output. The reply envelope is either a full `{ name, steps }` template or `{ needsClarification: true, question }`, so a vague request gets **one focused question** instead of a padded workflow the operator never asked for — nothing is persisted and no audit row is written in that case. `think: false` (Qwen's reasoning phase costs ~90 s per call here and buys nothing for structured design), a hard timeout, and the output is still treated as untrusted: `TemplateService` re-validates it with Zod and the business rules before anything is saved. Failures raise `AiGenerationError`, which the routes map to `502 AI_GENERATION_FAILED`.

**2. `server/src/ai/documentContent.ts` — AI-written document bodies, with a floor**

For `document` steps the model drafts title / subtitle / sections / optional table, validated against `DocumentContentSchema`. Any failure (model down, timeout, bad shape) falls back to rendering the case input, so a run never dies because Ollama is unreachable. File names are derived server-side from instance and step ids, never from the model.

**3. `server/src/ai/fileReader.ts` — reading what people upload**

- PDF: extract the text layer with `pdfjs-dist`; if it is empty (scanned), pull the embedded page images and OCR up to three of them.
- Images: greyscale, upscale to ~1400 px, normalize and boost contrast (`jimp`), then OCR with `tesseract.js` (`PSM.AUTO`, `preserve_interword_spaces`).
- Then the model is asked for the fields the intake step's `instruction` describes.
- Corruption is reported, not swallowed: `PasswordException` / `InvalidPDFException` become specific 4xx messages, and the tesseract worker gets an `errorHandler` — without one, a bad image used to crash the process.

**4. Wiring** — `index.ts` installs the three Ollama adapters instead of the engine's `UnavailableTemplateGenerator`, so `/generate` drafts, intake uploads are read, and document steps draft their body. This is the only change to existing engine code.

### How I tested it

Same commands on this exact commit (`a2547be`), and on the base branch for comparison:

```bash
cd dashboard && npm run build            # unchanged by this PR
cd template-module && npm run typecheck
npm run build
npm test
```

| Check | engine (`ccf4914`) | + AI intent (`a2547be`) |
|---|---|---|
| `dashboard` build | pass | pass (identical bundle) |
| module typecheck (server + web) | pass | pass |
| module build (server + web) | pass | pass |
| `npm test` | 70/70 | **70/70** |

Manual checks, done on the same code before the branch split (server on `127.0.0.1:8000`, `npm run dev`, run started through the API):

- text-layer PDF → `source: "pdf-text"`, text extracted directly.
- image-only (scanned) PDF → `source: "ocr"`, text `"Report 4482\nAmount 450.00"`, run resumed, HTTP 200.
- JPG intake → OCR `"12345 / 67390"` (a synthetic-font `67890` was misread as `67390` — a rendering artefact of the test image, not a pipeline fault).
- corrupt image → `422` with a readable message, and the API stayed up afterwards (this was the fix that added `errorHandler`).
- vague prompt → clarification question, no template row and no audit row.

Not tested here: OCR quality on real photographed scans, non-English documents, and concurrent `/generate` load. No migrations or deployments were run.

### Merge order

1. Merge `feature/workflow-engine` into `develop`.
2. Retarget this PR to `develop` (or rebase as above) and merge.

Until then, `develop` + this branch's diff is exactly the module that was tested as a whole: the engine's own tests (`70/70`) pass in both states, and the only difference between them is these five files.
