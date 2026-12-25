"""Documentation and project config must describe the project that exists."""
import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
DOCS = [
    REPO / "README.md",
    REPO / "CHATSYSTEM_SETUP.md",
    REPO / "AGENTS_README.md",
    REPO / "ChatSystem" / "README.md",
]


def test_documented_launch_commands_can_run():
    """A script using relative imports crashes when run by path."""
    commands = [
        (doc.name, script)
        for doc in DOCS
        for script in re.findall(r"^python (\S+\.py)", doc.read_text(encoding="utf-8"), re.M)
    ]
    assert commands
    for doc, script in commands:
        source = (REPO / script).read_text(encoding="utf-8")
        assert not re.search(r"^from \.", source, re.M), f"{doc}: `python {script}` cannot run"


def test_architecture_diagram_matches_the_tree():
    text = (REPO / "ChatSystem" / "README.md").read_text(encoding="utf-8")
    diagram = text.split("```\nChatSystem/\n", 1)[1].split("```", 1)[0]
    folder = None
    for line in diagram.splitlines():
        entry = re.match(r"(.*?)[├└]── (\S+)", line)
        if not entry:
            continue
        prefix, name = entry.groups()
        if name.endswith("/"):
            folder = REPO / "ChatSystem" / name
            assert folder.is_dir(), name
        else:
            assert prefix and (folder / name).is_file(), f"{folder}/{name}"


def test_documented_config_keys_exist():
    """Every key in the README's yaml samples must exist in config.yaml."""
    config = yaml.safe_load((REPO / "config.yaml").read_text(encoding="utf-8"))
    text = (REPO / "ChatSystem" / "README.md").read_text(encoding="utf-8")

    def check(sample, actual, path):
        for key, value in sample.items():
            assert key in actual, f"{path}{key} is documented but not in config.yaml"
            if isinstance(value, dict):
                check(value, actual[key], f"{path}{key}.")

    samples = re.findall(r"```yaml\n(.*?)```", text, re.S)
    assert samples
    for sample in samples:
        check(yaml.safe_load(sample), config, "")


def test_lint_rules_are_pinned():
    """Without a config `ruff check` reports whatever the installed release defaults to."""
    assert re.search(r'^select = \["E9", "F"\]', (REPO / "ruff.toml").read_text(), re.M)


def test_ci_runs_tests_lint_and_types():
    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "tests.yml").read_text())
    commands = " ".join(step.get("run", "") for step in workflow["jobs"]["test"]["steps"])
    for tool in ("pytest", "ruff check", "mypy"):
        assert tool in commands
