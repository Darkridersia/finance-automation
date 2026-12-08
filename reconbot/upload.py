"""Optional Google Drive upload.

Isolated in this one file so the rest of the project stays standard library plus
anthropic. With no credentials the upload is skipped and the run still exits 0,
exactly like the AI step.

Credentials arrive as ONE line of JSON in GDRIVE_SA_JSON. GitHub masks braces in
multi-line secrets, which corrupts the value.
"""

import os
from pathlib import Path

#: Writing into a folder the USER created needs the full Drive scope. The
#: narrower `drive.file` grants access only to files the application itself
#: created, so it cannot see a hand-made folder at all: `files.get` on it
#: returns 404 even when the service account has been given Editor, and the
#: upload fails with no obvious cause.
#:
#: Broad in name, narrow in effect. A service account's own Drive is empty, so
#: this scope reaches exactly what has been shared with it and nothing else.
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"

#: A service account has no storage of its own, so CREATING a file in a personal
#: Google account's Drive fails with HTTP 403 "Service Accounts do not have
#: storage quota". Google's two suggested fixes, shared drives and OAuth
#: delegation, both require Workspace and so are unavailable on a personal
#: account.
#:
#: UPDATING a file the user already owns works, because the bytes are charged to
#: that file's owner and the owner does not change. So the upload looks for an
#: existing file of the same name and updates it, and only falls back to
#: creating one.
QUOTA_HELP = (
    "a service account cannot CREATE files in a personal Google account's "
    "Drive. Create an empty file of this name in the Drive folder once, by "
    "hand; every run after that updates it in place."
)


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
            key, scopes=[DRIVE_SCOPE]
        )
        drive = build("drive", "v3", credentials=credentials)
    except Exception as error:
        print(f"  Drive upload skipped ({type(error).__name__})")
        return 0

    sent = 0
    for path in paths:
        try:
            existing = _find(drive, folder_id, path.name)
            media = MediaFileUpload(str(path), resumable=False)
            if existing:
                # The ONLY route that works for a service account on a personal
                # Google account. See QUOTA_HELP.
                drive.files().update(fileId=existing, media_body=media, fields="id").execute()
            else:
                drive.files().create(
                    body={"name": path.name, "parents": [folder_id]},
                    media_body=media,
                    fields="id",
                ).execute()
            sent += 1
        except Exception as error:
            if "storage quota" in str(error).lower():
                print(f"  Drive upload failed for {path.name}: {QUOTA_HELP}")
            else:
                # Print the message, not just the class. A bare class name sent
                # the last diagnosis of this exact failure down a dead end.
                print(f"  Drive upload failed for {path.name}: {str(error)[:300]}")
    return sent


def _find(drive, folder_id: str, name: str) -> str:
    """The id of a file called `name` already in the folder, or "" if none.

    The folder is listed and the names compared in Python, rather than putting
    the name into the Drive query. A name is attacker-controlled in the general
    case and the query language needs escaping, which is one more thing to get
    subtly wrong; comparing in Python needs none.

    Updating in place also keeps each report at a stable Drive link, instead of
    adding a new file beside last week's every run.
    """
    page = None
    while True:
        result = (
            drive.files()
            .list(
                q=f"'{folder_id}' in parents and trashed = false",
                pageSize=200,
                pageToken=page,
                fields="nextPageToken, files(id,name)",
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
        for entry in result.get("files", []):
            if entry["name"] == name:
                return entry["id"]
        page = result.get("nextPageToken")
        if not page:
            return ""
