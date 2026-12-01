"""Local AI readiness (4.0): what the offline-model screening needed - images, a time limit, reasoning effort and
context size for the local engine, one call at a time to a model server, and stopping a test run."""
import json
import shutil
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import ROOT, load_option, make_config
from docauto.models import BBox, DocumentResult, FieldDef, FieldSchema, Line, Page
from docauto.provider import Capability, ExtractRequest, ProviderContext, ProviderInfo

mod = load_option("tier3_ai/llm_openai_compatible/provider.py")
ANSWER = {"fields": {"invoice_number": {"value": "INV-7", "lines": ["p1.l0"], "confidence": 0.9}}}
SCHEMA = FieldSchema(name="Invoice", fields=[FieldDef(name="invoice_number")])


def doc(lines=("Invoice Number: INV-7",)):
    p = Page(pageNumber=1, width=1, height=1, lines=[
        Line(text=t, bbox=BBox(x=0.1, y=0.1 + i * 0.03, w=0.4, h=0.02), confidence=0.95) for i, t in enumerate(lines)])
    d = DocumentResult(documentId="d", pages=[p])
    d.rebuild_text()
    return d


class Server:
    """A fake model server: records each call; `ollama` answers /api/version, /api/show and /api/chat."""

    def __init__(self, monkeypatch, ollama=False, thinking=None, delay=0.0):
        self.calls, self.ollama, self.thinking, self.delay = [], ollama, thinking, delay
        self.in_flight = self.most = 0
        self.lock = threading.Lock()
        monkeypatch.setattr(mod.httpx, "post", self.post)
        monkeypatch.setattr(mod.httpx, "get", self.get)

    def get(self, url, timeout=None):
        req = httpx.Request("GET", url)
        if url.endswith("/api/version") and self.ollama:
            return httpx.Response(200, json={"version": "0.40.16"}, request=req)
        return httpx.Response(404, text="not found", request=req)

    def post(self, url, json=None, headers=None, timeout=None):
        with self.lock:
            self.in_flight += 1
            self.most = max(self.most, self.in_flight)
            self.calls.append({"url": url, "json": json, "timeout": timeout})
        try:
            if self.delay:
                time.sleep(self.delay)
            req = httpx.Request("POST", url)
            if url.endswith("/api/show"):
                return httpx.Response(200, json={"capabilities": ["completion"],
                                                 **({"thinking": {"values": self.thinking}} if self.thinking else {})},
                                      request=req)
            if url.endswith("/api/chat"):
                return httpx.Response(200, json={"message": {"role": "assistant", "content": globals()["json"].dumps(ANSWER)},
                                                 "done": True}, request=req)
            return httpx.Response(200, json={"choices": [{"message": {"content": globals()["json"].dumps(ANSWER)}}]},
                                  request=req)
        finally:
            with self.lock:
                self.in_flight -= 1

    def chats(self):
        return [c for c in self.calls if c["url"].endswith(("/chat/completions", "/api/chat"))]


def engine(**config):
    p = mod.LlmExtractionProvider()
    p.info = ProviderInfo(id="llm-local", displayName="", version="1", vendor="", tier=3, kind="extraction",
                          capabilities=[Capability.EXTRACT_SCHEMA], languages=["*"], runsLocally=True)
    p.init(ProviderContext(config={"baseUrl": "http://127.0.0.1:11434/v1", "model": "llama3.1:8b", **config},
                           credentials={}))
    return p


def read(p, d=None, images=None):
    return {f.name: f for f in p.extract(ExtractRequest(document=d or doc(), schema=SCHEMA, images=images or []))}


# ------------------------------------------------------------------ reasoning effort and the time limit
@pytest.mark.parametrize("setting,sent", [("off", "none"), ("low", "low"), ("HIGH", "high"), ("default", None),
                                          ("", None), (None, None), ("lots", None)])
def test_reasoning_effort_is_sent_as_openai_reasoning_effort(monkeypatch, setting, sent):
    s = Server(monkeypatch)
    assert read(engine(reasoningEffort=setting))["invoice_number"].value == "INV-7"
    body = s.chats()[0]["json"]
    assert body.get("reasoning_effort") == sent and s.chats()[0]["url"].endswith("/v1/chat/completions")


@pytest.mark.parametrize("value,seconds", [("900", 900.0), (45, 45.0), (None, 120.0), ("", 120.0), ("abc", 120.0)])
def test_time_limit_per_call(monkeypatch, value, seconds):
    s = Server(monkeypatch)
    read(engine(timeoutSeconds=value))
    assert s.chats()[0]["timeout"] == seconds


def test_a_timeout_says_how_long_it_waited(monkeypatch):
    def slow(url, json=None, headers=None, timeout=None):
        raise httpx.ReadTimeout("timed out")
    monkeypatch.setattr(mod.httpx, "post", slow)
    from docauto.errors import ProviderTimeout
    with pytest.raises(ProviderTimeout, match="no answer within 600 s"):
        read(engine(timeoutSeconds="600"))


# ------------------------------------------------------------------ context size: Ollama's own API
@pytest.mark.parametrize("thinking,effort,think", [
    ([False, True], "off", False), ([False, True], "low", True), ([False, True], "default", None),
    (["low", "medium", "high"], "off", False), (["low", "medium", "high"], "high", "high"),
    (None, "off", None)])
def test_context_size_goes_through_ollamas_own_api(monkeypatch, thinking, effort, think):
    s = Server(monkeypatch, ollama=True, thinking=thinking)
    p = engine(contextTokens="16384", reasoningEffort=effort)
    assert read(p)["invoice_number"].value == "INV-7"
    chat = s.chats()[0]
    assert chat["url"] == "http://127.0.0.1:11434/api/chat"
    body = chat["json"]
    assert body["options"]["num_ctx"] == 16384 and body["format"] == "json" and body["stream"] is False
    assert body.get("think") == think
    assert body["messages"][0]["role"] == "system" and "Invoice Number: INV-7" in body["messages"][1]["content"]


def test_ollama_images_are_plain_base64(monkeypatch):
    from PIL import Image
    s = Server(monkeypatch, ollama=True)
    read(engine(contextTokens=8192, sendImages=True), images=[Image.new("RGB", (40, 30), "white")])
    user = s.chats()[0]["json"]["messages"][1]
    assert len(user["images"]) == 1 and not user["images"][0].startswith("data:")
    import base64
    assert base64.b64decode(user["images"][0])[:2] == b"\xff\xd8"      # a JPEG


def test_context_size_on_another_server_is_left_to_it(monkeypatch):
    s = Server(monkeypatch, ollama=False)
    read(engine(contextTokens=8192, reasoningEffort="off"))
    chat = s.chats()[0]
    assert chat["url"].endswith("/v1/chat/completions") and "options" not in chat["json"]
    assert chat["json"]["reasoning_effort"] == "none"


def test_a_long_document_gets_a_note_about_the_context_size(monkeypatch):
    Server(monkeypatch, ollama=True)
    d = doc(["Invoice Number: INV-7"] + [f"Line {i} with some words that take up room" for i in range(300)])
    read(engine(contextTokens=2048), d)
    assert any("context size of 2048" in w for w in d.warnings)
    short = doc()
    read(engine(contextTokens=32768), short)
    assert not short.warnings


# ------------------------------------------------------------------ one call at a time
@pytest.mark.parametrize("limit,most", [(1, 1), ("2", 2), (None, 4)])
def test_calls_at_a_time_to_one_server(monkeypatch, limit, most):
    s = Server(monkeypatch, delay=0.15)
    p = engine(maxConcurrent=limit, baseUrl=f"http://limit-{limit}:11434/v1")
    threads = [threading.Thread(target=read, args=(p,)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(s.chats()) == 4 and s.most == most


def test_the_limit_is_shared_by_engines_on_the_same_server(monkeypatch):
    s = Server(monkeypatch, delay=0.15)
    a, b = engine(maxConcurrent=1, baseUrl="http://shared:11434/v1"), engine(maxConcurrent=1, baseUrl="http://shared:11434/v1")
    threads = [threading.Thread(target=read, args=(e,)) for e in (a, b, a, b)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert s.most == 1


def test_a_failed_call_frees_its_turn(monkeypatch):
    def boom(url, json=None, headers=None, timeout=None):
        raise httpx.ConnectError("refused")
    monkeypatch.setattr(mod.httpx, "post", boom)
    p = engine(maxConcurrent=1, baseUrl="http://flaky:11434/v1")
    from docauto.errors import ProviderError
    for _ in range(3):           # would hang on the second try if the turn were not given back
        with pytest.raises(ProviderError):
            read(p)


# ------------------------------------------------------------------ settings and config
def test_settings_page_and_config_for_the_local_engine(tmp_path, monkeypatch):
    from docauto import settings
    from docauto.config import load_config
    keys = [f["key"] for f in settings.ENGINES["llm-local"]["fields"]]
    assert keys == ["LOCAL_LLM_BASE_URL", "LOCAL_LLM_MODEL", "LOCAL_LLM_SEND_IMAGES", "LOCAL_LLM_TIMEOUT_SECONDS",
                    "LOCAL_LLM_REASONING", "LOCAL_LLM_CONTEXT_TOKENS", "LOCAL_LLM_MAX_CONCURRENT"]
    env = {"LOCAL_LLM_BASE_URL": "http://127.0.0.1:11434/v1", "LOCAL_LLM_MODEL": "gpt-oss:20b",
           "LOCAL_LLM_SEND_IMAGES": "true", "LOCAL_LLM_TIMEOUT_SECONDS": "900", "LOCAL_LLM_REASONING": "off",
           "LOCAL_LLM_CONTEXT_TOKENS": "16384"}
    cfg = load_config(ROOT / "config" / "document-service.yaml", env=env)
    local = cfg["providers"]["settings"]["llm-local"]["config"]
    assert local["sendImages"] is True and local["timeoutSeconds"] == "900"
    assert local["reasoningEffort"] is False        # the config file reads "off" as false; the engine reads it as off
    assert local["contextTokens"] == "16384" and local["maxConcurrent"] == "1"
    p = mod.LlmExtractionProvider()
    p.info = ProviderInfo(id="llm-local", displayName="", version="1", vendor="", tier=3, kind="extraction",
                          capabilities=[], languages=["*"], runsLocally=True)
    p.init(ProviderContext(config=local, credentials={}))
    assert (p.send_images, p.timeout, p.reasoning, p.context_tokens, p.max_concurrent) == (True, 900.0, "none", 16384, 1)
    plain = load_config(ROOT / "config" / "document-service.yaml", env={})["providers"]["settings"]["llm-local"]["config"]
    p.init(ProviderContext(config=plain, credentials={}))
    assert (p.send_images, p.timeout, p.reasoning, p.context_tokens, p.max_concurrent) == (False, 120.0, None, None, 1)
    monkeypatch.setenv("DOCAUTO_ENV_FILE", str(tmp_path / "local.env"))
    with pytest.raises(ValueError, match="must be a number"):
        settings.apply({"LOCAL_LLM_TIMEOUT_SECONDS": "two minutes"})
    assert settings.apply({"LOCAL_LLM_CONTEXT_TOKENS": ""}) == {"LOCAL_LLM_CONTEXT_TOKENS": ""}


# ------------------------------------------------------------------ stopping a test run
@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DOCAUTO_FOLDER_WATCHER", "false")
    monkeypatch.delenv("DOCAUTO_API_TOKEN", raising=False)
    import docauto.api.app as appmod
    from docauto.pipeline import DocumentService
    appmod.set_service(DocumentService(make_config()))
    return TestClient(appmod.app)


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract not installed")
def test_stop_a_running_test_run(client, monkeypatch):
    import docauto.api.app as appmod
    DF = "/api/docs/v1/df"
    s = client.post(f"{DF}/testsets/seed", params={"count": 1, "bilingual": "false"}).json()
    ts = appmod.docflow().testsets
    original, entered, gate = ts._evaluate, threading.Event(), threading.Event()

    def held(*a, **k):
        entered.set()
        gate.wait(30)
        return original(*a, **k)

    monkeypatch.setattr(ts, "_evaluate", held)
    combos = [{"ocr": "auto", "extraction": "builtin-rules"}, {"ocr": "tesseract", "extraction": "builtin-rules"}]
    run = client.post(f"{DF}/testsets/{s['id']}/runs", json={"combos": combos}).json()
    assert entered.wait(30)
    r = client.post(f"{DF}/testsets/{s['id']}/runs/{run['id']}/stop")
    assert r.status_code == 200 and r.json()["status"] == "stopping"
    gate.set()
    for _ in range(300):
        detail = client.get(f"{DF}/testsets/{s['id']}/runs/{run['id']}").json()
        if detail["status"] not in ("running", "stopping"):
            break
        time.sleep(0.2)
    assert detail["status"] == "stopped" and detail["finishedAt"]
    assert len(detail["rows"]) == 1                       # the document being read when the stop came
    first, second = detail["results"]
    assert first["stopped"] and first["documents"] == 1 and first["documentsPlanned"] == s["itemCount"]
    assert second["skipped"] == "the run was stopped before this combination"
    again = client.post(f"{DF}/testsets/{s['id']}/runs/{run['id']}/stop")
    assert again.status_code == 400 and "not running" in again.text
    assert client.post(f"{DF}/testsets/{s['id']}/runs/nope/stop").status_code == 400


def test_a_run_left_stopping_by_a_dead_process_is_closed():
    from docauto.pipeline import DocumentService
    from docauto.store import HOST
    st = DocumentService(make_config()).store
    st.testset_run_save({"id": "r1", "setId": "s1", "status": "stopping", "combos": [], "worker": f"{HOST}:999999999",
                         "createdAt": "2026-11-30T00:00:00Z"})
    st.testset_interrupted_runs()
    r = st.testset_run("s1", "r1")
    assert r["status"] == "failed" and "interrupted" in r["error"]


# ------------------------------------------------------------------ 4.0, from the re-run: no retry, progress per document
def _router_with(local: bool):
    from docauto.registry import RegisteredProvider
    from docauto.router import Router
    info = ProviderInfo(id="slow", displayName="", version="1", vendor="", tier=3, kind="extraction",
                        capabilities=[Capability.EXTRACT_SCHEMA], languages=["*"], runsLocally=local)
    return Router(None, None, {"router": {"max_retries": 2, "backoff_seconds": 0}}), RegisteredProvider(info, None, True)


@pytest.mark.parametrize("local,calls", [(True, 1), (False, 3)])
def test_a_local_engines_time_out_is_not_retried(local, calls):
    from docauto.errors import ProviderError, ProviderTimeout
    router, p = _router_with(local)
    seen = []

    def slow(_):
        seen.append(1)
        raise ProviderTimeout("no answer within 900 s", "slow")

    with pytest.raises(ProviderTimeout):
        router.run([p], slow)
    assert len(seen) == calls
    seen.clear()

    def refused(_):
        seen.append(1)
        raise ProviderError("connection refused", "slow")

    with pytest.raises(ProviderError):
        router.run([p], refused)
    assert len(seen) == 3            # other passing errors are still tried again, local or not


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract not installed")
def test_a_test_run_shows_its_progress_after_each_document(client, monkeypatch):
    import docauto.api.app as appmod
    DF = "/api/docs/v1/df"
    s = client.post(f"{DF}/testsets/seed", params={"count": 1, "bilingual": "false"}).json()
    ts = appmod.docflow().testsets
    original, second, gate, n = ts._evaluate, threading.Event(), threading.Event(), []

    def held(*a, **k):
        n.append(1)
        if len(n) == 2:              # the second document waits until the progress is checked
            second.set()
            gate.wait(30)
        return original(*a, **k)

    monkeypatch.setattr(ts, "_evaluate", held)
    run = client.post(f"{DF}/testsets/{s['id']}/runs", json={"combos": [{"ocr": "auto", "extraction": "builtin-rules"}]}).json()
    assert second.wait(30)
    detail = client.get(f"{DF}/testsets/{s['id']}/runs/{run['id']}").json()
    assert detail["status"] == "running" and len(detail["rows"]) == 1
    partial = detail["results"][-1]
    assert partial["inProgress"] and partial["documents"] == 1 and partial["documentsPlanned"] == s["itemCount"]
    gate.set()
    for _ in range(300):
        detail = client.get(f"{DF}/testsets/{s['id']}/runs/{run['id']}").json()
        if detail["status"] != "running":
            break
        time.sleep(0.2)
    assert detail["status"] == "completed" and len(detail["rows"]) == s["itemCount"]
    assert len(detail["results"]) == 1 and "inProgress" not in detail["results"][0]


# ------------------------------------------------------------------ 4.2: model family defaults from the benchmarks
@pytest.mark.parametrize("model,reasoning,context", [
    ("qwen3:8b", "none", 8192), ("qwen3-vl:8b", "none", 8192), ("Qwen/Qwen3-8B", "none", 8192),
    ("gpt-oss:20b", None, 8192), ("llama3.1:8b", None, None),
])
def test_a_models_family_sets_what_the_settings_leave_to_the_model(model, reasoning, context):
    p = engine(model=model)
    assert (p.reasoning, p.context_tokens) == (reasoning, context)


def test_the_settings_still_win_over_the_family_defaults():
    p = engine(model="qwen3:8b", reasoningEffort="high", contextTokens="16384")
    assert (p.reasoning, p.context_tokens) == ("high", 16384)
