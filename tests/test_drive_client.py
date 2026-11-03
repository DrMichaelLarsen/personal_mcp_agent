from __future__ import annotations

from unittest.mock import MagicMock

from app.adapters.drive_client import DriveClient


def test_upload_keeps_file_private_and_returns_its_link():
    service = MagicMock()
    uploaded = {"id": "file-1", "name": "report.pdf", "webViewLink": "https://drive.google.com/file/d/file-1/view"}
    service.files.return_value.create.return_value.execute.return_value = uploaded
    client = DriveClient()
    client._service = service

    result = client.upload_bytes("report.pdf", "application/pdf", b"%PDF-", folder_id="folder-1")

    assert result == uploaded
    assert service.files.return_value.create.call_args.kwargs["body"] == {"name": "report.pdf", "parents": ["folder-1"]}
    service.permissions.assert_not_called()
