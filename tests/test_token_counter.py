import json
import unittest

from core.token_counter import count_input_tokens, extract_usage_token_counts, resolve_response_token_counts


class TokenUsageTests(unittest.TestCase):
    def test_extracts_usage_from_responses_completed_event(self):
        counts = extract_usage_token_counts({
            "type": "response.completed",
            "response": {
                "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
            },
        })

        self.assertEqual(counts, (100, 20, 120))

    def test_normal_response_usage_overrides_local_estimates(self):
        body = json.dumps({
            "output": [],
            "usage": {"input_tokens": 80, "output_tokens": 12, "total_tokens": 92},
        })

        self.assertEqual(resolve_response_token_counts(body, "openai", 5), (80, 12, 92))

    def test_zero_usage_output_falls_back_to_generated_content(self):
        body = json.dumps({
            "choices": [{"message": {"content": "hello world"}}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 0, "total_tokens": 8},
        })

        input_tokens, output_tokens, total_tokens = resolve_response_token_counts(body, "openai")

        self.assertEqual(input_tokens, 8)
        self.assertGreater(output_tokens, 0)
        self.assertEqual(total_tokens, input_tokens + output_tokens)

    def test_zero_usage_and_empty_content_keeps_zero_output(self):
        body = json.dumps({
            "choices": [{"message": {"content": ""}}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 0, "total_tokens": 8},
        })

        self.assertEqual(resolve_response_token_counts(body, "openai"), (8, 0, 8))

    def test_anthropic_cached_prompt_tokens_are_added_to_input(self):
        # Anthropic 的 input_tokens 只含未命中缓存部分，缓存命中/写入需并入入参统计
        counts = extract_usage_token_counts({
            "type": "message_start",
            "message": {
                "usage": {
                    "input_tokens": 1,
                    "cache_read_input_tokens": 24512,
                    "cache_creation_input_tokens": 316,
                    "output_tokens": 79,
                },
            },
        })

        self.assertEqual(counts, (24829, 79, 24908))

    def test_openai_prompt_tokens_are_not_double_counted(self):
        # OpenAI 的 prompt_tokens 已包含缓存命中部分，不能再累加明细
        counts = extract_usage_token_counts({
            "usage": {
                "prompt_tokens": 8000,
                "completion_tokens": 100,
                "total_tokens": 8100,
                "prompt_tokens_details": {"cached_tokens": 7680},
            },
        })

        self.assertEqual(counts, (8000, 100, 8100))

    def test_anthropic_usage_without_cache_fields_is_unchanged(self):
        counts = extract_usage_token_counts({
            "usage": {"input_tokens": 120, "output_tokens": 30},
        })

        self.assertEqual(counts, (120, 30, 150))

    def test_local_input_fallback_counts_instructions_and_tool_schemas(self):
        minimal = {"input": "hello"}
        complete = {
            "instructions": "Follow the project rules carefully.",
            "input": "hello",
            "tools": [{
                "type": "function",
                "name": "search_files",
                "description": "Search workspace files by a regular expression.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Regular expression to find"},
                        "path": {"type": "string", "description": "Directory to search"},
                    },
                    "required": ["query"],
                },
            }],
        }

        self.assertGreater(count_input_tokens(complete, "openai"), count_input_tokens(minimal, "openai"))


if __name__ == "__main__":
    unittest.main()
