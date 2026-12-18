"""Download statements from a Google Drive folder.

This is the half of the loop that removes the typing: the only manual step left
is dropping a statement into the folder, and a scheduled run picks it up.

Scopes. Reading uses `drive.readonly`. That sounds broad and is not: a service
account has its own empty Drive, so it reads exactly what has been shared with
it and nothing else. Share the one inbox folder and the scope is folder-wide,
not account-wide.

`drive.file`, which looks like the careful choice, does not work for this at
all. It grants access only to files the application itself created, so a folder
made by hand in the Drive UI is invisible to it — `files.get` returns 404 even
when the service account has been granted Editor.

No state is kept about which files have already been processed. A re-run that
downloads last month's statement again is harmless, because cross-file
de-duplication in `reconbot.ingest` drops rows that appear in more than one
export. A processed-files list would be one more thing to get out of step with
reality for no gain.
"""

import io
import os
from pathlib import Path

#: Read-only on what has been shared with the service account.
SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]

#: Downloaded at most this many statements per run, newest first, so a folder
#: with years of history does not turn one scheduled run into an hour of traffic.
#: Not an argument: nothing ever passed one, and a knob with no caller is a knob
#: nobody has tested. A backfill edits this line.
DEFAULT_LIMIT = 12


class DriveUnavailable(Exception):
    """No credentials, no folder, or the API refused."""


def _service():
    from ..config import service_account_info

    try:
        key = service_account_info()
    except Exception as error:
        raise DriveUnavailable(f"{type(error).__name__} reading the service-account key") from error
    if not key:
        raise DriveUnavailable("neither GDRIVE_SA_JSON nor GDRIVE_SA_JSON_FILE is set")
    try:
        from google.oauth2 import service_account
        from googleapiclient.discovery import build

        credentials = service_account.Credentials.from_service_account_info(key, scopes=SCOPES)
        return build("drive", "v3", credentials=credentials)
    except DriveUnavailable:
        raise
    except Exception as error:
        raise DriveUnavailable(f"{type(error).__name__} building the Drive client") from error


def pull(dest: Path, folder_id: str = "") -> list[Path]:
    """Download the PDFs in the inbox folder into `dest`. Returns their paths.

    Raises `DriveUnavailable` rather than returning an empty list, because an
    empty list is indistinguishable from "the folder was empty" and a silent
    credential failure would publish a report over no data at all.
    """
    folder_id = folder_id or os.environ.get("GDRIVE_INBOX_FOLDER_ID", "").strip()
    if not folder_id:
        raise DriveUnavailable("GDRIVE_INBOX_FOLDER_ID is not set")

    drive = _service()
    dest.mkdir(parents=True, exist_ok=True)

    try:
        listing = (
            drive.files()
            .list(
                q=(
                    f"'{folder_id}' in parents and trashed=false and ("
                    "mimeType='application/pdf' or "
                    "mimeType='text/csv' or "
                    "mimeType='application/vnd.openxmlformats-officedocument."
                    "spreadsheetml.sheet')"
                ),
                orderBy="modifiedTime desc",
                pageSize=DEFAULT_LIMIT,
                fields="files(id,name,modifiedTime)",
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
    except Exception as error:
        raise DriveUnavailable(
            f"{type(error).__name__} listing the folder. Check that the folder is "
            f"shared with the service account."
        ) from error

    from googleapiclient.http import MediaIoBaseDownload

    saved: list[Path] = []
    for entry in listing.get("files", []):
        # Drive names are not trustworthy as paths: a name may contain separators.
        safe = Path(entry["name"]).name or f"{entry['id']}.pdf"
        target = dest / safe
        buffer = io.BytesIO()
        downloader = MediaIoBaseDownload(buffer, drive.files().get_media(fileId=entry["id"]))
        done = False
        while not done:
            _, done = downloader.next_chunk()
        target.write_bytes(buffer.getvalue())
        saved.append(target)

    return saved
