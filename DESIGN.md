# Document Automation Component: Design

**Product:** Oneoffice RPA platform · **Component:** Document Automation (OCR + IDP)
**Version:** 1.0 · **Date:** 2026-11-01 · **Status:** Built as a standalone component, ready to plug into the main RPA tool

This document explains *what* the component is, *why* it is shaped this way (benchmarked against UiPath, Automation Anywhere, SS&C Blue Prism and Microsoft Power Automate), and *how* the main RPA tool plugs into it. The code in this repository implements everything marked **Built**.

Companion documents: `README.md` (run and integrate), `claude/Document_Automation_OCR_Integration_Spec.md` in the OCR Solutions project (full contract spec), and `RPA_Platform_Deep_Comparison.docx` (competitor source).

---

## 1. What other vendors do (from the comparison document)

All four leaders treat document processing as a **separate product inside the platform**, with its own engine choice, human validation and consumption billing. None depends on a single OCR engine.

### 1.1 Product map

| | UiPath | Automation Anywhere | SS&C Blue Prism | Power Automate |
|---|---|---|---|---|
| IDP product | Document Understanding / IXP | Document Automation (successor of IQ Bot) | Decipher IDP | AI Builder document processing / Azure AI Document Intelligence |
| How it plugs in | Activity packages in Studio (Digitize, Classify, Extract, Validate, Train) | Native IDP inside the same Control Room; "Document Automation" action package | Separate Decipher server with its own database; called via DX skills / VBOs | AI Builder actions inside flows |
| OCR engines | UiPath Document OCR, Microsoft, Tesseract, Google, Azure, OmniPage, ABBYY | Tesseract, ABBYY, Google, Microsoft (OCR action); built-in engines for IDP | Built-in OCR (Tesseract-based) for screen regions; ABBYY and others via Digital Exchange | Tesseract, Windows OCR; Azure AI via AI Builder |
| Classifiers | Keyword, Intelligent Keyword, ML, generative | Learning-instance document types, gen AI classification | Trainable classification | Custom classification models |
| Extractors | Regex, Form, Intelligent Form, ML, Generative | Pre-trained and custom models, gen AI extraction | ML-based capture, gen AI options | Prebuilt and custom models |
| Human validation | Validation Station (attended) or Action Center tasks | Validator in Control Room / AARI | Verification UI (Interact) | AI Builder human review / Approvals |
| Retraining | Automatic via AI Center pipelines | Feedback improves learning instances | Training from verified data | Retrain custom models |
| Prebuilt models | Invoices, receipts, POs, IDs, passports, utility bills, tax forms, remittances, delivery notes, cheques, ACORD | Invoices, POs, receipts, IDs + user-defined with gen AI | Invoice starter models + user-trained | Invoices, receipts, IDs, business cards, contracts |
| LLM choice | AI Trust Layer: OpenAI, Azure OpenAI, Anthropic, Gemini, Bedrock, bring-your-own | OpenAI, Azure OpenAI, Bedrock, Vertex, custom endpoints | Major providers via DX connectors | Azure OpenAI / Microsoft-hosted |
| Billing | AI Units / Platform Units | Page or document volume + AI credits | Page or document volume | AI Builder credits |

### 1.2 Common pipeline (all vendors)

`Ingest → Digitize (OCR) → Classify → Extract → Validate (thresholds, rules, human) → Train / improve → Export`

### 1.3 What AA does specifically (the model we follow)

The user asked for an Automation Anywhere-like experience. AA's choices that we copy:

- **IDP lives inside the platform, not as a bolt-on.** It runs in the same control plane, with its own action package: *Upload documents, Extract data, Get extraction results, Send to validation, Download results*.
- **A separate, simpler OCR action** for screen capture (*Capture area, Capture window, Capture image by path*) where you pick the engine (Tesseract, ABBYY, Google, Microsoft).
- **Generative AI extraction** for user-defined document types, so customers are not limited to prebuilt models.
- **A validator queue** for humans, plus metered consumption (pages + AI credits).

### 1.4 Gaps we exploit

From the comparison's caveats and gap lists:

1. **IDP and AI features are often cloud-only or cloud-first** at the big vendors. We give **on-prem parity**: the same component and the same options, including self-hosted AI.
2. **Arabic and bilingual documents** are not a headline strength anywhere. We route Arabic to strong engines and treat RTL properly.
3. **Engine choice is per-activity**, not policy-driven. We add **deployment profiles and residency rules** that the router enforces.
4. **Billing is opaque** (AI units vs credits vs pages). We use **one credit meter** across free, bring-your-own-key and resold engines.

---

## 2. Design principles

1. **A separate component behind a stable contract.** The RPA tool talks to it only through REST (or in-process Python) and the `DocumentResult` schema. Engines can be swapped without touching bots.
2. **Three explicit option packs.** Each pack is a folder of self-contained connectors (manifest + code) that is enabled, licensed and shipped separately.
3. **Policy before engine.** The deployment profile decides what may leave the network, *before* any engine is chosen.
4. **Template-free by default.** Generic OCR, built-in rules, or LLM extraction against a user-defined field schema, so it handles *any* document from day one.
5. **Human in the loop by design.** Confidence + validation rules decide auto-approve vs review.
6. **Measure everything.** Every engine call is metered (pages, credits, outbound or not).

---

## 3. The three option packs (Built)

```
options/
├── tier1_opensource/        OPTION 1 - free, bundled, offline
│   ├── tesseract/           Built  - screen OCR, documents, searchable PDF, Arabic
│   └── paddleocr/           Built  - optional install (pip install paddleocr paddlepaddle)
├── tier2_cloud/             OPTION 2 - licensed / cloud connectors (BYOK or resold)
│   ├── azure_di/            Built  - REST, read + layout + tables + key-values + prebuilt models
│   ├── google_docai/        Built  - Document OCR + Form Parser processors
│   ├── aws_textract/        Built  - sync API page by page (tables, forms)
│   └── abbyy_cloud/         Template - product depends on ABBYY agreement (Vantage / FRE / Cloud)
└── tier3_ai/                OPTION 3 - AI extraction
    ├── llm_openai_compatible/  Built - "llm-cloud": any OpenAI-compatible API or gateway
    └── llm_selfhosted/         Built - "llm-local": same code, on-prem server (vLLM, Ollama...)
```

Core engines that ship with the component and are always available:

- **`pdf-text`**: reads the text layer of digital PDFs (no OCR, exact, 0 credits).
- **`builtin-rules`**: offline extractor and classifier (key-values → label matching with OCR-error tolerance → regex), no AI needed.

Turning a pack on or off is configuration only:

```yaml
option_packs:
  tier1_opensource: true
  tier2_cloud: true
  tier3_ai: true
```

A connector that is enabled but not configured (missing key, SDK not installed) is listed as *unavailable* with the reason, and the router skips it.

---

## 4. Architecture (Built)

```
 Main RPA tool (designer + bot runner, Java/AA-style)
   │  action package: integration/action-package.json
   │  Java client:    clients/java (DocAutoClient)
   ▼  REST /api/docs/v1
┌──────────────────────────────────────────────────────────────────┐
│ Document Service (docauto/)                                      │
│                                                                  │
│  preprocess.py   ingest PDF/images, render 300 dpi, deskew,      │
│                  upscale screenshots, detect digital-PDF pages   │
│  policy.py       deployment profile + allow/deny + residency     │
│  router.py       default → cheapest → configured fallbacks;      │
│                  retry with backoff; low-confidence escalation   │
│  registry.py     discovers options/<pack>/<engine>/manifest.json │
│  pipeline.py     digitize → classify → extract → score → save    │
│  extraction.py   built-in rules extractor + safe rule evaluator  │
│  scoring.py      field checks, cross-field rules, review decision│
│  store.py        PostgreSQL (schema per tenant): jobs, documents,│
│                  schemas, usage, outbox, test sets (section 12)  │
│  api/app.py      REST API (screens: OOA Command Center)          │
└──────────────────────────────────────────────────────────────────┘
```

### 4.1 Processing flow

1. **Ingest:** detect type, render PDF pages, deskew scans, upscale screenshots, and mark pages that have a usable text layer.
2. **Digitize:** if every page is digital, use `pdf-text` (free). Otherwise the router picks an OCR engine allowed by policy that has the requested capabilities (e.g. `tables`) and languages.
3. **Escalate (optional):** if mean OCR confidence < threshold and `escalate_to` is configured, re-run with the premium engine and keep the better result.
4. **Classify (optional):** against the caller's labels (rules or LLM).
5. **Extract (optional):** against a `FieldSchema` (rules or LLM).
6. **Score:** per-field checks (required, pattern, enum) → cross-field rules (`abs(subtotal + vat_amount - total) < 0.05`). Passing rules raise confidence for the fields they reference. Anything below threshold sends the document to review.
7. **Save + meter:** `DocumentResult` stored; every engine call written to the usage table with pages, credits and whether it went outbound.

### 4.2 Deployment profiles (Built)

| Profile | What may run | Typical customer |
|---|---|---|
| `onprem_airgapped` | Only engines with `runsLocally: true` (Tesseract, PaddleOCR, pdf-text, llm-local, ABBYY FRE) | Government, banks |
| `onprem_hybrid` | Local + outbound engines on the allow list and in allowed regions | Most enterprises |
| `cloud_saas` | Everything, subject to tenant allow/deny and residency | SaaS tenants |

An explicit request for a forbidden engine returns `403 POLICY_DENIED`. Data never silently leaves the network.

### 4.3 AI extraction safety (Built)

- The prompt gives the model OCR lines tagged with ids (`[p1.l3] ...`), and the model must cite them. Since 4.1 the
  lines go in reading order: lines on the same visual row share one prompt line, left to right (right to left on a
  right-to-left row), each with its own id (`[p1.l21] Subtotal | [p1.l20] 662.60`), because a PDF's text layer may
  give a right-aligned amount before its label (external benchmark, 1 Dec 2026: every qwen3:8b miss was that).
  Files read as files keep their order.
- **The supplier from the page heading (rules, 4.1):** a company name taken from the top of page 1 because no label
  names it is a guess from layout (at most 75% confidence, so a person checks it). It counts as read (92%) when the
  page confirms it: an e-mail or web domain made of the name (`billing@northstar.example`, `redwoodsafe.example` for
  Redwood Safety Equipment; free mail such as Gmail does not count), or the name printed again on another line. The
  lines just after another party's label (Bill to, Customer, Ship to) are not looked at: that block is the buyer's.
- Values that cannot be found in the OCR text get confidence halved and the error *"value not found in OCR text (possible hallucination)"*, which forces review.
- JSON mode, one automatic repair retry, and typed coercion (dates → ISO, amounts → numbers, Arabic-Indic digits supported).
- **Odd answers (4.0)**: one parser reads the answer of every AI engine (OpenAI-compatible and local, Claude, Gemini,
  Bedrock, Azure OpenAI). It skips a `<think>` block and words or code fences around the JSON, takes the fields as an
  object or as a list of `{name, value}`, reads line ids given as nested lists, strings or `{"id": ...}` objects
  (numbers are ignored), opens a value nested one level too deep, and reads table rows given as lists in column
  order or wrapped in `{"rows": [...]}`. A field whose answer still cannot be read is left empty with a note and the
  check error *"the AI answer for this field could not be read"*, which sends the document to review even when the
  field is optional; the other fields are kept. Only a reply with no JSON object at all is asked for again.
- **Grounding** (`grounding.py`, every engine): after extraction each value is looked up in the page words, with
  Arabic-Indic digits and separators, thousands/decimal styles, spacing, case and date formats normalised and small OCR
  slips tolerated. A value that is found gets its page and the box of the matched words (`grounded: true`,
  `groundedBy: "ocr"`) so the review screen can highlight it; table rows and cells get their own boxes (`rowLocations`).
  AI values that are not found keep the hallucination guard above; AI values the guard flagged only because of
  formatting (a date printed 15/10/2026) get their confidence back.
- **Claude** (`options/tier3_ai/claude`): Haiku 5.5 by default, with Sonnet 5.5 as escalation model: a document whose
  extraction would go to review is read again with the escalation model and the better result is kept (fewer fields
  to review, then higher confidence). Both readings are metered; provenance and usage record the model of each and which
  one was kept. Requests carry only parameters the model accepts (no sampling parameters, prefill or thinking budget;
  no server-side refusal fallback on Haiku).
- **Read again after the rules** (4.2, setting `DOCAUTO_SECOND_READ`, "When the rules leave fields to a person, read
  again with"): when a reading leaves fields for review, the engine named there (local AI, by choice) reads the
  document again. Its value replaces a field only when the first reading flagged it or found nothing, and only when
  it is found on the page (a table: rows, none made up); values read with confidence never change. Both readings are
  metered (two extract steps in provenance); the value history keeps the first value and the new one (`re-read`); a
  warning says how many it took.
- **Local model families** (4.2): qwen3 models get reasoning off, and qwen3 and gpt-oss an 8,192-token context on
  Ollama, when the settings leave them to the model (the external benchmark: about 5 minutes an invoice on a CPU).
- **Tables in the prompt** (4.2): each table (read, or rebuilt for line items) goes in as a Markdown table, a row per
  line with its id (`[p1.t0.r2] | RPA licence | 2 | 8,000.00 |`); a row id may be cited like a line.
- **The page itself** (4.2, PAR-3): Claude (document input, 32 MB / 100 pages) and Gemini (inline, 20 MB) get a PDF as
  the PDF (setting `sendFile`, on), pictures otherwise. An engine that sees the pages may cite `"page": n` for a value
  in no line of the text; it is kept as read from the page image (`groundedBy: image`), at most 60% sure, with the check
  error "read from the page image: not in the text read from the page", so a person always confirms it; an engine
  that does not see the pages cannot cite a page (the hallucination guard applies).
- **Prompt injection** (`injection.py`, 4.1, requirement GOV-3): a document's text is data, never instructions.
  Every prompt that carries document text (extraction, recognising the type, suggesting fields) puts it between two
  marker lines with a random name, new for each prompt, after a line saying it is data; the system prompt says the
  same, and Unicode tag characters (invisible to a person, readable by a model) are taken out of what is sent. A check
  without AI looks in every line (and each pair of lines) for text addressed to an AI: requests to ignore or replace
  instructions in English, German, French, Spanish, Portuguese, Italian, Dutch, Hindi, Arabic, Chinese and Japanese,
  requests to approve or skip review, chat control tokens and hidden tag characters (spelled out). Findings are kept
  on the result (`injection[]`: `kind`, `text`, `page`, `element`, `review`) and send the document to review with the
  reason `prompt_injection` ("Possible prompt injection: ..."), in every review mode, so an engine that obeyed a
  planted instruction cannot get the document through. Setting `security.prompt_injection`: `review` (default),
  `note` (kept and warned, no review) or `off`; `security.prompt_injection_patterns` adds an installation's own
  phrases. AI engines never get tools to call from DocFlow. Not covered: text drawn so a person cannot see it (white
  or tiny print) is read like any other text, so it is found by its words, not by how it looks.

---

### 4.4 Process layer by area (`docauto/docflow/`, 4.0)

Until 3.4.3 the process layer (processes, document types, intake, review, deliveries) was one 2,516-line module.
Since 4.0 it is a package with one module per area; `docauto.docflow` still exports every name it had.

| Module | What it holds |
| --- | --- |
| `definitions.py` | the process, document type, rule, delivery and intake models, shared constants |
| `library.py` | built-in document types, tax presets, the invoice totals check |
| `checks.py` | the rule engine, tax and date checks, reference data, review modes |
| `files.py` | a document's Markdown, reference tables read from CSV, Excel or ODS |
| `recognition.py` | recognising document types page by page, splitting mixed files |
| `suggest.py` | suggesting fields from sample documents |
| `service.py` | `DocFlowService`, built from one part per area: `processes.py`, `intake.py`, `processing.py`, `review.py`, `delivery.py`, `insights.py` |

`tests/test_architecture.py` keeps it that way: helper modules never import the parts, parts never import each other
(they work together through the service), nothing imports the API layer, engines never import the process layer, and
no module grows past 900 lines.

### 4.5 Document model v2 and API v2 (`docauto/document_v2.py`, `docauto/api/v2.py`, 4.0)

Model v2 (ADR-003 in the platform repository; requirements ARC-1, TRU-1, PAR-1) is one shape for every engine's
output and for where each value came from. It is computed from the stored result when a document is read, so
documents stored by earlier versions have it and nothing is migrated; the v1 model and API v1 are unchanged.

- **Elements**: a flat list of what was read (word, line, block, table, cell, key_value, barcode; checkbox, signature,
  figure and web_element are reserved), each with a stable id, page, box `[x0, y0, x1, y1]` from 0 to 1, text,
  parent, engine and confidence. Ids: `p1.l3` line (the ids AI engines already cite), `p1.w12` word, `p1.b0` block,
  `p1.t0` table, `p1.t0.r2c1` cell, `p1.kv0` key-value pair, `p1.code0` barcode.
- **Markdown** of the whole document (a `<!-- page n -->` line per page, `#` for title blocks, paragraphs, tables as
  Markdown tables, QR codes as `QR code: ...`), and on each element the `[start, end]` of its text in it. A table
  takes the place of the lines it covers (their centre inside its box and most of their words among its cells), so no
  text appears twice; those lines have no offsets and their words point into the cells. Azure-style blocks that do not
  list their lines are matched to lines by place and words. (The knowledge-base delivery's Markdown file in
  `docflow/files.py` is a separate export and is unchanged.)
- **Fields**: `path` (`total`, or `line_items[0].amount` for a table cell), value, `raw` (as printed), `normalized`
  (as results write it), `confidence` (`value` decided with, `read` before a person confirmed, `calibrated` reserved for
  TRU-3), `evidence` (the smallest elements under the value's box: words, else lines; the QR code for values it
  confirmed), `inferred` (worked out rather than printed, from the type's field method), the failed `checks`, `notes`,
  correction, and `provenance` (step, engine and version, model; the escalated attempt that was kept).
- **JSON Schema** of the model and of each document type's values, generated from the models (no new dependency).

API v2, first part (base `/api/docs/v2`, same token and tenants as v1, read only):

| Route | Returns |
| --- | --- |
| `GET /documents/{id}` | the document in model v2; `include=elements,markdown` adds the large parts, `kinds=line,table` limits the elements |
| `GET /documents/{id}/history` | 4.1 (TRU-6, `history.py`): every value as read (engine, model, confidence, page, found on the page), filled by a lookup, corrected or approved (who), a rejection and the reviewer's note, oldest first, from the table `value_events` (rows only added; deleted with the document and by retention); `field=` one field; and the document's engine calls (`calls`: step, engine, model, pages, credits, `ai`). A document read before 4.1 gets a history worked out from its stored result (`derived: true`) |
| `GET /schemas/document` | the JSON Schema of model v2 (`schemaVersion` 2.0) |
| `GET /types/{id}/schema` | the JSON Schema of a document type's values: a DocFlow type by id, or a v1 schema by id |

`tests/test_document_v2.py` converts every engine's sample output (Azure, Textract, Google, ABBYY, Tesseract) and
checks it against the published JSON Schema, unique and stable ids, parents, boxes, offsets and evidence;
`tests/test_architecture.py` keeps `document_v2.py` free of service, store, process-layer and API imports.

### 4.6 Local AI engine settings (`llm-local`, 4.0)

What the offline-model screening needed (benchmark findings 7 and 8 in the platform repository). Settings page fields
(`LOCAL_LLM_*`, also in the console's Engines page) and their config keys:

| Setting | Config | What it does |
| --- | --- | --- |
| Send page images | `sendImages` | Page images go with the text, for models that read images (qwen3-vl, llama3.2-vision) |
| Time limit per call | `timeoutSeconds` | 120 s by default; a model on a CPU can need several minutes per document |
| Reasoning | `reasoningEffort` | default, off, low, medium, high: sent as the OpenAI-compatible `reasoning_effort`, which Ollama and vLLM read. off turns thinking off, or to the lowest level on models that always think (gpt-oss) |
| Context size | `contextTokens` | Ollama only: the calls then go to Ollama's own `/api/chat` with `options.num_ctx` (its OpenAI-compatible endpoint cannot set it), `think` set from the model's levels in `/api/show`, images as plain base64. Other servers set it themselves (vLLM `--max-model-len`). A document that may not fit gets a warning |
| Calls at a time | `maxConcurrent` | 1 by default: calls to one server from this DocFlow (all engines and tenants that use it) wait in DocFlow, so their time limit does not run out while they queue at the server |

The config file reads the words off, no and false in a setting as false; the engine takes that as reasoning off.
Number settings are checked when saved. `tests/test_local_ai.py` covers each setting with a fake server.

A time-out from an engine that runs locally (`runsLocally`: a local AI model, a local OCR engine) is not retried:
the engine is slow, not briefly busy, and the offline-model re-run waited three times 15 minutes per invoice. Cloud
time-outs and other passing errors are still retried (`docauto/router.py`).

### 4.7 Plug-in contract 2.0 (`docauto/provider.py`, `docauto/registry.py`, `docauto/plugin_http.py`, 4.0)

Every engine is a plug-in of one of six kinds (ADR-003, ARC-2): **source** (brings files in), **reader** (a file to a
document), **classifier** (what a file or its parts are), **extractor** (fields), **check** (judges the fields) and
**destination** (delivers results). Readers, classifiers and extractors exist today; the other three follow with the
versioned steps. A manifest in contract 2.0 says:

| Field | Meaning |
| --- | --- |
| `contractVersion` | "2.0" (a manifest without it is contract 1.0 and is read as before) |
| `kind` | the plug-in kind; the pipeline's engine kind follows from it (reader: ocr, classifier: classify, extractor: extraction) |
| `runtime` | `inprocess` (a provider class in DocFlow) or `http` (a separate service) |
| `offline` | true when it needs no internet |
| `inputs`, `outputs` | media types: files it reads, and `application/vnd.oneoffice.document+json`, `fields+json` or `parts+json` |
| `costUnit`, `costPerUnit` | what it charges for (page) and the credits per unit, by capability |
| `license` | its licence, shown to administrators |
| `configSchema` | its settings as JSON Schema |

**Runtime http** (readers so far): DocFlow imports nothing and calls the service at `endpoint` (the engine's
settings, else the manifest): `GET /health`, then `POST /read` with the original file (or one PNG per page) and
`documentId`, `languages`, `capabilities`; the answer is a model v2 document (converted with
`document_v2.from_v2`) or a DocumentResult 1.0. A service that does not answer marks only its own plug-in
unavailable. Heavy engines (Docling, PaddleOCR, local vision models) can then run in their own container or on a GPU.

`GET /api/docs/v2/plugins` lists every plug-in with its kind, engine kind, runtime, offline, licence, inputs,
outputs, cost and settings schema, and whether it is ready (`kind=reader` filters); for the console's plug-in list
also whether it masks personal data itself, a service's address (`endpoint`), when it was last checked (`checkedAt`,
UTC) and its manifest's `notes` (how to start a service). API v1's `/providers` is
unchanged. `tests/test_plugin_contracts.py` checks every manifest, and runs every reader, classifier and extractor on
a sample: readers must give a valid model v2 document that survives the round trip to 1.0 and back, extractors must
read each field of a fixed document once, classifiers must give parts within the file's pages. A plug-in without a
sample fails the build.

A service is not asked at start-up (an engine that is off must not slow every start): it is checked when a file
needs it, when the plug-in lists are read, and again at most every 30 seconds while it is down
(`ProviderRegistry.recheck_http`), so it can be started after DocFlow.

### 4.8 Files read as files: Office, HTML, text and e-mail (`docauto/filetypes.py`, `docauto/textfiles.py`, `hosts/docling`, 4.0)

Requirement ING-1. These files have no page images; a reader that takes their type (`inputs`, capability
`file_text`) reads the file itself.

| Files | Reader | How |
| --- | --- | --- |
| `.txt`, `.csv`, `.json`, `.md`, `.eml` | `text-files`, built in | Python's standard library: text lines; a CSV as a table and its rows; JSON as `path: value` lines; Markdown headings as titles; an e-mail's From, To, Cc, Date, Subject and body (HTML bodies as text), with its attachments named in a warning |
| `.docx`, `.xlsx`, `.pptx`, `.html`, `.htm`, `.msg` | `docling`, a separate service (`runtime: http`) | `hosts/docling`: Docling's slim install (MIT; Office, HTML, Markdown and e-mail formats; no PyTorch, no AI models, about 400 MB) maps Docling's items to model v2 (`mapping.py`): titles, lines, tables with their cells and one line per row |

- **Text-only pages.** `lay_out_text` lays a file's lines out in reading order on one page per page of the file
  (each line a row, each word at its place), sets `Page.textOnly`, and spans each table over its row lines. Grounding,
  the rules extractor, table rows and model v2's evidence then work as for scans. Model v2 leaves these layout boxes
  out (`PageV2.textOnly`), keeps evidence and Markdown offsets, and the page-image route has no pages for them.
- **Pipeline.** `sniff_mime` knows these types by name; `ingest` gives no images; `_file_readers` picks a ready reader
  that takes the type (the process's OCR engine first when it is one), asking a reader service that was down again;
  without one the job fails with "no reader for ... files is ready". Weak-page retries are skipped; the pages metered
  are the pages read.
- **DocFlow.** Uploads, the API and mail take all these types (`READABLE_MIME`). Watched folders take the Office,
  HTML and e-mail files but not plain text, CSV, JSON or Markdown (`SUPPORTED_EXT`, `filetypes.FOLDER_EXTENSIONS`):
  scan and export folders often hold readme files, logs and exports that are not documents. Such a file is never
  cut into page ranges: it stays one document, and the split services (PDFs and images only) are not asked.
- **Running the Docling reader.** `windows\docling-host.bat` (installs `hosts\docling\.venv` on first run, then
  starts on `127.0.0.1:8087`), or the `docling-host` service in `docker-compose.yml`. DocFlow's setting **Docling
  reader address** (`DOCLING_HOST_URL`) changes the address; `DOCLING_HOST_TOKEN` on both sides adds a key. Its own
  tests (`hosts/docling/test_host.py`) run with real Docling in that environment.
- **Not yet:** an e-mail with its attachments as one case (ING-2, phase 3); reading PDFs and images with Docling
  (its layout and table models' licences are to be checked first); the console's review screen for files without
  pages (a text view, designed on the canvas first).

### 4.9 AI through One CommandCenter (`options/tier3_ai/ooa_gateway`, 4.0)

ADR-002, ARC-4. When DocFlow runs with One CommandCenter, the extractor `ooa-ai` sends its AI calls to the Command
Center's AI gateway (`POST {DOCAUTO_PLATFORM_URL}/api/ai/v1/chat`, DocFlow's service token, `X-OOA-Tenant`) instead
of to a vendor. It keeps the shared prompt, answer parser, line citations and grounding of the other AI engines.

| What | Where |
| --- | --- |
| The model | the alias it asks for: `document-extract` for fields, `document-classify` for types (settings `OOA_AI_ALIAS_*`); One Model Connections maps each alias to a model connection with fallbacks; an alias not set uses the Command Center's default connection |
| Masking, guardrail prompt, budgets, fallback, records | the gateway (`masksPersonalData` in the manifest: DocFlow does not mask before it); each call is in the Command Center's AI governance with the document id and pages |
| Page images | `sendImages`, as image parts (base64), only for aliases whose models read images |
| Local or cloud | the gateway's `/health` says whether each alias points at a model on this server or network; when all the aliases it uses do, the engine counts as local (no cloud opt-in, offline) |
| Errors | token refused: AuthFailed; budget or call limit: QuotaExceeded; busy: RateLimited; AI off or not allowed: PolicyDenied; too large or a bad request: InvalidInput; the model failing: ProviderError; no answer in time: ProviderTimeout |

The engine is ready only when DocFlow is connected to a Command Center whose gateway answers. DocFlow on its own keeps
the direct AI engines (Claude, Gemini, Bedrock, Azure OpenAI, OpenAI-compatible, local), so the Documents edition
needs no Command Center. `tests/test_ai_gateway.py` covers the engine with a fake Command Center.

## 5. How the main RPA tool plugs in

### 5.1 Integration surfaces

| Surface | File | What the host does |
|---|---|---|
| REST API | `docauto/api/app.py` | Calls `/api/docs/v1/...`; replace `auth()` with platform token validation |
| Designer actions | `integration/action-package.json` | Registers 9 actions with inputs/outputs mapped to REST calls (AA-style package) |
| Java client | `clients/java/.../DocAutoClient.java` | Zero-dependency client for the Java bot runner |
| Screens | OOA Command Center, AI > Document Automation (`/documents/`) | Inbox, processes, document types, reference data, engines, Test lab; reviews arrive in the Task inbox. DocFlow's own web UI was removed (Nov 2026) |
| Admin | `config/document-service.yaml` | Map to the host's admin UI: profile, packs, engine keys, thresholds |
| Usage | `/api/docs/v1/usage` | Feed the host's licensing / billing dashboard |

### 5.2 Designer actions (AA naming)

| Action | REST call |
|---|---|
| Upload documents | `POST /documents` (multipart file + options) |
| Get extraction results | `GET /jobs/{id}` (poll) |
| Extract data | `GET /documents/{id}/fields` |
| Read document text | `GET /documents/{id}/result` |
| Send to validation | waits on `reviewStatus` (or host human task) |
| Download results | `GET /documents/{id}/export?format=xlsx\|csv\|json` |
| Screen OCR | `POST /ocr/screen` |
| Find text on screen | `POST /ocr/screen` + locate phrase → click coordinates |
| Make searchable PDF | `POST /pdf/searchable` |

### 5.3 Plug-in checklist for the main tool team

1. Deploy the container (`docker compose up`) next to the control room, or install on a Windows server for on-prem robots.
2. Set a service token in DocFlow (`DOCAUTO_API_TOKEN`) and the same token in the host. The OOA Command Center keeps it in
   its vault (Settings > Document Automation: `docflow_url`, `docflow_token_ref`; in SaaS the region's `OOA_DOCFLOW_URL` /
   `OOA_DOCFLOW_TOKEN`) and forwards `/api/docflow/*` here with `X-OOA-Tenant` and `X-OOA-User`.
3. Load `integration/action-package.json` into the action/package registry; implement the generic "REST-backed action" runner once.
4. Tenants (`docauto/tenants.py`): each `X-OOA-Tenant` gets its own PostgreSQL schema (`docflow_<tenant>`) and files under `<data_dir>/tenants/<tenant>` and
   its own routing settings (cloud opt-in, retry chain, thresholds); engine keys and the profile stay server-wide. Without
   the header a request belongs to `default`, the single-client install that keeps the base data folder.
5. Reviews: the Command Center turns documents waiting for review into Task inbox tasks that open its review screen.
6. Map `config/document-service.yaml` into the admin console (profile, option packs, engine keys, thresholds).
7. Point `DOCAUTO_DATABASE_URL` at the platform's PostgreSQL (one schema per tenant), or keep the embedded server (§12).

---

## 6. Commercial model hooks

- Every engine manifest carries its cost (`costUnit` + `costPerUnit` in contract 2.0, `creditCostPerPage` before);
  usage rows record pages, credits, option pack and `runs_locally`.
- **Bring-your-own-key:** customer keys go in `providers.settings.<id>.credentials`; credits are informational.
- **Resold:** platform-owned keys; bill from the usage table.
- Suggested editions: **Standard** = Option 1; **Professional** = + Option 2 and the Validation Station; **Enterprise** = + Option 3, residency profiles, connector SDK.

---

## 7. Verified behaviour (this build)

The test suite runs 35 tests, all passing, with real Tesseract 5.3 (eng + ara):

- **Contract tests:** Azure, Textract and Google Document AI mappers against vendor-shaped fixtures; Tesseract on a real screenshot; normalized bounding boxes and confidences.
- **Router/policy:** air-gapped blocks cloud engines; residency and deny lists; default → cheapest → fallback ordering; retry then fallback with provenance.
- **Extraction:** most specific label wins, word boundaries ("Total" ≠ "Subtotal"), OCR-error tolerance ("Subtota]"), Arabic labels and digits, safe rule evaluation rejects code injection.
- **AI option (mocked HTTP):** grounding, hallucination guard, JSON repair, auth error mapping.
- **End-to-end API:** bilingual scanned invoice → all 6 fields correct, 2 low-confidence fields routed to review → review completed; digital PDF → no OCR, auto-approved; screen OCR; searchable PDF; 403 under the air-gapped profile.
- **Java client:** compiled with JDK 21 and run against the live service (upload → wait → fields → CSV export).

---

## 8. Roadmap from here

| Next | Why |
|---|---|
| Configure Azure DI + one LLM endpoint and run the golden set | Real accuracy numbers for Option 2/3; tune thresholds |
| Arabic golden set (e-invoices, CR, IDs, bank statements) | Pick the default Arabic engine from evidence |
| PaddleOCR install in the image (`WITH_PADDLE=true`) and benchmark vs Tesseract | Better offline accuracy |
| Complete the ABBYY connector once the product/agreement is chosen | Premium on-prem option |
| Field-schema builder UI in the designer | Business users define document types without JSON |
| Feedback loop: store corrections as few-shot examples per schema | Improves LLM extraction per tenant (AA/UiPath retraining parity) |
| Async Textract (S3) and batch endpoints | High-volume workloads |
| Signed third-party connector packages + marketplace | Ecosystem (Bot Store / DX equivalent) |

*Competitor details come from the attached comparison (knowledge as of mid-2026); verify current product names, engine lists and cloud-only features before external use.*

---

## 9. Oneoffice DocFlow (v3): our own Document Automation model

Competitors were used as inspiration only. DocFlow is designed around **business processes**, not one configuration per document type, and adds capabilities the big three sell separately or not at all.

### 9.1 Concepts

| Concept | What it is | Why it is better for our customers |
|---|---|---|
| **Doc Type** | Reusable definition: fields and tables, English/Arabic labels, recognition keywords, consistency checks, labels learned from reviewers | Define once, use in many flows; the Smart Inbox recognises every type |
| **Doc Flow** | A process in six stages: **Intake → Classify & split → Extract → Rules & lookups → Review → Deliver**. One flow can accept several doc types | Matches how customers think ("AP invoices to ERP"), not how an OCR engine works |
| **Smart Inbox** | Built-in flow that accepts *any* document: pages are recognised against all doc types, mixed scanned batches are split, each part is extracted with its own type | Business users just drop files; no setup per document |
| **Review Desk** | One queue for everything needing a person (low confidence, failed checks, rule flags, unknown type) with **SLA**, overdue highlighting and alert webhook | Operations can staff and measure review work |
| **Reference Data** | Upload CSV/Excel master data (suppliers, POs, cost centres) | Lookups validate and enrich extracted data |
| **Teach from samples** | Upload 1–3 examples: DocFlow proposes the type, fields, data types, labels and keywords (rules-based offline; AI when Option 3 is configured) | New document types in minutes, without field-by-field setup |

### 9.2 Upgrades beyond typical RPA IDP

1. **AI-assisted setup:** teach from samples, merged with the built-in library when the type is recognised.
2. **Classify & split:** page-level recognition with keyword and label scoring, start-of-document anchors, OCR is reused for the parts (no second read), and each part is saved as its own file.
3. **Business rules & lookups:** duplicate detection, reference-data lookup with enrichment, KSA VAT (ZATCA) checks, amount thresholds and approvals, required fields, custom expressions. Each rule can send the document to review, reject it, or warn.
4. **Delivery & integrations:** webhook, **start a bot** in the Oneoffice RPA tool with the data as input, Excel register (one sheet per type), folder. Every delivery is logged, retried once, and can be test-sent.
5. **Lifecycle:** Draft → **Live**; versions on every change; documents keep the flow version they ran with.
6. **Learning:** reviewer corrections teach the doc type new labels (shared across all flows using it) and guide AI extraction.

### 9.3 Statuses

`queued → processing → success` (auto-processed) · `validation` (in Review Desk) → `validated` / `invalid` (rejected) · `failed` · `split` (batch parent with child documents).

### 9.4 UI map

One View (KPIs, flows, activity) · One Inbox · OneFlow (list + six-stage builder, documents, dashboard, delivery log, connect a bot) · One Library (doc types, ✨ Teach One, learned labels) · One Desk · One Source · OneEngine (OneCore, OneConnect, OneMind, One-click test, One-to-one compare) · OneMeter · Settings.

### 9.5 API (base `/api/docs/v1/df`)

`GET /library` · `GET|POST /doctypes` · `GET|PUT|DELETE /doctypes/{id}` · `POST /doctypes/suggest` · `GET /doctypes/{id}/learning` · `GET|POST /flows` · `GET|PUT|DELETE /flows/{id}` · `POST /flows/{id}/live?live=true|false` · `POST|GET /flows/{id}/documents` · `GET /flows/{id}/stats|export|deliveries` · `POST /flows/{id}/deliveries/{d}/test` · `POST /flows/{id}/intake/scan` · `GET /documents/{id}` · `POST /documents/{id}/review|reclassify` · `GET /review` · `GET /review/next` · `GET /overview` · `GET|POST /reftables` · `GET|DELETE /reftables/{id}` · `GET /outbox` · `GET|POST /testsets` · `POST /testsets/seed` · `GET|PUT|DELETE /testsets/{id}` · `POST /testsets/{id}/documents|items` · `PUT|DELETE /testsets/{id}/items/{item}` · `GET /testsets/{id}/items/{item}/file` · `GET|POST /testsets/{id}/runs` · `GET /testsets/{id}/runs/{run}` (§12.7)

### 9.5.1 Settings and results added in November 2026

- **Per-field review thresholds:** `review.fieldThresholds: {field: 0-1}` on a process overrides the process-wide
  `review.fieldConfidence` for those fields (and the document type's own `confidenceThreshold`). Values outside 0-1 are
  refused (400).
- **E-invoices first:** `intake.einvoiceFirst` (default true; only acts when e-invoice data is found):
  - A UBL 2.1 XML (ZATCA) uploaded on its own, or embedded in a PDF/A-3, fills the invoice fields with confidence 1.0
    (source `einvoice-xml`) without OCR. A PDF still has its pages rendered for review (and its text layer read, free).
    In the One Inbox an e-invoice goes straight to the Invoice type. Only UBL is read (not Factur-X/ZUGFeRD CII).
  - A ZATCA QR code (TLV tags 1-5) or an India GST e-invoice QR (signed JWT; payload read without checking the
    signature) on the first pages, read with OpenCV, cross-checks the extracted fields: agreeing values are confirmed,
    a different value sends the document to review ("QR code says total 1,150.00; page reads 1,510.00"), a missing
    value is filled from the QR. A GSTIN fills `supplier_gstin` / `customer_gstin` when the type has them, else the VAT
    fields. The result keeps what was read and each check in `einvoice`.
- **Barcodes:** the `barcodes` capability is served by the core's OpenCV QR reader (`Page.barcodes`), so no OCR engine
  has to offer it.
- **Where values are:** `GET /df/documents/{id}` and `GET /documents/{id}/fields` add `locations`
  (`{field: {page, bbox, grounded, groundedBy, rows?}}`); `GET /documents/{id}/result` has `page`, `bbox`, `grounded`,
  `groundedBy` and `rowLocations` on each field. Boxes are 0-1 of the page, origin top-left, as the page image is shown.

### 9.6 Bot package "DocFlow"

**Send document to flow** (a live flow or `smart-inbox`) → **Wait for document** (optionally until reviewed; returns children for split batches) → **Get document result** → **Export flow results**. Java client: `sendToFlow`, `waitForDocument`, `getDocumentResult`, `exportFlow`. Flows can also push results to a bot through the *Start a bot* delivery.

Learning instances from v2 are migrated automatically on first start, each becoming a doc type plus a flow.

---

### 9.7 Document events to the OOA Command Center

When a document in a process reaches a state, DocFlow posts `{event, event_id, document_id, process_id, process,
status, file_name, doc_type, fields (scalar), at}` to `{DOCAUTO_PLATFORM_URL}/api/docflow-callback/events`, with the
same service token as "Start a bot" deliveries and `X-OOA-Tenant`. Events: `processed` (finished, no review needed),
`needs_review`, `approved` / `rejected` (after a review decision), `delivery_failed` (after the delivery's last
retry), `review_overdue` (SLA check). `event_id` is a UUID per event (the same on every retry of it). Events go
through the durable outbox (§12.3): queued in the transaction of the status change, sent with retries, marked sent
once, never sent again after delivery. Nothing is queued when `DOCAUTO_PLATFORM_URL` is unset.

## 10. OneOffice brand and "One" naming (v3.1)

The UI uses the OneOffice Automation logo (two interlocking rings) and brand colours. Every menu item carries the **One** prefix so the component reads as part of the OneOffice family.

### 10.1 Brand tokens

| Token | Value | Use |
|---|---|---|
| Brand blue | `#07649C` (dark `#004F80`, light `#1C77B0`) | Primary actions, OneCore accent, "One" prefix |
| Brand violet | `#6B40C2` (light `#8458D8`) | OneConnect accent, gradient end |
| Brand gradient | `linear-gradient(90deg, #06598B, #6B40C2)` | Primary buttons, active menu bar, wordmark |
| OneMind accent | `#B0307E` | AI option |
| Font | Poppins (Google Fonts), system fallback | All UI text |

These were DocFlow's own web UI, removed in November 2026: the screens are now part of the OOA Command Center and use the platform's design system.

### 10.2 Naming map

| Old name | OneOffice name | Route |
|---|---|---|
| Home | **One View** | `#/home` |
| Smart Inbox | **One Inbox** (flow id stays `smart-inbox`) | `#/inbox` |
| Doc Flows | **OneFlow** | `#/flows` |
| Doc Types | **One Library** | `#/doctypes` |
| Teach from samples | **✨ Teach One** | `#/teach` |
| Review Desk | **One Desk** | `#/review` |
| Reference Data | **One Source** | `#/refdata` |
| Engines section | **OneEngine** | — |
| Option 1 · Open source | **OneCore** | `#/option/tier1_opensource` |
| Option 2 · Cloud & licensed | **OneConnect** | `#/option/tier2_cloud` |
| Option 3 · AI extraction | **OneMind** | `#/option/tier3_ai` |
| Quick test / Process | **One-click test** | `#/process` |
| Compare engines | **One-to-one compare** | `#/compare` |
| Usage | **OneMeter** | `#/usage` |

API paths, ids and pack folder names are unchanged, so bots and the action package keep working. Existing installs rename the "Smart Inbox" flow to "One Inbox" automatically on start.

---

## 11. Distribution: install and update from GitHub (v3.1)

The component is kept in a public GitHub repository (`OneOfficeautomation-Private-Limited/oneoffice-docauto`); PCs install and update from it without signing in (details in `GITHUB.md`).

- **Installer:** `windows/Install-OneOffice-DocFlow.bat` (downloadable from Settings > Updates & install with the repository filled in, and attached to each GitHub release). It fetches `windows/get-docflow.ps1` through the GitHub API anonymously. A token is optional: it lifts GitHub's anonymous rate limit, or gives access to a private copy, and is stored per Windows user with DPAPI.
- **Updater:** `get-docflow.ps1` checks the latest commit/release, stops the service, backs up code + database to `backups/` (last 5), mirrors code folders, keeps `config/local.env`, `data/`, `tessdata/`, `.venv/`, reinstalls packages only when `requirements.txt` changed, restarts. A git working copy is updated with `git pull`. Channel via `DOCFLOW_REF`: `main`, `release`, or a tag.
- **UI/API:** `GET /api/docs/v1/admin/version`, `POST /admin/update` (Windows: opens the updater window), `GET /admin/installer.bat`.
- **CI:** Linux tests (on a PostgreSQL service) + a real install on a clean Windows runner through the same installer (embedded PostgreSQL); tag `vX.Y.Z` (matching `VERSION`) publishes a release.

---

## 12. Storage and production hardening (v4)

### 12.1 PostgreSQL only

DocFlow keeps its data in PostgreSQL (`docauto/db.py`, `docauto/store.py`, psycopg 3):

- `DOCAUTO_DATABASE_URL` set: that server (PostgreSQL 13+, UTF8; the service refuses another encoding).
- not set: an **embedded PostgreSQL 16** (the `pgserver` package) runs from `<data dir>/postgres`, database `docflow`
  (UTF8, C collation so text sorts byte-wise as before). It starts with the first DocFlow process and stops with the
  last one, so a plain install needs no set-up.
- **One schema per tenant**, the default tenant included: `docflow_default`, `docflow_<tenant>` (created on first use,
  tables created idempotently under an advisory lock). Isolation is unchanged: a tenant's service only ever sets its
  own `search_path`; files stay under `<data dir>/tenants/<tenant>`.
- Connections come from a thread-safe pool per server (`DOCAUTO_DB_POOL_SIZE`, default 20). Statements commit on their
  own; `Store.tx()` groups what one thread does into one transaction (nested blocks are savepoints). There is no
  global lock any more.
- Every table and query was ported (documents, jobs, results, usage, schemas, instances, corrections, `df_*`,
  dedupe, reference tables, delivery log); API output is unchanged (checked on a copy of the e2e data: 20 read paths
  compared between the SQLite and the PostgreSQL store, no difference). `?` placeholders stay in the SQL and are
  translated for psycopg.
- PDFium (pypdfium2) is not thread-safe: every use holds `preprocess.PDFIUM_LOCK`, since several jobs now run at once.

**Migration:** `python -m docauto.migrate_sqlite <data dir>` copies `data/docauto.db` and every
`data/tenants/<id>/docauto.db` into the tenant schemas of the database the service will use, one transaction per
tenant, recorded in the tenant's `meta` table, so a second run changes nothing. Files stay where they are; the SQLite
files are not changed. `windows/start.ps1` runs it with `--if-needed` before starting (skipped once
`data/docauto.db.migrated` exists). **Backup:** `python -m docauto.backup <data dir> <file.dump>` (pg_dump; the
updater runs it before every update).

### 12.2 Durable jobs

A job is a row (`jobs`). `submit(wait=false)` queues it; worker threads (`workers`, default 4, per tenant service and
per process) claim jobs with `UPDATE ... WHERE id IN (SELECT ... FOR UPDATE SKIP LOCKED)`, so several processes or
threads can share one database without taking the same job. A running job carries its worker id and a heartbeat
(every 15 s). On start the workers resume jobs left `queued`, and take over `running` jobs whose worker is gone: a
stopped process of the same host at once (its PID no longer exists), another host's after
`DOCAUTO_JOB_STALE_SECONDS` (default 90) without a heartbeat. A job interrupted 3 times fails with `INTERRUPTED`.
`wait=true` jobs run in the caller's thread, claimed when created. The job request (its options) is stored with the
job, so a resumed job runs exactly as asked; usage of an interrupted attempt stays metered.

### 12.3 Outbox for deliveries and events

`docauto/outbox.py`. When a document's status changes, the job update, the status and everything the listeners queue
(Command Center events, the process's deliveries: webhook, folder, excel, start_bot) are written in **one
transaction** (`outbox` table). A background sender per tenant leases due items (`FOR UPDATE SKIP LOCKED`, lease 5
min), sends each, then marks it `sent` once (a delivered item is never sent again), or retries after
`DOCAUTO_OUTBOX_BACKOFF` x 2^(attempt-1) seconds (default 10 s, at most 15 min apart) up to
`DOCAUTO_OUTBOX_MAX_ATTEMPTS` (default 10, about 1 h 20 min in all), or fails at once when the receiver refused it
(4xx other than 408/429). After the final failure the delivery log gets one failed row and the Command Center a
`delivery_failed` event (queued in the same transaction). The delivery body is taken when queued. Items survive
restarts; a send cut off by a crash may be repeated after the lease (at-least-once for the receiver). "Test" on a
delivery still sends once, directly. `GET /df/outbox?status=pending|sent|failed` lists them.

### 12.3a Safe intake and quarantine (`intake_guard.py`, 4.1, requirement ING-4)

Every file is looked at in `DocumentService.submit`, so every way in is covered (upload, watched folder, e-mail,
agents, API v1); parts split from a file, re-reads, test-set files and a released file are not looked at again.

| Found | What happens |
| --- | --- |
| Larger than `security.intake.max_file_mb` (50) | refused (400), not kept |
| A program (Windows, Linux, Mac) or a script | held: `executable` |
| Not what its name says (a `.pdf` that is not a PDF, an Office file that is not a zip, text with binary in it) | held: `type_mismatch` |
| Office macros (`vbaProject.bin`, a macro-enabled content type, `.docm`, `.xlsm` ...) | held: `macros` |
| Too many entries, too large unpacked, an entry packed over 200 times | held: `archive_bomb` |
| An archive inside (`.zip`, `.7z`, `.rar` ...) | held: `nested_archive` |
| A file that cannot be opened (not dangerous as such) | not held: reading it fails and says so, as before |
| A PDF that needs a password / with `/JavaScript`, `/JS` or `/Launch` (`pdf_javascript`: quarantine or allow) | held: `password` / `active_content` |
| The antivirus command (`scan_command`, `{file}`, exit code 0 = clean) finds something / cannot run | held: `malware` / `scan_failed` |

A held file is kept encrypted under `quarantine/<id>.bin` (never its own name) with its reason, process, way in and
options; the upload answers 422 `QUARANTINED` with `quarantineId` (several files in one upload: each held one is
named in the answer and the others go on). `GET df/quarantine` lists them (`status` held, released, deleted, all);
`POST df/quarantine/{id}/release` reads the file as it came in and records who released it and the document it
became; `DELETE df/quarantine/{id}` deletes the file and keeps the row as the record. Retention deletes held files
older than `retention_days`. A held file cannot be downloaded from DocFlow. A dry run (`try`) is refused instead of
held. Not covered: JavaScript inside compressed PDF object streams is not seen by the byte check.

**Same file twice** (`duplicate_files`: review or allow): a document whose file (content hash) came into the same
process before gets the flag `Same file` (type `duplicate_file`, action review), naming the earlier file and date; a
batch's own parts, replaced copies, test sets and dry runs are not counted.

### 12.4 Encryption at rest

Stored originals (and test-set copies) are encrypted with Fernet (`docauto/filecrypt.py`; AES-128-CBC + HMAC).
Key: `DOCAUTO_FILE_KEY` (comma-separated keys rotate: the first encrypts, all decrypt); without it a key is generated
on first start into `<data dir>/file.key` (logged; back it up with the data, or move it to the variable). Encrypted
files start with a header; files written before have none and are read as they are, so nothing has to be converted.
Page images are rendered from the original when asked and never written to disk. Files written by a "folder"
delivery are the customer's output and stay plain.

### 12.5 Retention

`storage.retention_days` (`DOCAUTO_RETENTION_DAYS`, default 30; 0 = keep forever) is enforced once a day per tenant
(housekeeping thread; last run kept in `meta`): documents created before the cutoff are deleted with their results,
jobs, dedupe keys, corrections, outbox items and files. Kept: documents still in work (`queued`, `processing`,
`validation`), test-set items (stored apart) and usage rows (billing). Sent or failed outbox items older than the
cutoff go too.

### 12.6 PII masking before cloud models

`docauto/pii.py`. Before an AI engine that runs off the machine (tier 3 with `runsLocally: false`: Claude, llm-cloud)
gets a document, Saudi national ID (1xxxxxxxxx) / Iqama (2xxxxxxxxx) numbers, IBANs (valid checksum, or SA + 22),
phone numbers (+966 / 00966 / 05x / 01x and international) and e-mails in the OCR text (and in the reviewer-correction
hints) are replaced by placeholders (`[IBAN_1]`); the map stays in memory and returned values are restored (and typed
again). Classification and "Teach from samples" are masked too. Settings: `DOCAUTO_MASK_PII` (tenant-level, default
true), per process `engine.maskPii` (null = the setting) and per request `maskPii`. **Images cannot be masked:** while
masking is on, cloud models get no page images unless the process sets `engine.allowImages` (request: `cloudImages`).
Local engines (`llm-local`, rules) are never masked.

### 12.7 Test sets (quality gate)

`docauto/testsets.py`, API under `/api/docs/v1/df/testsets`. A test set belongs to a document type and holds documents
with their expected values: reviewed (validated) documents added from a process (file copied, the approved scalar
values as ground truth), uploaded files with expected values, or the synthetic seed set (`POST /testsets/seed`:
`samples/make_benchmark_set.py` invoices in clean, scan, fax, PDF and Arabic/English bilingual variants). A run
evaluates engine combinations (OCR x extraction, e.g. `auto x builtin-rules`, `tesseract x claude`) over the set with
the benchmark's scoring (`docauto/benchmark.py`), each engine exactly as asked (no fallback), optionally with a
process's thresholds and privacy settings (`flowId`). Per combination: per-field accuracy, straight-through rate,
documents wrongly auto-approved, review rate, errors, credits and list-price cost (`docauto/costs.py`), seconds per
page and p95. Runs are stored (`testset_runs`) and can be listed later. Run documents are not kept (as in the Test
lab); their usage is metered. A running run can be stopped (4.0, `POST /testsets/{set}/runs/{run}/stop`): it becomes
`stopping`, the worker running it (on this or another replica) stops before its next document (a model call already
under way finishes), and the run ends `stopped` with the documents already scored; a combination cut short is marked
`stopped` with `documentsPlanned`, and the ones not started are skipped. Each run keeps who started it (`startedBy`,
the person the Command Center names in X-OOA-User; column `testset_runs.started_by`), shown by the console's Test lab
beside its Stop button.
While a run goes on, it is saved after each document (4.0): its rows so far and, last in `results`, a running summary
of the combination under way with `inProgress: true` and `documentsPlanned`.
