"""The chat system must start when tiktoken cannot download its vocabulary."""
import pytest

from ChatSystem.core import conversation


@pytest.fixture
def offline(monkeypatch):
    calls = []

    def fail(*args, **kwargs):
        calls.append(args)
        raise ConnectionError("no network")

    monkeypatch.setattr(conversation, "_fallback_encoding", None, raising=False)
    monkeypatch.setattr(conversation.tiktoken, "encoding_for_model", fail)
    monkeypatch.setattr(conversation.tiktoken, "get_encoding", fail)
    return calls


def test_conversation_starts_without_tokenizer_download(offline, tmp_path):
    manager = conversation.ConversationManager(auto_save=False, history_file=str(tmp_path / "h.json"))
    before = manager.count_tokens()
    manager.add_message("user", "x" * 400)
    assert manager.count_tokens() - before == 104  # 100 estimated + 4 overhead


def test_failed_download_is_attempted_and_warned_once(offline, tmp_path, capsys):
    for _ in range(3):
        conversation.ConversationManager(auto_save=False, history_file=str(tmp_path / "h.json"))
    assert len(offline) == 1
    assert capsys.readouterr().out.count("tokenizer unavailable") == 1
