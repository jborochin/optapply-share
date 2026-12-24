"""Keep every test away from the owner's real answers file, database, .env and Telegram."""
import pytest

from optapply import paths


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "TECH_ANSWERS", tmp_path / "tech_answers.yaml")
    monkeypatch.setattr(paths, "DB", tmp_path / "optapply.db")
    monkeypatch.setattr(paths, "DATA", tmp_path / "data")
    answers = tmp_path / "answers.yaml"
    answers.write_text(paths.ANSWERS_EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(paths, "ANSWERS", answers)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.delenv("DASHBOARD_URL", raising=False)
    from optapply import cli

    monkeypatch.setattr(cli, "_load_dotenv", lambda *a, **k: None)
