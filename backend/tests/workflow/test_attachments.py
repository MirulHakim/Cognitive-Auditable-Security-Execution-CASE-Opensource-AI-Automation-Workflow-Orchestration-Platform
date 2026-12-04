"""CASE — a stored attachment that disappeared is reported, not ignored."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.workflow.attachments import AttachmentError, StoredAttachment, read_attachment


def _stored(stored_id: str) -> StoredAttachment:
    return StoredAttachment(
        id=stored_id, name="letter.pdf", mime_type="application/pdf", size=10
    )


def test_a_missing_attachment_is_reported(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("src.workflow.attachments.attachments_root", lambda: tmp_path)
    with pytest.raises(AttachmentError) as failure:
        read_attachment(_stored("0" * 32 + ".pdf"))
    assert failure.value.code == "ATTACHMENT_UNAVAILABLE"
    assert failure.value.status_code == 422


def test_an_id_that_escapes_the_folder_is_refused(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr("src.workflow.attachments.attachments_root", lambda: tmp_path)
    (tmp_path.parent / "outside.pdf").write_bytes(b"secret")
    with pytest.raises(AttachmentError) as failure:
        read_attachment(_stored("../outside.pdf"))
    assert failure.value.code == "ATTACHMENT_UNAVAILABLE"
