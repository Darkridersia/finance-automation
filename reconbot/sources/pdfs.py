"""Open a PDF, decrypt it if it is protected, and hand back its text.

Isolated from the parsers so that `pypdf` is imported in exactly one place and
the format-specific modules stay testable against plain strings.

The password is read from the environment, never passed on the command line,
because a command line ends up in shell history and in CI logs.
"""

import os
from pathlib import Path

#: Which environment variable holds the password for which source.
PASSWORD_VARS = {
    "EWALLET": "TNG_PDF_PASSWORD",
    "BANK": "BANK_PDF_PASSWORD",
}


class PdfUnreadable(Exception):
    """The file is not a PDF, is corrupt, or the password is wrong."""


def password_for(source: str) -> str:
    return os.environ.get(PASSWORD_VARS.get(source, ""), "").strip()


def extract_text(path: Path, password: str = "") -> str:
    """Every page's text, joined with newlines.

    An encrypted PDF with no password supplied raises rather than returning an
    empty string: silence here would look exactly like a statement with no
    transactions, and the run would report a clean month that was never read.
    """
    try:
        from pypdf import PdfReader
    except ImportError as error:  # pragma: no cover - environment, not logic
        raise PdfUnreadable("pypdf is not installed; pip install -r requirements.txt") from error

    try:
        reader = PdfReader(str(path))
    except Exception as error:
        raise PdfUnreadable(f"{path.name} could not be opened as a PDF") from error

    if reader.is_encrypted:
        if not password:
            raise PdfUnreadable(
                f"{path.name} is password-protected and no password was supplied "
                f"(set the matching variable from {sorted(PASSWORD_VARS.values())})"
            )
        # pypdf returns 0 for a failed decrypt rather than raising. Checking the
        # result is the only way to tell a wrong password from a good one, and a
        # wrong password otherwise surfaces as a PDF with no readable text.
        if reader.decrypt(password) == 0:
            raise PdfUnreadable(f"{path.name}: the password was rejected")

    pages = []
    for page in reader.pages:
        try:
            pages.append(page.extract_text() or "")
        except Exception:
            # One unreadable page must not lose the rest of the statement. The
            # gap shows up as unparsed rows, which are reported.
            pages.append("")
    text = "\n".join(pages)

    if not text.strip():
        raise PdfUnreadable(
            f"{path.name} yielded no text. It is probably a scan rather than a "
            f"text PDF, which this project does not OCR."
        )
    return text
