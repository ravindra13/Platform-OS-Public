# api/text_router.py
from datetime import datetime
from pathlib import Path
from typing import Optional
import uuid
from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/text", tags=["Text Storage"])

SAVE_DIR = Path("saved_texts")
SAVE_DIR.mkdir(exist_ok=True)


class TextSubmission(BaseModel):
    content: str = Field(..., min_length=1, description="Pasted text content")
    filename: Optional[str] = Field(default=None, description="Optional custom filename")


def _resolve_filename(custom_name: Optional[str], fallback_prefix: str = "paste") -> str:
    if custom_name and custom_name.strip():
        safe_name = Path(custom_name.strip()).name
        if not safe_name.endswith(".txt"):
            safe_name += ".txt"
        return safe_name
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{fallback_prefix}_{timestamp}_{uuid.uuid4().hex[:6]}.txt"


HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Save Text</title>
  <style>
    body {
      font-family: system-ui, -apple-system, sans-serif;
      max-width: 720px;
      margin: 40px auto;
      padding: 0 16px;
      background: #f9fafb;
      color: #111827;
    }
    h2 { margin-bottom: 16px; }
    .card {
      background: #fff;
      border: 1px solid #e5e7eb;
      border-radius: 8px;
      padding: 16px;
      margin-bottom: 16px;
    }
    label {
      display: block;
      font-size: 13px;
      font-weight: 600;
      margin-bottom: 6px;
      color: #374151;
    }
    input[type="text"], textarea {
      width: 100%;
      box-sizing: border-box;
      padding: 10px 12px;
      margin-bottom: 12px;
      border: 1px solid #d1d5db;
      border-radius: 6px;
      font-size: 14px;
      font-family: inherit;
    }
    input[type="file"] {
      margin-bottom: 12px;
      font-size: 14px;
    }
    textarea {
      min-height: 220px;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      resize: vertical;
    }
    .actions {
      display: flex;
      gap: 12px;
      align-items: center;
      flex-wrap: wrap;
    }
    button {
      background: #2563eb;
      color: #fff;
      border: none;
      padding: 10px 18px;
      border-radius: 6px;
      font-size: 14px;
      cursor: pointer;
    }
    button:hover { background: #1d4ed8; }
    a {
      color: #2563eb;
      text-decoration: none;
      font-size: 14px;
    }
    a:hover { text-decoration: underline; }
    #status {
      margin-top: 14px;
      font-size: 14px;
      word-break: break-word;
    }
  </style>
</head>
<body>
  <h2>Paste or Upload Text</h2>

  <div class="card">
    <label for="filename">Optional Filename (applies to paste or upload)</label>
    <input id="filename" type="text" placeholder="e.g., notes.txt" />

    <label for="content">Option 1: Paste Text</label>
    <textarea id="content" placeholder="Paste your text here..."></textarea>
    <div class="actions">
      <button onclick="saveText()">Save Pasted Text</button>
      <a href="/api/text/latest" target="_blank">View Latest File &rarr;</a>
    </div>
  </div>

  <div class="card">
    <label for="fileInput">Option 2: Upload a Text File (.txt, .md, .csv, .json, .log)</label>
    <input id="fileInput" type="file" accept=".txt,.md,.csv,.json,.log,text/*" />
    <div class="actions">
      <button onclick="uploadFile()">Upload File</button>
    </div>
  </div>

  <div id="status"></div>

  <script>
    async function parseResponse(res) {
      const rawText = await res.text();
      let data;
      try {
        data = JSON.parse(rawText);
      } catch {
        throw new Error(`HTTP ${res.status} (${res.statusText}): ${rawText.slice(0, 150)}`);
      }
      if (!res.ok) {
        const msg = Array.isArray(data.detail)
          ? data.detail.map(e => e.msg).join(", ")
          : data.detail;
        throw new Error(msg || `HTTP ${res.status} error`);
      }
      return data;
    }

    async function saveText() {
      const statusEl = document.getElementById("status");
      const content = document.getElementById("content").value;
      const filenameVal = document.getElementById("filename").value.trim();

      if (!content.trim()) {
        statusEl.style.color = "#dc2626";
        statusEl.textContent = "Please paste some text before saving.";
        return;
      }

      statusEl.style.color = "#374151";
      statusEl.textContent = "Saving...";

      try {
        const res = await fetch("/api/text/save", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            content: content,
            filename: filenameVal || null
          })
        });

        const data = await parseResponse(res);
        statusEl.style.color = "#16a34a";
        statusEl.textContent = `Saved as "${data.filename}" (${data.bytes_written} bytes).`;
        document.getElementById("content").value = "";
      } catch (err) {
        statusEl.style.color = "#dc2626";
        statusEl.textContent = `Error: ${err.message}`;
      }
    }

    async function uploadFile() {
      const statusEl = document.getElementById("status");
      const fileInput = document.getElementById("fileInput");
      const filenameVal = document.getElementById("filename").value.trim();

      if (!fileInput.files.length) {
        statusEl.style.color = "#dc2626";
        statusEl.textContent = "Please choose a file first.";
        return;
      }

      statusEl.style.color = "#374151";
      statusEl.textContent = "Uploading...";

      try {
        const formData = new FormData();
        formData.append("file", fileInput.files[0]);
        if (filenameVal) {
          formData.append("filename", filenameVal);
        }

        const res = await fetch("/api/text/upload", {
          method: "POST",
          body: formData
        });

        const data = await parseResponse(res);
        statusEl.style.color = "#16a34a";
        statusEl.textContent = `Uploaded as "${data.filename}" (${data.bytes_written} bytes).`;
        fileInput.value = "";
      } catch (err) {
        statusEl.style.color = "#dc2626";
        statusEl.textContent = `Error: ${err.message}`;
      }
    }
  </script>
</body>
</html>
"""


@router.get("/save", response_class=HTMLResponse)
def text_paste_page():
    return HTML_PAGE


@router.post("/save")
def save_pasted_text(payload: TextSubmission):
    safe_name = _resolve_filename(payload.filename, fallback_prefix="paste")
    file_path = SAVE_DIR / safe_name

    try:
        file_path.write_text(payload.content, encoding="utf-8")
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save file: {exc}")

    return {
        "status": "saved",
        "filename": safe_name,
        "bytes_written": len(payload.content.encode("utf-8")),
    }


@router.post("/upload")
async def upload_text_file(
    file: UploadFile = File(...),
    filename: Optional[str] = Form(default=None),
):
    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    try:
        content = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="File must be UTF-8 encoded text.")

    chosen_name = filename or file.filename
    safe_name = _resolve_filename(chosen_name, fallback_prefix="upload")
    file_path = SAVE_DIR / safe_name

    try:
        file_path.write_text(content, encoding="utf-8")
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save file: {exc}")

    return {
        "status": "saved",
        "filename": safe_name,
        "bytes_written": len(raw_bytes),
    }


@router.get("/latest", response_class=PlainTextResponse)
def get_latest_file():
    files = [f for f in SAVE_DIR.glob("*.txt") if f.is_file()]
    if not files:
        raise HTTPException(
            status_code=404,
            detail="No saved files found (or Render container restarted).",
        )

    latest_file = max(files, key=lambda f: f.stat().st_mtime)
    return latest_file.read_text(encoding="utf-8")