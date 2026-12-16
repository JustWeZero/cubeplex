"""The operator's secret must stay out of command parameters and diagnostics."""

import getpass
import sys
import warnings

import click
import pytest
from click.testing import CliRunner

from cubeplex.cli import main
from cubeplex.config import config


def command() -> list[str]:
    return [
        "admin",
        "adapter-credential",
        "--database",
        config.get("database.name"),
        "--org-slug",
        "example",
        "--name",
        "writer",
    ]


@pytest.mark.parametrize("flag", [[], ["--token"], ["--token-stdin"]])
def test_plaintext_arguments_are_rejected_without_echo(flag: list[str]) -> None:
    result = CliRunner().invoke(main, [*command(), *flag, "private-token"])
    assert result.exit_code == 2
    assert "private-token" not in result.output


@pytest.mark.parametrize(
    "value",
    [b"", b"\n", b" ", b"private token", b"private\r", b"private\nnext", b"private=\0", b"\xff"],
)
def test_invalid_input_is_never_stored_or_printed(value: bytes) -> None:
    result = CliRunner().invoke(main, [*command(), "--token-stdin"], input=value)
    assert result.exit_code == 1 and "bearer token" in result.output
    assert "private" not in result.output


def test_mismatched_database_is_refused_before_reading_input() -> None:
    args = command()
    args[3] = "another-database"
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 1 and "database" in result.output


def test_interactive_input_fails_closed_if_getpass_cannot_hide_the_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def insecure_terminal(prompt: str) -> str:
        warnings.warn("input would be visible", getpass.GetPassWarning, stacklevel=1)
        raise AssertionError("getpass fallback would have echoed the secret")

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(getpass, "getpass", insecure_terminal)
    with pytest.raises(click.ClickException, match="hidden input"):
        main.main(command(), standalone_mode=False)
