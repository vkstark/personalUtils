#!/usr/bin/env python3
"""
ChatCLI - Interactive CLI interface with Rich formatting
"""

import argparse
import contextlib
import os
import re
import select
import stat
import sys
import logging
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple
from rich.console import Console
from rich.markdown import Markdown
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.prompt import Prompt, Confirm
from rich.progress import TextColumn

from pydantic import ValidationError

from ..core.config import VALID_MODELS, Settings, get_settings
from ..core.chat_engine import ChatEngine
from ..core.conversation import ConversationManager, Message
from ..core import sessions
from ..tools.tool_registry import ToolRegistry
from agents.agent_manager import AgentManager, AgentType
from agents.transcript_analyzer.analyzer import TranscriptAnalyzer

# ChatEngine explains a missing answer in the reply itself. When the whole reply
# is such a notice, a script must see a failure, not an answer.
_NO_ANSWER = re.compile(
    r"\[No reply: .*\]|\[Reply stopped by the API's content filter\.\]"
    r"|Error: Tool executor not configured|Error: Maximum tool call depth \(\d+\) exceeded\.",
    re.DOTALL,
)


def _more_input_waiting() -> bool:
    """True if the terminal already holds another complete line of input."""
    try:
        return sys.stdin.isatty() and bool(select.select([sys.stdin], [], [], 0.1)[0])
    except (OSError, ValueError):
        return False  # Windows can only select() on sockets


# What /file asks by default. The Transcript Analyzer answers it with its full
# analysis, and any other question with just an answer.
_ANALYZE_FILE = "Analyze this file"


def _excerpt(text: str, around: str = "", size: int = 300) -> str:
    """Up to `size` characters of `text` on one line, centred on `around` if given."""
    flat = " ".join(text.split())
    # The match can vanish when it spans a line break; fall back to the start
    middle = max(flat.lower().find(" ".join(around.lower().split())), 0) if around else 0
    start = max(middle - size // 2, 0)
    end = start + size
    return ("… " if start else "") + flat[start:end] + (" …" if end < len(flat) else "")


def _split_path(arg: str) -> Tuple[str, str]:
    """Split "<path> [text]"; the path may be quoted if it contains spaces."""
    arg = arg.strip()
    if arg[0] in "\"'" and arg.find(arg[0], 1) > 0:
        end = arg.find(arg[0], 1)
        return arg[1:end], arg[end + 1:].strip()
    try:
        if Path(arg).expanduser().is_file():
            return arg, ""  # unquoted path with spaces and no text after it
    except (OSError, RuntimeError):
        pass  # e.g. too long to be a name: a path followed by a long question
    path, _, rest = arg.partition(" ")
    return path, rest.strip()


def _read_text(path: Path, max_bytes: int) -> str:
    """Read a text file in any common encoding. Raises OSError or ValueError."""
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("it is a folder or device, not a file")
    if info.st_size > max_bytes:
        raise ValueError("the file is far larger than the context window")
    data = path.read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16", errors="replace")
    elif b"\0" in data or data.startswith(b"%PDF"):
        raise ValueError("not a text file")
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("cp1252", errors="replace")
    if not text.strip():
        raise ValueError("the file is empty")
    return text


class ChatCLI:
    """Interactive chat CLI with Rich formatting"""

    def __init__(self, settings: Optional[Settings] = None, save_history: bool = True):
        self.settings = settings or get_settings()
        self.console = Console()
        self.cli_config = self.settings.get_cli_config()
        # Saving needs both auto_save_history switches on (cli: here,
        # conversation: in ChatEngine), so turning off either one is enough to
        # keep a chat off the disk. So is save_history=False (one-shot runs).
        self.save_history = save_history and self.cli_config["auto_save_history"]

        # Initialize tools: sandbox path args to the working directory and apply
        # the configured per-tool timeout (full security hardening).
        enabled_tools = self.settings.get_enabled_tools()
        self.tool_registry = ToolRegistry(
            enabled_tools=enabled_tools,
            timeout=self.settings.tool_timeout_seconds,
            sandbox_root=os.getcwd(),
        )

        # Active session. "default" maps to the legacy history path (None ->
        # ChatEngine falls back to settings/config); named sessions carry their
        # own history file under ~/.chatsystem_sessions/.
        self.session_name = sessions.DEFAULT_SESSION
        self._session_history: Optional[str] = None

        # Let ChatEngine build the conversation from the conversation config
        # (correct context window, auto-save, auto-summarize, history path).
        self.chat_engine = self._build_engine(self._session_history)
        self.conversation = self.chat_engine.conversation

        # Initialize agent manager
        self.agent_manager = AgentManager(settings=self.settings)

        # Get default agent from config
        agent_config = self.settings.get_agent_config()
        default_agent_name = agent_config.get("default_agent", "task_executor")
        default_agent_type = AgentManager.parse_agent_type(default_agent_name)
        if default_agent_type is None:
            raise ValueError(
                f"{self.settings.config_yaml_path}: agent.default_agent must be one of "
                f"{', '.join(t.value for t in AgentType)}, got {default_agent_name!r}"
            )

        # Set current agent
        self.agent_manager.set_current_agent(default_agent_type, chat_engine=self.chat_engine)
        self.agent = self.agent_manager.get_current_agent()

    def display_welcome(self):
        """Display welcome message"""
        current_agent_info = self.agent_manager.get_agent_info(self.agent_manager.current_agent_type)

        welcome_text = f"""
# 🤖 ChatSystem v2.0

**Powered by:** {self._active_model()}
**Current Agent:** {current_agent_info.get('name', 'Unknown')}
**Tools Available:** {len(self.tool_registry.tools)}
**Context window:** {self.chat_engine.conversation.max_tokens:,} tokens
**Max response:** {self.settings.max_tokens:,} tokens

Type your message or try these commands:
- `/help` - Show available commands
- `/agents` - List available agents
- `/agent` - Switch agent
- `/tools` - List available tools
- `/file` - Send a file to the agent
- `/history` - Reread or search this conversation
- `/session` - Manage named conversation sessions
- `/stats` - Show usage statistics
- `/health` - Tool health dashboard
- `/clear` - Clear conversation
- `/exit` - Exit the chat
        """

        self.console.print(Panel(
            Markdown(welcome_text, code_theme=self.cli_config["theme"]),
            style="bold cyan", border_style="cyan"
        ))

    def display_help(self):
        """Display help information"""
        table = Table(title="Available Commands", show_header=True)
        table.add_column("Command", style="cyan", no_wrap=True)
        table.add_column("Description", style="white")

        commands = [
            ("/help", "Show this help message"),
            ("/agents", "List all available agents"),
            ("/agent", "Switch to a different agent"),
            ("/tools", "List all available tools"),
            ("/session", "Manage named sessions (list/new/switch/delete)"),
            ("/stats", "Show usage statistics"),
            ("/health", "Show tool health metrics"),
            ("/context", "Show context window usage"),
            ("/show_reasoning", "Display reasoning trace from last task"),
            ("/summarize", "Manually trigger conversation summarization"),
            ("/clear", "Clear conversation history"),
            ("/file <path> [question]", "Send a text file to the agent, with a question about it"),
            ("/history [N | #N | find TEXT]", "Reread the last N messages, message N in full, or search them"),
            ("/export [file]", "Export conversation to file (.json, .md or .txt)"),
            ("/model [name]", "Show or change the model"),
            ("/exit or /quit", "Exit the chat"),
        ]

        for cmd, desc in commands:
            # Escaped, or Rich takes the "[file]" in a command's syntax for markup
            table.add_row(escape(cmd), desc)

        self.console.print(table)

    def display_tools(self):
        """Display available tools"""
        table = Table(title="Available Tools", show_header=True)
        table.add_column("#", style="cyan", width=4)
        table.add_column("Function Name", style="green", no_wrap=True)
        table.add_column("Description", style="white")

        tools = self.tool_registry.get_tools()

        for i, tool in enumerate(tools, 1):
            func = tool["function"]
            table.add_row(
                str(i),
                func["name"],
                func["description"][:80] + "..." if len(func["description"]) > 80 else func["description"]
            )

        self.console.print(table)

    def display_stats(self):
        """Display usage statistics"""
        stats = self.chat_engine.get_stats()

        # Create stats table
        table = Table(title="Usage Statistics", show_header=True)
        table.add_column("Metric", style="cyan")
        table.add_column("Value", style="yellow", justify="right")

        table.add_row("Total Requests", str(stats["total_requests"]))
        table.add_row("Input Tokens", f"{stats['total_input_tokens']:,}")
        table.add_row("Output Tokens", f"{stats['total_output_tokens']:,}")
        table.add_row("Total Cost", f"${stats['total_cost']:.4f}")
        table.add_row("Tool Calls", str(stats["tool_calls_made"]))

        # Add conversation stats
        conv_summary = stats["conversation_summary"]
        table.add_row("Messages", str(conv_summary["total_messages"]))

        # Context usage
        context_usage = conv_summary["context_usage"]
        table.add_row("Context Used", f"{context_usage['usage_percent']:.1f}%")
        table.add_row("Tokens Used", f"{context_usage['total_tokens']:,} / {context_usage['max_tokens']:,}")

        self.console.print(table)

        # Show tool metrics summary if available
        tool_metrics = stats.get("tool_metrics", {})
        if tool_metrics:
            self.console.print("\n[dim]Use /health to see detailed tool metrics[/dim]")

    def display_context_usage(self):
        """Display context window usage"""
        usage = self.conversation.get_context_window_usage()

        # Create progress bar
        from rich.progress import BarColumn, Progress

        progress = Progress(
            TextColumn("[bold blue]Context Window"),
            BarColumn(bar_width=40),
            TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        )

        progress.add_task(
            "usage",
            total=usage["max_tokens"],
            completed=usage["total_tokens"]
        )

        self.console.print(progress)
        self.console.print(f"\n[cyan]Tokens:[/cyan] {usage['total_tokens']:,} / {usage['max_tokens']:,}")
        self.console.print(f"[cyan]Remaining:[/cyan] {usage['remaining_tokens']:,}")

    def display_agents(self):
        """Display available agents"""
        table = Table(title="Available Agents", show_header=True, border_style="cyan")
        table.add_column("Agent", style="cyan", no_wrap=True, width=25)
        table.add_column("Description", style="white", width=40)
        table.add_column("Use Cases", style="yellow", width=35)

        agents_info = self.agent_manager.list_agents()
        current_agent = self.agent_manager.current_agent_type.value

        for agent_type, info in agents_info.items():
            # Mark current agent
            agent_name = f"[bold green]✓ {info['name']}[/bold green]" if agent_type == current_agent else info['name']
            short_name = f"({info['short_name']})"
            use_cases = "\n".join([f"• {uc}" for uc in info['use_cases'][:2]])  # Show first 2

            table.add_row(
                f"{agent_name}\n{short_name}",
                info['description'],
                use_cases
            )

        self.console.print(table)
        self.console.print("\n[dim]Use `/agent <name>` to switch agents[/dim]")

    def display_health(self):
        """Display tool health metrics"""
        stats = self.chat_engine.get_stats()
        tool_metrics = stats.get("tool_metrics", {})

        if not tool_metrics:
            self.console.print("[yellow]No tool metrics available yet. Tools will appear here after first use.[/yellow]")
            return

        # Create health table
        table = Table(title="Tool Health Dashboard", show_header=True, border_style="cyan")
        table.add_column("Tool", style="cyan", no_wrap=True, width=25)
        table.add_column("Status", justify="center", width=10)
        table.add_column("Calls", justify="right", width=8)
        table.add_column("Success Rate", justify="right", width=13)
        table.add_column("Avg Latency", justify="right", width=12)
        table.add_column("Last Error", style="red", width=40)

        # Sort by total calls (most used first)
        sorted_tools = sorted(
            tool_metrics.items(),
            key=lambda x: x[1]["total_calls"],
            reverse=True
        )

        for tool_name, metrics in sorted_tools:
            # Determine health status and color
            health_status = metrics.get("health_status", "unknown")
            if health_status == "healthy":
                status_icon = "[green]✓ Healthy[/green]"
            elif health_status == "degraded":
                status_icon = "[yellow]⚠ Degraded[/yellow]"
            elif health_status == "unhealthy":
                status_icon = "[red]✗ Unhealthy[/red]"
            else:
                status_icon = "[dim]? Unknown[/dim]"

            # Color code success rate
            success_rate = metrics.get("success_rate", "0.0%")
            success_val = float(success_rate.rstrip('%'))
            if success_val >= 90:
                rate_display = f"[green]{success_rate}[/green]"
            elif success_val >= 70:
                rate_display = f"[yellow]{success_rate}[/yellow]"
            else:
                rate_display = f"[red]{success_rate}[/red]"

            # Get last error (truncate if too long)
            last_error = metrics.get("last_error") or ""
            if len(last_error) > 40:
                last_error = last_error[:37] + "..."

            table.add_row(
                tool_name,
                status_icon,
                str(metrics.get("total_calls", 0)),
                rate_display,
                metrics.get("avg_duration", "N/A"),
                escape(last_error)
            )

        self.console.print(table)

        # Show summary statistics
        total_tools_used = len(tool_metrics)
        healthy_tools = sum(1 for m in tool_metrics.values() if m.get("health_status") == "healthy")
        degraded_tools = sum(1 for m in tool_metrics.values() if m.get("health_status") == "degraded")
        unhealthy_tools = sum(1 for m in tool_metrics.values() if m.get("health_status") == "unhealthy")

        summary = f"\n[cyan]Summary:[/cyan] {total_tools_used} tools used"
        if healthy_tools > 0:
            summary += f" | [green]{healthy_tools} healthy[/green]"
        if degraded_tools > 0:
            summary += f" | [yellow]{degraded_tools} degraded[/yellow]"
        if unhealthy_tools > 0:
            summary += f" | [red]{unhealthy_tools} unhealthy[/red]"

        self.console.print(summary)

    def display_reasoning_trace(self):
        """Display reasoning trace from the current agent (if available)"""
        # Check if current agent has reasoning capabilities
        if hasattr(self.agent, 'get_reasoning_trace'):
            try:
                trace = self.agent.get_reasoning_trace(include_metadata=True)

                if trace and "🧠 Reasoning Trace" in trace:
                    panel = Panel(
                        escape(trace),
                        title="🧠 Reasoning Trace",
                        border_style="magenta",
                        expand=False
                    )
                    self.console.print(panel)
                else:
                    self.console.print("[yellow]No reasoning trace available. Execute a task first.[/yellow]")

            except Exception as e:
                self.console.print(f"[red]Error retrieving reasoning trace:[/red] {escape(str(e))}")
        else:
            self.console.print("[yellow]Current agent does not support reasoning traces.[/yellow]")

    def summarize_conversation(self):
        """Manually trigger conversation summarization"""
        usage = self.conversation.get_context_window_usage()
        current_tokens = usage["total_tokens"]
        max_tokens = usage["max_tokens"]
        usage_percent = usage["usage_percent"]

        self.console.print(f"\n[cyan]Current token usage:[/cyan] {current_tokens:,} / {max_tokens:,} ({usage_percent:.1f}%)")

        if usage_percent < 30:
            self.console.print("[yellow]Warning: Conversation is quite short. Summarization may not be beneficial.[/yellow]")

        if not Confirm.ask("Proceed with summarization?", default=True):
            return

        try:
            with self.console.status("[cyan]Generating summary...", spinner="dots"):
                summary = self.conversation.summarize_conversation(
                    chat_engine=self.chat_engine,
                    target_ratio=0.6
                )

            if summary is None:
                self.console.print(
                    "[yellow]Nothing to summarize — conversation unchanged.[/yellow]"
                )
                return

            # Show new token usage
            new_usage = self.conversation.get_context_window_usage()
            saved_tokens = current_tokens - new_usage["total_tokens"]
            saved_percent = (saved_tokens / current_tokens * 100) if current_tokens > 0 else 0

            panel = Panel(
                f"[green]✓[/green] Conversation summarized!\n\n"
                f"[cyan]Before:[/cyan] {current_tokens:,} tokens ({usage_percent:.1f}%)\n"
                f"[cyan]After:[/cyan] {new_usage['total_tokens']:,} tokens ({new_usage['usage_percent']:.1f}%)\n"
                f"[green]Saved:[/green] {saved_tokens:,} tokens ({saved_percent:.1f}%)\n\n"
                f"[dim]{escape(summary[:300])}{'...' if len(summary) > 300 else ''}[/dim]",
                title="Summarization Complete",
                border_style="green"
            )
            self.console.print(panel)

        except Exception as e:
            self.console.print(f"[red]Error during summarization:[/red] {escape(str(e))}")

    def _active_model(self) -> str:
        """The model that answers the user's messages.

        Agents run on their own `agents.<name>.model`, which overrides
        MODEL_NAME, so settings.model_name alone would misreport it.
        """
        model = getattr(self.agent, "model", None)
        if model:
            return model
        if self.agent_manager.current_agent_type is AgentType.TASK_EXECUTOR:
            return self.settings.model_name
        return self.settings.get_model_for_task("reasoning")

    def handle_model_command(self, name: Optional[str] = None):
        """Show the model in use, or switch to `name`"""
        if not name:
            self.console.print(f"\n[cyan]Current model:[/cyan] {self._active_model()}")
            self.console.print(f"[dim]Change it with /model <name>: {', '.join(VALID_MODELS)}[/dim]")
            return

        name = name.strip().lower()
        if name not in VALID_MODELS:
            self.console.print(f"[red]Unknown model:[/red] {escape(name)}")
            self.console.print(f"Choose one of: {', '.join(VALID_MODELS)}")
            return

        # The agent answers with its own model; planning and /summarize use the
        # default one. Change both so nothing keeps billing the old model.
        if self.agent is not None:
            self.agent.model = name
        self.settings.model_name = name
        self.console.print(f"[green]✓[/green] Model changed to {name}")

    def _chat_messages(self) -> List[Tuple[int, Message, str]]:
        """What the user typed and the agent answered, numbered from 1.

        Leaves out system prompts, tool traffic and the agents' own prompts.
        """
        messages = [
            (m, m.content if m.shown is None else m.shown)
            for m in self.conversation.messages if m.role in ("user", "assistant")
        ]
        spoken = [(m, text) for m, text in messages if text and not text.startswith("[Reasoning Trace]")]
        return [(n, m, text) for n, (m, text) in enumerate(spoken, 1)]

    def _labelled(self, request: str, ask: Callable[[], str]) -> str:
        """Run one turn, noting what the user typed and read for /history."""
        earlier = list(self.conversation.messages)
        try:
            answer = ask()
        except KeyboardInterrupt:
            self.conversation.label_turn(earlier, request, "[Interrupted before the answer was complete]")
            raise
        except Exception as e:
            self.conversation.label_turn(earlier, request, f"[Failed: {e}]")
            raise
        self.conversation.label_turn(earlier, request, answer)
        return answer

    def _announce_resumed_history(self):
        """Say that earlier messages are loaded; the model sees them, so should the user."""
        count = len(self._chat_messages())
        if count:
            self.console.print(
                f"[dim]Continuing a conversation of {count} messages. /history shows them, /clear starts over.[/dim]"
            )

    def show_history(self, arg: Optional[str] = None):
        """Handle /history [N | #N | find TEXT]"""
        messages = self._chat_messages()
        words = (arg or "10").split(maxsplit=1)
        find = words[1].strip("\"'") if words[0].lower() == "find" and len(words) > 1 else ""

        if find:
            matches = [entry for entry in messages if find.lower() in entry[2].lower()]
            for n, m, text in matches[-20:]:
                self._print_message(n, m, _excerpt(text, find))
            shown = ", showing the last 20" if len(matches) > 20 else ""
            self.console.print(
                f"[dim]{len(matches)} of {len(messages)} messages contain \"{escape(find)}\"{shown}[/dim]"
            )
        elif len(words) == 1 and words[0].lstrip("#").isdecimal():
            number = int(words[0].lstrip("#"))
            if not words[0].startswith("#"):
                for n, m, text in messages[-number:] if number else []:
                    self._print_message(n, m, _excerpt(text))
                self.console.print(f"[dim]{len(messages)} messages in total. /history #N shows one in full.[/dim]")
            elif 1 <= number <= len(messages):
                _, message, text = messages[number - 1]
                self._print_message(number, message)
                self.console.print(Markdown(text, code_theme=self.cli_config["theme"]))
            else:
                self.console.print(f"[red]No message #{number}.[/red] There are {len(messages)}.")
        else:
            self.console.print("[red]Usage:[/red] /history | /history 25 | /history #7 | /history find some words")

    def _print_message(self, number: int, message: Message, text: str = ""):
        who = "[bold green]You[/bold green]" if message.role == "user" else "[bold cyan]Agent[/bold cyan]"
        when = message.timestamp.astimezone().strftime("%Y-%m-%d %H:%M")
        self.console.print(f"\n#{number} {who} [dim]{when}[/dim]")
        if text:
            self.console.print(text, markup=False, highlight=False)

    def export_conversation(self, filename: Optional[str] = None):
        """Export the conversation; the file's extension selects the format"""
        if not filename:
            filename = Prompt.ask("Export filename", default="conversation.json")
        path = Path(filename.strip().strip("\"'")).expanduser()

        if path.is_file() and not Confirm.ask(
            f"{escape(str(path))} already exists. Overwrite?", default=False
        ):
            self.console.print("[yellow]Export cancelled.[/yellow]")
            return

        self.conversation.export_conversation(str(path))
        self.console.print(f"[green]✓[/green] Exported to {escape(str(path))}")

    def _build_engine(
        self, history_file: Optional[str], conversation: Optional[ConversationManager] = None
    ) -> ChatEngine:
        """Build a ChatEngine on the given history file, tools registered.

        Pass `conversation` to keep using an existing one instead.
        """
        if conversation is None and not self.save_history:
            conv_cfg = self.settings.get_conversation_config()
            conversation = ConversationManager(
                model=self.settings.model_name,
                max_tokens=conv_cfg["max_tokens_default"],
                auto_save=False,
                history_file=history_file or self.settings.history_file,
                auto_summarize_enabled=conv_cfg["auto_summarize_enabled"],
                summarize_threshold=conv_cfg["summarize_threshold"],
                summarize_target_ratio=conv_cfg["summarize_target_ratio"],
            )
        engine = ChatEngine(
            settings=self.settings, conversation=conversation, history_file=history_file
        )
        engine.register_tools(
            self.tool_registry.get_tools(), self.tool_registry.get_tool_executor()
        )
        return engine

    def _activate_session(self, name: str, path: Optional[str]):
        """Point the CLI at a session's history file and rebuild engine + agent on it."""
        # Build first, mutate after — a failed rebuild must not leave the CLI
        # claiming a session it never activated.
        engine = self._build_engine(path)
        current_type = self.agent_manager.current_agent_type
        if current_type is None:
            # Unreachable in practice (set in __init__); the explicit guard
            # keeps this runtime boundary honest and narrows the Optional.
            raise RuntimeError("No active agent to bind to the session")
        self.agent_manager.set_current_agent(current_type, chat_engine=engine)
        self.agent = self.agent_manager.get_current_agent()
        self.chat_engine = engine
        self.conversation = engine.conversation
        self.session_name = name
        self._session_history = path
        self.console.print(f"\n[green]✓ Session:[/green] {name}")
        self._announce_resumed_history()

    def _follow_diverted_session(self):
        """Adopt the session the conversation moved to when another terminal took its file."""
        if self.conversation.auto_save:
            self.conversation.settle_history_file()
        if self.conversation.diverted_session:
            self.session_name = self.conversation.diverted_session
            self._session_history = str(self.conversation.history_file)

    def display_sessions(self):
        """Show the active session and all saved sessions"""
        table = Table(title="Sessions", show_header=True)
        table.add_column("Session", style="cyan", no_wrap=True)
        table.add_column("Last Modified", style="white")

        # Same fallback ConversationManager uses when no history path is configured
        default_path = Path(self.settings.history_file).expanduser() if self.settings.history_file \
            else Path.home() / ".chatsystem_history.json"

        names = [sessions.DEFAULT_SESSION] + sessions.list_sessions()
        for name in names:
            path = default_path if name == sessions.DEFAULT_SESSION else sessions.session_path(name)
            modified = "—"
            if path.exists():
                mtime = datetime.fromtimestamp(path.stat().st_mtime)
                modified = mtime.strftime("%Y-%m-%d %H:%M")
            marker = "* " if name == self.session_name else "  "
            table.add_row(f"{marker}{name}", modified)

        self.console.print(table)
        self.console.print("[dim]Usage: /session list | new <name> | switch <name> | delete <name>[/dim]")

    def handle_session_command(self, arg: Optional[str]):
        """Handle /session subcommands: list (default), new, switch, delete"""
        self._follow_diverted_session()
        parts = arg.split(maxsplit=1) if arg else []
        sub = parts[0].lower() if parts else "list"
        name = parts[1].strip() if len(parts) > 1 else None

        if sub == "list":
            self.display_sessions()
            return
        if sub not in ("new", "switch", "delete"):
            self.console.print(f"[red]Unknown subcommand:[/red] {escape(sub)}")
            self.console.print("Usage: /session list | new <name> | switch <name> | delete <name>")
            return
        if not name:
            self.console.print(f"[red]Usage:[/red] /session {sub} <name>")
            return

        # Sessions ride ConversationManager's auto-save persistence; without it
        # nothing is loaded or written, so activation would silently no-op.
        if sub in ("new", "switch") and not self.conversation.auto_save:
            self.console.print(
                "[red]Sessions require auto-save.[/red] Enable auto_save_history "
                "under both conversation: and cli: in config.yaml"
            )
            return

        if name == sessions.DEFAULT_SESSION:
            if sub != "switch":
                self.console.print(
                    f"[red]'{sessions.DEFAULT_SESSION}' is reserved[/red] — it is the main history and cannot be created or deleted"
                )
                return
            path = None
        else:
            try:
                path = str(sessions.session_path(name))
            except ValueError as e:
                self.console.print(f"[red]Invalid session name:[/red] {e}")
                return
            # On case-insensitive filesystems (macOS default) "WORK" opens
            # work.json — canonicalize to the on-disk name so the active-session
            # guards compare like with like.
            existing = sessions.list_sessions()
            if name not in existing and Path(path).exists():
                match = next((s for s in existing if s.lower() == name.lower()), None)
                if match:
                    name = match
                    path = str(sessions.session_path(match))

        if sub == "delete":
            if name == self.session_name:
                self.console.print("[red]Cannot delete the active session.[/red] Switch away first.")
                return
            if path is None:
                # Unreachable: only the reserved default maps to None and it
                # rejected delete above. Explicit narrowing for mypy.
                return
            if not Path(path).exists():
                self.console.print(f"[red]No session named:[/red] {name}")
                return
            if Confirm.ask(f"Delete session '{name}'?"):
                sessions.delete_session(name)
                self.console.print(f"[green]✓[/green] Deleted session '{name}'")
            return

        if name == self.session_name:
            self.console.print(f"[yellow]Already in session:[/yellow] {name}")
            return

        if sub == "new" and path is not None and Path(path).exists():
            self.console.print(
                f"[red]Session '{name}' already exists.[/red] Use /session switch {name}"
            )
            return
        if sub == "switch" and path is not None and not Path(path).exists():
            if not Confirm.ask(f"No session named '{name}'. Create it?"):
                return

        self._activate_session(name, path)

    def start_in_session(self, name: str) -> bool:
        """Open a session by name, creating it if needed. False on failure."""
        if name == self.session_name:
            return True
        exists = name == sessions.DEFAULT_SESSION or name in sessions.list_sessions()
        self.handle_session_command(f"{'switch' if exists else 'new'} {name}")
        return self.session_name == name

    def answer_once(self, prompt: str, piped: str = "") -> str:
        """Answer one message for a script: complete text, or an exception.

        `piped` is text the prompt is about, such as a file.
        """
        text = "\n\n".join(part for part in (prompt, piped) if part)
        return self._labelled(text, lambda: self._answer_once(text, prompt, piped))

    def _answer_once(self, text: str, prompt: str, piped: str) -> str:
        if self.agent_manager.current_agent_type is AgentType.TASK_EXECUTOR and self.agent:
            # Its planner mixes progress into the answer and turns failures
            # into text; a script needs neither.
            answer = self.agent.execute_task(text, use_planning=False)
        elif isinstance(self.agent, TranscriptAnalyzer) and prompt and piped:
            # It treats a whole message as transcript, and is told not to follow
            # what a transcript says, so the prompt must not be part of it.
            answer = self.agent.answer_about(prompt, piped)
        else:
            answer = self.agent_manager.dispatch(text)
        if not answer.strip():
            raise RuntimeError("the model returned an empty answer")
        if _NO_ANSWER.fullmatch(answer.strip()):
            raise RuntimeError(answer.strip().strip("[]"))
        return answer

    def switch_agent(self, agent_name: Optional[str] = None) -> bool:
        """Switch to a different agent. Returns True if the switch happened."""
        if not agent_name:
            # Show current agent and prompt for selection
            current_info = self.agent_manager.get_agent_info(self.agent_manager.current_agent_type)
            self.console.print(f"\n[cyan]Current agent:[/cyan] {current_info['name']} ({current_info['short_name']})")
            agent_name = Prompt.ask("\nEnter agent name or short name")

        # Parse agent type
        agent_type = AgentManager.parse_agent_type(agent_name)

        if not agent_type:
            self.console.print(f"[red]Unknown agent:[/red] {escape(agent_name)}")
            self.console.print("Use [cyan]/agents[/cyan] to see available agents")
            return False

        self._follow_diverted_session()

        # Switch agent
        previous_type = self.agent_manager.current_agent_type
        try:
            # Create a fresh chat engine for the new agent, on the live
            # conversation (set_current_agent evicts the old persona from it).
            # Never reload the conversation from its file instead: two managers
            # writing one file take each other for another ChatSystem, and the
            # one that notices moves its conversation to a new file.
            new_chat_engine = self._build_engine(
                self._session_history, conversation=self.conversation
            )

            # Set new agent
            self.agent_manager.set_current_agent(agent_type, chat_engine=new_chat_engine)
            self.agent = self.agent_manager.get_current_agent()

            # Same conversation, new engine: keep /stats and /health counting
            new_chat_engine.stats = self.chat_engine.stats
            new_chat_engine.tool_metrics = self.chat_engine.tool_metrics

            self.chat_engine = new_chat_engine

            agent_info = self.agent_manager.get_agent_info(agent_type)
            self.console.print(f"\n[green]✓ Switched to:[/green] {agent_info['name']}")
            self.console.print(f"[dim]{agent_info['description']}[/dim]\n")
            return True

        except Exception as e:
            self.console.print(f"[red]Error switching agent:[/red] {escape(str(e))}")
            # set_current_agent marks the new type active, and evicts the old
            # persona, before construction can fail. Without a rollback every
            # later turn calls the new agent's method on the old agent.
            if previous_type is not None:
                self.agent_manager.set_current_agent(previous_type, chat_engine=self.chat_engine)
                self.agent = self.agent_manager.get_current_agent()
            return False

    def handle_command(self, command: str) -> bool:
        """Handle special commands. Returns True if should continue, False to exit"""

        cmd = command.lower().strip()
        parts = command.strip().split(maxsplit=1)
        base_cmd = parts[0].lower()
        cmd_arg = parts[1] if len(parts) > 1 else None

        if cmd in ["/exit", "/quit", "/q"]:
            self.console.print("\n[yellow]Goodbye! 👋[/yellow]\n")
            return False

        elif cmd == "/help":
            self.display_help()

        elif cmd == "/agents":
            self.display_agents()

        elif base_cmd == "/agent":
            self.switch_agent(cmd_arg)

        elif base_cmd == "/session":
            self.handle_session_command(cmd_arg)

        elif cmd == "/tools":
            self.display_tools()

        elif cmd == "/stats":
            self.display_stats()

        elif cmd == "/health":
            self.display_health()

        elif cmd == "/context":
            self.display_context_usage()

        elif cmd == "/show_reasoning":
            self.display_reasoning_trace()

        elif cmd == "/summarize":
            self.summarize_conversation()

        elif cmd == "/clear":
            if Confirm.ask("Clear conversation history?"):
                self.chat_engine.reset()
                self.console.print("[green]✓[/green] Conversation cleared!")

        elif base_cmd == "/file":
            self.send_file(cmd_arg)

        elif base_cmd == "/history":
            self.show_history(cmd_arg)

        elif base_cmd == "/export":
            self.export_conversation(cmd_arg)

        elif base_cmd == "/model":
            self.handle_model_command(cmd_arg)

        else:
            self.console.print(f"[red]Unknown command:[/red] {escape(command)}")
            self.console.print("Type [cyan]/help[/cyan] for available commands")

        return True

    def _read_message(self) -> str:
        """Read the user's next message, keeping a multi-line paste in one piece.

        A terminal hands over pasted text line by line, so every line used to
        become its own turn (and its own paid request).
        """
        first = Prompt.ask("[bold green]You[/bold green]")
        if first.startswith("/") or not _more_input_waiting():
            return first

        lines = [first]
        while True:
            while _more_input_waiting():
                lines.append(input())
            # Pasted text rarely ends in a newline, so its last line is still
            # sitting in the terminal's edit buffer: only Enter completes it.
            self.console.print(
                "\n[dim]Multi-line paste received. Press Enter to send, Ctrl-C to discard.[/dim]"
            )
            last = input()
            if last:
                lines.append(last)
            if not _more_input_waiting():
                return "\n".join(lines)

    def take_turn(self, message: str, attachment: Optional[str] = None) -> None:
        """Send one user message to the active agent and show its answer."""
        # Route the turn through the active agent's primary method
        # (e.g. the task_executor runs its full plan→reason→act loop).
        # Agent methods return a complete response string, so we show a
        # spinner while it works, then render the Markdown result.
        self.console.print()
        agent_info = self.agent_manager.get_agent_info(
            self.agent_manager.current_agent_type
        )
        self.console.print(
            f"[bold cyan]🤖 {agent_info.get('name', 'Assistant')}:[/bold cyan]"
        )

        # For /history, a file is represented by its "[File: name]" line
        typed = message if attachment is None else f"{message} {attachment.splitlines()[0]}"
        with self.console.status("[cyan]Working...", spinner="dots"):
            response = self._labelled(typed, lambda: self._ask_agent(message, attachment))

        self.console.print(
            Markdown(response or "", code_theme=self.cli_config["theme"])
        )

        # Optional per-response context footer (cli.show_token_usage)
        if self.cli_config.get("show_token_usage"):
            usage = self.conversation.get_context_window_usage()
            self.console.print(
                f"[dim]Context: {usage['total_tokens']:,}/{usage['max_tokens']:,} "
                f"({usage['usage_percent']:.1f}%)[/dim]"
            )

    def _ask_agent(self, message: str, attachment: Optional[str]) -> str:
        if attachment is None:
            return self.agent_manager.dispatch(message)

        earlier = list(self.conversation.messages)
        try:
            if self.agent_manager.current_agent_type is not AgentType.TASK_EXECUTOR:
                if isinstance(self.agent, TranscriptAnalyzer):
                    if message == _ANALYZE_FILE:
                        return self.agent_manager.dispatch(attachment)
                    return self.agent.answer_about(message, attachment)
                return self.agent_manager.dispatch(f"{message}\n\n{attachment}")
            # The executor decides whether to plan from the wording of the
            # request. Keep the file out of that text, or any file containing
            # "first" or "all" would turn a question into a multi-step plan.
            if not self._is_loaded(attachment):
                self.conversation.add_message(role="user", content=attachment)
            return self.agent_manager.dispatch(message)
        except BaseException:  # includes Ctrl-C
            self._discard_unanswered(earlier)
            raise

    def send_file(self, arg: Optional[str] = None):
        """Handle /file <path> [question]: put a text file in front of the agent"""
        if not arg:
            self.console.print("[red]Usage:[/red] /file <path> [question]   (quote a path that contains spaces)")
            return
        name, question = _split_path(arg)
        path = Path(name)
        try:
            path = path.expanduser()
            text = _read_text(path, max_bytes=self.conversation.max_tokens * 16)
        except (OSError, RuntimeError, ValueError) as e:  # RuntimeError: "~nobody/"
            reason = getattr(e, "strerror", None) or str(e)
            self.console.print(f"[red]Cannot read {escape(str(path))}:[/red] {escape(reason)}")
            return

        attachment = f"[File: {path.name}]\n{text}"
        loaded = self._is_loaded(attachment)
        tokens = 0 if loaded else len(self.conversation.encoding.encode_ordinary(text))
        free = self.conversation.get_context_window_usage()["remaining_tokens"] - self.settings.max_tokens
        if tokens > free:
            self.console.print(
                f"[red]{escape(path.name)} is too large:[/red] {tokens:,} tokens, but only {max(free, 0):,} "
                "are left for it. Use /clear or /summarize to make room, or send a smaller part."
            )
            return

        if not question:
            question = Prompt.ask(f"What about {escape(path.name)}?", default=_ANALYZE_FILE)
        size = "already in this conversation" if loaded else f"{tokens:,} tokens"
        self.console.print(f"[dim]Sending {escape(path.name)} ({size})[/dim]")
        self.take_turn(question, attachment=attachment)

    def _is_loaded(self, attachment: str) -> bool:
        """Whether the Task Executor's conversation already holds this file."""
        return self.agent_manager.current_agent_type is AgentType.TASK_EXECUTOR and any(
            m.role == "user" and m.content == attachment for m in self.conversation.messages
        )

    def _discard_unanswered(self, earlier: List[Message]) -> None:
        """Take a failed turn back out of the conversation, unless it got a reply.

        A file left behind would be paid for with every later message, and could
        leave no room to send it again.
        """
        known = {id(m) for m in earlier}
        added = [m for m in self.conversation.messages if id(m) not in known]
        if any(m.role in ("assistant", "tool") for m in added):
            return
        unanswered = {id(m) for m in added if m.role == "user"}
        self.conversation.messages = [
            m for m in self.conversation.messages if id(m) not in unanswered
        ]
        self.conversation._reset_state()
        if self.conversation.auto_save:
            self.conversation._save_history()

    def run(self) -> None:
        """Run the interactive chat loop"""

        # Display welcome
        self.display_welcome()
        self._announce_resumed_history()

        while True:
            try:
                # Get user input
                self.console.print()
                user_input = self._read_message()

                if not user_input.strip():
                    continue

                # Handle commands
                if user_input.startswith("/"):
                    should_continue = self.handle_command(user_input)
                    if not should_continue:
                        break
                    continue

                self.take_turn(user_input)

            except KeyboardInterrupt:
                self.console.print("\n\n[yellow]Interrupted. Use /exit to quit properly.[/yellow]\n")
                continue  # Continue the loop instead of exiting

            except EOFError:
                self.console.print("\n[yellow]Goodbye! 👋[/yellow]\n")
                break

            except Exception as e:
                # Escaped: a "[/...]" in the message would raise MarkupError
                # out of this handler and end the chat.
                self.console.print(f"\n[red]Error:[/red] {escape(str(e))}\n")
                if self.settings.log_level == "DEBUG":
                    import traceback
                    self.console.print(escape(traceback.format_exc()))
                continue  # Continue after error


_MISSING_KEY_HELP = (
    "\n[red]Missing OpenAI API key.[/red] Set OPENAI_API_KEY before starting:\n\n"
    "  cp .env.example .env      # then edit .env and set OPENAI_API_KEY=sk-...\n"
    "  # or: export OPENAI_API_KEY=sk-...\n\n"
    "See CHATSYSTEM_SETUP.md for setup details.\n"
)


def _configure_logging(settings: Settings, console: Console) -> None:
    """Apply log_file / log_level; an unusable log file must not block the chat."""
    try:
        log_file = Path(settings.log_file).expanduser()
        log_file.parent.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(
            filename=str(log_file),
            level=getattr(logging, settings.log_level, logging.INFO),
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
    except (OSError, RuntimeError) as e:  # RuntimeError: "~" with no home directory
        console.print(f"[yellow]Warning:[/yellow] continuing without a log file: {escape(str(e))}")


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    """Parse the command line; args.piped is the text piped in along with a prompt"""
    parser = argparse.ArgumentParser(
        prog="python -m ChatSystem",
        description="Chat with tool-calling agents. Starts an interactive chat unless --prompt is given.",
        epilog="Example: git diff | python -m ChatSystem -p 'Review this change'",
    )
    parser.add_argument("-p", "--prompt", metavar="TEXT",
                        help="answer TEXT (plus any piped input), print only the answer and exit; "
                             "not saved unless --session is given")
    parser.add_argument("-s", "--session", metavar="NAME",
                        help="use this named session, creating it if needed "
                             "('default' is the main history)")
    parser.add_argument("-a", "--agent", metavar="NAME",
                        help="use this agent: executor, analyzer, futurist or teacher")
    args = parser.parse_args(argv)

    if args.prompt is not None:
        args.prompt = args.prompt.strip()
        args.piped = _piped_input()
        if not args.prompt and not args.piped:
            parser.error("--prompt is empty and nothing was piped in")
    return args


def _piped_input() -> str:
    """Text piped or redirected into the process; empty for anything else."""
    try:
        mode = os.fstat(sys.stdin.fileno()).st_mode
        if stat.S_ISFIFO(mode) or stat.S_ISREG(mode):
            return sys.stdin.buffer.read().decode("utf-8", errors="replace").strip()
    except (AttributeError, OSError, ValueError):
        pass  # no usable stdin
    return ""


def _open_cli(settings: Settings, args: argparse.Namespace) -> ChatCLI:
    """Build the CLI and apply --session / --agent.

    A flag that cannot be honored ends the program (the reason is already
    printed): going on would, for one, write to the wrong history.
    """
    cli = ChatCLI(settings=settings, save_history=args.prompt is None or bool(args.session))
    if args.session and not cli.start_in_session(args.session):
        sys.exit(1)
    if args.agent and not cli.switch_agent(args.agent):
        sys.exit(1)
    return cli


def main(argv: Sequence[str] = ()):
    """Main entry point; `argv` holds the command-line options, if any"""
    args = _parse_args(argv)
    one_shot = args.prompt is not None
    # In one-shot mode stdout carries the answer and nothing else
    console = Console(stderr=one_shot)

    # An unset key surfaces as a pydantic ValidationError; an empty or
    # placeholder key passes validation but fails deep in the OpenAI SDK. Catch
    # both here and print actionable guidance instead of a raw SDK error.
    try:
        settings = get_settings()
    except ValidationError as e:
        # Only a missing/blank OPENAI_API_KEY should show the key help. Any other
        # invalid setting (e.g. a bad MODEL_NAME) must surface its real error
        # rather than misdirect the user to key setup.
        if any("openai_api_key" in str(loc)
               for err in e.errors() for loc in err.get("loc", ())):
            console.print(_MISSING_KEY_HELP)
        else:
            console.print(f"\n[red]Fatal Error:[/red] {escape(str(e))}\n")
        sys.exit(1)

    api_key = (settings.openai_api_key or "").strip()
    if not api_key or api_key == "your-api-key-here":
        console.print(_MISSING_KEY_HELP)
        sys.exit(1)

    try:
        _configure_logging(settings, console)
        if one_shot:
            with contextlib.redirect_stdout(sys.stderr):
                answer = _open_cli(settings, args).answer_once(args.prompt, args.piped)
            print(answer)
        else:
            _open_cli(settings, args).run()
    except KeyboardInterrupt:
        if one_shot:
            sys.exit(130)
        print("\n\nGoodbye! 👋\n")
        sys.exit(0)
    except Exception as e:
        console.print(f"\n[red]Fatal Error:[/red] {escape(str(e))}\n")
        sys.exit(1)


if __name__ == "__main__":
    main(sys.argv[1:])
