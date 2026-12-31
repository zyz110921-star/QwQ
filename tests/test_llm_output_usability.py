from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.core.executor import execute_workflow  # noqa: E402


def lesson_schema_workflow(retries: int = 0) -> dict:
    return {
        "id": "wf_output_usable",
        "name": "可交付输出测试",
        "version": "0.2.0",
        "input_schema": [],
        "output_schema": [
            {"name": "lesson_plan_title", "type": "string"},
            {"name": "lesson_plan", "type": "string"},
        ],
        "nodes": [
            {
                "id": "final",
                "type": "llm",
                "name": "完整教案输出",
                "config": {"prompt": "输出完整教案"},
                "output_schema": [
                    {"name": "lesson_plan_title", "type": "string"},
                    {"name": "lesson_plan", "type": "string"},
                ],
            }
        ],
        "connections": [],
        "error_handling": {"strategy": "retry_then_fail", "max_retries": retries},
    }


class SequenceModel:
    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.messages = []

    def __call__(self, messages):
        self.messages.append(messages)
        return self.outputs.pop(0)


class LlmOutputUsabilityTest(unittest.TestCase):
    def test_double_encoded_inner_json_is_unwrapped_into_both_fields(self) -> None:
        inner = {
            "lesson_plan_title": "《岳阳楼记》复习课教案",
            "lesson_plan": "# 《岳阳楼记》复习课教案\n\n## 教学目标\n1. 理解主旨",
        }
        outer = json.dumps({"lesson_plan_title": json.dumps(inner, ensure_ascii=False)}, ensure_ascii=False)
        context = execute_workflow(lesson_schema_workflow(), {}, llm_fn=lambda _: outer)
        self.assertEqual(context["status"], "succeeded", msg=str(context))
        self.assertEqual(context["outputs"]["lesson_plan_title"], "《岳阳楼记》复习课教案")
        self.assertIn("## 教学目标", context["outputs"]["lesson_plan"])
        self.assertNotIn("lesson_plan", context["outputs"]["lesson_plan_title"])

    def test_markdown_answer_for_two_declared_fields_derives_title_and_body(self) -> None:
        markdown = "# 《背影》教学设计\n\n## 教学过程\n教师引导学生朗读。"
        context = execute_workflow(lesson_schema_workflow(), {}, llm_fn=lambda _: markdown)
        self.assertEqual(context["status"], "succeeded", msg=str(context))
        self.assertEqual(context["outputs"]["lesson_plan_title"], "《背影》教学设计")
        self.assertEqual(context["outputs"]["lesson_plan"], markdown)

    def test_missing_field_is_not_reported_success_and_retry_receives_feedback(self) -> None:
        model = SequenceModel([
            json.dumps({"lesson_plan_title": "只有标题"}, ensure_ascii=False),
            json.dumps(
                {"lesson_plan_title": "完整标题", "lesson_plan": "完整教案正文，足够直接使用。"},
                ensure_ascii=False,
            ),
        ])
        context = execute_workflow(lesson_schema_workflow(retries=1), {}, llm_fn=model)
        self.assertEqual(context["status"], "succeeded", msg=str(context))
        attempts = context["node_results"]["final"]["attempts"]
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0]["error"]["code"], "LLM_OUTPUT_SCHEMA_MISMATCH")
        self.assertEqual(context["outputs"]["lesson_plan"], "完整教案正文，足够直接使用。")
        self.assertIn("上一次输出不合格", model.messages[1][-1]["content"])
        self.assertIn("lesson_plan", model.messages[1][-1]["content"])

    def test_exhausted_invalid_formats_fail_without_null_outputs(self) -> None:
        model = SequenceModel([
            json.dumps({"lesson_plan_title": "只有标题"}, ensure_ascii=False),
            json.dumps({"lesson_plan_title": "还是缺正文"}, ensure_ascii=False),
        ])
        context = execute_workflow(lesson_schema_workflow(retries=1), {}, llm_fn=model)
        self.assertEqual(context["status"], "failed")
        node = context["node_results"]["final"]
        self.assertEqual(node["error"]["code"], "LLM_OUTPUT_SCHEMA_MISMATCH")
        self.assertEqual(node["outputs"], {})
        self.assertEqual(context["outputs"], {})

    def test_literal_newlines_and_unicode_escapes_are_decoded(self) -> None:
        raw = (
            '{"lesson_plan_title": "\\u300a\\u5cb3\\u9633\\u697c\\u8bb0\\u300b教案", '
            '"lesson_plan": "# 教学目标\n一、理解文章主旨。\n\n# 教学过程\n教师范读，学生齐读。"}'
        )
        context = execute_workflow(lesson_schema_workflow(), {}, llm_fn=lambda _: raw)
        self.assertEqual(context["status"], "succeeded", msg=str(context))
        self.assertEqual(context["outputs"]["lesson_plan_title"], "《岳阳楼记》教案")
        body = context["outputs"]["lesson_plan"]
        self.assertIn("# 教学目标\n一、理解文章主旨。\n\n# 教学过程", body)
        self.assertNotIn("\\n", body)
        self.assertNotRegex(body, r"\\u[0-9a-fA-F]{4}")

    def test_double_encoded_lesson_body_is_unwrapped(self) -> None:
        inner = {
            "lesson_plan_title": "《背影》教案",
            "lesson_plan": "# 《背影》教案\n\n## 教学目标\n体会父子深情。\n\n## 教学过程\n朗读并赏析细节。",
        }
        outer = json.dumps(
            {
                "lesson_plan_title": inner["lesson_plan_title"],
                "lesson_plan": json.dumps(inner, ensure_ascii=False),
            },
            ensure_ascii=False,
        )
        context = execute_workflow(lesson_schema_workflow(), {}, llm_fn=lambda _: outer)
        self.assertEqual(context["status"], "succeeded", msg=str(context))
        self.assertEqual(context["outputs"]["lesson_plan"], inner["lesson_plan"])
        self.assertNotIn('{"lesson_plan', context["outputs"]["lesson_plan"])
        self.assertNotIn("\\n", context["outputs"]["lesson_plan"])

    def test_single_declared_string_still_accepts_plain_text(self) -> None:
        wf = {
            "id": "wf_single",
            "name": "单文本",
            "version": "0.2.0",
            "nodes": [
                {
                    "id": "one",
                    "type": "llm",
                    "name": "回答",
                    "config": {"prompt": "回答"},
                    "output_schema": [{"name": "answer", "type": "string"}],
                }
            ],
            "connections": [],
        }
        context = execute_workflow(wf, {}, llm_fn=lambda _: "直接就是一段文字回答")
        self.assertEqual(context["status"], "succeeded")
        self.assertEqual(context["node_results"]["one"]["outputs"]["answer"], "直接就是一段文字回答")


if __name__ == "__main__":
    unittest.main()
