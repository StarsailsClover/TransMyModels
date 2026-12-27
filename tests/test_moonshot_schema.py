import copy
import unittest

from transmymodels.server import _sanitize_moonshot_chat_tools, _wrap_ref_siblings


def desktop_like_schema():
    return {
        "type": "object",
        "properties": {
            "prompt": {
                "$ref": "#/$defs/__schema20",
                "type": "string",
                "description": "Prompt to run",
            }
        },
        "required": ["prompt"],
        "$defs": {
            "__schema20": {
                "$ref": "#/$defs/__schema2",
                "type": "string",
                "minLength": 1,
            },
            "__schema2": {"type": "string"},
        },
    }


class MoonshotSchemaTests(unittest.TestCase):
    def test_wraps_ref_siblings_in_properties_and_defs(self):
        schema = desktop_like_schema()

        self.assertEqual(_wrap_ref_siblings(schema), 2)
        self.assertEqual(
            schema["properties"]["prompt"],
            {
                "type": "string",
                "description": "Prompt to run",
                "allOf": [{"$ref": "#/$defs/__schema20"}],
            },
        )
        self.assertEqual(
            schema["$defs"]["__schema20"],
            {
                "type": "string",
                "minLength": 1,
                "allOf": [{"$ref": "#/$defs/__schema2"}],
            },
        )

    def test_bare_refs_and_literal_data_are_untouched(self):
        schema = {
            "type": "object",
            "properties": {
                "a": {"$ref": "#/$defs/A"},
                "b": {
                    "type": "object",
                    "default": {"$ref": "literal", "note": "data"},
                    "examples": [{"$ref": "literal"}],
                },
            },
            "$defs": {"A": {"type": "string"}},
        }
        original = copy.deepcopy(schema)

        self.assertEqual(_wrap_ref_siblings(schema), 0)
        self.assertEqual(schema, original)

    def test_appends_to_existing_allof(self):
        schema = {
            "allOf": [{"type": "string"}],
            "$ref": "#/$defs/A",
            "description": "d",
        }

        self.assertEqual(_wrap_ref_siblings(schema), 1)
        self.assertEqual(
            schema,
            {
                "allOf": [
                    {"type": "string"},
                    {"$ref": "#/$defs/A"},
                ],
                "description": "d",
            },
        )

    def test_sanitizer_only_touches_kimi_models(self):
        schema = desktop_like_schema()
        body = {
            "model": "Kimi-K3",
            "tools": [{"type": "function", "function": {"parameters": schema}}],
        }
        self.assertEqual(_sanitize_moonshot_chat_tools(body), 2)

        other = {
            "model": "DeepSeek-V4.1-Flash",
            "tools": [
                {
                    "type": "function",
                    "function": {"parameters": desktop_like_schema()},
                }
            ],
        }
        original = copy.deepcopy(other)
        self.assertEqual(_sanitize_moonshot_chat_tools(other), 0)
        self.assertEqual(other, original)

    def test_sanitizer_is_idempotent(self):
        body = {
            "model": "moonshot-kimi-k3",
            "tools": [
                {
                    "type": "function",
                    "function": {"parameters": desktop_like_schema()},
                }
            ],
        }
        self.assertEqual(_sanitize_moonshot_chat_tools(body), 2)
        self.assertEqual(_sanitize_moonshot_chat_tools(body), 0)


if __name__ == "__main__":
    unittest.main()
