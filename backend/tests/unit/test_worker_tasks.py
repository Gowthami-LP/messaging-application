import hashlib
import struct

from app.services import worker_tasks


def png_with_dimensions(width: int, height: int) -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", width, height)
    )


def test_detect_image_dimensions_reads_png_and_gif_headers():
    png = png_with_dimensions(320, 240)
    gif = b"GIF89a" + struct.pack("<HH", 64, 48)

    assert worker_tasks._detect_image_dimensions(png, "image/png") == (320, 240)
    assert worker_tasks._detect_image_dimensions(gif, "image/gif") == (64, 48)


def test_detect_image_dimensions_returns_none_for_invalid_headers():
    assert worker_tasks._detect_image_dimensions(b"not an image", "image/png") == (
        None,
        None,
    )


def test_analyze_uploaded_image_includes_dimensions_hash_and_size():
    content = png_with_dimensions(10, 20)

    result = worker_tasks.analyze_uploaded_file(
        content,
        "picture.png",
        "image/png",
    )

    assert result["sha256"] == hashlib.sha256(content).hexdigest()
    assert result["size_bytes"] == len(content)
    assert result["filename"] == "picture.png"
    assert result["width"] == 10
    assert result["height"] == 20
    assert isinstance(result["worker_pid"], int)


def test_compute_voice_waveform_handles_empty_and_nonempty_audio():
    empty_waveform = worker_tasks._compute_voice_waveform(b"", bars=4)
    waveform = worker_tasks._compute_voice_waveform(bytes(range(256)), bars=8)

    assert empty_waveform == [10, 10, 10, 10]
    assert len(waveform) == 8
    assert all(10 <= level <= 100 for level in waveform)


def test_analyze_voice_file_includes_waveform():
    result = worker_tasks.analyze_uploaded_file(
        b"\x00\x80\xff",
        "voice.webm",
        "audio/webm",
        is_voice=True,
    )

    assert len(result["waveform"]) == 24
    assert "width" not in result


def test_score_search_results_orders_by_relevance_then_recency():
    messages = [
        {"id": "older", "content": "cat", "created_at": "2025-01-01"},
        {"id": "newer", "content": "CAT", "created_at": "2026-01-01"},
        {"id": "best", "content": "cat cat", "created_at": "2024-01-01"},
        {"id": "unmatched", "content": "dog", "created_at": "2027-01-01"},
    ]

    result = worker_tasks.score_search_results(messages, "cat")

    assert [item["id"] for item in result["results"]] == [
        "best",
        "newer",
        "older",
        "unmatched",
    ]
    assert (
        result["results"][0]["relevance_score"]
        > result["results"][1]["relevance_score"]
    )


def test_build_chat_export_payload_counts_types_and_formats_transcript():
    messages = [
        {
            "message_type": "text",
            "created_at": "2026-01-01",
            "sender_id": "alice",
            "content": "Hello",
        },
        {
            "message_type": "image",
            "created_at": "2026-01-02",
            "sender_id": "bob",
            "content": "Photo",
        },
    ]

    result = worker_tasks.build_chat_export_payload(messages, "bob")

    assert result["other_user_id"] == "bob"
    assert result["total_messages"] == 2
    assert result["message_type_counts"] == {"text": 1, "image": 1}
    assert result["transcript"] == (
        "[2026-01-01] alice: Hello\n[2026-01-02] bob: Photo"
    )
