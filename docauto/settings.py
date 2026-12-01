"""Editable settings (config/local.env) exposed to the web UI.

The YAML config reads ${ENV_VAR}s; this module defines which variables the UI
may edit, how they are grouped (by option pack / engine), and writes them back
to local.env while preserving comments. Secrets are never returned in clear.
"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import Any

MASK = "••••••••"

# field: key, label, type (text|secret|bool|select|number|path), help, options, default
DEPLOYMENT = [
    {"key": "DOCAUTO_PROFILE", "label": "Deployment profile", "type": "select",
     "options": ["onprem_airgapped", "onprem_hybrid", "cloud_saas", "custom"], "default": "onprem_hybrid",
     "help": "Air-gapped: only local engines. Hybrid: local + approved cloud engines. SaaS: everything. Custom: only "
             "the engines in Engines allowed below (local or cloud), in the allowed regions."},
    {"key": "DOCAUTO_ALLOW", "label": "Engines allowed", "type": "text", "default": "*", "allowEmpty": True,
     "help": "Engine ids, comma separated; * for any (e.g. tesseract, paddleocr, azure-di, claude). With the Custom "
             "profile, only these run."},
    {"key": "DOCAUTO_ALLOWED_REGIONS", "label": "Allowed processing regions", "type": "text", "default": "",
     "help": "Comma-separated regions or groups (eu, uk, gcc, ksa, uae, india, us, canada, australia, japan, "
             "singapore, brazil, or a cloud's own name such as westeurope). Empty = no region restriction."},
    {"key": "DOCAUTO_DENY", "label": "Disabled engines", "type": "text", "default": "",
     "help": "Comma-separated engine ids that must never be used."},
    {"key": "DOCAUTO_API_TOKEN", "label": "API token for the RPA tool", "type": "secret", "default": "",
     "help": "Empty = no authentication (local testing only)."},
    {"key": "DOCAUTO_PLATFORM_URL", "label": "Command Center address", "type": "text", "default": "",
     "placeholder": "http://127.0.0.1:8720",
     "help": "Where \"Start a bot\" deliveries start their bot. In SaaS, {tenant} is replaced by the tenant."},
    {"key": "DOCAUTO_ALLOWED_FOLDERS", "label": "Folders processes may use", "type": "text", "default": "",
     "placeholder": "Scans=\\\\scan01\\scans; D:\\DocFlow\\incoming",
     "help": "Processes may watch, and save results in, only these folders on this server and the folders inside "
             "them. Separate folders with ';'; 'Name=folder' gives a folder the name people see. Empty = any folder "
             "(as before 3.2.0). In SaaS, {tenant} is replaced by the tenant."},
    {"key": "DOCAUTO_RETENTION_DAYS", "label": "Keep documents for (days)", "type": "number", "default": "30",
     "help": "Documents (files, results) older than this are deleted every day. 0 = keep forever. Documents still "
             "waiting for review and test-set documents are kept."},
]
DEFAULTS = [
    {"key": "DOCAUTO_DEFAULT_SCREEN_OCR", "label": "Screen OCR engine", "type": "engine", "kind": "ocr", "default": "tesseract"},
    {"key": "DOCAUTO_DEFAULT_OCR", "label": "Document OCR engine", "type": "engine", "kind": "ocr", "default": "tesseract"},
    {"key": "DOCAUTO_DEFAULT_EXTRACTION", "label": "Extraction engine", "type": "engine", "kind": "extraction",
     "default": "builtin-rules"},
    {"key": "DOCAUTO_DEFAULT_CLASSIFY", "label": "Recognise and split engine", "type": "engine", "kind": "extraction",
     "default": "", "allowEmpty": True,
     "help": "The engine that recognises document types (3.4.0): an AI engine reads each page's text against the "
             "types' descriptions; a cloud recognise-and-split service (Azure Content Understanding, Google Document "
             "AI splitter, Amazon Bedrock Data Automation) is sent the whole file. Empty: the words on the page (on "
             "this server, offline)."},
    {"key": "DOCAUTO_SECOND_READ", "label": "When the rules leave fields to a person, read again with", "type": "engine",
     "kind": "extraction", "default": "", "allowEmpty": True,
     "help": "4.2: an engine (local AI, such as qwen3:8b, by choice) reads a document again when its reading leaves "
             "fields for review. Its value is taken only for those fields, and only when it is found on the page; "
             "values read with confidence are never changed. Empty: off."},
    {"key": "DOCAUTO_CLOUD_OPT_IN", "label": "Cloud opt-in", "type": "bool", "default": "false",
     "help": "Off = local-only: no engine that sends documents off this machine may run (OneConnect, cloud OneMind)."},
    {"key": "DOCAUTO_ESCALATE_THRESHOLD", "label": "Retry pages below this OCR confidence (0-1)", "type": "number",
     "default": "0.85"},
    {"key": "DOCAUTO_RETRY_LOCAL", "label": "Local engines that re-read weak pages", "type": "text",
     "default": "paddleocr", "help": "Comma-separated engine ids, tried in order. Free."},
    {"key": "DOCAUTO_ESCALATE_TO", "label": "Cloud engine for pages still weak", "type": "engine", "kind": "ocr",
     "default": "", "allowEmpty": True, "help": "Only with cloud opt-in. Costs credits per page."},
    {"key": "DOCAUTO_FIELD_THRESHOLD", "label": "Field review threshold (0-1)", "type": "number", "default": "0.85",
     "help": "Fields below this confidence go to the Validation Station."},
    {"key": "DOCAUTO_DOC_THRESHOLD", "label": "Document review threshold (0-1)", "type": "number", "default": "0.80"},
    {"key": "DOCAUTO_MASK_PII", "label": "Mask personal data before cloud AI", "type": "bool", "default": "true",
     "help": "E-mails, IBANs, card numbers, phone numbers and national ids are replaced by placeholders before text "
             "goes to a cloud AI model, and restored in the results. Page images cannot be masked: with this on they "
             "are only sent when a process allows images. Local engines are never masked."},
    {"key": "DOCAUTO_PII_PATTERNS", "label": "Kinds of personal data to mask", "type": "text", "default": "",
     "allowEmpty": True,
     "help": "Empty: every kind. Or a list of: email, iban, card, phone, sa-id, ae-id, in-aadhaar, in-pan, us-ssn, "
             "uk-nino, cn-id, br-cpf, za-id."},
    {"key": "DOCAUTO_PII_EXTRA", "label": "Own personal data patterns", "type": "text", "default": "", "allowEmpty": True,
     "help": "More kinds to mask, as NAME=pattern separated by ; (e.g. EMPLOYEE=EMP-\\d{6}; NHS=\\d{3} \\d{3} \\d{4})."},
    {"key": "DOCAUTO_PRICE_CURRENCY", "label": "Currency for prices and cost estimates", "type": "text", "default": "USD",
     "help": "An ISO currency code (USD, EUR, INR, SAR, JPY...). List prices are in US dollars and converted at the rate below."},
    {"key": "DOCAUTO_PRICE_RATE", "label": "1 US dollar in that currency", "type": "number", "default": "1",
     "help": "For example 0.92 for EUR or 83 for INR. Own prices below are already in the chosen currency."},
    {"key": "DOCAUTO_PRICES", "label": "Own prices per 1,000 pages", "type": "text", "default": "", "allowEmpty": True,
     "help": "Contract prices that replace list prices: engine.ocr=price or engine.extract=price, separated by ; "
             "(e.g. azure-di.ocr=1.2; claude-haiku-5-5.extract=0.6). Also prices engines or models with no list price."},
    {"key": "DOCAUTO_DATE_ORDER", "label": "Dates written with numbers only are", "type": "select",
     "options": ["DMY", "MDY", "YMD"], "default": "DMY",
     "help": "DMY: day first (14/11/2026), MDY: month first (11/14/2026, as in the US), YMD: year first. "
             "A document type may set its own."},
    {"key": "DOCAUTO_DECIMAL_MARK", "label": "Decimal mark in amounts", "type": "select", "options": ["auto", ".", ","],
     "default": "auto", "help": "auto: worked out from each number. Set it when 1.234 must mean one thousand two "
                                "hundred and thirty-four (\",\") or one point two three four (\".\"). A document type may set its own."},
    {"key": "DOCAUTO_MAX_UPLOAD_MB", "label": "Largest upload (MB)", "type": "number", "default": "200"},
    {"key": "DOCAUTO_MAX_PAGES", "label": "Most pages in one document", "type": "number", "default": "500"},
    {"key": "DOCAUTO_WATCH_SECONDS", "label": "Look at watched folders every (seconds)", "type": "number", "default": "5",
     "help": "How often DocFlow wakes up; each process's own Check the folder every decides when its folder is read."},
    {"key": "DOCAUTO_FILE_SETTLE_SECONDS", "label": "Wait before reading a new file (seconds)", "type": "number",
     "default": "2", "help": "A file changed more recently is still being copied: it is read on a later look."},
    {"key": "DOCAUTO_PROCESSED_FOLDER", "label": "Folder name for files read", "type": "text", "default": "processed",
     "help": "Inside each watched folder; files read are moved there."},
    {"key": "DOCAUTO_WEBHOOK_TIMEOUT", "label": "Web address deliveries: wait for an answer (seconds)", "type": "number",
     "default": "15"},
    {"key": "DOCAUTO_CORRECTIONS_REMEMBERED", "label": "Reviewer corrections AI reading learns from", "type": "number",
     "default": "8", "help": "The newest corrections of a document type, shown to AI reading as examples. 0: none."},
    {"key": "DOCAUTO_FOLDER_LIST_MAX", "label": "Folders shown at a time when choosing a folder", "type": "number",
     "default": "300", "help": "More shows more but takes longer (the files waiting in each are counted). The search box finds any."},
    {"key": "DOCAUTO_TEACH_MAX_SAMPLES", "label": "Most example files for Teach from samples", "type": "number",
     "default": "5", "help": "More examples find more fields; each is read once (local engines: free)."},
    {"key": "DOCAUTO_OFFERED_LANGUAGES", "label": "Languages offered for document types", "type": "text",
     "default": "", "allowEmpty": True, "help": "Empty: every language the OCR engines here can read. Or language codes, comma separated (en, ar, ur, hi, fr, zh...). People choose a "
                                 "document type's languages from these; GET /df/languages lists what the OCR "
                                 "engines here can read."},
]
PACKS = {
    "tier1_opensource": {"key": "DOCAUTO_PACK_OPENSOURCE", "title": "OneCore · Open source",
                         "summary": "Free engines that run on this machine. Nothing leaves the network."},
    "tier2_cloud": {"key": "DOCAUTO_PACK_CLOUD", "title": "OneConnect · Cloud & licensed",
                    "summary": "Commercial OCR/IDP services. Bring your own key, or use keys resold by Oneoffice."},
    "tier3_ai": {"key": "DOCAUTO_PACK_AI", "title": "OneMind · AI extraction",
                 "summary": "Large language models read any document against your field list. No templates."},
}
ENGINES: dict[str, dict[str, Any]] = {
    "tesseract": {"fields": [
        {"key": "TESSERACT_CMD", "label": "tesseract.exe path", "type": "path", "default": "",
         "help": "Blank = find on PATH / default install folder."},
        {"key": "TESSDATA_PREFIX", "label": "Language data folder (tessdata)", "type": "path", "default": ""}],
        "install": None},
    "paddleocr": {"fields": [], "install": "pip install paddleocr paddlepaddle"},
    "azure-di": {"fields": [
        {"key": "AZURE_DI_ENDPOINT", "label": "Endpoint", "type": "text", "default": "",
         "placeholder": "https://<resource>.cognitiveservices.azure.com"},
        {"key": "AZURE_DI_KEY", "label": "Key", "type": "secret", "default": ""},
        {"key": "AZURE_DI_REGION", "label": "Region", "type": "text", "default": "", "allowEmpty": True,
         "help": "The Azure region of the resource, e.g. westeurope, uaenorth, centralindia, eastus. Used by the "
                 "residency policy; empty = not known, so a policy that limits regions does not use it."}], "install": None},
    "google-docai": {"fields": [
        {"key": "GCP_PROJECT", "label": "GCP project id", "type": "text", "default": ""},
        {"key": "DOCAI_LOCATION", "label": "Location", "type": "text", "default": "us", "suggestions": ["us", "eu"],
         "help": "The processor's location: us, eu, or another location Google offers for Document AI."},
        {"key": "DOCAI_OCR_PROCESSOR", "label": "Document OCR processor id", "type": "text", "default": ""},
        {"key": "DOCAI_FORM_PROCESSOR", "label": "Form Parser processor id", "type": "text", "default": ""},
        {"key": "GOOGLE_APPLICATION_CREDENTIALS", "label": "Service-account JSON path", "type": "path", "default": ""}],
        "install": "pip install google-cloud-documentai"},
    "aws-textract": {"fields": [
        {"key": "AWS_REGION", "label": "Region", "type": "text", "default": "", "placeholder": "me-central-1"},
        {"key": "AWS_ACCESS_KEY_ID", "label": "Access key id", "type": "text", "default": ""},
        {"key": "AWS_SECRET_ACCESS_KEY", "label": "Secret access key", "type": "secret", "default": ""}],
        "install": "pip install boto3"},
    # 3.4.0: cloud services that recognise and split a whole file
    "azure-content-understanding": {"fields": [
        {"key": "AZURE_CU_ENDPOINT", "label": "Endpoint", "type": "text", "default": "",
         "placeholder": "https://<resource>.services.ai.azure.com"},
        {"key": "AZURE_CU_KEY", "label": "Key", "type": "secret", "default": ""},
        {"key": "AZURE_CU_MODEL", "label": "Completion model", "type": "text", "default": "gpt-4.1",
         "suggestions": ["gpt-4.1", "gpt-4.1-mini", "gpt-5.2"], "allowEmpty": True,
         "help": "A model deployed for Content Understanding in the resource. Empty: the resource's default."},
        {"key": "AZURE_CU_PROCESSING_LOCATION", "label": "Where it may be processed", "type": "select",
         "options": ["geography", "dataZone", "global"], "default": "geography",
         "help": "geography: in the resource's geography only."},
        {"key": "AZURE_CU_REGION", "label": "Region", "type": "text", "default": "", "allowEmpty": True,
         "help": "The Azure region of the resource. Used by the residency policy."}], "install": None},
    "google-docai-split": {"fields": [
        {"key": "GCP_PROJECT", "label": "GCP project id", "type": "text", "default": ""},
        {"key": "DOCAI_LOCATION", "label": "Location", "type": "text", "default": "us", "suggestions": ["us", "eu"]},
        {"key": "DOCAI_SPLIT_PROCESSOR", "label": "Splitter or classifier processor id", "type": "text", "default": "",
         "help": "A Custom Splitter or Custom Classifier processor; its kinds of document named as your document types."},
        {"key": "DOCAI_SPLIT_VERSION", "label": "Processor version", "type": "text", "default": "", "allowEmpty": True,
         "help": "Empty: the processor's default version."},
        {"key": "GOOGLE_APPLICATION_CREDENTIALS", "label": "Service-account JSON path", "type": "path", "default": ""}],
        "install": "pip install google-cloud-documentai"},
    "aws-bda": {"fields": [
        {"key": "BDA_REGION", "label": "Region", "type": "text", "default": "", "placeholder": "us-east-1"},
        {"key": "BDA_PROJECT_ARN", "label": "Project ARN", "type": "text", "default": "",
         "help": "A Data Automation project with the splitter on and one blueprint per document type, named as the type."},
        {"key": "BDA_STAGE", "label": "Project stage", "type": "select", "options": ["LIVE", "DEVELOPMENT"], "default": "LIVE"},
        {"key": "BDA_PROFILE_ARN", "label": "Profile ARN", "type": "text", "default": "", "allowEmpty": True,
         "help": "Empty: AWS's own profile for the region."},
        {"key": "BDA_ACCESS_KEY_ID", "label": "Access key id", "type": "text", "default": "", "allowEmpty": True,
         "help": "Empty: the server's own AWS role or profile."},
        {"key": "BDA_SECRET_ACCESS_KEY", "label": "Secret access key", "type": "secret", "default": ""}],
        "install": "pip install boto3"},
    "abbyy": {"fields": [
        {"key": "ABBYY_PRODUCT", "label": "ABBYY product", "type": "select", "options": ["", "vantage", "fre", "cloud"],
         "default": "", "help": "Template connector: needs implementation for the product in your ABBYY agreement."}],
        "install": None},
    "llm-cloud": {"fields": [
        {"key": "LLM_BASE_URL", "label": "API base URL", "type": "text", "default": "",
         "placeholder": "https://<provider>/v1", "help": "Any OpenAI-compatible /chat/completions endpoint."},
        {"key": "LLM_MODEL", "label": "Model id", "type": "text", "default": ""},
        {"key": "LLM_API_KEY", "label": "API key", "type": "secret", "default": ""},
        {"key": "LLM_REGION", "label": "Processing region", "type": "text", "default": ""},
        {"key": "LLM_SEND_IMAGES", "label": "Send page images (vision models)", "type": "bool", "default": "true"}],
        "install": None},
    "claude": {"fields": [
        {"key": "CLAUDE_API_KEY", "label": "Anthropic API key", "type": "secret", "default": ""},
        {"key": "CLAUDE_MODEL", "label": "Model", "type": "select",
         "options": ["claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"], "default": "claude-haiku-5-5",
         "help": "Haiku 5.5: cheapest, the default. Sonnet 5.5: mid-tier. Opus 5.5: most accurate, most expensive."},
        {"key": "CLAUDE_ESCALATION_MODEL", "label": "Escalation model", "type": "select",
         "options": ["claude-sonnet-5-5", "claude-opus-5-5", "none"], "default": "claude-sonnet-5-5",
         "help": "Re-reads a document whose fields would go to review, and keeps the better result. none = off."},
        {"key": "CLAUDE_REGION", "label": "Processing region", "type": "text", "default": "",
         "help": "Used by the residency policy."},
        {"key": "CLAUDE_SEND_IMAGES", "label": "Send page images (better on scans)", "type": "bool", "default": "true"}],
        "install": "pip install anthropic"},
    # 3.4.0: direct connections to the big AI services, each reading documents and pages with the shared prompt
    "gemini": {"fields": [
        {"key": "GEMINI_SERVICE", "label": "Service", "type": "select", "options": ["ai-studio", "vertex"], "default": "ai-studio",
         "help": "ai-studio: Google AI Studio. vertex: Vertex AI in your Google Cloud project (express mode, with an API key)."},
        {"key": "GEMINI_API_KEY", "label": "API key", "type": "secret", "default": ""},
        {"key": "GEMINI_MODEL", "label": "Model", "type": "text", "default": "gemini-2.5-flash",
         "suggestions": ["gemini-2.5-flash", "gemini-2.5-pro"], "help": "Any Gemini model that reads images."},
        {"key": "GEMINI_REGION", "label": "Processing region", "type": "text", "default": "", "allowEmpty": True,
         "help": "Used by the residency policy."},
        {"key": "GEMINI_SEND_IMAGES", "label": "Send page images (better on scans)", "type": "bool", "default": "true"}],
        "install": None},
    "bedrock": {"fields": [
        {"key": "BEDROCK_REGION", "label": "Region", "type": "text", "default": "", "placeholder": "us-east-1"},
        {"key": "BEDROCK_MODEL", "label": "Model id", "type": "text", "default": "",
         "help": "A Bedrock model or inference profile id that reads images, such as a Claude or Amazon Nova model "
                 "enabled in your account."},
        {"key": "BEDROCK_ACCESS_KEY_ID", "label": "Access key id", "type": "text", "default": "", "allowEmpty": True,
         "help": "Empty: the server's own AWS role or profile."},
        {"key": "BEDROCK_SECRET_ACCESS_KEY", "label": "Secret access key", "type": "secret", "default": ""},
        {"key": "BEDROCK_SEND_IMAGES", "label": "Send page images (better on scans)", "type": "bool", "default": "true"}],
        "install": "pip install boto3"},
    "azure-openai": {"fields": [
        {"key": "AZURE_OPENAI_ENDPOINT", "label": "Endpoint", "type": "text", "default": "",
         "placeholder": "https://<resource>.openai.azure.com"},
        {"key": "AZURE_OPENAI_DEPLOYMENT", "label": "Deployment name", "type": "text", "default": "",
         "help": "The name of a deployed model that reads images."},
        {"key": "AZURE_OPENAI_KEY", "label": "Key", "type": "secret", "default": ""},
        {"key": "AZURE_OPENAI_API_VERSION", "label": "API version", "type": "text", "default": "2024-10-21"},
        {"key": "AZURE_OPENAI_REGION", "label": "Region", "type": "text", "default": "", "allowEmpty": True,
         "help": "The Azure region of the resource. Used by the residency policy."},
        {"key": "AZURE_OPENAI_SEND_IMAGES", "label": "Send page images (better on scans)", "type": "bool", "default": "true"}],
        "install": None},
    # 4.0: AI through One CommandCenter's AI gateway: the Command Center chooses the model behind each alias
    "ooa-ai": {"fields": [
        {"key": "OOA_AI_ALIAS_EXTRACT", "label": "Model alias for reading fields", "type": "text", "default": "document-extract",
         "help": "The name One Model Connections maps to a model connection (with fallbacks)."},
        {"key": "OOA_AI_ALIAS_CLASSIFY", "label": "Model alias for recognising types", "type": "text", "default": "document-classify"},
        {"key": "OOA_AI_SEND_IMAGES", "label": "Send page images", "type": "bool", "default": "false",
         "help": "Only when the models behind the aliases read images."},
        {"key": "OOA_AI_TIMEOUT_SECONDS", "label": "Time limit per call (seconds)", "type": "number", "default": "180"}],
        "install": None},
    # 4.0: the Docling reader runs as its own service (hosts/docling), so DocFlow only needs its address
    "docling": {"fields": [
        {"key": "DOCLING_HOST_URL", "label": "Docling reader address", "type": "text", "default": "", "allowEmpty": True,
         "placeholder": "http://127.0.0.1:8087",
         "help": "Where the Docling reader service runs (Word, Excel, PowerPoint, HTML and Outlook files). Empty: "
                 "this server, port 8087. Start it with windows\\docling-host.bat or docker compose."},
        {"key": "DOCLING_HOST_TOKEN", "label": "Key", "type": "secret", "default": "",
         "help": "Only when the service was started with DOCLING_HOST_TOKEN."}], "install": None},
    "llm-local": {"fields": [
        {"key": "LOCAL_LLM_BASE_URL", "label": "Server URL", "type": "text", "default": "",
         "placeholder": "http://localhost:11434/v1", "help": "Ollama, vLLM, LM Studio..."},
        {"key": "LOCAL_LLM_MODEL", "label": "Model id", "type": "text", "default": "",
         "suggestions": ["qwen3:8b", "gpt-oss:20b", "qwen3-vl:8b"],
         "help": "qwen3:8b on a server without a graphics card (about 5 minutes an invoice); gpt-oss:20b, or qwen3-vl:8b "
                 "to read page images, on a server with one. qwen3 models think less by default (reasoning off) and "
                 "both families get an 8,192-token context on Ollama, unless set below."},
        # 4.0: what the offline-model screening needed (docs/integration/document-intelligence/benchmark.md, platform)
        {"key": "LOCAL_LLM_SEND_IMAGES", "label": "Send page images", "type": "bool", "default": "false",
         "help": "Only for models that read images, such as qwen3-vl or llama3.2-vision."},
        {"key": "LOCAL_LLM_TIMEOUT_SECONDS", "label": "Time limit per call (seconds)", "type": "number", "default": "120",
         "help": "How long one call may take. A model on a CPU can need several minutes per document."},
        {"key": "LOCAL_LLM_REASONING", "label": "Reasoning", "type": "select",
         "options": ["default", "off", "low", "medium", "high"], "default": "default",
         "help": "How much the model thinks before it answers. off: no thinking (or the lowest level on models that "
                 "always think, such as gpt-oss); faster, and usually enough for reading fields. default: the model's own."},
        {"key": "LOCAL_LLM_CONTEXT_TOKENS", "label": "Context size (tokens)", "type": "number", "default": "",
         "allowEmpty": True,
         "help": "How much text the model reads at once. Ollama only (empty: Ollama's own, 4,096 on small "
                 "graphics cards, which cuts long documents). vLLM and other servers set it themselves."},
        {"key": "LOCAL_LLM_MAX_CONCURRENT", "label": "Calls at a time", "type": "number", "default": "1",
         "help": "Documents read by the model at the same time. Others wait in DocFlow, without using up their time "
                 "limit. Raise it only when the server answers calls in parallel (OLLAMA_NUM_PARALLEL, vLLM)."}],
        "install": None},
}


def all_fields() -> list[dict]:
    out = list(DEPLOYMENT) + list(DEFAULTS)
    out += [{"key": p["key"], "type": "bool", "default": "true"} for p in PACKS.values()]
    for e in ENGINES.values():
        out += e["fields"]
    return out


SECRET_KEYS = {f["key"] for f in all_fields() if f["type"] == "secret"}
EDITABLE_KEYS = {f["key"] for f in all_fields()}
FIELD_TYPES = {f["key"]: f["type"] for f in all_fields()}


def env_path() -> Path:
    if os.environ.get("DOCAUTO_ENV_FILE"):
        return Path(os.environ["DOCAUTO_ENV_FILE"])
    cfg = os.environ.get("DOCAUTO_CONFIG")
    base = Path(cfg).parent if cfg else Path(__file__).resolve().parent.parent / "config"
    return base / "local.env"


_LINE = re.compile(r"^\s*([A-Z0-9_]+)=(.*)$")


def read_env(path: Path | None = None) -> dict[str, str]:
    path = path or env_path()
    if not path.exists():
        return {}
    out = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        m = _LINE.match(line)
        if m:
            out[m.group(1)] = m.group(2).strip()
    return out


def write_env(updates: dict[str, str], path: Path | None = None) -> Path:
    path = path or env_path()
    if not path.exists():
        example = path.with_name("local.env.example")
        if example.exists():
            shutil.copy(example, path)
        else:
            path.write_text("# Oneoffice Document Automation local settings\n", encoding="utf-8")
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    pending = dict(updates)
    out = []
    for line in lines:
        m = _LINE.match(line)
        if m and m.group(1) in pending:
            out.append(f"{m.group(1)}={pending.pop(m.group(1))}")
        else:
            out.append(line)
    out += [f"{k}={v}" for k, v in pending.items()]
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    return path


def current_value(key: str, env_file: dict[str, str], default: str = "") -> str:
    # process env wins (start.ps1 loads local.env into it); file covers edits not yet applied
    v = os.environ.get(key)
    if v is None:
        v = env_file.get(key, default)
    return v


def _present(field: dict, env_file: dict[str, str]) -> dict:
    v = current_value(field["key"], env_file, field.get("default", ""))
    f = {k: v2 for k, v2 in field.items()}
    if field["type"] == "secret":
        f["isSet"] = bool(v)
        f["value"] = MASK if v else ""
    else:
        f["value"] = v
    return f


def describe() -> dict:
    env_file = read_env()
    return {
        "envFile": str(env_path()),
        "deployment": [_present(f, env_file) for f in DEPLOYMENT],
        "defaults": [_present(f, env_file) for f in DEFAULTS],
        "packs": {pid: {**p, "enabled": str(current_value(p["key"], env_file, "true")).lower() in ("true", "1", "yes")}
                  for pid, p in PACKS.items()},
        "engines": {eid: {"fields": [_present(f, env_file) for f in e["fields"]], "install": e["install"]}
                    for eid, e in ENGINES.items()},
    }


def apply(values: dict[str, Any]) -> dict[str, str]:
    """Validate, persist to local.env and the process environment. Returns what changed."""
    changed = {}
    for k, v in values.items():
        if k not in EDITABLE_KEYS:
            raise ValueError(f"'{k}' is not an editable setting")
        if k in SECRET_KEYS and v == MASK:
            continue  # unchanged secret
        if isinstance(v, bool):
            v = "true" if v else "false"
        v = "" if v is None else str(v).strip()
        if "\n" in v or "\r" in v:
            raise ValueError(f"'{k}' must be a single line")
        if v and FIELD_TYPES.get(k) == "number":   # 4.0: a typo no longer falls back to the default unseen
            try:
                float(v)
            except ValueError:
                raise ValueError(f"'{k}' must be a number")
        if k == "DOCAUTO_ALLOWED_FOLDERS":
            from .folders import parse
            parse(v, strict=True)          # every folder a full path
        changed[k] = v
    if changed:
        write_env(changed)
        for k, v in changed.items():
            os.environ[k] = v
    return {k: (MASK if k in SECRET_KEYS and v else v) for k, v in changed.items()}
