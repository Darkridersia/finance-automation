"""The .env loader.

The ordering test is the one that matters: a `.env` file must never be able to
override a secret supplied as a real environment variable, because that is how
CI passes credentials.
"""

from reconbot.config import load_env


def test_values_are_loaded(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("TNG_PDF_PASSWORD=0123456789\nGDRIVE_FOLDER_ID=abc\n", encoding="utf-8")
    monkeypatch.delenv("TNG_PDF_PASSWORD", raising=False)
    monkeypatch.delenv("GDRIVE_FOLDER_ID", raising=False)

    assert load_env(env) == 2
    import os

    assert os.environ["TNG_PDF_PASSWORD"] == "0123456789"


def test_the_real_environment_wins(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("TNG_PDF_PASSWORD=from-the-file\n", encoding="utf-8")
    monkeypatch.setenv("TNG_PDF_PASSWORD", "from-the-secret")

    assert load_env(env) == 0
    import os

    assert os.environ["TNG_PDF_PASSWORD"] == "from-the-secret"


def test_comments_blanks_and_quotes(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text('# a note\n\nACCOUNT_HOLDER_NAME="A B"\nbroken line\n', encoding="utf-8")
    monkeypatch.delenv("ACCOUNT_HOLDER_NAME", raising=False)

    assert load_env(env) == 1
    import os

    assert os.environ["ACCOUNT_HOLDER_NAME"] == "A B", "quotes must not become part of the value"


def test_a_missing_file_is_not_an_error(tmp_path):
    assert load_env(tmp_path / "nope") == 0


def test_the_key_can_come_from_a_file_rather_than_be_copied(tmp_path, monkeypatch):
    """Pointing at the key file means one copy of a private key on disk, not two."""
    from reconbot.config import service_account_info

    key = tmp_path / "sa.json"
    key.write_text('{"client_email": "x@y.iam.gserviceaccount.com"}', encoding="utf-8")
    monkeypatch.delenv("GDRIVE_SA_JSON", raising=False)
    monkeypatch.setenv("GDRIVE_SA_JSON_FILE", str(key))

    assert service_account_info()["client_email"] == "x@y.iam.gserviceaccount.com"


def test_the_inline_key_wins_over_a_stale_path(tmp_path, monkeypatch):
    """A path left in a .env must not shadow the secret a CI run supplies."""
    from reconbot.config import service_account_info

    key = tmp_path / "sa.json"
    key.write_text('{"client_email": "from-the-file"}', encoding="utf-8")
    monkeypatch.setenv("GDRIVE_SA_JSON_FILE", str(key))
    monkeypatch.setenv("GDRIVE_SA_JSON", '{"client_email": "from-the-secret"}')

    assert service_account_info()["client_email"] == "from-the-secret"


def test_no_key_configured_is_empty_not_an_error(monkeypatch):
    from reconbot.config import service_account_info

    monkeypatch.delenv("GDRIVE_SA_JSON", raising=False)
    monkeypatch.delenv("GDRIVE_SA_JSON_FILE", raising=False)
    assert service_account_info() == {}


def test_system_certificates_is_optional_and_never_raises():
    """A machine without truststore must still run. The function reports whether
    it did anything rather than failing."""
    from reconbot.config import use_system_certificates

    assert use_system_certificates() in (True, False)
