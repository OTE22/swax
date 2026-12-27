import pytest
from parser import parse_config


def test_basic_and_comments():
    cfg = parse_config("# header\nhost = localhost # inline\nport = 8080\n")
    assert cfg == {"host": "localhost", "port": "8080"}


def test_quoted_equals_and_hash():
    cfg = parse_config('url = "https://example.com/a?x=1&y=2"\ncolor = "#ff00aa" # accent\n')
    assert cfg["url"] == "https://example.com/a?x=1&y=2"
    assert cfg["color"] == "#ff00aa"


def test_escaped_quotes_and_empty_value():
    cfg = parse_config('greeting = "say \\"hi\\""\nempty = ""\n')
    assert cfg["greeting"] == 'say "hi"'
    assert cfg["empty"] == ""


def test_malformed_lines_raise():
    with pytest.raises(ValueError):
        parse_config("no_equals_here\n")
    with pytest.raises(ValueError):
        parse_config('unterminated = "oops\n')
    with pytest.raises(ValueError):
        parse_config("=missing_key\n")
