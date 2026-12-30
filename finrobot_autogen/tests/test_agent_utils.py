"""instruction_message must cope with several tool replies in one message: autogen
joins them with blank lines when the model makes parallel tool calls (issue #47)."""

import os
import sys

AUTOGEN_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, AUTOGEN_ROOT)

from finrobot.agents.utils import instruction_message  # noqa: E402

SAVED = "instruction & resources saved to "
TERMINATE = "\n\nReply TERMINATE at the end of your response."


class _Recipient:
    def __init__(self, content):
        self._content = content

    def chat_messages_for_summary(self, sender):
        return [{"content": "earlier message"}, {"content": self._content}]


def _instruction(*tool_replies):
    return instruction_message(_Recipient("\n\n".join(tool_replies)), [], None, {})


def _saved(path, text):
    path.write_text(text)
    return f"{SAVED}{path}"


def test_single_path(tmp_path):
    reply = _saved(tmp_path / "income.txt", "income\nprompt\n")
    assert _instruction(reply) == "income\nprompt\n" + TERMINATE


def test_path_with_spaces(tmp_path):
    reply = _saved(tmp_path / "my income stmt.txt", "income")
    assert _instruction(reply) == "income" + TERMINATE


def test_parallel_tool_replies(tmp_path):
    replies = [
        _saved(tmp_path / "income.txt", "income"),
        _saved(tmp_path / "segment.txt", "segment"),
        "Error: 0",
        _saved(tmp_path / "risk.txt", "risk"),
        "pe performance chart saved to <img ../report/pe.png>",
    ]
    assert _instruction(*replies) == "income\n\nsegment\n\nrisk" + TERMINATE


def test_single_path_next_to_other_tool_replies(tmp_path):
    reply = _saved(tmp_path / "income.txt", "income")
    assert _instruction("Error: 0", reply, "chart saved to <img a.png>") == "income" + TERMINATE


def test_repeated_path_is_read_once(tmp_path):
    first = _saved(tmp_path / "income.txt", "income")
    second = _saved(tmp_path / "segment.txt", "segment")
    assert _instruction(first, second, first) == "income\n\nsegment" + TERMINATE
