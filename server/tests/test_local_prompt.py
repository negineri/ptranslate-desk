"""PythonとRustが同じPFMLを生成することを共通データで確かめる。"""

import json
import unittest

from support import ROOT
from ptranslate.prompt import build_prompt, max_tokens, parse_request


class LocalPromptTests(unittest.TestCase):
    def test_shared_fixtures(self):
        cases = json.loads(
            (ROOT / "shared/local-translation-fixtures.json").read_text(encoding="utf-8")
        )
        for case in cases:
            with self.subTest(case=case["name"]):
                req = parse_request(case["body"])
                self.assertEqual(build_prompt(req), case["prompt"])
                self.assertEqual(max_tokens(req["text"]), case["max_tokens"])
