#!/usr/bin/env python3
"""
Conversation Manager - Handle message history and context
"""

import os
import re
import json
import stat
import tempfile
import tiktoken
import weakref
import contextlib
import collections
from typing import DefaultDict, List, Dict, Any, Optional, Literal, Tuple, TYPE_CHECKING
from datetime import datetime, timezone
from pathlib import Path
from pydantic import BaseModel, Field, TypeAdapter

from . import sessions

if TYPE_CHECKING:
    from ChatSystem.core.chat_engine import ChatEngine

# Prefix identifying rolling-summary messages among role=="system" messages.
# The full summary header is generated in exactly one place
# (summarize_conversation); merging matches on this prefix.
SUMMARY_MESSAGE_PREFIX = "[Conversation Summary -"

# Cap on the summary text written by the model. Rolling summaries
# fold prior summaries into each new one, so without a bound the single
# summary message could grow without limit across repeated summarizations.
MAX_SUMMARY_CHARS = 2000

# An automatic (non-LLM) summary keeps the model's last written summary whole and
# adds its own notes below this line. The notes have their own, smaller cap.
_NOTES_HEADER = "--- Messages compressed automatically, newest first ---"
MAX_NOTES_CHARS = 1000

# Reads the running message count back out of a prior summary's header
_SUMMARY_COUNT_RE = re.compile(re.escape(SUMMARY_MESSAGE_PREFIX) + r" (\d+) messages")


class _ApproximateEncoding:
    """
    Offline stand-in for a tiktoken encoding.

    tiktoken downloads its vocabulary on first use, so a machine without network
    access (or behind a strict proxy) and without a warm cache cannot build one.
    Token counts only drive context-window bookkeeping, so an estimate beats
    refusing to start. Errs slightly high: ~4 UTF-8 bytes per token.
    """

    name = "approximate"

    def encode_ordinary(self, text: str) -> range:
        """Return a sequence whose length approximates the token count."""
        return range((len(text.encode("utf-8", "replace")) + 3) // 4)


# Remembered per process so an offline machine pays for (and is warned about)
# the failed download once, not on every ConversationManager construction.
_fallback_encoding: Optional[_ApproximateEncoding] = None


def _load_encoding(model: str) -> Any:
    """Return the tiktoken encoding for `model`, or an estimate if unavailable."""
    global _fallback_encoding
    if _fallback_encoding is not None:
        return _fallback_encoding
    try:
        try:
            return tiktoken.encoding_for_model(model)
        except KeyError:
            # Unknown/unsupported model name - use the latest encoding
            return tiktoken.get_encoding("o200k_base")
    except Exception as e:
        print(f"Warning: tokenizer unavailable ({type(e).__name__}); token counts will be estimates")
        _fallback_encoding = _ApproximateEncoding()
        return _fallback_encoding


class Message(BaseModel):
    """
    Represents a single message in a chat conversation, conforming to the
    structure required by the OpenAI API.

    Attributes:
        role (Literal["system", "user", "assistant", "tool"]): The role of the
            message sender.
        content (Optional[str]): The textual content of the message.
        name (Optional[str]): The name of the function that was called, if the
            role is 'tool'.
        tool_calls (Optional[List[Dict[str, Any]]]): A list of tool calls made
            by the assistant.
        tool_call_id (Optional[str]): The ID of the tool call, used for responses
            from a 'tool' role.
        timestamp (datetime): The timestamp of when the message was created.
        shown (Optional[str]): What people should see instead of `content` when
            rereading the chat; "" hides the message. Never sent to the API.
    """

    role: Literal["system", "user", "assistant", "tool"]
    content: Optional[str] = None
    name: Optional[str] = None
    tool_calls: Optional[List[Dict[str, Any]]] = None
    tool_call_id: Optional[str] = None
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    tokens: Optional[int] = None
    shown: Optional[str] = None

    def get_token_count(self, encoding: Any) -> int:
        """
        Calculates and caches the token count for this message.

        Args:
            encoding: The tiktoken encoding to use.

        Returns:
            int: The token count for this message.
        """
        if self.tokens is not None:
            return self.tokens

        tokens = 0
        # Count tokens in content
        if self.content:
            # Bolt: Use encode_ordinary to skip special token checks for speed
            tokens += len(encoding.encode_ordinary(self.content))

        # Count tokens in tool calls
        if self.tool_calls:
            for tool_call in self.tool_calls:
                # Bolt: Use compact JSON and encode_ordinary for performance
                tool_str = json.dumps(tool_call, separators=(',', ':'))
                tokens += len(encoding.encode_ordinary(tool_str))

        # Add overhead for message structure (approximate)
        tokens += 4

        self.tokens = tokens
        return tokens

    def to_openai_format(self) -> Dict[str, Any]:
        """
        Converts the Message object to a dictionary format compatible with the
        OpenAI API.

        This method selectively includes fields that are not None to create a
        clean dictionary for the API request.

        Returns:
            Dict[str, Any]: A dictionary representing the message in the format
            expected by the OpenAI API.
        """
        msg: Dict[str, Any] = {"role": self.role}

        if self.content is not None:
            msg["content"] = self.content

        if self.name is not None:
            msg["name"] = self.name

        if self.tool_calls is not None:
            msg["tool_calls"] = self.tool_calls

        if self.tool_call_id is not None:
            msg["tool_call_id"] = self.tool_call_id

        return msg

    def to_text(self) -> str:
        """Render the content plus any tool calls as readable text."""
        parts = [self.content] if self.content else []
        for tool_call in self.tool_calls or []:
            function = tool_call.get("function") or {}
            parts.append(f"[tool call] {function.get('name')}({function.get('arguments') or ''})")
        return "\n".join(parts)


def _interrupted_tool_response(tool_call: Dict[str, Any]) -> Message:
    """Stand-in response for a tool call whose turn died before it was answered."""
    return Message(
        role="tool",
        content='{"error":"Tool call was interrupted; its outcome is unknown"}',
        name=(tool_call.get("function") or {}).get("name"),
        tool_call_id=tool_call.get("id"),
    )


def _repair_tool_sequence(messages: List[Message]) -> List[Message]:
    """
    Pair every assistant tool call with exactly one tool response.

    The API rejects any request whose history breaks that pairing, so a history
    saved mid-turn would fail on every message from then on. Unanswered calls get
    an error response; tool messages that answer nothing are dropped.
    """
    repaired: List[Message] = []
    pending: Dict[Optional[str], Dict[str, Any]] = {}
    for msg in messages:
        if msg.role == "tool":
            if pending.pop(msg.tool_call_id, None) is None:
                continue
        else:
            repaired.extend(_interrupted_tool_response(tc) for tc in pending.values())
            pending = {tc.get("id"): tc for tc in msg.tool_calls or []}
        repaired.append(msg)
    repaired.extend(_interrupted_tool_response(tc) for tc in pending.values())
    return repaired


class ConversationManager:
    """
    Manages the conversation history, context, and persistence for the chat system.

    This class is responsible for adding messages, tracking token usage,
    trimming the context window, and saving/loading the conversation history.

    Attributes:
        model (str): The name of the GPT model being used.
        max_tokens (int): The maximum number of tokens allowed in the context window.
        messages (List[Message]): A list of Message objects representing the
            conversation.
        auto_save (bool): A flag indicating whether to automatically save the
            history after each message.
        history_file (Path): The file path for storing the conversation history.
        encoding: The tiktoken encoding instance for the specified model.
        diverted_session (Optional[str]): Name of the session this conversation
            moved to because another process took over its history file.
    """

    # Every live manager in this process, see _record_own_write
    _instances: "weakref.WeakSet[ConversationManager]" = weakref.WeakSet()

    def __init__(
        self,
        model: str = "gpt-4o",
        max_tokens: int = 128000,
        system_prompt: Optional[str] = None,
        auto_save: bool = True,
        history_file: Optional[str] = None,
        auto_summarize_enabled: bool = True,
        summarize_threshold: float = 0.85,
        summarize_target_ratio: float = 0.6,
    ):
        """
        Initializes the ConversationManager.

        Args:
            model (str, optional): The GPT model name. Defaults to "gpt-4o".
            max_tokens (int, optional): The maximum context window size.
                Defaults to 128000.
            system_prompt (Optional[str], optional): An initial system prompt.
                Defaults to None.
            auto_save (bool, optional): Whether to auto-save the history.
                Defaults to True.
            history_file (Optional[str], optional): The path to the history
                file. Defaults to "~/.chatsystem_history.json".
        """
        self.model = model
        self.max_tokens = max_tokens
        self.messages: List[Message] = []
        self.auto_save = auto_save
        self.auto_summarize_enabled = auto_summarize_enabled
        self.summarize_threshold = summarize_threshold
        self.summarize_target_ratio = summarize_target_ratio
        self._total_tokens = 0
        self._role_counts: DefaultDict[str, int] = collections.defaultdict(int)
        self._batch_save_count = 0
        self._needs_save = False
        # Identity of the history file as this manager last read or wrote it
        self._disk_signature: Optional[Tuple[int, int, int]] = None
        self.diverted_session: Optional[str] = None
        self._cached_openai_messages: Optional[List[Dict[str, Any]]] = None
        self._cached_openai_messages_no_system: Optional[List[Dict[str, Any]]] = None
        self._cached_dumped_messages: Optional[List[Dict[str, Any]]] = None
        self._cached_summary: Optional[Dict[str, Any]] = None

        # Set up history file
        if history_file:
            self.history_file = Path(history_file).expanduser()
        else:
            self.history_file = Path.home() / ".chatsystem_history.json"

        # Ensure history directory exists (restrict perms on any dir we create —
        # the history can contain conversation content and tool output)
        try:
            self.history_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        except Exception as e:
            print(f"Warning: Could not create history directory: {e}")
        self._instances.add(self)

        # Initialize tokenizer
        self.encoding = _load_encoding(model)

        # Seed the system prompt and load prior history inside one save batch.
        # Ordering/batching is load-bearing: add_message auto-saves with O_TRUNC,
        # so an eager write here would clobber the existing history before it is
        # read. The default prompt is also skipped when history exists — the
        # loaded history already carries its system message.
        history_exists = self.auto_save and self.history_file.exists()
        with self.batch_saves():
            if system_prompt:
                self.add_message(role="system", content=system_prompt)
            elif not history_exists:
                self._add_default_system_prompt()
            if history_exists:
                self._load_history()
        if not self.messages:
            # e.g. an existing file with an empty message list
            self._add_default_system_prompt()

    def _reset_state(self):
        """
        Resets and recalculates the internal state from the current message list.

        This includes total tokens, role counts, and cache invalidation.
        This is an O(N) operation and should be used after bulk message modifications.
        """
        self._total_tokens = 0
        self._role_counts = collections.defaultdict(int)

        for msg in self.messages:
            self._total_tokens += msg.get_token_count(self.encoding)
            self._role_counts[msg.role] += 1

        self._invalidate_cache()

    def _add_default_system_prompt(self):
        """
        Adds a default system prompt to the conversation history.

        This prompt informs the AI about its capabilities and the available tools,
        guiding its behavior and responses.
        """
        system_prompt = """You are an advanced AI assistant with access to powerful utilities:

1. **CodeWhisper** - Analyze Python code structure and complexity
2. **APITester** - Test HTTP API endpoints
3. **DuplicateFinder** - Find duplicate files by hash or name
4. **SnippetManager** - Store and retrieve code snippets
5. **BulkRename** - Batch rename files with patterns
6. **EnvManager** - Manage .env configuration files
7. **FileDiff** - Compare and diff files
8. **GitStats** - Analyze git repository statistics
9. **ImportOptimizer** - Optimize Python imports
10. **PathSketch** - Visualize directory tree structure
11. **TodoExtractor** - Extract TODO comments from code
12. **DataConvert** - Convert between data formats

When users ask you to perform tasks, analyze if any tools can help. Break complex tasks into steps and execute them systematically. Always explain what you're doing and provide clear results."""

        self.add_message(role="system", content=system_prompt)

    def _invalidate_cache(self):
        """Invalidates the cached conversation history representations."""
        self._cached_openai_messages = None
        self._cached_openai_messages_no_system = None
        self._cached_dumped_messages = None
        self._cached_summary = None

    def add_message(
        self,
        role: Literal["system", "user", "assistant", "tool"],
        content: Optional[str] = None,
        name: Optional[str] = None,
        tool_calls: Optional[List[Dict[str, Any]]] = None,
        tool_call_id: Optional[str] = None,
    ) -> Message:
        """
        Adds a new message to the conversation history.

        This method creates a Message object and appends it to the internal
        list of messages. It also triggers an auto-save if enabled.

        Args:
            role (Literal["system", "user", "assistant", "tool"]): The role of
                the message sender.
            content (Optional[str], optional): The text content of the message.
                Defaults to None.
            name (Optional[str], optional): The name of the function called, for
                'tool' roles. Defaults to None.
            tool_calls (Optional[List[Dict[str, Any]]], optional): A list of
                tool calls. Defaults to None.
            tool_call_id (Optional[str], optional): The ID of the tool call.
                Defaults to None.

        Returns:
            Message: The newly created and added Message object.
        """
        message = Message(
            role=role,
            content=content,
            name=name,
            tool_calls=tool_calls,
            tool_call_id=tool_call_id,
        )

        self.messages.append(message)
        self._total_tokens += message.get_token_count(self.encoding)
        self._role_counts[role] += 1

        # Update caches incrementally if they are already populated
        if self._cached_openai_messages is not None:
            openai_msg = message.to_openai_format()
            self._cached_openai_messages.append(openai_msg)
            # Update no-system cache if it's already populated and new message isn't system
            if self._cached_openai_messages_no_system is not None and role != "system":
                self._cached_openai_messages_no_system.append(openai_msg)

        if self._cached_dumped_messages is not None:
            # use model_dump(mode='json') to pre-serialize complex types (e.g. datetime)
            self._cached_dumped_messages.append(message.model_dump(mode='json'))

        # Invalidate summary cache
        self._cached_summary = None

        # Auto-save if enabled
        if self.auto_save:
            self._save_history()

        return message

    def ensure_system_message(self, content: str) -> None:
        """
        Adds a system message unless an identical one is already in history.

        Keeps persona/system-prompt injection idempotent when the conversation
        was reloaded from disk — the loaded history already carries the persona,
        so re-injecting on every engine swap would duplicate it.
        """
        if any(m.role == "system" and m.content == content for m in self.messages):
            return
        self.add_message(role="system", content=content)

    def label_turn(self, earlier: List[Message], request: str, answer: str) -> None:
        """
        Records what the user typed and read in the turn that just ended.

        Agents wrap requests in prompts of their own, and a planned task adds a
        whole series of prompts and replies that the user never saw. The turn's
        first user message gets `request` as its `shown` text, its last
        assistant message `answer`, and all messages between them are hidden.

        Args:
            earlier (List[Message]): The messages from before the turn.
            request (str): The message as the user typed it.
            answer (str): The reply as the user saw it.
        """
        known = {id(m) for m in earlier}
        added = [
            i for i, m in enumerate(self.messages)
            if id(m) not in known and m.role in ("user", "assistant")
        ]
        labels = {i: "" for i in added}
        for i in [i for i in added if self.messages[i].role == "user"][:1]:
            labels[i] = request
        for i in [i for i in added if self.messages[i].role == "assistant"][-1:]:
            labels[i] = answer

        changed = False
        for i, label in labels.items():
            message = self.messages[i]
            if label == (message.content or ""):
                continue
            message.shown = label
            changed = True
            # Refresh just this entry; dropping the cache would re-dump everything
            if self._cached_dumped_messages is not None:
                self._cached_dumped_messages[i] = message.model_dump(mode='json')
        if changed and self.auto_save:
            self._save_history()

    def remove_system_messages_by_prefix(self, prefixes: Tuple[str, ...]) -> int:
        """
        Removes system messages whose content starts with any given prefix.

        Used to evict persisted agent personas on agent switch — a reloaded
        history carries the previous agent's persona as a plain system message
        and nothing else ever removes system messages. Rebuilds internal state
        via `_reset_state()` (the same full-rebuild path summarization uses)
        rather than hand-maintaining the incremental caches.

        Args:
            prefixes (Tuple[str, ...]): Content prefixes identifying the
                system messages to remove.

        Returns:
            int: The number of messages removed.
        """
        kept = [
            m for m in self.messages
            if not (m.role == "system" and m.content is not None
                    and m.content.startswith(prefixes))
        ]
        removed = len(self.messages) - len(kept)
        if removed:
            self.messages = kept
            self._reset_state()
            if self.auto_save:
                self._save_history()
        return removed

    def get_messages(self, include_system: bool = True) -> List[Dict[str, Any]]:
        """
        Retrieves the list of messages in a format compatible with the OpenAI API.

        Args:
            include_system (bool, optional): Whether to include the system
                prompt in the returned list. Defaults to True.

        Returns:
            List[Dict[str, Any]]: A list of message dictionaries.
        """
        # Ensure base cache is populated
        if self._cached_openai_messages is None:
            self._cached_openai_messages = [
                msg.to_openai_format() for msg in self.messages
            ]

        # If including system prompt, return a shallow copy of the full cached list
        if include_system:
            return self._cached_openai_messages[:]

        # Ensure no-system cache is populated
        if self._cached_openai_messages_no_system is None:
            self._cached_openai_messages_no_system = [
                msg for msg in self._cached_openai_messages if msg.get("role") != "system"
            ]

        # Return a shallow copy of the cached no-system list
        return self._cached_openai_messages_no_system[:]

    def count_tokens(self, messages: Optional[List[Message]] = None) -> int:
        """
        Counts the number of tokens in a list of messages.

        This method uses the tiktoken library to accurately count the tokens
        based on the model's encoding. It includes tokens from message content
        and tool calls.

        Args:
            messages (Optional[List[Message]], optional): A list of messages to
                count. If None, the entire conversation history is used.
                Defaults to None.

        Returns:
            int: The total number of tokens.
        """
        if messages is None:
            return self._total_tokens

        # Approximate token count for specified messages
        total_tokens = 0

        for message in messages:
            total_tokens += message.get_token_count(self.encoding)

        return total_tokens

    def get_context_window_usage(self) -> Dict[str, Any]:
        """
        Calculates and returns statistics about the context window usage.

        Returns:
            Dict[str, Any]: A dictionary containing the total tokens, max tokens,
            remaining tokens, and the usage percentage.
        """
        total_tokens = self.count_tokens()
        usage_percent = (total_tokens / self.max_tokens) * 100

        return {
            "total_tokens": total_tokens,
            "max_tokens": self.max_tokens,
            "remaining_tokens": self.max_tokens - total_tokens,
            "usage_percent": round(usage_percent, 2),
        }

    def trim_context(self, target_tokens: Optional[int] = None):
        """
        Trims the conversation history to a specified number of tokens.

        This method removes the oldest messages (excluding the system prompt)
        until the total token count is below the target. This is crucial for
        managing the context window and preventing overflow.

        Args:
            target_tokens (Optional[int], optional): The target number of tokens
                to trim down to. If None, it defaults to 80% of `max_tokens`.
                Defaults to None.
        """
        if target_tokens is None:
            target_tokens = int(self.max_tokens * 0.8)  # Leave 20% headroom

        # If current usage is within limits, do nothing
        if self._total_tokens <= target_tokens:
            return

        # Always keep system message
        system_messages = [m for m in self.messages if m.role == "system"]
        other_messages = [m for m in self.messages if m.role != "system"]

        # Track tokens as we remove messages
        current_tokens = self._total_tokens

        # Identify how many messages to remove
        num_to_remove = 0
        while current_tokens > target_tokens and num_to_remove < len(other_messages) - 1:
            msg_to_remove = other_messages[num_to_remove]
            current_tokens -= msg_to_remove.get_token_count(self.encoding)
            self._role_counts[msg_to_remove.role] -= 1
            num_to_remove += 1

        # Don't leave the kept history starting with orphaned tool messages
        # (a role=="tool" with no preceding assistant tool_calls is rejected by
        # the API). Drop any leading tool messages too.
        while (num_to_remove < len(other_messages) - 1
               and other_messages[num_to_remove].role == "tool"):
            msg_to_remove = other_messages[num_to_remove]
            current_tokens -= msg_to_remove.get_token_count(self.encoding)
            self._role_counts[msg_to_remove.role] -= 1
            num_to_remove += 1

        if num_to_remove > 0:
            self.messages = system_messages + other_messages[num_to_remove:]
            self._invalidate_cache()

        self._total_tokens = current_tokens

    def clear_history(self, keep_system: bool = True):
        """
        Clears the conversation history.

        By default, this method keeps the system prompt while removing all other
        messages, including rolling summaries of the cleared conversation.

        Args:
            keep_system (bool, optional): If True, the system prompt is
                retained. If False, the entire history is cleared and a new
                default system prompt is added. Defaults to True.
        """
        if keep_system:
            self.messages = [
                m for m in self.messages
                if m.role == "system" and not (m.content or "").startswith(SUMMARY_MESSAGE_PREFIX)
            ]
        else:
            self.messages = []
            self._add_default_system_prompt()

        self._reset_state()

        if self.auto_save:
            self._save_history()

    def _save_history(self):
        """
        Saves the current conversation history to a JSON file.

        The history is saved to the path specified by `self.history_file`.
        Any exceptions during the save process are caught and printed as
        warnings.
        """
        if self._batch_save_count > 0:
            self._needs_save = True
            return

        self._needs_save = False

        try:
            self._divert_if_changed_elsewhere()

            # Ensure dumped messages cache is populated
            if self._cached_dumped_messages is None:
                self._cached_dumped_messages = [
                    msg.model_dump(mode='json') for msg in self.messages
                ]
            history_data = {
                "model": self.model,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "messages": self._cached_dumped_messages,
            }

            # Write to a unique temp file in the same directory, fsync, then
            # atomically replace the live file — a crash or full disk mid-write
            # can no longer destroy the existing history (the previous O_TRUNC
            # open truncated the live file before writing). mkstemp creates the
            # file 0600, so the replaced file keeps owner-only permissions.
            # Resolve symlinks first: replacing the link itself would cut the
            # user's real (e.g. synced) file off from the conversation.
            target = Path(os.path.realpath(self.history_file))
            fd, tmp_path = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    # Use compact serialization (no indent, separators=(',', ':')) for speed and size
                    # We already used mode='json' in model_dump, so default=str is no longer needed
                    json.dump(history_data, f, separators=(',', ':'))
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, target)
                self._record_own_write()
            except Exception:
                # Leave the live file untouched; clean up the temp file.
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise

        except Exception as e:
            print(f"Warning: Could not save history: {e}")

    @staticmethod
    def _file_signature(info: os.stat_result) -> Tuple[int, int, int]:
        """Identify one version of a file; every save replaces it, changing all three."""
        return (info.st_ino, info.st_size, info.st_mtime_ns)

    def _divert_if_changed_elsewhere(self):
        """
        Continue in a new session if another process wrote the history file.

        Each save rewrites the whole file, so with the same conversation open in
        two terminals every save would erase the other one's messages. Costs one
        `stat` per save.
        """
        try:
            info = os.stat(self.history_file)
        except FileNotFoundError:
            return
        if not stat.S_ISREG(info.st_mode) or self._file_signature(info) == self._disk_signature:
            return

        # Always a session, whatever file this was, so /session can reopen it
        diverted = sessions.unused_session_path(self.history_file.stem)
        diverted.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        print(
            f"Warning: {self.history_file} was changed by another ChatSystem; "
            f"this conversation continues as session '{diverted.stem}' ({diverted})"
        )
        self.history_file = diverted
        self.diverted_session = diverted.stem
        self._disk_signature = None

    def settle_history_file(self):
        """
        Move to a new session now if another process has taken the history file.

        For callers about to reopen the file: what is on disk may no longer be
        this conversation, even though nothing has been saved since.
        """
        before = self.history_file
        self._divert_if_changed_elsewhere()
        if self.history_file != before:
            self._save_history()

    def _record_own_write(self):
        """
        Note the version just saved, for every manager in this process.

        Rebuilding an engine (/agent, /session) puts a second manager on the same
        file. One that was up to date with the version this save replaced must not
        mistake the save for another terminal's.
        """
        replaced = self._disk_signature
        written = self._file_signature(os.stat(self.history_file))
        for manager in list(ConversationManager._instances):
            if manager.history_file == self.history_file and manager._disk_signature == replaced:
                manager._disk_signature = written
        self._disk_signature = written

    def _load_history(self):
        """
        Loads the conversation history from the JSON file.

        This method reads the file specified by `self.history_file`, parses
        the JSON content, and populates the `self.messages` list using optimized
        bulk validation. Any exceptions during the loading process are caught
        and printed as warnings, and the unusable file is moved aside so the
        next save cannot overwrite it.
        """
        try:
            # utf-8-sig: accept the BOM Windows editors add when saving the file
            with open(self.history_file, "r", encoding="utf-8-sig") as f:
                self._disk_signature = self._file_signature(os.fstat(f.fileno()))
                raw_text = f.read()

            history_data = json.loads(raw_text) if raw_text.strip() else None
            if not history_data:
                return
            if not isinstance(history_data, dict) or "messages" not in history_data:
                raise ValueError("not a conversation history file")

            raw_messages = history_data["messages"]
            if not raw_messages:
                return

            # Bolt: Optimize history loading using bulk validation
            # TypeAdapter.validate_python is significantly faster than manual loop with Message(**data)
            adapter = TypeAdapter(List[Message])
            new_messages = _repair_tool_sequence(adapter.validate_python(raw_messages))

            # Bolt: Use extend to preserve existing additive behavior
            self.messages.extend(new_messages)

            # Bolt: Rebuild state and caches in a single optimized pass
            self._total_tokens = 0
            self._role_counts = collections.defaultdict(int)
            self._cached_openai_messages = []

            for msg in self.messages:
                self._total_tokens += msg.get_token_count(self.encoding)
                self._role_counts[msg.role] += 1
                self._cached_openai_messages.append(msg.to_openai_format())

            # Bolt: Optimize dumped cache by reusing raw loaded data for the new part
            # This avoids redundant model_dump calls on the entire history
            # Dump the validated Message objects (not the raw dicts) for the
            # loaded slice, so the cached-dump token counts match what
            # get_token_count just computed rather than whatever was on disk.
            existing_count = len(self.messages) - len(new_messages)
            existing_dumped = [msg.model_dump(mode='json') for msg in self.messages[:existing_count]]
            self._cached_dumped_messages = existing_dumped + [
                msg.model_dump(mode='json') for msg in new_messages
            ]

        except Exception as e:
            print(f"Warning: Could not load history: {e}")
            self._set_aside_unloadable_history()

    def _set_aside_unloadable_history(self):
        """Move a history file that failed to load out of the way of future saves."""
        # The real file, so that a symlink stays in place for the next save
        source = Path(os.path.realpath(self.history_file))
        if not source.is_file():
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup = source.with_name(f"{source.name}.corrupt-{stamp}")
        try:
            with contextlib.suppress(OSError):
                os.chmod(source, 0o600)
            os.rename(source, backup)
            print(f"Warning: The original file was kept as {backup}")
        except OSError as e:
            # Never overwrite what could not be set aside.
            self.auto_save = False
            self._needs_save = False
            print(f"Warning: Could not set {self.history_file} aside ({e}); this chat will not be saved")

    # Export format implied by the file name when none is given
    _EXPORT_FORMATS = {".md": "markdown", ".markdown": "markdown", ".txt": "text"}

    def export_conversation(self, filepath: str, format: Optional[str] = None):
        """
        Exports the current conversation to a file.

        Args:
            filepath (str): The path to the file where the conversation will be
                exported. A leading "~" is expanded.
            format (Optional[str], optional): "json" (complete, one object per
                message), "text" or "markdown" (readable transcripts). Defaults
                to what the file extension implies: .md, .txt, otherwise JSON.

        Raises:
            ValueError: If an unsupported format is specified.
        """
        filepath = os.path.expanduser(filepath)
        if format is None:
            format = self._EXPORT_FORMATS.get(Path(filepath).suffix.lower(), "json")

        # Exports carry the same conversation content as the history file, so
        # create them 0600 too rather than at the umask default.
        if format == "json":
            if self._cached_dumped_messages is None:
                self._cached_dumped_messages = [
                    msg.model_dump(mode='json') for msg in self.messages
                ]
            with self._open_private_write(filepath) as f:
                json.dump(
                    self._cached_dumped_messages,
                    f,
                    indent=2,
                )
        elif format == "text":
            with self._open_private_write(filepath) as f:
                for msg in self.messages:
                    f.write(f"[{msg.role.upper()}] {msg.timestamp}\n")
                    f.write(f"{msg.to_text()}\n\n")
        elif format == "markdown":
            text = self._render_markdown()  # before the target file is emptied
            with self._open_private_write(filepath) as f:
                f.write(text)
        else:
            raise ValueError(f"Unsupported format: {format}")

    def _render_markdown(self) -> str:
        """Render the dialogue as Markdown, leaving out system prompts and personas."""
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        parts = [f"# Conversation\n\nModel: {self.model}. Exported {now}."]
        for msg in self.messages:
            if msg.role == "system":
                header, _, summary = (msg.content or "").partition("\n")
                if header.startswith(SUMMARY_MESSAGE_PREFIX):
                    parts.append(f"## Earlier messages (summary)\n\n{summary}")
                continue
            if msg.role == "tool":
                parts.append(f"**Result of `{msg.name or 'tool'}`**\n\n{self._fenced(msg.content)}")
                continue
            when = msg.timestamp.astimezone().strftime("%Y-%m-%d %H:%M")
            speaker = "You" if msg.role == "user" else "Assistant"
            parts.append(f"## {speaker} ({when})")
            if msg.content:
                parts.append(msg.content)
            for tool_call in msg.tool_calls or []:
                function = tool_call.get("function") or {}
                parts.append(f"**Used `{function.get('name')}`**\n\n{self._fenced(function.get('arguments'))}")
        return "\n\n".join(parts) + "\n"

    @staticmethod
    def _fenced(text: Optional[str]) -> str:
        """Put text in a code block, indenting JSON, with a fence it cannot close early."""
        text = text or ""
        language = ""
        with contextlib.suppress(ValueError):
            text = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
            language = "json"
        longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
        fence = "`" * max(3, longest + 1)
        return f"{fence}{language}\n{text}\n{fence}"

    @staticmethod
    def _open_private_write(filepath: str):
        """Open a file for writing with owner-only (0600) permissions."""
        fd = os.open(filepath, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        # That mode only applies to a new file; tighten an existing one as well
        # (regular files only: exporting to /dev/stdout must not touch the device).
        if stat.S_ISREG(os.fstat(fd).st_mode):
            try:
                os.chmod(fd if os.chmod in os.supports_fd else filepath, 0o600)
            except OSError as e:
                print(f"Warning: Could not make {filepath} private: {e}")
        # backslashreplace: undecodable terminal input is stored as lone
        # surrogates, which strict UTF-8 refuses to write.
        return os.fdopen(fd, "w", encoding="utf-8", errors="backslashreplace")

    def get_summary(self) -> Dict[str, Any]:
        """
        Generates a summary of the conversation statistics.

        This summary includes the total number of messages, a breakdown of
        messages by role, context window usage, and the start and end times
        of the conversation.

        Returns:
            Dict[str, Any]: A dictionary containing the summary statistics.
        """
        if self._cached_summary is not None:
            return self._cached_summary.copy()

        self._cached_summary = {
            "total_messages": len(self.messages),
            "messages_by_role": dict(self._role_counts),
            "context_usage": self.get_context_window_usage(),
            "started_at": self.messages[0].timestamp if self.messages else None,
            "last_message_at": self.messages[-1].timestamp if self.messages else None,
        }
        return self._cached_summary.copy()

    @contextlib.contextmanager
    def batch_saves(self):
        """
        Context manager to batch multiple history saves into a single write.

        This is useful when adding multiple messages in a row (e.g., during tool calls)
        to avoid redundant disk I/O.
        """
        self._batch_save_count += 1
        try:
            yield
        finally:
            self._batch_save_count -= 1
            if self._batch_save_count == 0 and self._needs_save:
                self._save_history()

    def _choose_keep_count(self, other_messages: List[Message], keep_fraction: float, fixed_tokens: int) -> int:
        """
        How many of the newest messages summarization should keep verbatim.

        Counts tokens rather than messages: one huge tool result among the recent
        messages can hold most of the context by itself. The kept slice never
        starts on a tool response, because the API rejects one without the
        assistant(tool_calls) message that owns it.
        """
        budget = keep_fraction * self.count_tokens(other_messages)
        keep = 0
        for msg in reversed(other_messages):
            budget -= msg.get_token_count(self.encoding)
            if budget < 0:
                break
            keep += 1
        while keep and other_messages[-keep].role == "tool":
            keep -= 1
        if keep:
            return keep

        # Even the newest message (with the tool call that owns it) is over
        # budget. Keep it anyway, unless it cannot fit the window at all.
        keep = 1
        while keep < len(other_messages) and other_messages[-keep].role == "tool":
            keep += 1
        newest_tokens = self.count_tokens(other_messages[-keep:])
        return keep if fixed_tokens + newest_tokens < self.max_tokens else 0

    def summarize_conversation(self, chat_engine: Optional['ChatEngine'] = None, target_ratio: float = 0.5) -> Optional[str]:
        """
        Summarize the conversation to reduce token usage.

        This method uses an LLM to create a concise summary of the conversation
        history, replacing older messages with a summary while keeping recent
        messages intact. The summary is rolling: any prior summary message is
        folded into the new one, so at most one summary message exists after
        any summarize call. The replacement is only committed if it is strictly
        smaller than the current history.

        Args:
            chat_engine: Optional ChatEngine to use for summarization.
                If None, creates a summary without LLM (structural only).
            target_ratio (float): Share of the conversation's tokens to keep
                verbatim (0.0 to 1.0), newest messages first; the rest is
                summarized. Default 0.5 means compress to ~50% of current size.

        Returns:
            Optional[str]: The summary text that was created, or None if
                nothing was compressed (conversation too short, empty
                compression window, or candidate history not smaller).
        """
        if not self.messages:
            return None

        # Keep real system prompts/personas untouched. Prior rolling summaries
        # are system messages too, but are pulled out and folded into the new
        # summary so at most one summary message exists afterwards.
        system_messages = []
        prior_summaries = []
        for m in self.messages:
            if m.role != "system":
                continue
            if m.content is not None and m.content.startswith(SUMMARY_MESSAGE_PREFIX):
                prior_summaries.append(m)
            else:
                system_messages.append(m)
        other_messages = [m for m in self.messages if m.role != "system"]

        if len(other_messages) < 5 and self._total_tokens < self.max_tokens:
            # Too few messages to summarize meaningfully
            return None

        # Determine split point: the newest messages stay verbatim, the older
        # remainder is compressed into a summary.
        keep_fraction = min(0.9, max(0.1, target_ratio))
        split = len(other_messages) - self._choose_keep_count(
            other_messages, keep_fraction, self.count_tokens(system_messages)
        )
        if split <= 0:
            # Nothing left to summarize
            return None
        messages_to_summarize = prior_summaries + other_messages[:split]
        messages_to_keep = other_messages[split:]

        if chat_engine:
            # Use LLM to create intelligent summary
            summary_text = self._llm_summarize(chat_engine, messages_to_summarize)
            if re.fullmatch(r"\s*(\[[^\]]*\]\s*)?", summary_text):
                # Blank, or only a bracketed notice such as "[No reply: ...]":
                # never trade real messages for that.
                return None
        else:
            # Create structural summary without LLM
            summary_text = self._structural_summarize(messages_to_summarize)

        # Count the messages earlier rounds folded in, not their summary itself
        compressed = len(messages_to_summarize) - len(prior_summaries)
        for m in prior_summaries:
            match = _SUMMARY_COUNT_RE.match(m.content or "")
            compressed += int(match.group(1)) if match else 0

        # Create summary message (the sole place the summary header is generated)
        summary_message = Message(
            role="system",
            content=f"{SUMMARY_MESSAGE_PREFIX} {compressed} messages compressed]\n{summary_text}"
        )

        # Commit only if strictly smaller: LLM/structural output can be larger
        # than what it replaces, and committing that would grow the history.
        candidate = system_messages + [summary_message] + messages_to_keep
        if self.count_tokens(candidate) >= self._total_tokens:
            return None

        # Replace messages with summary + kept messages
        self.messages = candidate
        self._reset_state()

        if self.auto_save:
            self._save_history()

        return summary_text

    @contextlib.contextmanager
    def _detached_history(self):
        """
        Swap in an empty, unsaved history and restore the real one on exit.

        Lets an internal LLM request go through `ChatEngine.chat()` without its
        prompt and reply, or a failure halfway, ending up in the conversation.
        """
        saved = {
            name: getattr(self, name) for name in (
                "messages", "auto_save", "auto_summarize_enabled",
                "_total_tokens", "_role_counts", "_cached_openai_messages",
                "_cached_openai_messages_no_system", "_cached_dumped_messages",
                "_cached_summary",
            )
        }
        self.messages = []
        self.auto_save = False
        self.auto_summarize_enabled = False
        self._reset_state()
        try:
            yield
        finally:
            for name, value in saved.items():
                setattr(self, name, value)

    def _llm_summarize(self, chat_engine: 'ChatEngine', messages: List[Message]) -> str:
        """
        Use LLM to create an intelligent summary of messages.

        Args:
            chat_engine: ChatEngine to use for summarization
            messages: Messages to summarize

        Returns:
            Summary text
        """
        # Build conversation text
        conversation_text = []
        for msg in messages:
            role_label = msg.role.upper()
            content = msg.to_text()
            if msg.role != "system":
                # System messages here are prior summaries, already size-capped
                content = content[:MAX_SUMMARY_CHARS]
            conversation_text.append(f"[{role_label}] {content}")

        # Create summarization prompt
        prompt = f"""Summarize the following conversation concisely, preserving key information, decisions, and context:

{chr(10).join(conversation_text)}

Provide a concise summary in 3-5 short paragraphs (at most {MAX_SUMMARY_CHARS} characters) that captures:
1. Main topics discussed
2. Key decisions or conclusions
3. Important facts or data mentioned
4. Any ongoing tasks or action items"""

        # Get summary from LLM, keeping this internal exchange out of the history.
        # Tools are withheld: text being summarized must not trigger actions.
        conversation = getattr(chat_engine, "conversation", None)
        if not isinstance(conversation, ConversationManager):
            conversation = self
        tools = getattr(chat_engine, "tools", [])
        chat_engine.tools = []
        try:
            with conversation._detached_history():
                response = "".join(chat_engine.chat(prompt))
        finally:
            chat_engine.tools = tools

        if len(response) > MAX_SUMMARY_CHARS:
            # Cut the middle: the prompt asks for ongoing tasks at the end
            half = (MAX_SUMMARY_CHARS - 5) // 2
            response = f"{response[:half]}\n...\n{response[-half:]}"
        return response

    def _structural_summarize(self, messages: List[Message]) -> str:
        """
        Create a structural summary without using LLM.

        Args:
            messages: Messages to summarize

        Returns:
            Summary text
        """
        # The only system messages passed in are prior rolling summaries
        prior_summaries = [m for m in messages if m.role == "system"]
        messages = [m for m in messages if m.role != "system"]

        summary_lines = []
        summary_lines.append(f"Summarized {len(messages)} messages:")

        # Count by role
        role_counts: Dict[str, int] = {}
        for msg in messages:
            role_counts[msg.role] = role_counts.get(msg.role, 0) + 1

        summary_lines.append(f"  - User messages: {role_counts.get('user', 0)}")
        summary_lines.append(f"  - Assistant messages: {role_counts.get('assistant', 0)}")
        summary_lines.append(f"  - Tool messages: {role_counts.get('tool', 0)}")

        # Include first and last message snippets
        if messages:
            first_msg = messages[0]
            last_msg = messages[-1]

            if first_msg.content:
                summary_lines.append(f"\nFirst message: {first_msg.content[:200]}...")
            if last_msg.content:
                summary_lines.append(f"Last message: {last_msg.content[:200]}...")

        # Keep what the model wrote untouched, and earlier notes below the new
        # ones, so that running out of room drops the oldest notes first.
        written = []
        for prior in prior_summaries:
            body = (prior.content or "").partition("\n")[2]
            text, _, notes = body.partition(_NOTES_HEADER)
            if text.strip():
                written.append(text.strip())
            if notes.strip():
                summary_lines.append(f"\n{notes.strip()}")

        notes = "\n".join(summary_lines)[:MAX_NOTES_CHARS]
        return "\n\n".join(written + [f"{_NOTES_HEADER}\n{notes}"])

    def auto_summarize_if_needed(self, chat_engine: Optional['ChatEngine'] = None, threshold: float = 0.85) -> bool:
        """
        Automatically summarize conversation if token usage exceeds threshold.

        Args:
            chat_engine: Optional ChatEngine for LLM-based summarization
            threshold (float): Token usage threshold (0.0 to 1.0) to trigger summarization.
                Default 0.85 means summarize at 85% capacity.

        Returns:
            bool: True if a summary was committed, False otherwise
        """
        usage = self.get_context_window_usage()

        # Avoid division by zero
        if usage["max_tokens"] == 0:
            return False

        usage_ratio = usage["total_tokens"] / usage["max_tokens"]

        if usage_ratio >= threshold:
            # Trigger summarization; None means nothing was compressed
            summary = self.summarize_conversation(
                chat_engine=chat_engine, target_ratio=self.summarize_target_ratio
            )
            return summary is not None

        return False

    def maybe_auto_summarize(self, chat_engine: Optional['ChatEngine'] = None) -> bool:
        """
        Auto-summarize using this manager's configured settings.

        Honors ``auto_summarize_enabled`` and ``summarize_threshold`` from config.
        Defaults to a structural (non-LLM) summary so it is cheap and
        recursion-free when called inside the live chat loop; pass ``chat_engine``
        for an LLM-based summary (used by the explicit ``/summarize`` command).

        Returns:
            bool: True if summarization was performed.
        """
        if not self.auto_summarize_enabled:
            return False
        return self.auto_summarize_if_needed(
            chat_engine=chat_engine, threshold=self.summarize_threshold
        )
