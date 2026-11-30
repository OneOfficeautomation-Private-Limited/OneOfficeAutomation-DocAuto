# The Docling reader for DocFlow: Word, Excel, PowerPoint, HTML and Outlook files (no models, no GPU needed)
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py mapping.py ./
EXPOSE 8087
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8087"]
