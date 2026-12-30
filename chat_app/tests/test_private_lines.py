"""A line sent to an asker alone carries only an https link with a host and no user."""

from __future__ import annotations

import pytest
from loom_chat_app import private_lines


@pytest.mark.parametrize(
    ("url", "safe"),
    [
        ("https://loom.example.com/consent?request=1", True),
        ("https://loom.example.com:8443/consent", True),
        ("http://loom.example.com/consent", False),
        ("https://someone@loom.example.com/consent", False),
        ("https://someone:secret@loom.example.com/consent", False),
        ("https:///consent", False),
        ("https://loom.example.com:port/consent", False),
        ("https://loom.example.com/con sent", False),
        ("https://loom.example.com/consent\n", False),
        ("javascript:alert(1)", False),
        ("", False),
    ],
)
def test_a_line_s_link_is_https_with_a_host_and_no_user(url: str, safe: bool) -> None:
    assert private_lines.safe_link(url) is safe
