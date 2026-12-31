from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.agents.workflow_ir_agent import (  # noqa: E402
    LLMWorkflowAgent,
    build_system_prompt,
)
from src.core.goal_alignment import goal_alignment_issues  # noqa: E402
from src.core.pipeline import generate_and_validate, generate_and_validate_stream  # noqa: E402
from src.validators.node_config_validator import validate_runtime_workflow  # noqa: E402

REQUIREMENT = "帮我做一个能生成初中语文教案的工作流，输入课文题目，输出完整教案"


def lesson_plan_workflow() -> dict:
    return {
        "id": "wf_lesson_plan",
        "name": "初中语文教案生成工作流",
        "version": "0.2.0",
        "input_schema": [{"name": "topic", "type": "string", "required": True}],
        "output_schema": [{"name": "lesson_plan", "type": "string"}],
        "nodes": [
            {
                "id": "analyze",
                "type": "llm",
                "name": "分析课文并提炼教学目标",
                "config": {"prompt": "针对输入的初中语文课文，提炼教学目标和重难点。"},
                "input_schema": [{"name": "topic", "type": "string", "required": True}],
                "output_schema": [{"name": "teaching_focus", "type": "string"}],
            },
            {
                "id": "compose",
                "type": "llm",
                "name": "撰写完整语文教案",
                "config": {"prompt_template": "根据教学重点 {teaching_focus} 撰写完整初中语文教案正文，包含教学目标、重难点、教学过程、板书和作业。"},
                "input_schema": [{"name": "teaching_focus", "type": "string", "required": True}],
                "output_schema": [{"name": "lesson_plan", "type": "string"}],
            },
        ],
        "connections": [{"source": "analyze", "target": "compose"}],
        "error_handling": {"strategy": "fail_fast", "max_retries": 0},
    }


def drifted_mindmap_workflow() -> dict:
    return {
        "id": "wf_wrong_mindmap",
        "name": "语文成绩与思维导图工作流",
        "version": "0.2.0",
        "input_schema": [{"name": "score", "type": "number", "required": True}],
        "output_schema": [{"name": "result", "type": "string"}],
        "nodes": [
            {
                "id": "mindmap",
                "type": "transform",
                "name": "生成思维导图",
                "config": {"template": "# 语文思维导图\n- 成绩：{score}"},
                "output_schema": [{"name": "result", "type": "string"}],
            }
        ],
        "connections": [],
        "error_handling": {"strategy": "fail_fast", "max_retries": 0},
    }


class ScriptedAgent:
    mode = "fake"

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.feedbacks = []

    def generate(self, requirement, feedback=None):
        self.feedbacks.append((requirement, feedback))
        return self.outputs.pop(0)

    def generate_stream(self, requirement, feedback=None):
        self.feedbacks.append((requirement, feedback))
        yield json.dumps(self.outputs.pop(0), ensure_ascii=False)


class GoalAlignmentTest(unittest.TestCase):
    def test_lesson_plan_request_rejects_score_and_mindmap_drift(self) -> None:
        wrong = drifted_mindmap_workflow()
        self.assertTrue(validate_runtime_workflow(wrong).is_valid, "structural validator alone would accept it")
        issues = goal_alignment_issues(REQUIREMENT, wrong)
        self.assertTrue(any(issue.code == "GOAL_MISMATCH" for issue in issues))
        self.assertEqual(goal_alignment_issues(REQUIREMENT, lesson_plan_workflow()), ())
        self.assertEqual(goal_alignment_issues("整理一份会议纪要", lesson_plan_workflow()), ())

    def test_nonstream_pipeline_repairs_drift_and_only_returns_lesson_plan(self) -> None:
        agent = ScriptedAgent([drifted_mindmap_workflow(), lesson_plan_workflow()])
        result = generate_and_validate(REQUIREMENT, agent)
        self.assertTrue(result.is_valid, msg=str(result.errors))
        self.assertEqual(result.attempts, 2)
        self.assertEqual(result.workflow["name"], "初中语文教案生成工作流")
        self.assertEqual(len(agent.feedbacks), 2)
        feedback = agent.feedbacks[1][1]
        self.assertIn("GOAL_MISMATCH", feedback)
        self.assertIn("禁止把教案替换为思维导图", feedback)

    def test_stream_pipeline_repairs_drift_too(self) -> None:
        agent = ScriptedAgent([drifted_mindmap_workflow(), lesson_plan_workflow()])
        events = list(generate_and_validate_stream(REQUIREMENT, agent))
        result = next(event["result"] for event in events if event["type"] == "result")
        self.assertTrue(result.is_valid, msg=str(result.errors))
        self.assertEqual(result.attempts, 2)
        self.assertEqual(result.workflow["name"], "初中语文教案生成工作流")
        self.assertIn("GOAL_MISMATCH", agent.feedbacks[1][1])

    def test_prompt_has_no_subject_specific_mindmap_example_and_emphasizes_fidelity(self) -> None:
        prompt = build_system_prompt("{}")
        self.assertNotIn("帮我生成一个语文学科的思维导图", prompt)
        self.assertIn("Never substitute a nearby task", prompt)
        self.assertIn("LESSON", prompt.upper())
        agent = LLMWorkflowAgent(
            api_key="test-key", base_url="https://api.example.com/v1", model="test-model"
        )
        messages = agent._messages(REQUIREMENT, None)
        self.assertIn("本轮唯一任务目标", messages[1]["content"])


if __name__ == "__main__":
    unittest.main()
