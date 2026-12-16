"""
NOVA Phase 8: Local File, Codebase, PDF & DOCX Q&A Engine
Reads code, markdown, CSV, JSON, logs, PDFs, and Word (.docx) documents safely.
"""
import os
import re
from pathlib import Path

TEXT_EXTS = {
    ".py", ".js", ".ts", ".jsx", ".tsx", ".json", ".md", ".txt",
    ".csv", ".log", ".sh", ".bat", ".yaml", ".yml", ".html", ".css", ".sql"
}
DOC_EXTS = {".pdf", ".docx"}
ALLOWED_EXTS = TEXT_EXTS | DOC_EXTS
MAX_CHARS = 14000
MAX_DOC_BYTES = 25 * 1024 * 1024  # 25 MB max for PDF/DOCX


def normalize_to_wsl_path(raw_path: str) -> Path:
    p = raw_path.strip().strip('"').strip("'")
    if os.name != "nt":
        wsl_unc = re.match(r"^(?:\\\\|//)wsl(?:\.localhost|\$)[\\/][^\\/]+([\\/].*)$", p, re.IGNORECASE)
        if wsl_unc:
            p = wsl_unc.group(1).replace("\\", "/")
        elif len(p) >= 2 and p[1] == ":":
            drive = p[0].lower()
            rest = p[2:].replace("\\", "/").lstrip("/")
            p = f"/mnt/{drive}/{rest}"
        elif "\\" in p:
            p = p.replace("\\", "/")
    return Path(p).expanduser().resolve()


def _extract_single_file(target: Path, char_limit: int = MAX_CHARS) -> tuple[str, str]:
    ext = target.suffix.lower()
    try:
        file_size = target.stat().st_size
    except OSError as exc:
        return "", f"Failed to inspect {target.name}: {exc}"

    if ext in DOC_EXTS and file_size > MAX_DOC_BYTES:
        size_mb = file_size / (1024 * 1024)
        return "", f"Skipped '{target.name}' ({size_mb:.1f} MB exceeds 25 MB PDF/DOCX limit)."

    if ext == ".pdf":
        try:
            from pypdf import PdfReader
            reader = PdfReader(str(target))
            pages_txt = []
            for idx, page in enumerate(reader.pages, start=1):
                txt = (page.extract_text() or "").strip()
                if txt:
                    pages_txt.append(f"[Page {idx}]\n{txt}")
                if sum(len(x) for x in pages_txt) > char_limit:
                    break
            full_txt = "\n\n".join(pages_txt)
            if not full_txt.strip():
                return "", f"No selectable text found in PDF '{target.name}' (might be a scanned image)."
            truncated = full_txt[:char_limit]
            note = f" (truncated to {char_limit} chars)" if len(full_txt) > char_limit else ""
            return f"PDF: {target.name}{note}\n{truncated}", f"Loaded PDF {target.name} ({len(reader.pages)} pages)"
        except ImportError:
            return "", "pypdf not installed. Run: pip install pypdf"
        except Exception as exc:
            return "", f"Failed to read PDF {target.name}: {exc}"

    if ext == ".docx":
        try:
            import docx
            doc = docx.Document(str(target))
            blocks = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
            for table in doc.tables:
                for row in table.rows:
                    seen_tcs = set()
                    cells = []
                    for cell in row.cells:
                        tc_id = id(cell._tc)
                        if tc_id in seen_tcs:
                            continue
                        seen_tcs.add(tc_id)
                        cell_txt = " ".join(cell.text.split())
                        if cell_txt:
                            cells.append(cell_txt)
                    if cells:
                        blocks.append(" | ".join(cells))
            full_txt = "\n".join(blocks)
            if not full_txt.strip():
                return "", f"No readable text found in DOCX '{target.name}'."
            truncated = full_txt[:char_limit]
            note = f" (truncated to {char_limit} chars)" if len(full_txt) > char_limit else ""
            return f"DOCX: {target.name}{note}\n{truncated}", f"Loaded DOCX {target.name}"
        except ImportError:
            return "", "python-docx not installed. Run: pip install python-docx"
        except Exception as exc:
            return "", f"Failed to read DOCX {target.name}: {exc}"

    try:
        with target.open("r", encoding="utf-8", errors="replace") as fh:
            sample = fh.read(char_limit + 1)
        was_truncated = len(sample) > char_limit
        truncated = sample[:char_limit]
        note = f" (truncated to {char_limit} chars)" if was_truncated else ""
        return f"FILE: {target.name}{note}\n```\n{truncated}\n```", f"Loaded {target.name}"
    except Exception as exc:
        return "", f"Failed to read {target.name}: {exc}"


def read_target_context(raw_path: str) -> tuple[str, str]:
    target = normalize_to_wsl_path(raw_path)
    if not target.exists():
        return "", f"Path not found: {target}"

    if target.is_file():
        if target.suffix.lower() not in ALLOWED_EXTS:
            return "", f"Unsupported file type '{target.suffix}'. Supported: {', '.join(sorted(ALLOWED_EXTS))}"
        return _extract_single_file(target, MAX_CHARS)

    if target.is_dir():
        chunks = []
        total = 0
        files_read = 0
        for item in sorted(target.iterdir()):
            if item.is_file() and item.suffix.lower() in ALLOWED_EXTS:
                block, _ = _extract_single_file(item, char_limit=3500)
                if not block:
                    continue
                if total + len(block) > MAX_CHARS:
                    break
                chunks.append(block + "\n")
                total += len(block)
                files_read += 1
        if not chunks:
            return "", f"No readable files found in {target}"
        return "\n".join(chunks), f"Loaded {files_read} files from {target.name}"

    return "", f"Invalid target: {target}"