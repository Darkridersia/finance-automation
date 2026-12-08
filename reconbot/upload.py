"""Optional Google Drive upload.

Isolated in this one file so the rest of the project stays standard library plus
anthropic. With no credentials the upload is skipped and the run still exits 0,
exactly like the AI step.

Credentials arrive as ONE line of JSON in GDRIVE_SA_JSON. GitHub masks braces in
multi-line secrets, which corrupts the value.
"""

import os
from pathlib import Path


def upload(paths: list[Path]) -> int:
    """Upload each file to the configured Drive folder. Returns the count sent."""
    from .config import service_account_info

    folder_id = os.environ.get("GDRIVE_FOLDER_ID", "").strip()
    try:
        key = service_account_info()
    except Exception as error:
        print(f"  Drive upload skipped ({type(error).__name__} reading the key)")
        return 0
    if not key or not folder_id:
        return 0

    try:
        from google.oauth2 import service_account
        from googleapiclient.discovery import build
        from googleapiclient.http import MediaFileUpload

        credentials = service_account.Credentials.from_service_account_info(
            key, scopes=["https://www.googleapis.com/auth/drive.file"]
        )
        drive = build("drive", "v3", credentials=credentials)
    except Exception as error:
        print(f"  Drive upload skipped ({type(error).__name__})")
        return 0

    sent = 0
    for path in paths:
        try:
            drive.files().create(
                body={"name": path.name, "parents": [folder_id]},
                media_body=MediaFileUpload(str(path), resumable=False),
                fields="id",
            ).execute()
            sent += 1
        except Exception as error:
            print(f"  Drive upload failed for {path.name} ({type(error).__name__})")
    return sent
