#!/usr/bin/env python3
"""
Behaviour of the three persona agents (transcript analyzer, futurist, teacher).

Hermetic: a real ChatEngine whose OpenAI client is a stub that records each
request. No API calls, and no writes outside tmp_path.
"""

from types import SimpleNamespace

import pytest

from ChatSystem.core.chat_engine import ChatEngine
from ChatSystem.core.config import Settings, get_settings
from ChatSystem.core.conversation import ConversationManager
from agents.agent_manager import AgentManager, AgentType
from agents.framework_teacher.teacher import FrameworkTeacher
from agents.persona import PERSONA_MARKER_PREFIX
from agents.task_executor.executor import AgentExecutor
from agents.transcript_analyzer.analyzer import TranscriptAnalyzer
from agents.trillionaire_futurist.futurist import TrillionaireFuturist

TRANSCRIPT = "Ann: we shipped late.\nBob: why?"


@pytest.fixture(autouse=True)
def _own_client_cache(monkeypatch):
    """ChatEngine caches clients by API key; keep ours away from other suites."""
    monkeypatch.setattr(ChatEngine, "_client_cache", {})


class _Client:
    """OpenAI client stub: records requests and always answers `reply`."""

    def __init__(self, reply="ok"):
        self.reply = reply
        self.requests = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **params):
        self.requests.append(params)
        message = SimpleNamespace(content=self.reply, tool_calls=None)
        return SimpleNamespace(usage=None, choices=[SimpleNamespace(message=message)])

    def prompts(self):
        return [r["messages"][-1]["content"] for r in self.requests]

    def personas(self):
        """The marker line of every persona sent with each request."""
        return [
            [m["content"].split("\n", 1)[0] for m in r["messages"]
             if m["role"] == "system" and m["content"].startswith(PERSONA_MARKER_PREFIX)]
            for r in self.requests
        ]


def _engine(client=None, history_file=None):
    engine = ChatEngine(
        settings=Settings(openai_api_key="test-key"),
        conversation=ConversationManager(
            model="gpt-4o", auto_save=history_file is not None,
            history_file=str(history_file) if history_file else None),
    )
    engine.client = client or _Client()
    return engine


def _agent(cls, client=None, **kwargs):
    engine = _engine(client)
    return cls(chat_engine=engine, settings=engine.settings, **kwargs), engine.client


class TestPersonaIsolation:
    def test_agents_sharing_an_engine_each_send_only_their_own_persona(self):
        engine = _engine()
        analyzer, futurist, teacher = (
            cls(chat_engine=engine, settings=engine.settings)
            for cls in (TranscriptAnalyzer, TrillionaireFuturist, FrameworkTeacher))

        analyzer.analyze(TRANSCRIPT)
        teacher.teach("negotiation")
        futurist.respond("raise or bootstrap")

        assert engine.client.personas() == [
            ["[Agent Persona: transcript_analyzer]"],
            ["[Agent Persona: framework_teacher]"],
            ["[Agent Persona: trillionaire_futurist]"],
        ]

    def test_history_saved_by_another_agent_does_not_bring_its_persona(self, tmp_path):
        history = tmp_path / "history.json"
        saved = _engine(history_file=history)
        AgentExecutor(chat_engine=saved, settings=saved.settings)

        reloaded = _engine(history_file=history)
        FrameworkTeacher(chat_engine=reloaded, settings=reloaded.settings).teach("focus")

        assert reloaded.client.personas() == [["[Agent Persona: framework_teacher]"]]

    def test_other_agents_persona_is_back_after_a_failed_request(self):
        engine = _engine()
        AgentExecutor(chat_engine=engine, settings=engine.settings)
        teacher = FrameworkTeacher(chat_engine=engine, settings=engine.settings)
        sent = engine.client.personas

        def fail(**params):
            engine.client.requests.append(params)
            raise ConnectionError("offline")

        engine.client.chat.completions.create = fail
        with pytest.raises(ConnectionError):
            teacher.teach("focus")

        assert sent() == [["[Agent Persona: framework_teacher]"]]
        assert any(
            (m.content or "").startswith("[Agent Persona: task_executor]")
            for m in engine.conversation.messages)

    def test_clearing_the_whole_history_does_not_lose_the_persona(self):
        teacher, client = _agent(FrameworkTeacher)
        teacher.chat_engine.conversation.clear_history(keep_system=False)
        teacher.teach("focus")
        assert client.personas() == [["[Agent Persona: framework_teacher]"]]


class TestSettings:
    @pytest.fixture
    def default_home(self, tmp_path, monkeypatch):
        """Default settings that resolve inside tmp_path, not the real home."""
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        monkeypatch.setenv("OPENAI_API_KEY", "default-key")
        get_settings.cache_clear()
        yield tmp_path
        get_settings.cache_clear()

    @pytest.mark.parametrize("cls", [TranscriptAnalyzer, TrillionaireFuturist, FrameworkTeacher])
    def test_api_key_and_history_file_come_from_the_given_settings(self, cls, default_home):
        history = default_home / "work.json"
        agent = cls(settings=Settings(openai_api_key="work-key", history_file=str(history)))

        assert agent.chat_engine.client.api_key == "work-key"
        assert history.exists()
        assert not (default_home / ".chatsystem_history.json").exists()

    def test_given_engine_supplies_the_settings(self, default_home):
        engine = _engine()
        assert FrameworkTeacher(chat_engine=engine).settings is engine.settings


class TestAnalyzerFollowUps:
    @staticmethod
    def _cli_session():
        """The analyzer as the CLI runs it: every message goes to dispatch()."""
        engine = _engine()
        manager = AgentManager(settings=engine.settings)
        manager.set_current_agent(AgentType.TRANSCRIPT_ANALYZER, chat_engine=engine)
        return manager, engine.client

    @pytest.mark.parametrize("message", [
        "Expand on step 3",
        "Rewrite step 3: make it cheaper",
        "3 more examples of the second lesson",
        "Which framework matters most?",
    ])
    def test_message_after_an_analysis_is_sent_as_written(self, message):
        manager, client = self._cli_session()
        manager.dispatch(TRANSCRIPT)
        manager.dispatch(message)
        first, second = client.prompts()
        assert TRANSCRIPT in first and "TRANSCRIPT START" in first
        assert second == message

    def test_opening_question_is_not_analyzed_as_a_transcript(self):
        manager, client = self._cli_session()
        manager.dispatch("What can you do?")
        assert client.prompts() == ["What can you do?"]

    @pytest.mark.parametrize("use_llm", [True, False], ids=["/summarize", "automatic"])
    def test_follow_ups_still_work_after_the_conversation_is_summarized(self, use_llm):
        manager, client = self._cli_session()
        engine = manager.current_agent.chat_engine
        engine.settings.stream_responses = False
        manager.dispatch(TRANSCRIPT + "\nAnn: we skipped the tests again" * 40)
        for _ in range(2):  # the second summary replaces the first
            manager.dispatch("Tell me more")
            manager.dispatch("Go on")
            assert engine.conversation.summarize_conversation(
                chat_engine=engine if use_llm else None, target_ratio=0.1)
            assert not any(
                m.role == "user" and "TRANSCRIPT START" in m.content
                for m in engine.conversation.messages)

        manager.dispatch("Expand on step 3")
        assert client.prompts()[-1] == "Expand on step 3"

    @pytest.mark.parametrize("transcript", [
        "Bob: can you hear me?",
        "Speaker 2: we should have tested it",
        "[00:12] so what did we learn?",
        "Ann: one\nBob: two?",
        "we shipped late " * 30,
    ])
    def test_second_transcript_is_still_analyzed(self, transcript):
        analyzer, client = _agent(TranscriptAnalyzer)
        analyzer.analyze(TRANSCRIPT)
        analyzer.follow_up("Go on")
        analyzer.analyze(transcript)
        assert f"START---\n{transcript}\n---" in client.prompts()[-1]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
