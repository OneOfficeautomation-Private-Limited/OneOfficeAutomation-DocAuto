# DocFlow's Docling reader

A small service that reads **Word (.docx), Excel (.xlsx), PowerPoint (.pptx), HTML and Outlook (.msg)** files for
DocFlow, with [Docling](https://github.com/docling-project/docling) (MIT). It uses Docling's slim install with only
these formats: no PyTorch and no AI models, so it runs offline on any CPU. PDFs and images stay with DocFlow's own
readers; text, CSV, JSON, Markdown and `.eml` files are read by DocFlow itself.

DocFlow calls it as a plug-in that runs as its own service (plug-in contract 2.0, `runtime: http`, manifest
`options/tier1_opensource/docling/manifest.json`): `GET /health` and `POST /read` with the file; the answer is a
document in model v2 (`mapping.py`). When the service is off, only this reader is unavailable, and DocFlow asks
again when the next such file arrives (at most every 30 seconds), so it can be started at any time.

## Run it

- **Windows:** `windows\docling-host.bat` in the DocFlow folder. The first run makes `hosts\docling\.venv` and
  installs about 400 MB; then it starts on `127.0.0.1:8087`.
- **Docker:** `docker compose up docling-host` (the `docling-host` service in `docker-compose.yml`; DocFlow's
  container already points at it).
- **By hand:** `pip install -r requirements.txt`, then `uvicorn app:app --host 127.0.0.1 --port 8087`.

On another address or port, set **Docling reader address** in DocFlow's Settings (`DOCLING_HOST_URL`). To require a
key, start the service with `DOCLING_HOST_TOKEN` and set the same key in DocFlow's settings.

## Licences

docling-slim, docling-core, python-docx, python-pptx, openpyxl, beautifulsoup4, marko, pylatexenc, rtree and
python-oxmsg are MIT; mail-parser and doclang are Apache-2.0 (checked 30 Nov 2026). No model weights are installed.
Reading PDFs and images with Docling would need its layout and table models: their licences are to be checked before
that is added.

## Tests

In this folder's environment: `python -m pytest test_host.py` (real Docling on generated Word, Excel, PowerPoint and
HTML files). DocFlow's own suite tests the mapping without Docling (`tests/test_file_documents.py`).
