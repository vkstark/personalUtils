# 🤖 ChatSystem - GPT-Powered Chat with Function Calling

A production-ready chat system powered by OpenAI's GPT models with **12 integrated utility tools** and **agentic capabilities**.

## ✨ Features

- 🎯 **OpenAI GPT-4o/GPT-4.1** integration with streaming support
- 🛠️ **12 Utility Tools** integrated as native function calling
- 🤖 **Agentic Workflows** with planning and reasoning
- 💬 **Conversation Memory** with context management
- 🎨 **Beautiful CLI** powered by Rich
- 📊 **Token Tracking** and cost calculation
- ⚙️ **Structured Outputs** with 100% schema compliance
- 💾 **Auto-save** conversation history

---

## 🚀 Quick Start

### 1. Installation

```bash
# Install dependencies
pip install -r requirements.txt

# Set up environment
cp .env.example .env
# Edit .env and add your OpenAI API key
```

### 2. Configuration

Edit `.env`:
```env
OPENAI_API_KEY=your-api-key-here
MODEL_NAME=gpt-4o
```

Edit `config.yaml` to customize tools and behavior.

### 3. Run Interactive Chat

```bash
python -m ChatSystem
python -m ChatSystem --session work --agent teacher   # start in a named session / with another agent
```

### 4. Ask from a Script

`-p` answers one prompt and exits. Piped text is added to the prompt, only the answer goes to
stdout, and the exit code is non-zero if there is no answer.

```bash
git diff | python -m ChatSystem -p "Review this change" > review.md
python -m ChatSystem -a analyzer -p "" < interview.txt                       # full analysis
python -m ChatSystem -a analyzer -p "What did Bob promise?" < interview.txt  # one question
python -m ChatSystem -s work -p "Which deadlines did I mention?"
```

Without `--session` nothing is saved and earlier chats are not sent. With it, the prompt continues
that session (`default` is the main history). `-p` reads piped input to its end, so inside a
`while read` loop give it `< /dev/null`, or the first call swallows the rest of the list.

---

## 🛠️ Integrated Tools

All **12 personalUtils** are available as function calling tools:

| # | Tool | Description |
|---|------|-------------|
| 1 | **CodeWhisper** | Analyze Python code structure, complexity, functions, classes |
| 2 | **APITester** | Test HTTP API endpoints (GET, POST, PUT, DELETE) |
| 3 | **DuplicateFinder** | Find duplicate files by hash or filename |
| 4 | **SnippetManager** | Store and retrieve code snippets with tags |
| 5 | **BulkRename** | Batch rename files with patterns/regex |
| 6 | **EnvManager** | List .env variables or compare two .env files, values hidden |
| 7 | **FileDiff** | Compare files and show differences |
| 8 | **GitStats** | Analyze git repository statistics |
| 9 | **ImportOptimizer** | Optimize Python import statements |
| 10 | **PathSketch** | Visualize a directory tree |
| 11 | **TodoExtractor** | Extract TODO/FIXME comments from code |
| 12 | **DataConvert** | Convert between JSON, YAML, CSV, XML |

---

## 📚 Usage Examples

### Basic Chat
```python
from ChatSystem import ChatEngine, get_settings

settings = get_settings()
engine = ChatEngine(settings=settings)

for chunk in engine.chat("Hello! What can you do?"):
    print(chunk, end="")
```

### Using Tools
```python
from ChatSystem.tools import ToolRegistry

# Register tools
registry = ToolRegistry(enabled_tools=["CodeWhisper", "APITester"])
tools = registry.get_tools()
engine.register_tools(tools, registry.get_tool_executor())

# Chat will automatically use tools
response = engine.chat("Analyze the code in ./myproject")
```

### Agentic Workflow
```python
from agents.task_executor import AgentExecutor

agent = AgentExecutor(chat_engine=engine, max_iterations=5)

# Complex multi-step task
result = agent.execute_task(
    "Find all duplicate Python files, analyze their complexity, "
    "and extract TODO comments from them"
)

print(result)
print(agent.get_reasoning_trace())
```

---

## 🎨 CLI Commands

| Command | Description |
|---------|-------------|
| `/help` | Show available commands |
| `/tools` | List all available tools |
| `/stats` | Show usage statistics (tokens, cost) |
| `/context` | Show context window usage |
| `/clear` | Clear conversation history |
| `/file <path> [question]` | Send a text file to the agent with a question, e.g. `/file ~/calls/acme.txt what did we promise?`. Quote paths with spaces |
| `/history [N \| #N \| find TEXT]` | Reread the last N messages (default 10), show message N in full, or search the conversation |
| `/export [file]` | Export conversation to file; asks before overwriting (see [Exporting](#exporting-a-conversation)) |
| `/model [name]` | Show the model in use, or switch the active agent to another one |
| `/exit` | Exit the chat |

Text pasted over several lines is sent as one message: paste it, then press Enter.

### Exporting a conversation

`/export` asks for a file name; the extension picks the format:

| File name | You get |
|-----------|---------|
| `chat.md` | Readable transcript: your turns, the replies, and each tool call with its result. System prompts are left out |
| `chat.txt` | Plain text, every message including system prompts |
| anything else | JSON with every field, for scripts |

`~` works (`~/notes/chat.md`), and exports are readable only by you. From Python, call
`conversation.export_conversation("chat.md")`, or pass `format="json"`, `"text"` or
`"markdown"` to override the extension.

---

## 📖 Example Sessions

### Code Analysis
```
You: Analyze the ChatSystem/core directory

🤖 Assistant: I'll analyze the code structure for you.
[Uses analyze_python_code tool]

Found 3 Python files:
- chat_engine.py: 200 LOC, 5 classes, complexity: 45
- conversation.py: 150 LOC, 2 classes, complexity: 28
- config.py: 100 LOC, 1 class, complexity: 12

Total complexity: 85
...
```

### Multi-Step Task
```
You: Find duplicate files and then analyze any Python duplicates

🤖 Assistant: I'll break this down into steps.

📋 Plan:
1. Find duplicate files
2. Filter Python files
3. Analyze their code

🚀 Executing:
[Step 1] Finding duplicates...
Found 3 sets of duplicates

[Step 2] Filtering .py files...
2 Python file duplicates found

[Step 3] Analyzing code...
[Detailed analysis]
```

---

## ⚙️ Configuration

### Model Selection

In `config.yaml`:
```yaml
models:
  simple: gpt-4o-mini        # $0.15/$0.60 per 1M tokens
  general: gpt-4o            # $2.50/$10.00 per 1M tokens
  long_context: gpt-4.1      # 1M token context
  reasoning: o3-mini         # Advanced reasoning
```

### Enable/Disable Tools

```yaml
tools:
  enabled:
    - CodeWhisper
    - APITester
    # Add or remove as needed
```

With every entry commented out the model gets no tools; without the `enabled` key it gets all of them.

### Agent Settings

```yaml
agents:
  task_executor:
    max_iterations: 5
    enable_planning: true
    model: o3-mini
```

Each of the four agents has its own block under `agents:`.

---

## 🏗️ Architecture

```
ChatSystem/
├── core/
│   ├── config.py          # Pydantic settings
│   ├── chat_engine.py     # OpenAI integration
│   └── conversation.py    # Memory management
│
├── tools/
│   ├── tool_adapter.py    # Convert utilities to OpenAI schema
│   ├── tool_registry.py   # Tool discovery and registration
│   └── tool_executor.py   # Safe tool execution
│
├── interface/
│   └── cli.py             # Rich-powered CLI
│
└── examples/
    ├── basic_chat.py
    ├── tool_usage.py
    └── agentic_workflow.py
```

The agents live in the top-level `agents/` package; see [AGENTS_README.md](../AGENTS_README.md).

---

## 💰 Cost Optimization

The system tracks token usage and costs in real-time:

```python
stats = engine.get_stats()
print(f"Total cost: ${stats['total_cost']:.4f}")
print(f"Input tokens: {stats['total_input_tokens']:,}")
print(f"Output tokens: {stats['total_output_tokens']:,}")
```

**Model Costs (per 1M tokens):**
- gpt-4o-mini: $0.15 / $0.60 (cheapest, fast)
- gpt-4o: $2.50 / $10.00 (best general purpose)
- gpt-4.1: $2.00 / $8.00 (long context)
- o3-mini: $1.10 / $4.40 (reasoning)

---

## 🧪 Running Examples

```bash
# Basic chat
python ChatSystem/examples/basic_chat.py

# Tool usage demonstration
python ChatSystem/examples/tool_usage.py

# Agentic workflow
python ChatSystem/examples/agentic_workflow.py
```

---

## 🔧 Advanced Usage

### Custom System Prompt

```python
from ChatSystem.core import ConversationManager

conversation = ConversationManager(
    model="gpt-4o",
    system_prompt="You are a helpful coding assistant..."
)

engine = ChatEngine(conversation=conversation)
```

### Streaming Responses

```python
# Stream tokens in real-time
for chunk in engine.chat("Hello!", stream=True):
    print(chunk, end="", flush=True)
```

### Context Management

```python
# Check context usage
usage = conversation.get_context_window_usage()
print(f"Using {usage['usage_percent']}% of context")

# Trim if needed
conversation.trim_context(target_tokens=50000)
```

---

## 📊 Features Comparison

| Feature | ChatSystem | Basic OpenAI |
|---------|------------|--------------|
| Function Calling | ✅ 12 tools | ❌ Manual setup |
| Structured Outputs | ✅ 100% compliance | ⚠️ ~95% |
| Streaming | ✅ Real-time | ✅ |
| Context Management | ✅ Auto-summarize | ❌ Manual |
| Cost Tracking | ✅ Real-time | ❌ |
| Agentic Workflows | ✅ Built-in | ❌ |
| Conversation Memory | ✅ Auto-save | ❌ |
| Beautiful CLI | ✅ Rich UI | ❌ |

---

## 🤝 Contributing

The system is modular and extensible:

1. **Add New Tools**: A tool must be registered in `tool_adapter.py`, `tool_executor.py` and `config.yaml`; missing one fails silently
2. **Custom Agents**: Create new agent behaviors in `agents/`
3. **New Interfaces**: Build web/API interfaces alongside CLI

---

## 📝 License

MIT License - See LICENSE file

---

## 🙏 Acknowledgments

- **OpenAI** - GPT models and API
- **Pydantic** - Data validation
- **Rich** - Beautiful terminal UI
- **Tiktoken** - Token counting

---

## 🐛 Troubleshooting

### API Key Error
```
Error: OpenAI API key not configured
```
**Solution**: Set `OPENAI_API_KEY` in `.env` file

### Module Not Found
```
ModuleNotFoundError: No module named 'openai'
```
**Solution**: Run `pip install -r requirements.txt`

### "was changed by another ChatSystem"
The same conversation is open in two terminals. Whichever saves second continues in a new
session, named in the warning, so neither overwrites the other. Both stay available through
`/session switch`.

### "Could not load history"
The history file is damaged or is not a history file. It is moved to
`<name>.corrupt-<timestamp>` and the chat starts fresh; repair that copy and move it back
to restore the conversation.

### Context Window Full
Older messages are summarized automatically once usage passes `summarize_threshold`
(85% by default). Use `/summarize` to do it sooner, or `/clear` to start over.

---

**Built with ❤️ for the personalUtils project**
