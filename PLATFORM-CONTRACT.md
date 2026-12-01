# Platform contract v1: DocFlow and the OOA Command Center

This is the agreement between DocFlow (this repository) and the OOA platform's One CommandCenter. It covers what the
Command Center calls here, and what DocFlow calls back there. `tests/test_platform_contract.py` checks it on every
push, so a change that breaks the platform fails CI here first.

The platform keeps a copy of this agreement, written from its own side, in
`docs/integration/document-automation-contract.md`.

## The rules

1. **v1 only grows.** Everything under `/api/docs/v1` that is listed below keeps its path, method, inputs and the
   response fields named here. New routes, new optional inputs and new response fields can be added at any time.
2. **Breaking changes need v2.** Removing or renaming a route or field, changing what it means, or making an input
   required starts `/api/docs/v2`. v1 keeps working for at least one platform release after that.
3. **Versions.** `VERSION` is DocFlow's version (major.minor.patch). `pyproject.toml`, `docauto.__version__` and the
   image tag in `docker-compose.yml` say the same; a test checks this. The major number changes only with a new
   contract version.
4. **The platform pins a version.** Each platform release ships one tested DocFlow version and states the range it
   works with. DocFlow's `GET /api/docs/v1/admin/version` (no token needed) gives the running version.
5. **Upgrade order.** DocFlow is upgraded first, then the Command Center. Because v1 only grows, a newer DocFlow
   always works with the Command Center already installed.

## Who calls whom

```
browser ──> Command Center /api/docflow/<route> ──(permission check)──> DocFlow /api/docs/v1/<route>
runner  ──> Command Center /api/agent/docflow/documents ─────────────> DocFlow /api/docs/v1/df/flows/{id}/documents
DocFlow ──> Command Center /api/docflow-callback/start-bot   ("Start a bot" deliveries)
DocFlow ──> Command Center /api/docflow-callback/events      (document events; see "Known gaps")
DocFlow ──> Command Center /api/docflow-callback/send-mail   (e-mail deliveries, "tell people" checks; 3.3.0)
DocFlow ──> Command Center /api/docflow-callback/secret      (vault keys for cloud storage deliveries; 3.3.0)
DocFlow ──> Command Center /api/docflow-callback/credentials (AI engine keys from Model connections; 3.4.0)
Command Center ──> DocFlow POST /api/docs/v1/admin/reload  (load the engines again; 3.4.0)
```

The browser never sees DocFlow's address or token.

## Every request from the Command Center

| Header | Value |
|---|---|
| `Authorization` | `Bearer <DOCAUTO_API_TOKEN>`. On premises the token is in the Command Center's vault (Settings > Document Automation `docflow_token_ref`). In SaaS it comes from the region's `OOA_DOCFLOW_TOKEN`. |
| `X-OOA-Tenant` | The tenant id: lower case, `^[a-z0-9][a-z0-9_-]{0,62}$`. Always `default` on premises. Anything else gets `400 BAD_TENANT`. |
| `X-OOA-User` | The person's display name, URL-encoded UTF-8. Only used for "reviewed by" and audit. |
| `Content-Type`, `Accept` | Passed through from the browser. No other request header is forwarded. |

Only `Content-Type` and `Content-Disposition` come back from DocFlow's response. A wrong token gets `401`, which
the Command Center shows as "DocFlow refused the Command Center's token".

## Routes the platform calls (under `/api/docs/v1/`)

The console's screens (`platform/ui/src/docflow/http.ts`), through the proxy:

| Method | Route | Used for |
|---|---|---|
| GET | `df/overview` | Home page counts |
| GET | `df/flows` | Process list (also read by the email poller and "Send document to process") |
| POST | `df/flows` | New process |
| GET, PUT | `df/flows/{id}` | Open and save a process |
| POST | `df/flows/{id}/live?live=true\|false` | Go live, back to draft |
| GET | `df/flows/{id}/documents?limit=200&fields=true` | A process's documents (`{id}` may be `all`) |
| POST | `df/flows/{id}/documents` | Add documents: multipart field `files`. Query `source`, `requireLive`, `wait` |
| GET | `df/documents/{id}` | One document with fields, confidence, flags |
| POST | `df/documents/{id}/review` | Approve or reject (`action`) |
| POST | `df/documents/{id}/reclassify` | Change the document type |
| GET | `df/review` | Review queue (also read every 20 s for Task inbox tasks) |
| GET | `df/doctypes`, `df/library` | Document types, built-in library |
| POST | `df/doctypes` | New document type |
| GET, PUT, DELETE | `df/doctypes/{id}` | Open, save, delete a document type |
| POST | `df/doctypes/suggest` | Teach from samples: multipart field `files` |
| GET, POST | `df/reftables` | Reference data list, upload |
| GET, DELETE | `df/reftables/{id}` | Reference table rows (`?limit=`), delete |
| POST | `df/test` | Test lab: multipart `file`, `docType`, `engines` (comma list) |
| GET | `providers` | Engines and whether each is ready |
| GET | `costs` | Prices and the cloud opt-in |
| GET | `usage?groupBy=provider_id` | Pages and credits per engine |
| GET, PUT | `admin/settings` | Engine settings and routing (`{"values": {...}}`) |
| POST | `admin/providers/{id}/test` | Test one engine |
| GET | `documents/{id}/result` | OCR text and which engines read it |
| GET | `df/folders?path=&q=` | Folder picker (3.2.0): no `path`, the folders processes may use; with `path`, the folders inside it; `q` (3.3.0) only those whose name has these words |
| POST | `df/folders` | New folder inside one processes may use: `{"path", "name"}` (3.2.0) |
| POST | `df/folders/preview` | What a list of folders being edited would give, saving nothing: `{"folders"}` (3.2.0) |

The proxy also allows `documents/{id}/page/{n}.png` and `documents/{id}/file`, and any other `df/...` route. It never
forwards `admin/update` or `admin/installer.bat`.

### Response fields the platform reads

- **`df/flows`, `df/flows/{id}`**: `id`, `name`, `description`, `folder`, `docTypes`, `status` (`draft`/`live`),
  `isInbox`, `version`, `classify`, `engine`, `review.fieldConfidence`, `review.slaHours`, `rules[]`,
  `deliveries[]` (`id`, `type`, `name`, `enabled`, `on`, `params`), `intake.inputFolder`, `intake.pollSeconds`,
  `intake.email`, `updatedAt`, and optionally `stats`, `docTypeNames`. The built-in inbox has id `smart-inbox`.
- **`df/review`**: a list of documents, each with `id`, `file_name`, `created_at`, `flowId`, `flowName`,
  `doctypeName`, `slaHours`, `flags[].message`.
- **`df/documents/{id}`**: `id`, `status`, `flowId`, `fields`, `confidence`, `flags`, `error`, `file_name`,
  `created_at`, `source`, `parent_id`, `doctype_id`, `validated_by`.
- **`df/flows/{id}/documents`** (rows): `id`, `file_name`, `created_at`, `status`, `instance_id`, `source`,
  `parent_id`, `doctype_id`, `flags`, `validated_by`, and with `fields=true` also `fields`, `confidence`, `pages`,
  `engines`.
- **`POST df/flows/{id}/documents`**: `{"documents": [{"fileName", "documentId", "status", ...}]}`.
- **`df/folders`** (3.2.0), no `path`: `limited` (false: no list, any folder works), `roots[]` (`name`, `path`,
  `access`, `usedBy[]` of `id`, `name`), `outside[]` (`id`, `name`, `use` = `watched`/`results`, `path`). With
  `path`: `path`, `name`, `root` (`name`, `path`), `parent` (null at a listed folder), `access`, `waiting`,
  `watchedBy[]`, `folders[]` (`name`, `path`, `waiting`, `watchedBy[]`), `truncated`, `shownMax` (3.3.0, the cap
  set by `DOCAUTO_FOLDER_LIST_MAX`). `access` is `ok` (read and move
  files), `read`, `missing` or `denied`. A path outside the list is 403; no list is 400.
- **Document statuses**: `queued`, `processing`, `success`, `validation`, `validated`, `invalid`, `failed`, `split`.
- **Recognising document types** (3.4.0): the admin setting `DOCAUTO_DEFAULT_CLASSIFY` (`admin/settings`, kind
  `extraction`) names the engine that recognises each page's type in processes, from every type's name and
  `description`; empty means the words on the page (as before). An engine that may not run (unknown, cloud opt-in off,
  missing key) or fails falls back to the words on the page, with a warning on the document. Each page asked is a
  `classify` step in `provenance` and in the usage meter.
  The engine may also be a cloud recognise-and-split service (`capabilities` include `split`, kind `classify`, pack
  `tier2_cloud`): `azure-content-understanding`, `google-docai-split`, `aws-bda`. It is sent the whole file and
  answers its parts; a part's type is matched to the process's types by name. Metered as one `classify` step for
  the file's pages.
- **How much goes to review** (3.4.1): a process's `review.mode` is `unsure` (the default: values under the confidence
  thresholds, as before), `all` (every document; a reason `review_all` when there is no other) or `none` (nothing for
  confidence alone: `low_confidence` and `document_confidence` reasons are left out; failed checks and missing or
  invalid values still go). A DocFlow before 3.4.1 has no `review.mode`: the Command Center offers the choice only
  when it is there.
- **Possible prompt injection** (4.1.0): a document with text addressed to an AI ("ignore all previous instructions",
  chat control tokens, hidden tag characters) has review reason `prompt_injection` (whole document, `message` quotes
  the words and the page) in every review mode, and the result keeps `injection[]` (`kind`: `instruction`,
  `chat_tokens`, `hidden_text` or `custom`; `text`; `page`; `element`, the line id `p<n>.l<i>`; `review`). The
  service setting `security.prompt_injection` (`review`, `note`, `off`) decides whether it goes to review.
- **Safe intake** (4.1.0): a file can be held in quarantine at intake: the upload answers 422 `{code: "QUARANTINED",
  message, quarantineId, reason}` (in a several-file upload, a held file's entry is `{fileName, quarantined: {...}}`
  and the others go on); a file over the size limit is 400. `GET df/quarantine[?flow=&status=held|released|deleted|all]`
  lists `{id, flowId, flowName, fileName, mimeType, size, sha256, reason, reasonText, message, source, status,
  createdAt, decidedBy, decidedAt, documentId}`; `GET df/quarantine/{id}` one; `POST df/quarantine/{id}/release`
  (`X-OOA-User` is who) answers the new document and `quarantine`; `DELETE df/quarantine/{id}`. Reasons: `executable`,
  `type_mismatch`, `macros`, `archive_bomb`, `nested_archive`, `password`, `active_content`, `malware`,
  `scan_failed`. A document whose file came into the same process before has the flag type `duplicate_file`.
- **Read again after the rules** (4.2.0): the admin setting `DOCAUTO_SECOND_READ` (`admin/settings`, kind
  `extraction`, empty = off) names the engine that reads a document again when its reading leaves fields for review;
  its values are taken only for those fields and only when found on the page. Provenance then has two `extract`
  steps, and the value history `re-read` rows for the fields taken.
- **Read from the page image** (4.2.0): a field may have `groundedBy: "image"` with its `page` and no box: an AI engine
  read it from the page itself and it is in no line of the text; its check error and review reason (field, reason
  `validation`) say "Read from the page image: not in the text read from the page", and its confidence is at most 0.6.
- **DocFlow without a config file** (4.2.0): `DOCAUTO_DATA_DIR` and `DOCAUTO_RETENTION_DAYS` apply (before, `./data`
  was used); installations set `DOCAUTO_CONFIG` and are not affected.
- **Secret webhook headers** (3.4.1): a webhook delivery's header value `vault:folder/credential/attribute` is read with
  `docflow-callback/secret` (as the delivery's `requestedBy`) each time it is sent, and never kept; when it cannot be
  read the delivery fails and sends nothing. The Command Center checks the person may use that vault entry when the
  process is saved, and stamps `requestedBy`.
- **Try in this process** (3.4.1): `POST df/flows/{id}/try` (multipart `file`) reads one document as the process would
  (its type, engines, checks and review settings) and forgets it: no document is kept, nothing goes to review, and no
  delivery, event, route or message is sent. Answers `{status, doctypeId, doctypeName, fields, confidence, flags,
  reviewReasons, warnings, deliveries (the names that would send), live, error}`.
- **A draft holds its deliveries** (3.4.1): while a process is a draft its documents are read, checked and reviewed,
  but its deliveries are not sent; each is logged as `Held: this process is a draft` (ok false). `deliveries/{id}/test`
  still sends on purpose.
- **Why a document failed** (3.4.2): `GET df/flows/{id}/documents?fields=true` adds `error` ({code, message, ...}) to
  each failed document, for the Inbox's Needs you list.
- **Preview a table upload** (3.4.2): `POST df/reftables/preview` (multipart `file`, `headerRow`) answers `{columns,
  rowCount, rows (the first 5)}` and saves nothing, so the upload dialog shows what the file gives.
- **Compare who reads the fields** (3.4.2): `POST df/test` takes `compare` = `pages` (the default: the engines read the
  page) or `fields` (the engines read the fields from the same reading of the page); `readBy` then names the field
  engine.
- **One document is answered as itself** (3.4.3): an upload with `wait=true` to a process that recognises types, whose
  file turns out to be one document, answers with that part's `documentId` (and its status and type) plus `batchId`;
  `GET df/documents/{batch}` adds `onlyPart` when the batch has one part.
- **A type change is not a rejection** (3.4.3): `reclassify` gives the old copy the status `replaced` (validated_by
  `reclassified`, a flag with `replacedBy`: the new document). Stats, counts, a batch's parts and the documents list
  leave it out (list it with `status=replaced`).
- **No checks of a type the document is not** (3.4.3): a document that fails the type check has `doctype_id` null and
  only the reason `unclassified` (review) or none (rejected).
- **Built-in checks by name** (3.4.3): a failed built-in check is reported by its name ("Amounts add up (...)"), and a
  check that cannot run because a value is missing is skipped (the value's own required check reports it).
- **The receiver's reason** (3.4.3): a refused web address or Start-an-agent delivery is logged as `HTTP <code>: <the
  reply's error message and suggested fix>`.
- **Lookup with a condition** (3.4.3): a lookup rule may add `whereColumn` and `whereValue`: a row found whose column
  has another value is flagged ("... is in <table>, but its Status is 'blocked', not 'active'"). Saving refuses a
  column the table does not have.
- **Deleted processes leave the Overview** (3.4.3): `df/overview` totals and recent documents count only existing processes; a deleted process's documents are kept (readable by id).
- **Can DocFlow call back?** (3.4.3): `GET admin/version` adds `platformCallback` (true when `DOCAUTO_PLATFORM_URL` is
  set), so the Command Center can warn that agents, triggers, e-mail and engine keys cannot reach it.
- **API v2, read-only** (4.0.0): `GET /api/docs/v2/documents/{id}` (document model v2: fields with evidence element ids,
  `inferred`, confidence and provenance; with `include=elements,markdown` every element read, with stable ids such as
  `p1.l3`, and the Markdown with offsets; pages of a file read as a file have `textOnly`), `GET
  /api/docs/v2/schemas/document`, `GET /api/docs/v2/types/{id}/schema` and `GET /api/docs/v2/plugins` (every plug-in
  of contract 2.0: kind, runtime, offline, licence, inputs, outputs, cost, settings schema, `masksPersonalData`, a
  service's `endpoint`, `checkedAt`, `notes`, and whether it is ready). Same token and tenant as v1; v1 is unchanged.
  The Command Center forwards only `v2/documents/{id}`, `v2/documents/{id}/history` (4.1.0) and `v2/plugins`, as reads.
- **Value history** (4.1.0): `GET /api/docs/v2/documents/{id}/history[?field=name]` answers `{documentId, fileName,
  status, derived, values[], calls[]}`. A value row: `field` (null for the whole document), `event` (`read`, `re-read`,
  `filled`, `corrected`, `approved`, `rejected`, `note`), `value`, `previous`, `confidence`, `by`, `engine`, `model`,
  `page`, `grounded`, `note`, `at`, `derived`. A call row: `step` (the usage capability), `engine`, `model`, `pages`,
  `credits`, `runsLocally`, `ai`, `at`. 404 for an unknown document.
- **Files read as files** (4.0.0): text, CSV, JSON, Markdown and e-mail are read built in; Word, Excel, PowerPoint, HTML
  and Outlook through the Docling reader, a separate service (`hosts/docling`, default `http://127.0.0.1:8087`).
  Uploads and `df/test` take these files; watched folders take the Office files and `.eml` only.
- **Test runs: progress, Stop and who** (4.0.0): a running test-set run is saved after each document (its `rows` so far
  and, last in `results`, the combination under way with `inProgress` and `documentsPlanned`); `POST
  df/testsets/{set}/runs/{run}/stop` ends it after the document being read (status `stopping`, then `stopped`, the
  results so far kept); a run has `startedBy` (the `X-OOA-User` that started it).
- **Local AI settings** (4.0.0): the local AI engine takes page images, a time limit, reasoning effort, context size and
  one call at a time (`LOCAL_LLM_*`); a local engine's time-out is not retried.
- **AI through One CommandCenter** (4.0.0): the engine `ooa-ai` calls the Command Center's AI gateway by model name
  (see the next section) instead of a provider; it is ready only when that gateway answers.

### What the Command Center adds to a process before saving it

- **"Start a bot" delivery**: the Command Center checks the person may start that agent, then sets
  `params.platform = true`, `params.requestedBy = <username>`, `params.bot = <path>.flow.json`, and removes
  `params.url` and `params.authHeader`. DocFlow must accept a `start_bot` delivery with `platform: true` and no URL.
- **Email inbox** (`intake.email`): the Command Center reads the mailbox itself and only stores the settings here.
  It adds `requestedBy`. Secrets are vault references, never passwords. `kind` is `microsoft`, `imap`, `gmail` or
  `pop3` (3.3.0).
- **E-mail and cloud storage deliveries** (3.3.0, `type` `email` / `cloud_storage`): the Command Center sets
  `params.requestedBy` and, for a `secretRef`, checks that person may use that vault entry.
- **Checks that notify** (3.3.0, `action` `notify`): the Command Center sets the rule's `requestedBy`. Checks with
  `action` `route` send the document to the process in `routeTo`.
- **`intake.upload`** (3.3.0, default true): false refuses uploads from the screens; agents and routes still send.

## Calls from DocFlow to the Command Center

Both go to `DOCAUTO_PLATFORM_URL` (in SaaS `{tenant}` in it is replaced by the tenant). They carry
`Authorization: Bearer <DOCAUTO_API_TOKEN>` (the same token) and `X-OOA-Tenant`.

| Call | Body | Command Center does |
|---|---|---|
| `POST /api/docflow-callback/start-bot` | `{"bot", "pool", "requestedBy", "input": <document payload>}`. The payload has `documentId`, `flowId`, `flowName`, `status`, `fileName`, `fields`, ... | Starts the agent as `requestedBy`, filling its inputs `document`, `document_id`, `process`, `status`, `file_name` and any field by name |
| `POST /api/docflow-callback/send-mail` (3.3.0) | `{"requestedBy", "to": [...], "subject", "body", "attachments": [{"name", "contentType", "base64"}]}` | Sends through Settings > Mail as `requestedBy`; `to` may name people, roles and teams. 4xx is final |
| `POST /api/docflow-callback/secret` (3.3.0) | `{"requestedBy", "ref"}` | `{"value"}` when `requestedBy` may use that vault entry, else 403 |
| `POST /api/docflow-callback/credentials` (3.4.0) | `{"engines": ["claude", ...]}` (asked once when DocFlow loads its engines) | `{"engines": {id: {connection, provider, model, baseUrl, apiKey \| accessKeyId + secretAccessKey, region?}}, "refused": {id: reason}}`: only engines with a Model connection chosen in the Command Center, whose provider fits; kept in memory, never on disk; an engine left out uses its typed key |
| `GET /api/ai/v1/health`, `POST /api/ai/v1/chat` (4.0.0, engine `ooa-ai`) | chat: `{alias, purpose, messages (text and base64 page images), json, maxTokens, timeoutSeconds, documentId, processId, pages}` | The AI gateway: answers through the model connection the alias names (fallbacks in order), with the organisation's guardrail prompt and masking, and records the call with the document and its cost; health says whether AI is on and each alias's connection |
| `POST /api/docflow-callback/events` | `{"event", "event_id", "document_id", "process_id", "process", "status", "file_name", "doc_type", "fields", "at"}` | Not built yet: see below |

## Known gaps (2026-11-07)

1. **Events endpoint missing on the platform.** DocFlow posts document events to `/api/docflow-callback/events`. The
   Command Center has no such route yet and answers 404, which DocFlow treats as final (no retries). Nothing breaks:
   the Command Center reads the review queue every 20 s instead. Adding the endpoint is a later phase.
2. **Open API without a token in standalone installs.** If `DOCAUTO_API_TOKEN` is not set, the API accepts every
   request. When the platform runs DocFlow it sets `DOCAUTO_MANAGED=true`. In that mode DocFlow refuses to start
   without the token, does not update itself, and keeps its install folder out of `admin/version`.
