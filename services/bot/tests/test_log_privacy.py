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
# Names that hold spoken words: frame.text, message.content, m.get("content"), and the local
# variables the bot keeps them in. A new variable with spoken words belongs in this set.
WORDS = {"text", "content", "_heard", "_bot_text"}


def _words_given_to(call: ast.Call):
    """Reads of spoken words among a log call's arguments. len(x.text) is a count."""
    todo: list[ast.AST] = [*call.args, *(k.value for k in call.keywords)]
    while todo:
        node = todo.pop()
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "len":
            continue
        name = (
            node.attr if isinstance(node, ast.Attribute)
            else node.id if isinstance(node, ast.Name)
            else node.value if isinstance(node, ast.Constant)
            else None
        )
        if name in WORDS:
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
            "logger.debug('DEBUG-MARK'); logger.info('INFO-MARK'); "
            # Pipecat's TTS, when the voice service has failed (tts_service.py):
            "logger.warning('TTS#0: service is no longer usable, not speaking [REPLY-MARK]')"
        )
        return subprocess.run(
            [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True
        ).stderr

    def test_the_bot_does_not_log_debug_lines(self):
        env = {k: v for k, v in os.environ.items() if k != "LOG_LEVEL"}
        err = self._bot_stderr(env)
        self.assertIn("INFO-MARK", err)
        self.assertNotIn("DEBUG-MARK", err)

    def test_a_reply_the_voice_service_could_not_speak_is_not_logged(self):
        err = self._bot_stderr(dict(os.environ))
        self.assertNotIn("REPLY-MARK", err)
        self.assertIn("not speaking", err)  # the event itself stays in the log

    def test_log_level_can_be_raised_for_local_debugging(self):
        # Lower case too: a level loguru does not know stops the bot at import.
        self.assertIn("DEBUG-MARK", self._bot_stderr({**os.environ, "LOG_LEVEL": "debug"}))

    def test_an_empty_log_level_means_info(self):
        self.assertIn("INFO-MARK", self._bot_stderr({**os.environ, "LOG_LEVEL": ""}))


if __name__ == "__main__":
    unittest.main()
