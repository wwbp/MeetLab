"""What people say in a meeting is study data: it goes to the database, never to the logs
(CloudWatch). Two guards: the bot's log level, and no log call that is given spoken words."""
import ast
import os
import subprocess
import sys
import unittest
from pathlib import Path

BOT = Path(__file__).resolve().parents[1] / "meetlab_bot"
LOG_METHODS = {"trace", "debug", "info", "success", "warning", "error", "exception", "critical"}
# Attributes that hold spoken words: frame.text, message.content.
WORDS = {"text", "content"}


def _words_given_to(call: ast.Call):
    """Attribute reads of spoken words among a log call's arguments. len(x.text) is a count."""
    todo: list[ast.AST] = [*call.args, *(k.value for k in call.keywords)]
    while todo:
        node = todo.pop()
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "len":
            continue
        if isinstance(node, ast.Attribute) and node.attr in WORDS:
            yield node
        todo.extend(ast.iter_child_nodes(node))


class LogPrivacyTests(unittest.TestCase):
    def test_no_log_call_is_given_spoken_words(self):
        found = []
        for path in sorted(BOT.glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text())):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in LOG_METHODS
                    and getattr(node.func.value, "id", None) == "logger"
                    and any(_words_given_to(node))
                ):
                    found.append(f"{path.name}:{node.lineno}")
        self.assertEqual(found, [], "log calls that print what someone said")

    def _bot_stderr(self, env):
        # A fresh process: the level is set when the bot module is imported. Pipecat's own
        # DEBUG lines print each transcript and each reply, so the level is the guard for them.
        code = (
            "import meetlab_bot.bot; from loguru import logger; "
            "logger.debug('DEBUG-MARK'); logger.info('INFO-MARK')"
        )
        return subprocess.run(
            [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True
        ).stderr

    def test_the_bot_does_not_log_debug_lines(self):
        env = {k: v for k, v in os.environ.items() if k != "LOG_LEVEL"}
        err = self._bot_stderr(env)
        self.assertIn("INFO-MARK", err)
        self.assertNotIn("DEBUG-MARK", err)

    def test_log_level_can_be_raised_for_local_debugging(self):
        self.assertIn("DEBUG-MARK", self._bot_stderr({**os.environ, "LOG_LEVEL": "DEBUG"}))


if __name__ == "__main__":
    unittest.main()
