# CASE Document Generator — formats, templates and remediation

This page describes the Document Generator as implemented in
`backend/src/workflow/document_engine.py`,
`backend/src/workflow/document_formats.py`,
`backend/src/workflow/document_service.py` and
`backend/src/workflow/document_routes.py`. The rest of the workflow engine is
described in [`README.md`](README.md).

## 1. Supported formats

| Format | Managed template upload/draft | Custom workflow output | MIME type |
|---|---|---|---|
| `DOCX` | yes | yes | `application/vnd.openxmlformats-officedocument.wordprocessingml.document` |
| `XLSX` | yes | yes | `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet` |
| `PDF` | yes | yes | `application/pdf` |
| `JSON` | yes | yes | `application/json` |
| `HTML` | yes | yes | `text/html; charset=utf-8` |
| `CSV` | no | yes | `text/csv; charset=utf-8` |
| `PPTX` | no | yes | `application/vnd.openxmlformats-officedocument.presentationml.presentation` |

Managed templates are the existing `document_templates` library (Personal and
Workspace scope, admin-only Workspace sharing/deletion). No new approval flow was
added for the document library; workflow template approval and AI-draft pending
rules are unchanged. CSV and PPTX are generated formats only.

The format check constraints are widened by
`backend/migrations/023_document_formats.sql`:

* `document_templates.format` allows `DOCX, XLSX, PDF, JSON, HTML`.
* `generated_documents.format` allows `DOCX, XLSX, PDF, JSON, HTML, CSV, PPTX`.

Apply migration 023 before storing HTML templates or HTML/CSV/PPTX generated
documents.

## 2. Defect remediation

| ID | Defect | Change |
|---|---|---|
| P1.1 / P2.1 / P2.2 | PDF templates were flattened to unrelated text by the fallback and lost tables, columns, images and headings. | PyMuPDF now extracts ordered layout pages (headings, paragraphs, grid tables with column widths, images, multi-column blocks). The stored HTML blueprint is used by WeasyPrint; the ReportLab fallback renders the same layout pages. Unsupported elements are recorded in `fallback_unsupported` and the fallback refuses with `PDF_FALLBACK_UNSUPPORTED` instead of silently flattening. |
| P1.2 | XLSX template loops stopped after 20 blocks and could leave unresolved tokens in the output. | Loop expansion continues until no loop tokens remain, with a 1000-block safety limit (`XLSX_LOOP_LIMIT_EXCEEDED`). Any leftover placeholder or template tag raises `XLSX_UNRESOLVED_TOKEN`. Formulas below a repeated row are translated by openpyxl. |
| P2.3 | JSON templates with array/loop syntax compiled into meaningless data. | Token and schema extraction and compilation reject `{{items[].name}}`, `{% ...` and `{# ...` with `JSON_LOOP_UNSUPPORTED`. |
| P2.4 / P3.1 | Legacy builders rejected uppercase extensions and Excel coerced numeric-looking strings. | The legacy PDF, Word and Excel builders check the extension case-insensitively and never append a duplicate extension. The legacy Excel builder writes cell strings as strings (no numeric coercion). |
| P2.5 | Scanned PDF templates had no readable text and could not be templated. | Text-less PDF pages are OCRed with the existing Tesseract path (`eng+msa` by default) and become text-only template pages. Mixed PDFs OCR only the scanned pages. Real Tesseract is covered by tests. |
| P2.6 | Custom JSON accepted missing/empty/invalid payload shapes. | JSON payloads require a non-empty title and non-empty content (object, string or array); validation runs for both AI synthesis and compilation. |
| P3.2 | Missing required placeholder values silently became blank. | Placeholders default to `required: true`; missing required values raise `DOCUMENT_REQUIRED_VALUE_MISSING`. A placeholder explicitly marked `required: false` (or `optional: true`) stays blank. Array placeholders are optional. |
| P3.3 | Storage `OSError`s could leak server paths or escape as unhandled errors. | Template upload, template read, generated file read/write and record-save failures return `DOCUMENT_STORAGE_FAILED` (500) with a generic message, never a path. Partial files are removed on failure. |
| P3.4 | XLSX preview reported `truncated: false` when the 60-row preview cap was reached. | The XLSX row cap sets `truncated: true` and appends an ellipsis line; small sheets stay untruncated. |
| Section 6 | PyMuPDF 1.24+ exposes the `pymupdf` module; `import fitz` broke on newer installs. | `_pymupdf_module()` tries `pymupdf` then `fitz`. Integration tests import `pymupdf`. |

## 3. Template lifecycle and API

Routes are in `document_routes.py` and all authenticate through the existing
session dependency, enforce the existing document permissions and audit through
the existing audit port:

* `GET /api/documents` — library listing.
* `POST /api/documents/templates` — upload a template (`DOCX`, `XLSX`, `PDF`,
  `JSON`, `HTML`); scope `PERSONAL` or `WORKSPACE` (admin).
* `DELETE /api/documents/templates/{template_id}` — delete a template and its
  stored file.
* `GET /api/documents/templates/{template_id}/preview` — **new**; readable text
  preview with placeholders visible, audited as `DOCUMENT_PREVIEWED` on
  `document_template:{id}`.
* `POST /api/documents/test-generate` — generate from a template with supplied
  values.
* `GET /api/documents/generated/{document_id}/preview` — generated preview;
  audit details never include the document name or text.
* `DELETE /api/documents/generated/{document_id}` — delete a generated document
  and its stored file.
* `GET /api/documents/{kind}/{document_id}/download` — download a stored file.

Template metadata now also exposes `layoutSource`, `layoutLimitations`,
`ocrPages` and `tableCount` in `template_to_json`.

The dashboard documents library accepts `.html` templates, shows the new formats
and upload hint; the workflow editor's `document` node lists all seven
`outputFormat` options. Workflow rules, `schemas.py` and the AI drafter's
`CONFIG_RULES` accept the new formats; any other format is rejected with
`document-format`.

### Template upload security limits

Uploads are checked before a file is stored or parsed. The upload route reads at
most `MAX_TEMPLATE_BYTES` (15 MB) and rejects larger files with
`DOCUMENT_TOO_LARGE` (413); the document service also enforces the configured
`MAX_UPLOAD_BYTES` limit (default 15 MB).

* **File signatures:** DOCX and XLSX uploads must start with the ZIP local-file
  header `PK\x03\x04`; PDF uploads must start with `%PDF-`. JSON and HTML
  uploads must be UTF-8 text without NUL bytes; JSON must start with `{` or `[`,
  and HTML must start with `<`. Other content returns
  `DOCUMENT_SIGNATURE_INVALID`.
* **Macro rejection:** macro-enabled extensions (`docm`, `dotm`, `xlsm`, `xltm`,
  `xlsb`, `xlam`, `pptm`, `potm`, `ppsm`, `sldm`, `ppam`) are rejected with
  `DOCUMENT_MACRO_REJECTED`. Inside DOCX/XLSX archives, any part whose name
  contains `vbaproject` or ends with `.vba` is rejected. `[Content_Types].xml`
  is also rejected if it contains `macroenabled` or `vbaproject`
  (case-insensitive).
* **Archive limits:** a DOCX/XLSX archive may contain at most 2000 parts
  (`DOCUMENT_ARCHIVE_TOO_MANY_FILES`), expand to at most 100 MB
  (`DOCUMENT_ARCHIVE_TOO_LARGE`, 413), and may not exceed a 100:1 compression
  ratio (`DOCUMENT_ARCHIVE_COMPRESSION_RATIO`). The service checks the declared
  ZIP sizes first as an early guard, then streams every part to count actual
  decompressed bytes, so forged ZIP headers cannot hide an oversized or
  high-ratio archive. Directory-like parts with data are counted too. Corrupt
  Office packages return `DOCX_INVALID` or `XLSX_INVALID`.
* **Content safety:** HTML and image validation rules are described in
  `HTML custom output and HTML templates` below. Values filled into DOCX/XLSX
  templates are escaped or kept as literal text, as described in
  `Placeholders and repeating blocks` and `Multi-sheet XLSX`.

## 4. Placeholders and repeating blocks

* Placeholders use `{{key}}` (nested keys such as `{{customer.name}}` use dots;
  dot keys are also expanded into nested dictionaries for Jinja-based DOCX
  templates).
* Schema resources include `placeholders` with `key`, `label`, `type`, `hint`
  and `required`. Missing required values are rejected before any compiler runs.
* DOCX placeholders use the existing `docxtpl` loops. Template values are
  XML-escaped with Jinja autoescaping before insertion, so characters such as
  `&`, `<` and `>` stay intact and cannot inject Word XML.
* XLSX loops expand repeating rows (no 20-block cap; 1000-block safety limit).
* JSON does not support loops (`JSON_LOOP_UNSUPPORTED`).
* HTML templates support only `{% for item in items %}...{% endfor %}` and
  `{{placeholder}}` syntax. Any other `{% ... %}` tag or `{# ... #}` comment
  raises `HTML_LOOP_UNSUPPORTED`. Loop fields are collected into schema `loops`.
  Values are HTML-escaped before insertion, and the rendered HTML is sanitised
  again.

## 5. PDF template extraction, OCR and layout limits

### Structured extraction

PyMuPDF reads each page into `layout_pages` with ordered blocks:

* `heading` / `paragraph` (text, alignment, bold; font size used to classify
  headings);
* `table` (rows, column widths from detected grid lines or cell edges);
* `image` (embedded image bytes, size);
* `columns` (side-by-side text columns as a block containing per-column blocks).

`schema["tables"]` lists tables with page number, rows and column count.
Merged cells are preserved as blank cells in their extracted row (the schema
does not store HTML span metadata). The stored `layout_blueprint_html` plus
`schema["layout_pages"]` are saved with the template; `layout_blueprint_html` is
not returned in placeholders.

`schema["layout_source"]` is `STRUCTURED` when PyMuPDF layout was read, or
`TEXT_ONLY` with `layout_extraction_unavailable` and `fallback_unsupported`
`layout extraction unavailable`.

`schema["layout_limitations"]` can include:

* `ocr_text_only` — page text came from OCR; no positional layout exists;
* `vector_graphics_present` / annotations — elements outside tables that the
  fallback cannot reproduce;
* `table_detection_failed` / `table_detection_unavailable` — table layout could
  not be preserved;
* `layout_extraction_unavailable` — PyMuPDF unavailable; text-only extraction.

Any non-empty `fallback_unsupported` causes the ReportLab fallback to raise
`PDF_FALLBACK_UNSUPPORTED` (422) rather than emit a flattened document. If no
placeholder tokens exist, a `{{content}}` paragraph is added at the top of page 1
and the schema is marked `auto_content: true`.

### Rendering

* **Custom PDF**: WeasyPrint HTML renderer first; if WeasyPrint or its native
  libraries are unavailable, the ReportLab fallback preserves title, subtitle,
  headings, paragraphs/runs, lists, tables, images, page breaks, page size,
  margins, header and footer (`{page}` is replaced with the page number).
* **Template PDF**: WeasyPrint renders the stored HTML blueprint; fallback uses
  `render_pdf_layout_reportlab` over `layout_pages`, preserving headings,
  paragraphs, tables (column widths proportional), images and columns. Filled
  placeholder values are HTML-escaped before they enter the blueprint.

### OCR configuration

OCR reuses `backend/src/ai_intent/file_reader.py` (`_ocr_scanned_pdf`), which
now returns `page_texts` so per-page OCR mapping is possible.

| Environment variable | Default | Meaning |
|---|---|---|
| `CASE_OCR_ENABLED` | `true` in config; host `.env` sets `false` | Enables OCR. When false, scanned template extraction fails with `OCR_DISABLED` (503). |
| `CASE_OCR_LANG` | `eng+msa` | Requested Tesseract languages. Every requested pack must be installed, otherwise `OCR_LANGUAGE_UNAVAILABLE` (503). |
| `CASE_TESSERACT_CMD` | system `tesseract` | Path to the Tesseract binary. |
| `CASE_TESSDATA_DIR` | system tessdata | Optional folder holding downloaded language packs. |
| `CASE_OCR_TIMEOUT_SECONDS` | `60` | OCR timeout per page. |
| `CASE_OCR_PDF_DPI` | `200` | Render DPI for scanned PDF pages. |
| `CASE_OCR_PDF_MAX_PAGES` | `10` | Maximum OCRed pages. |

Missing `pytesseract`/Tesseract reports `OCR_UNAVAILABLE` (503); an empty scan
reports `PDF_OCR_EMPTY` (503); an encrypted PDF reports `PDF_ENCRYPTED`. OCR text
on pages is read as plain lines (no font/table positions), so the fallback error
message list includes `ocr_text_only` in `layout_limitations`.

## 6. Custom payload schemas

All custom payloads are validated before compilation
(`validate_custom_payload`), both in `compile_custom_document` and in
`synthesize_custom_payload` after the AI returns JSON.

### Rich DOCX, PDF and HTML (`normalise_document_model`)

```json
{
  "title": "Complaint report",
  "subtitle": "Prepared for the housing office",
  "header": "CASE",
  "footer": "Page {page}",
  "pageSize": "A4",
  "margins": {"top": 72, "right": 72, "bottom": 72, "left": 72},
  "content": [
    {"type": "paragraph", "text": "Body text", "bold": true},
    {"type": "heading", "level": 2, "text": "Details"},
    {"type": "list", "ordered": true, "items": ["First", {"text": "Nested", "level": 1}]},
    {"type": "table", "headers": ["Item", "Price"], "rows": [["Pen", "2.50"]]},
    {"type": "image", "src": "data:image/png;base64,...", "width": 2, "align": "center", "alt": "Logo"},
    {"type": "pagebreak"}
  ]
}
```

* `content` (alias `blocks`) may be a plain string (split into paragraphs on
  blank lines) or a list of blocks/strings. `subtitle` is optional and is
  rendered under the title; `pageSize` is `A4` or `LETTER` (default `A4`).
* `header`/`footer`/`margins`/`pageSize` are applied by DOCX and PDF; HTML uses
  the managed responsive CSS, `css` and `contentHtml`/`html` extension points.
  PDF rich `footer` supports `{page}`; DOCX header/footer are static text.
* Block types and aliases: `paragraph` (`text`), `heading` (`level` 1–3,
  `h1`/`h2`/`h3`), `subheading` (`subtitle`/`subheading`), `list`
  (`bullets`/`bullet_list`/`numbered_list`; `ordered`, `items` with optional
  `level` 0–5), `table` (`headers`, `rows` with text/number/bool/date cells),
  `image`, `pagebreak` (`page_break`/`break`).
* Paragraph/heading blocks accept `align` (`left`, `center`, `right`,
  `justify`), `bold`, `italic`, `underline`, `fontSize` (6–96), `color` (hex),
  or `runs` (list of `{text, bold, italic, underline, fontSize, color}`).
* Images must be embedded as base64 data URIs (`data:image/png|jpeg|gif|webp;base64,...`)
  or `{data|base64, mimeType}`; local paths and remote URLs are rejected with
  `DOCUMENT_IMAGE_INVALID`. Decoded bytes are magic-sniffed, verified with
  Pillow, capped at 5 MB (`DOCUMENT_IMAGE_TOO_LARGE`, 413) and 40 million pixels
  (`DOCUMENT_IMAGE_INVALID`). `width`/`height` are in inches (0–20,
  `DOCUMENT_FORMAT_INVALID` if invalid).

### Multi-sheet XLSX

```json
{
  "title": "Workbook title (optional)",
  "sheets": [
    {
      "name": "Complaints",
      "title": "Complaints register",
      "headers": ["Code", "Amount", "Active", "Date"],
      "columns": [
        {"type": "string"},
        {"type": "number", "format": "0.00"},
        {"type": "boolean"},
        {"type": "date", "format": "yyyy-mm-dd"}
      ],
      "rows": [["00123", "45.50", true, "2026-12-17"]]
    }
  ]
}
```

* Without `sheets`, the legacy shape `{title, headers, rows}` produces one sheet
  named `Document` (string-only rows).
* `sheets` must be a non-empty list of sheet objects when present, with at most
  50 sheets. Each object uses `name` (or `sheetName`) as its required worksheet
  name, trimmed and 1–31 characters. Names cannot contain `[]:*?/\`, cannot
  start or end with an apostrophe `'`, and must be unique case-insensitively.
  Invalid names return `XLSX_SHEET_NAME_INVALID`; duplicate names return
  `XLSX_SHEET_NAME_DUPLICATE`.
* `headers` is a list (default empty) and must be a list when provided; each
  value becomes text. `columns` is optional; each entry is a type name or an
  object with `type`, optional `format` and optional `header`/`name`. `rows` is
  a list of row lists (default empty), with at most 5000 data rows per sheet.
  A non-object sheet, bad headers/columns/rows shape, empty `sheets`, too many
  sheets or more than 5000 rows returns `XLSX_INVALID`. Every row must be a
  list; cell
  type conversion failures return `XLSX_INVALID_DATA`. Optional sheet `title`
  must be text.
* Column types: `string`/`text`/`auto` (preserves strings, numbers and dates),
  `number`/`numeric`/`float`/`integer`/`int` (rejects non-numeric with
  `XLSX_INVALID_DATA`), `boolean`/`bool` (`true`/`false`), `date`/`datetime`
  (ISO strings or date values). A cell can force a type with
  `{"value": ..., "type": "number"}`. Ordinary string values stay text, so
  identifiers such as `00123` keep their leading zeros.
* The compiler applies headers, title row, bold blue header fill, borders,
  freeze panes, auto-filter, column widths, formats and alignments. Empty sheets
  are created; a lone sheet uses `title` as the sheet heading, multiple sheets
  use each sheet's own `title`. Dict/list cells in text columns become JSON text;
  title, header and data strings that start with `=` are stored as literal text,
  not formulas, including values filled into uploaded XLSX templates; values
  must be finite numbers; timezone-aware ISO dates are stored in UTC.

### CSV

```json
{"title": "Optional", "headers": ["Name", "Note"], "rows": [["A, B", "Line 1\nLine 2"]]}
```

`headers` must be a non-empty list and `rows` a list of lists (or use the first
sheet of `sheets`). Output is UTF-8 CSV with `QUOTE_MINIMAL` and CRLF line
endings; commas, quotes and newlines are quoted; missing cells become empty;
booleans/dates/objects are serialised predictably (`true`/`false`, ISO dates,
JSON for dict/list). String headers and cells that start with `=`, `+`, `-`,
`@`, a tab or a carriage return get a leading apostrophe, so spreadsheet
programs keep them as text instead of formulas or controls. Invalid shape
raises `CSV_INVALID`; a row longer than the header count is truncated to the
header count.

### PPTX

```json
{
  "title": "Complaint deck",
  "slides": [
    {
      "title": "Overview",
      "subtitle": "Prepared for the housing office",
      "items": [{"text": "First point", "bold": true}, {"text": "Nested", "level": 1}],
      "ordered": true,
      "align": "center",
      "content": [{"type": "paragraph", "text": "Slide body"}],
      "table": {"headers": ["Item", "Price"], "rows": [["Pen", "2.50"]]},
      "image": {"src": "data:image/png;base64,...", "width": 2, "align": "center"}
    }
  ]
}
```

* 16:9 deck (13.333 × 7.5 in), up to 100 slides (`MAX_PPTX_SLIDES`), at least
  one slide unless a non-empty `title` is given (then one title slide).
* Slide fields: `title`, `subtitle`, `items` (`bullets`; text or styled objects
  with `bold`, `italic`, `underline`, `fontSize`, `color`, `level`), `ordered`,
  `align` (`left`, `center`, `right`, `justify`), `content`/`blocks` (rich
  blocks except `pagebreak`), `table`, and `image`.
* Invalid shapes raise `PPTX_INVALID`; embedded image rules match the rich model.

### HTML custom output and HTML templates

Custom HTML output is assembled from managed responsive CSS plus the rich model,
optional `css` and `contentHtml`/`html`, then sanitised as a whole. HTML templates
use the same sanitiser on upload and on render.

Sanitisation (`HTML_UNSAFE_CONTENT`, 422) enforces:

* **Allowed tags only**: structural/formatting HTML, headings, lists, tables,
  images, links, `figure`/`blockquote`/`pre`/`code`, `style`, `meta`; `script`,
  `iframe`, `form`, `object`, `embed`, SVG/MathML, etc. are rejected.
* **No event handlers** (`on*` attributes are rejected), only whitelisted
  attributes per tag, and only HTML doctype declarations; comments are dropped,
  processing instructions and unknown declarations are rejected.
* **Links**: `href` must start with `http://`, `https://` or `mailto:`;
  `target` is `_blank` or `_self`; `rel="noopener noreferrer"` is added when
  missing.
* **Images**: `src` must be a PNG/JPEG/GIF/WebP base64 data URI matching its
  magic bytes; size capped (413 `DOCUMENT_IMAGE_TOO_LARGE`).
* **CSS**: only whitelisted properties; no `@import`, `url(...)`, `expression`,
  `javascript:`, `vbscript:`, `behavior`, `-moz-binding`, `data:text/html`,
  `</style>`/`<script` or CSS escapes; only `@media` nesting is allowed; rules
  must be balanced and declarations well formed.
* **Template values** are escaped with `html.escape` before insertion, and the
  rendered result is sanitised again. HTML comments are dropped before schema
  extraction, so placeholders in comments are ignored. Style blocks keep valid
  CSS selectors (for example `>` combinators) but may not contain `<` or CSS
  escapes. HTML template loops must be non-nested and matched. The managed HTML
  gets a viewport meta tag and responsive `@media (max-width:640px)` CSS; the
  sanitiser also adds `rel="noopener noreferrer"` to links without it.

Custom HTML supports `title`, `subtitle`, `content`/`blocks`, `css`,
`contentHtml`/`html`; the payload's `contentHtml`/`html` is appended inside the
managed body. Legacy `documents.py` HTML generation is unchanged.

## 7. AI drafting, workflow integration and limits

* `synthesize_custom_payload` prompts for the format-specific shape, validates
  the model's JSON with `validate_custom_payload`, rejects invalid shapes instead
  of compiling them, and uses the deterministic case-data fallback (which
  compiles for all seven formats) when Ollama is unavailable.
* For `XLSX`, the prompt requires the multi-sheet shape
  `{"title": ..., "sheets": [{"name": ..., "headers": [...], "rows": [...]}]}`.
  It tells the model to return one sheet object for every worksheet requested in
  the instructions or present in the workflow data, in the same order, with a
  different name and that worksheet's own headers and rows. It also says not to
  return only the first worksheet and not to merge separate tables, and repeats
  the reminder after the workflow data. Legacy `{title, headers, rows}` answers
  remain accepted. `echoes_the_shape` checks the top-level `headers` and the
  `headers` inside every sheet; if every header is one of the prompt's example
  words (`Column`, `Column name`, `Header`, `Field`, `Value`), the answer is
  replaced by the deterministic case-data fallback.
* `custom_schema` and the AI prompt describe all seven formats; the document
  step (`steps.py`/`document_service.generate_custom_for_workflow`) dispatches
  custom formats, and template-backed `generate_for_workflow` now also supports
  HTML templates through the same lifecycle.
* Existing workflow execution, gates, checkpointing and audit remain
  authoritative. No new audit events were added; template preview reuses
  `DOCUMENT_PREVIEWED`. Errors are `DocumentError(code, message, status_code)`
  mapped to `WorkflowError`; imports use `src.audit.port` only; no sensitive
  text/path is placed in error messages.

Known limits:

* CSV and PPTX are generation-only formats (no template upload/preview layout).
* HTML template loops support only simple `for ... in ...` / `endfor`; there are
  no conditionals, filters or expressions.
* PDF template extraction is structural, not pixel-perfect: merged cells become
  blank cells in extracted rows; vector graphics, annotations and arbitrary
  positioned drawing elements are not reproduced by the ReportLab fallback and
  are refused with `PDF_FALLBACK_UNSUPPORTED`; OCR pages carry text only
  (`ocr_text_only`).
* WeasyPrint is the primary PDF renderer. When its native libraries
  (Pango/Cairo/GObject) cannot load, the ReportLab fallback preserves the
  extracted structure and refuses unsupported elements
  (`PDF_FALLBACK_UNSUPPORTED`). The test file includes a real WeasyPrint test
  that runs when the native libraries load and is skipped when they do not.
* Legacy `document_generators/` builders remain for the existing `documents.py`
  path; the new engine uses `document_formats.py`.
* `backend/requirements.txt` includes `python-pptx>=1.0.0` (plus the existing
  `PyMuPDF>=1.24.0`, `weasyprint`, `reportlab`, `docxtpl`, `openpyxl`,
  `python-docx`, `Pillow`, `pytesseract`).

## 8. Verification

From `backend/` with the virtual environment:

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. ./.venv/Scripts/python.exe -B -m pytest \
  tests/workflow/test_document_remediation_and_features.py -p no:cacheprovider -q

PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. ./.venv/Scripts/python.exe -B -m pytest \
  tests/workflow -m "not integration" -p no:cacheprovider -q

PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. ./.venv/Scripts/python.exe -B -m pytest \
  tests/ai_intent -p no:cacheprovider -q
```

The new test file renders real DOCX, XLSX, PDF, HTML, CSV and PPTX files and
reads them back with their own libraries. OCR tests override
`CASE_OCR_ENABLED`/`CASE_OCR_LANG` to use the installed Tesseract engine with
`eng` and `msa` (the checked-in host `.env` has `CASE_OCR_ENABLED=false`).
WeasyPrint's primary path is tested with a mocked capturing renderer for exact
HTML markup checks, and `test_real_weasyprint_custom_pdf_and_template_pdf`
renders real PDFs with the native WeasyPrint library when it is available (it
skips when the Pango/Cairo/GObject libraries cannot load). On this Windows host
the WeasyPrint runtime DLLs are in `C:\Program Files\Tesseract-OCR`; adding that
folder with `os.add_dll_directory` before importing WeasyPrint lets the real
primary renderer run, and the generated PDFs report producer `WeasyPrint 70.0`.
The ReportLab fallback is
tested with real generated files.
