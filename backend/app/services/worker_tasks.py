import hashlib
import os
import struct
from typing import Any


def _detect_image_dimensions(
    file_bytes: bytes,
    content_type: str,
) -> tuple[int | None, int | None]:
    """Extract basic width/height for PNG or GIF headers without external libs."""
    try:
        if content_type == "image/png" or file_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            if len(file_bytes) >= 24 and file_bytes[12:16] == b"IHDR":
                width, height = struct.unpack(">II", file_bytes[16:24])
                return width, height
        elif (
            content_type == "image/gif" or file_bytes[:6] in (b"GIF87a", b"GIF89a")
        ) and len(file_bytes) >= 10:
            width, height = struct.unpack("<HH", file_bytes[6:10])
            return width, height
    except struct.error:
        return None, None
    return None, None


def _compute_voice_waveform(file_bytes: bytes, bars: int = 24) -> list[int]:
    """Compute a normalized 0..100 amplitude envelope across audio bytes."""
    if not file_bytes:
        return [10] * bars
    chunk_size = max(1, len(file_bytes) // bars)
    waveform: list[int] = []
    for index in range(bars):
        start = index * chunk_size
        chunk = file_bytes[start : start + chunk_size]
        if not chunk:
            waveform.append(12)
            continue
        avg_deviation = sum(abs(byte - 128) for byte in chunk) / len(chunk)
        level = max(10, min(100, int((avg_deviation / 128.0) * 140)))
        waveform.append(level)
    return waveform


def analyze_uploaded_file(
    file_bytes: bytes,
    filename: str,
    content_type: str,
    is_voice: bool = False,
) -> dict[str, Any]:
    """CPU-bound inspection of uploaded media, documents, or voice audio."""
    sha256_hash = hashlib.sha256(file_bytes).hexdigest()
    result: dict[str, Any] = {
        "sha256": sha256_hash,
        "size_bytes": len(file_bytes),
        "filename": filename,
        "content_type": content_type,
        "worker_pid": os.getpid(),
    }
    if is_voice:
        result["waveform"] = _compute_voice_waveform(file_bytes)
    elif content_type.startswith("image/"):
        width, height = _detect_image_dimensions(file_bytes, content_type)
        if width is not None and height is not None:
            result["width"] = width
            result["height"] = height
    return result


def score_search_results(
    messages_payload: list[dict[str, Any]],
    query: str,
) -> dict[str, Any]:
    """Rank search matches by term frequency, exactness, and recency."""
    terms = [term.lower() for term in query.split() if term.strip()]
    query_lower = query.lower().strip()
    scored: list[dict[str, Any]] = []

    for item in messages_payload:
        text = str(item.get("content", "")).lower()
        score = 0
        if query_lower and query_lower in text:
            score += 50
        for term in terms:
            score += text.count(term) * 10
        scored.append({**item, "relevance_score": score})

    scored.sort(
        key=lambda msg: (msg["relevance_score"], msg.get("created_at", "")),
        reverse=True,
    )
    return {
        "results": scored,
        "worker_pid": os.getpid(),
    }


def build_chat_export_payload(
    messages: list[dict[str, Any]],
    other_user_id: str,
) -> dict[str, Any]:
    """Aggregate message statistics and plain-text transcript in a worker process."""
    lines: list[str] = []
    type_counts: dict[str, int] = {}
    for msg in messages:
        msg_type = str(msg.get("message_type", "text"))
        type_counts[msg_type] = type_counts.get(msg_type, 0) + 1
        timestamp = msg.get("created_at", "")
        sender = msg.get("sender_id", "")
        content = msg.get("content", "")
        lines.append(f"[{timestamp}] {sender}: {content}")

    return {
        "other_user_id": other_user_id,
        "total_messages": len(messages),
        "message_type_counts": type_counts,
        "transcript": "\n".join(lines),
        "worker_pid": os.getpid(),
    }
