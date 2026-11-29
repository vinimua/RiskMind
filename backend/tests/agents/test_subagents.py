"""定义加载的业务约束；注册成功不代表执行或授权成功。"""

from pathlib import Path

import pytest
from pydantic import ValidationError

from risk_platform.agents.subagents import load_definitions


DEFINITION = """---
name: investigator
description: 调查正式任务
tools: [search]
model: inherit
skills: [method]
max_model_calls: 4
max_tool_calls: 6
max_tokens: 10000
timeout_seconds: 60
---
依据真实结果调查并引用来源。
"""


def load(root):
    return load_definitions(root, tool_names={"search", "metrics"},
        skill_names={"method"}, model_names={"configured-model"})


def test_two_definitions_share_loader_and_are_immutable(tmp_path):
    (tmp_path / "a.md").write_text(DEFINITION, encoding="utf-8")
    (tmp_path / "b.md").write_text(DEFINITION.replace("name: investigator", "name: analyst")
        .replace("tools: [search]", "tools: [metrics]")
        .replace("model: inherit", "model: configured-model"), encoding="utf-8")
    definitions = load(tmp_path)
    assert definitions["analyst"].tools == ("metrics",)
    assert definitions["investigator"].system_prompt == "依据真实结果调查并引用来源。"
    with pytest.raises(TypeError):
        definitions["new"] = definitions["analyst"]
    with pytest.raises(ValidationError):
        definitions["analyst"].model = "other"


@pytest.mark.parametrize("old,new", [
    ("tools: [search]", "tools: [unknown]"),
    ("skills: [method]", "skills: [unknown]"),
    ("model: inherit", "model: unknown"),
    ("max_model_calls: 4", "max_model_call: 4"),
    ("max_model_calls: 4", "max_model_calls: true"),
    ("max_model_calls: 4", "max_model_calls: 0"),
    ("tools: [search]", "tools: [search, search]"),
    ("tools: [search]", "tools: []"),
    ("model: inherit", "model: inherit\nmodel: configured-model"),
    ("---\nname:", "\n---\nname:"),
    ("依据真实结果调查并引用来源。", " "),
])
def test_invalid_configuration_fails_instead_of_falling_back(tmp_path, old, new):
    (tmp_path / "agent.md").write_text(DEFINITION.replace(old, new), encoding="utf-8")
    with pytest.raises(ValueError):
        load(tmp_path)


def test_duplicate_agent_names_fail(tmp_path):
    for name in ("a.md", "b.md"):
        (tmp_path / name).write_text(DEFINITION, encoding="utf-8")
    with pytest.raises(ValueError, match="名称重复"):
        load(tmp_path)


def test_dependency_iterators_are_consumed_once(tmp_path):
    for name in ("alpha", "beta"):
        (tmp_path / f"{name}.md").write_text(DEFINITION.replace("name: investigator", "name: " + name), encoding="utf-8")
    result = load_definitions(tmp_path, tool_names=iter(["search"]), skill_names=iter(["method"]), model_names=iter([]))
    assert set(result) == {"alpha", "beta"}


def test_bundled_definitions_reference_real_dependencies():
    from risk_platform.agents.skills import SkillDirectory
    from risk_platform.execution.tools import TOOL_DEFINITIONS
    root = Path(__file__).parents[2] / "src/risk_platform/agents"
    definitions = load_definitions(root / "definitions", tool_names=TOOL_DEFINITIONS,
        skill_names={item["name"] for item in SkillDirectory(root / "skill_library").snapshot()}, model_names=())
    assert set(definitions) == {"knowledge-investigator", "metric-investigator"}
