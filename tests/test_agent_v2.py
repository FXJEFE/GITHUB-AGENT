"""Tests for agent_v2.py: /agent approvals, routing fallback, indexing, /web, /skill.

Most of agent_v2's sibling modules are not in this repository as source, so they
are replaced here with small stand-ins.
"""
import asyncio
import enum
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


class TaskType(enum.Enum):
    CHAT = "chat"
    ANALYSIS = "analysis"
    SUMMARIZE = "summarize"
    FILE_EDIT = "file_edit"


class ActivityStream:
    def __init__(self, *_):
        pass

    def emit(self, *_, **__):
        pass

    def __getattr__(self, name):
        return name


for _event in ("SYSTEM", "QUERY_RECEIVED", "TOOL_DISPATCH", "RESPONSE_DONE",
               "MODEL_SELECTED", "CONTEXT_BUDGET", "RAG_SEARCH", "GENERATING"):
    setattr(ActivityStream, _event, _event)


def _module(name, **attrs):
    module = types.ModuleType(name)
    module.__dict__.update(attrs)
    return module


def _load(name):
    # Loaded under another name: dataclasses look their module up in
    # sys.modules, where the av2 fixture blocks some of these names.
    spec = importlib.util.spec_from_file_location(f"under_test_{name}", ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def av2(monkeypatch, tmp_path):
    def noop(*_, **__):
        return None

    logs = ("log_skill_usage log_task log_tool_usage log_spawned_agent "
            "log_model_routing log_wsl_kali_usage log_dynamic_context_action")
    stubs = [
        _module("activity_stream", ActivityStream=ActivityStream),
        _module("kali_tools", TOOLS={}, CATEGORIES={}, list_tools=noop,
                tool_help=noop, run_tool=noop, parse_args_with_preset=noop),
        _module("security_tools_installer"),
        _module("file_browser", FileBrowser=object, get_browser=noop),
        _module("model_router", ModelRouter=object, TaskType=TaskType,
                list_models=noop, get_router=noop, MODEL_CONFIGS={}),
        _module("memory_handoff", save_context_chunk=noop,
                load_recent_handoffs=noop, get_handoff_summary=noop),
        _module("persistence_logger", **{n: noop for n in logs.split()}),
        _module("larry_paths", BASE_DIR=tmp_path, DATA_DIR=tmp_path,
                LOG_DIR=tmp_path, CONFIG_FILE=tmp_path / "none.json",
                MCP_CONFIG_FILE=tmp_path / "mcp.json", bootstrap=noop),
    ]
    for stub in stubs:
        monkeypatch.setitem(sys.modules, stub.__name__, stub)
    # None makes "import x" raise ImportError: these are optional in agent_v2.
    for name in ("readline", "pyreadline3", "skill_manager", "context_manager",
                 "web_tools", "mcp_client", "mcp_host", "safe_code_executor",
                 "universal_file_handler", "hardware_profiles", "token_manager",
                 "unified_context_manager", "cross_platform_paths",
                 "sandbox_manager", "security_command_center",
                 "bash_script_runner", "agent_tools", "mcp_supervisor",
                 "embeddings", "voice_module", "rag_integration",
                 "production_rag"):
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setattr(sys, "path", list(sys.path))
    return _load("agent_v2")


class Browser:
    def __init__(self):
        self.calls = []

    def ls(self, path):
        self.calls.append("ls")
        return "listing"

    def read_full(self, path):
        self.calls.append("read_file")
        return "text", True

    def write(self, *_, **__):
        self.calls.append("write_file")
        return "written"

    def edit_lines(self, *_, **__):
        self.calls.append("edit_file")
        return "edited"


class MCP:
    def __init__(self, calls):
        self.calls = calls

    def call_tool(self, name, params):
        self.calls.append("mcp")
        return "mcp result"


class Router:
    available_models = ["m"]
    current_model = "m"

    def __init__(self, replies=("ok",)):
        self.replies = list(replies)
        self.prompts = []
        self.systems = []

    def route_query(self, q):
        return "m", TaskType.CHAT, 8192

    def detect_task(self, q):
        return TaskType.CHAT

    def generate(self, prompt, system=None, **_):
        self.prompts.append(prompt)
        self.systems.append(system)
        return self.replies.pop(0)


class History:
    history = []

    def add(self, *_):
        pass

    def get_context(self, **_):
        return ""


@pytest.fixture
def agent(av2, monkeypatch):
    a = av2.EnhancedAgent.__new__(av2.EnhancedAgent)
    a.browser = Browser()
    a.calls = a.browser.calls
    a.mcp = MCP(a.calls)
    a.router = Router()
    a.activity = ActivityStream()
    a.conversation = History()
    a.system_prompt = "BASE RULES"
    a.forced_model = "m"
    a.rag = a.rag_manager = a.context_mgr = a.profile_manager = None
    a.skill_manager = a.voice_manager = a.web_scraper = a.youtube = None
    a.active_skill = None
    a.current_profile = "SPEED"
    a.speech_enabled = False
    a.subagents = {}

    def shell(*_, **__):
        a.calls.append("run_command")
        return types.SimpleNamespace(stdout="out", stderr="")

    def snippet(code):
        a.calls.append("run_snippet")
        return {"status": "ok", "output": "out"}

    monkeypatch.setattr(av2.subprocess, "run", shell)
    a.run_snippet = snippet
    return a


RISKY = [
    ("run_command", {"command": "whoami"}, "run_command"),
    ("run_snippet", {"code": "print(1)"}, "run_snippet"),
    ("write_file", {"path": "a", "content": "b"}, "write_file"),
    ("edit_file", {"path": "a", "start": 1, "end": 1, "content": "b"}, "edit_file"),
    ("some_mcp_tool", {"x": 1}, "mcp"),
]


def action(name, params):
    return json.dumps({"name": name, "parameters": params})


# ── approvals ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("name,params,ran", RISKY)
def test_risky_action_refused_without_approval(agent, name, params, ran):
    def broken(*_):
        raise RuntimeError("no terminal")

    for kwargs in ({}, {"approve_cb": lambda *_: False},
                   {"approve_cb": lambda *_: None}, {"approve_cb": broken}):
        out = agent._execute_agent_action(action(name, params), **kwargs)
        assert "not approved" in out.lower()
    assert agent.calls == []


@pytest.mark.parametrize("name,params,ran", RISKY)
def test_risky_action_runs_once_when_approved(agent, name, params, ran):
    asked = []

    def approve(n, p):
        asked.append((n, p))
        return True

    agent._execute_agent_action(action(name, params), approve_cb=approve)
    assert asked == [(name, params)]
    assert agent.calls == [ran]


@pytest.mark.parametrize("name", ["ls", "read_file", "search"])
def test_read_only_tools_never_ask(agent, name):
    def fail(*_):
        raise AssertionError("asked")

    out = agent._execute_agent_action(action(name, {"path": "."}), approve_cb=fail)
    assert "not approved" not in out.lower()


def test_refusal_reaches_model_and_loop_continues(agent):
    agent.router = Router([
        "Thought: x\nAction: " + action("run_command", {"command": "whoami"}),
        "Final Answer: done",
    ])
    assert asyncio.run(agent.process_query_agentic("go")) == "done"
    assert "not approved" in agent.router.prompts[1].lower()
    assert agent.calls == []


def test_loop_passes_approval_on(agent):
    agent.router = Router([
        "Action: " + action("run_command", {"command": "whoami"}),
        "Final Answer: done",
    ])
    asyncio.run(agent.process_query_agentic("go", approve_cb=lambda *_: True))
    assert agent.calls == ["run_command"]


@pytest.mark.parametrize("reply,ok", [
    ("y", True), (" YES ", True), ("", False), ("n", False), ("yep", False)])
def test_terminal_prompt(av2, monkeypatch, reply, ok):
    monkeypatch.setattr("builtins.input", lambda *_: reply)
    assert av2._approve_in_terminal("run_command", {"command": "x"}) is ok


def test_terminal_prompt_refuses_on_eof(av2, monkeypatch):
    def eof(*_):
        raise EOFError

    monkeypatch.setattr("builtins.input", eof)
    assert av2._approve_in_terminal("run_command", {"command": "x"}) is False


def test_terminal_prompt_shows_everything_escaped(av2, monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda *_: "n")
    command = "rm x\r\x1b[2Kls\u202e\x9b" + "a" * 5000 + "END"
    av2._approve_in_terminal("bad\x1b[2Kname", {"command": command})
    shown = capsys.readouterr().out
    assert "rm x" in shown and "END" in shown
    assert not any(c in shown for c in "\r\x1b\u202e\x9b")


# ── router fallback ──────────────────────────────────────────────────────────
def test_query_survives_emergency_router(av2, agent, monkeypatch):
    def broken():
        raise RuntimeError("down")

    monkeypatch.setattr(sys.modules["model_router"], "get_router", broken)
    agent.router = None
    agent.forced_model = None
    out = asyncio.run(agent.process_query("open the file notes.txt"))
    assert "[Emergency]" in out


@pytest.mark.parametrize("task", ["chat", "nonsense", None])
def test_query_survives_plain_text_task(agent, task):
    agent.router.detect_task = lambda q: task
    assert asyncio.run(agent.process_query("hello")) == "ok"


# ── startup indexing ─────────────────────────────────────────────────────────
def test_index_runs_after_rag_is_ready(av2, monkeypatch, tmp_path):
    threads = []

    class Thread:
        def __init__(self, target, **_):
            threads.append(target)

        def start(self):
            pass

    class Rag:
        indexed = 0

        def get_stats(self):
            return {"status": "ok", "collections": {"knowledge_base": 0}}

        def index_directory(self, *_, **__):
            self.indexed += 1

    rag = Rag()
    monkeypatch.setattr(av2.threading, "Thread", Thread)
    monkeypatch.setattr(av2, "get_rag", lambda **_: rag)
    monkeypatch.setattr(av2, "get_router", Router)
    monkeypatch.setattr(av2, "ActivityStream", ActivityStream)
    a = av2.EnhancedAgent(str(tmp_path))
    assert rag.indexed == 0
    threads[0]()
    assert a.rag is rag and rag.indexed == 1


# ── CLI commands ─────────────────────────────────────────────────────────────
def cli(av2, agent, monkeypatch, *lines):
    feed = iter([*lines, "/quit"])
    monkeypatch.setattr(av2, "EnhancedAgent", lambda: agent)
    monkeypatch.setattr(av2, "_read_user_prompt", lambda *_: next(feed))
    asyncio.run(av2.main())


def test_agent_command_asks(av2, agent, monkeypatch):
    agent.router = Router([
        "Action: " + action("run_command", {"command": "whoami"}),
        "Final Answer: done",
    ])
    asked = []
    monkeypatch.setattr("builtins.input", lambda *_: asked.append(1) or "n")
    cli(av2, agent, monkeypatch, "/agent do it")
    assert asked == [1]
    assert agent.calls == []


def test_web_summarize(av2, agent, monkeypatch, capsys):
    agent.web_scraper = types.SimpleNamespace(
        summarize_url=lambda url: f"SUMMARY {url}")
    cli(av2, agent, monkeypatch, "/web summarize https://example.com",
        "/web summarize file:///etc/passwd", "/web summarize")
    out = capsys.readouterr().out
    assert "SUMMARY https://example.com" in out
    assert "SUMMARY file" not in out
    assert "Only http" in out


@pytest.fixture
def skills(agent, tmp_path):
    agent.skill_manager = _load("skill_manager").SkillManager(str(tmp_path / "skills"))
    return agent.skill_manager


def test_get_prompt(skills):
    prompt = skills.get_prompt("READ_FILE")
    assert "Read and display file contents" in prompt
    assert "filepath" in prompt and "/read script.py" in prompt
    assert skills.get_prompt("nope") is None
    skills.disable_skill("read_file")
    assert skills.get_prompt("read_file") is None


def test_skill_list_set_unknown_clear(av2, agent, skills, monkeypatch, capsys):
    cli(av2, agent, monkeypatch, "/skill")
    assert "read_file" in capsys.readouterr().out
    cli(av2, agent, monkeypatch, "/skill nope")
    assert agent.active_skill is None
    cli(av2, agent, monkeypatch, "/skill READ_FILE")
    assert agent.active_skill == "read_file"
    cli(av2, agent, monkeypatch, "/skill nope")
    assert agent.active_skill == "read_file"
    cli(av2, agent, monkeypatch, "/skill default")
    assert agent.active_skill is None


def test_active_skill_reaches_chat(agent, skills):
    agent.active_skill = "read_file"
    asyncio.run(agent.process_query("hello"))
    system = agent.router.systems[0]
    assert system.startswith("BASE RULES")
    assert "Read and display file contents" in system


def test_process_query_multi_keeps_base_rules(agent, skills):
    agent.process_query_multi("hello", skill_name="READ_FILE")
    system = agent.router.systems[0]
    assert system.startswith("BASE RULES")
    assert "Read and display file contents" in system


# ── telegram ─────────────────────────────────────────────────────────────────
def test_telegram_skill(skills):
    # telegram_bot needs a token and a network to import, so run the method alone.
    import ast
    tree = ast.parse((ROOT / "telegram_bot.py").read_text(encoding="utf-8"))
    func = next(n for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef) and n.name == "cmd_skill")
    scope = {}
    exec(compile(ast.Module([func], []), "telegram_bot.py", "exec"), scope)
    conv = types.SimpleNamespace(current_skill="DEFAULT")
    bot = types.SimpleNamespace(skill_manager=skills,
                                get_conversation=lambda _: conv)
    run = lambda args: scope["cmd_skill"](bot, 1, args)
    assert "read_file" in run("")
    run("nope")
    assert conv.current_skill == "DEFAULT"
    run("Read_File")
    assert conv.current_skill == "read_file"
    run("default")
    assert conv.current_skill == "DEFAULT"
