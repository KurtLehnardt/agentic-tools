"""Split a unified diff into size-bounded chunks by file, with no truncation.

The concatenation of the chunks is byte-for-byte the input diff. ``pack``
checks that before it returns and raises if it ever fails, so a chunked diff can
never silently lose content (the old ``gh pr diff | head -3000`` did).

Chunks are filled greedily in diff order. A file is kept whole when it fits. A
file larger than the chunk limit is split at hunk boundaries, then at line
boundaries, and each part records "part k of n". A single line longer than the
limit becomes its own chunk, marked ``oversize``, because splitting inside a
line would make it unreadable; it is still never dropped.

File paths and stats are metadata parsed from the diff headers. They are
untrusted text from the PR and are only reported as data.
"""

import base64
import hashlib
import re

DEFAULT_MAX_CHUNK_BYTES = 60000
MIN_CHUNK_BYTES = 1024
MAX_CHUNK_BYTES = 16 * 1024 * 1024

_LINE_RE = re.compile(rb"[^\n]*\n|[^\n]+\Z")
_HUNK_RE = re.compile(rb"\A@@ -[0-9]+(?:,([0-9]+))? \+[0-9]+(?:,([0-9]+))? @@")


class PackError(RuntimeError):
    """Internal invariant failure: the chunks do not reassemble the input."""


def _lines(data):
    return [m.group(0) for m in _LINE_RE.finditer(data)]


def _decode_path(raw):
    text = raw.decode("utf-8", "replace").rstrip("\r\n")
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        text = text[1:-1]
    return text


def _strip_prefix(text):
    for prefix in ("a/", "b/"):
        if text.startswith(prefix):
            return text[len(prefix):]
    return text


def split_sections(data):
    """Split a diff into sections, one per ``diff --git`` header.

    Returns a list of dicts: path, bytes (the exact section bytes), additions,
    deletions, binary. Text before the first header is a section with path None.
    """
    sections = []
    current = None
    for line in _lines(data):
        if line.startswith(b"diff --git ") or current is None:
            current = {"lines": [], "header": line.startswith(b"diff --git ")}
            sections.append(current)
        current["lines"].append(line)
    return [_describe(s["lines"], s["header"]) for s in sections]


def _describe(lines, has_header):
    path = None
    old_path = None
    additions = deletions = 0
    binary = False
    old_left = new_left = 0
    in_hunk = False
    for line in lines:
        if in_hunk and (old_left > 0 or new_left > 0):
            if line.startswith(b"+"):
                additions += 1
                new_left -= 1
            elif line.startswith(b"-"):
                deletions += 1
                old_left -= 1
            elif line.startswith(b"\\"):
                pass
            else:
                old_left -= 1
                new_left -= 1
            continue
        match = _HUNK_RE.match(line)
        if match:
            in_hunk = True
            old_left = int(match.group(1)) if match.group(1) is not None else 1
            new_left = int(match.group(2)) if match.group(2) is not None else 1
            continue
        if in_hunk:
            continue
        if line.startswith(b"+++ "):
            target = _decode_path(line[4:])
            if target != "/dev/null":
                path = _strip_prefix(target)
        elif line.startswith(b"--- "):
            source = _decode_path(line[4:])
            if source != "/dev/null":
                old_path = _strip_prefix(source)
        elif line.startswith(b"rename to ") and path is None:
            path = _decode_path(line[len(b"rename to "):])
        elif line.startswith(b"Binary files ") or line.startswith(b"GIT binary patch"):
            binary = True
    if path is None and has_header:
        header = _decode_path(lines[0][len(b"diff --git "):])
        cut = header.rfind(" b/")
        path = header[cut + 3:] if cut >= 0 else (old_path or header)
    if path is None:
        path = old_path
    data = b"".join(lines)
    return {"path": path, "bytes": data, "additions": additions, "deletions": deletions,
            "binary": binary}


def _units(data):
    """Split one file section into its header and its hunks."""
    units, current = [], []
    for line in _lines(data):
        if line.startswith(b"@@ ") and current:
            units.append(b"".join(current))
            current = []
        current.append(line)
    if current:
        units.append(b"".join(current))
    return units


def _pieces(data, limit):
    """Split one section into pieces of at most ``limit`` bytes where possible."""
    if len(data) <= limit:
        return [data]
    pieces, current = [], b""
    for unit in _units(data):
        parts = [unit] if len(unit) <= limit else _lines(unit)
        for part in parts:
            if current and len(current) + len(part) > limit:
                pieces.append(current)
                current = b""
            current += part
            if len(current) >= limit:
                pieces.append(current)
                current = b""
    if current:
        pieces.append(current)
    return pieces


def pack(data, max_chunk_bytes=DEFAULT_MAX_CHUNK_BYTES):
    """Chunk a diff. Returns (chunks, files, summary).

    ``chunks`` is a list of dicts: index (1-based), total, bytes (raw bytes),
    size, sha256, oversize, files (list of {path, part, parts}).
    """
    sections = split_sections(data)
    chunks = []
    current = None

    def start():
        chunk = {"data": b"", "files": []}
        chunks.append(chunk)
        return chunk

    for section in sections:
        pieces = _pieces(section["bytes"], max_chunk_bytes)
        for number, piece in enumerate(pieces, 1):
            if current is None or (current["data"] and len(current["data"]) + len(piece) > max_chunk_bytes):
                current = start()
            current["data"] += piece
            current["files"].append({"path": section["path"], "part": number, "parts": len(pieces)})

    if b"".join(c["data"] for c in chunks) != data:
        raise PackError("diff chunks do not reassemble the input; refusing to report")

    total = len(chunks)
    out_chunks = []
    for index, chunk in enumerate(chunks, 1):
        raw = chunk["data"]
        out_chunks.append({"index": index, "total": total, "bytes": raw, "size": len(raw),
                           "sha256": hashlib.sha256(raw).hexdigest(),
                           "oversize": len(raw) > max_chunk_bytes, "files": chunk["files"]})
    files = [{"path": s["path"], "additions": s["additions"], "deletions": s["deletions"],
              "binary": s["binary"], "size": len(s["bytes"])} for s in sections]
    summary = {"files": len(files), "additions": sum(f["additions"] for f in files),
               "deletions": sum(f["deletions"] for f in files), "total_bytes": len(data),
               "sha256": hashlib.sha256(data).hexdigest(), "chunks": total,
               "max_chunk_bytes": max_chunk_bytes, "truncated": False}
    return out_chunks, files, summary


def chunk_content(raw):
    """JSON-safe content: UTF-8 text when it decodes, else base64. Never lossy."""
    try:
        return {"encoding": "utf-8", "content": raw.decode("utf-8")}
    except UnicodeDecodeError:
        return {"encoding": "base64", "content": base64.b64encode(raw).decode("ascii")}
