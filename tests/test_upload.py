"""The Drive lookup, against a fake Drive.

`upload._find` is what keeps each report at a stable link: it looks for a file
of the same name and updates it, because a service account cannot CREATE a file
in a personal account's Drive at all. It walks the folder a page at a time, and
a wrong continuation check either stops at the first page or never stops.

No network and no credentials here. The fake returns what the real API returns.
"""

from reconbot import upload


class FakeFiles:
    """Google's client is `drive.files().list(**kw).execute()`."""

    def __init__(self, pages):
        self.pages = list(pages)
        self.queries = []

    def list(self, **kw):
        self.queries.append(kw)
        page = self.pages[len(self.queries) - 1]
        return type("Request", (), {"execute": staticmethod(lambda: page)})()


class FakeDrive:
    def __init__(self, pages):
        self._files = FakeFiles(pages)

    def files(self):
        return self._files


def test_the_second_page_is_read():
    """The report is usually not the first file in the folder."""
    drive = FakeDrive(
        [
            {"files": [{"id": "1", "name": "exceptions.csv"}], "nextPageToken": "page2"},
            {"files": [{"id": "2", "name": "report.html"}]},
        ]
    )

    assert upload._find(drive, "FOLDER", "report.html") == "2"
    assert drive.files().queries[1]["pageToken"] == "page2"


def test_a_missing_file_ends_the_walk():
    """Returns "" rather than looping, so the caller falls back to creating."""
    drive = FakeDrive([{"files": [{"id": "1", "name": "other.csv"}]}])

    assert upload._find(drive, "FOLDER", "report.html") == ""
    assert len(drive.files().queries) == 1


def test_the_filename_never_enters_the_drive_query():
    """Names are compared in Python on purpose. Drive's query language needs
    escaping, and a filename is attacker-controlled in the general case."""
    drive = FakeDrive([{"files": []}])
    upload._find(drive, "FOLDER", "report'; drop--.html")

    query = drive.files().queries[0]["q"]
    assert "FOLDER" in query
    assert "report" not in query


def test_no_credentials_means_no_upload(tmp_path, monkeypatch, capsys):
    """Every optional piece degrades instead of failing. With nothing
    configured the run must still finish, having sent nothing."""
    for name in ("GDRIVE_SA_JSON", "GDRIVE_SA_JSON_FILE", "GDRIVE_FOLDER_ID"):
        monkeypatch.delenv(name, raising=False)
    report = tmp_path / "report.html"
    report.write_text("<p>hi</p>", encoding="utf-8")

    assert upload.upload([report]) == 0


def test_a_broken_key_is_reported_not_raised(tmp_path, monkeypatch, capsys):
    """A malformed credential is a setup mistake. It must not take the run down
    after the report has already been written."""
    monkeypatch.setenv("GDRIVE_SA_JSON", "{not json")
    monkeypatch.setenv("GDRIVE_FOLDER_ID", "FOLDER")

    assert upload.upload([tmp_path / "report.html"]) == 0
    assert "skipped" in capsys.readouterr().out
