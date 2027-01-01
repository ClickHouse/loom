"""The config file is refused at load on each static error, with the key and never a value."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from adapters import second
from loom_chat_app import cli
from loom_chat_app.config import ConfigError, load


@pytest.fixture
def files(tmp_path: Path) -> dict[str, str]:
    paths = {"token": tmp_path / "token", "key": tmp_path / "key.pem"}
    for path in paths.values():
        path.write_text("secret")
    return {name: str(path) for name, path in paths.items()}


def valid(files: dict[str, str]) -> dict[str, Any]:
    return {
        "loom": {
            "url": "https://loom.example.com",
            "org": "acme",
            "namespace": "handbook",
            "token_file": files["token"],
        },
        "platform": {"adapter": "testing"},
        "identity": {"email_domains": ["example.com"]},
    }


def write(tmp_path: Path, data: Any) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(data if isinstance(data, str) else yaml.safe_dump(data))
    return path


def refused(tmp_path: Path, data: Any) -> ConfigError:
    with pytest.raises(ConfigError) as caught:
        load(write(tmp_path, data))
    return caught.value


def test_a_valid_file_loads_with_the_defaults(tmp_path: Path, files: dict[str, str]) -> None:
    cfg = load(write(tmp_path, valid(files)))
    assert str(cfg.store.embedded_file) == "/var/lib/chat-app/turns.db"
    assert cfg.store.dsn_file is None
    assert (cfg.store.lease_ttl_s, cfg.limits.inflight_per_replica) == (30, 8)


def test_a_repeated_key_is_refused_by_its_path(tmp_path: Path, files: dict[str, str]) -> None:
    text = yaml.safe_dump(valid(files)) + "store:\n  retention_days: 7\n  retention_days: 8\n"
    error = refused(tmp_path, text)
    assert (error.code, error.path) == ("duplicate_key", "store.retention_days")


@pytest.mark.parametrize(
    ("change", "code", "path"),
    [
        ({"store": {"lease_ttl_s": 2}}, "out_of_bounds", "store.lease_ttl_s"),
        ({"ui": {"theme": "dark"}}, "unknown_key", "ui.theme"),
        ({"ui": {"help_pointer": "#help."}}, "help_pointer_form", "ui.help_pointer"),
        ({"ui": {"help_pointer": "#help\nor ask"}}, "help_pointer_form", "ui.help_pointer"),
        ({"ui": {"help_pointer": "x" * 201}}, "out_of_bounds", "ui.help_pointer"),
        ({"platform": {"adapter": "slack"}}, "missing_key", "platform.credential_files.bot_token"),
        ({"platform": {"adapter": "nope"}}, "unknown_adapter", "platform.adapter"),
        ({"loom": {"consumer": "Not A Label"}}, "invalid_value", "loom.consumer"),
        ({"loom": {"url": "https://bot:pw@loom.example.com"}}, "invalid_value", "loom.url"),
        ({"loom": {"url": "https://loom.example.com/a@b"}}, "invalid_value", "loom.url"),
        ({"loom": {"org": "a" * 129}}, "out_of_bounds", "loom.org"),
        # Sent as a header: printable ASCII with no space at either end, as the SDK sends.
        ({"loom": {"namespace": "handbook "}}, "invalid_value", "loom.namespace"),
        ({"loom": {"namespaces": ["eng", "h\u00e9"]}}, "invalid_value", "loom.namespaces.1"),
        # The capsule's directory: a relative one would follow the working directory.
        (
            {"loom": {"session_protection_dir": "run/session-protection"}},
            "invalid_value",
            "loom.session_protection_dir",
        ),
    ],
)
def test_a_wrong_value_is_refused_by_its_code_and_path(
    tmp_path: Path, files: dict[str, str], change: dict[str, Any], code: str, path: str
) -> None:
    data = valid(files)
    for section, values in change.items():
        data[section] = {**data.get(section, {}), **values}
    error = refused(tmp_path, data)
    assert (error.code, error.path) == (code, path)


@pytest.mark.parametrize(
    ("identity", "code", "path"),
    [
        (None, "missing_key", "identity"),
        ({}, "email_domains_empty", "identity.email_domains"),
        ({"email_domains": []}, "email_domains_empty", "identity.email_domains"),
        ({"email_domains": ["Example.COM"]}, "invalid_value", "identity.email_domains.0"),
        ({"email_domains": ["example.com"] * 101}, "out_of_bounds", "identity.email_domains"),
        (
            {"email_domains": ["example.com"], "unmapped": "anyone"},
            "invalid_value",
            "identity.unmapped",
        ),
        (
            {"email_domains": ["example.com"], "automations": ["bot id"]},
            "invalid_value",
            "identity.automations.0",
        ),
        # The canary must be no one the app answers.
        (
            {"email_domains": ["example.com"], "canary_subject": "canary@example.com"},
            "canary_is_person",
            "identity.canary_subject",
        ),
        (
            {"email_domains": [".example.com"], "canary_subject": "canary@ops.example.com"},
            "canary_is_person",
            "identity.canary_subject",
        ),
    ],
)
def test_the_identity_section_is_refused_by_its_code_and_path(
    tmp_path: Path,
    files: dict[str, str],
    identity: dict[str, Any] | None,
    code: str,
    path: str,
) -> None:
    data = valid(files)
    del data["identity"]
    if identity is not None:
        data["identity"] = identity
    error = refused(tmp_path, data)
    assert (error.code, error.path) == (code, path)
    assert "example" not in str(error).lower()


def test_identity_and_limits_load_with_their_defaults(
    tmp_path: Path, files: dict[str, str]
) -> None:
    cfg = load(write(tmp_path, valid(files)))
    assert (cfg.identity.required_grant, cfg.identity.unmapped) == (True, "refuse")
    assert cfg.identity.email_domains == ["example.com"] and cfg.identity.automations == []
    per_person = cfg.limits.per_person
    assert (cfg.limits.queue_wait_s, per_person.questions, per_person.window_s) == (30, 6, 60)
    assert cfg.ui.marks.limited == "hourglass"
    assert (cfg.threads.history_messages, cfg.threads.dm_message_cap) == (50, 50)
    assert (cfg.ui.late_reply_after_s, cfg.ui.edit_window_s) == (60, 240)
    # The capsule lives in the chart's private emptyDir.
    assert cfg.loom.session_protection_dir == Path("/run/chat-app/session-protection/v1")
    # Asking for the unmapped as the app needs no domain list.
    data = {**valid(files), "identity": {"unmapped": "service"}}
    assert load(write(tmp_path, data)).identity.email_domains == []


@pytest.mark.parametrize(
    ("change", "code", "path"),
    [
        (
            {"limits": {"per_person": {"questions": 0}}},
            "out_of_bounds",
            "limits.per_person.questions",
        ),
        (
            {"limits": {"per_person": {"window_s": 5}}},
            "out_of_bounds",
            "limits.per_person.window_s",
        ),
        ({"limits": {"queue_wait_s": 601}}, "out_of_bounds", "limits.queue_wait_s"),
        ({"ui": {"marks": {"limited": "Hour Glass"}}}, "invalid_value", "ui.marks.limited"),
        # Loom takes at most 50 history messages.
        (
            {"threads": {"history_messages": 60}},
            "history_messages_over_cap",
            "threads.history_messages",
        ),
        ({"threads": {"history_messages": 0}}, "out_of_bounds", "threads.history_messages"),
        ({"threads": {"dm_message_cap": 501}}, "out_of_bounds", "threads.dm_message_cap"),
        ({"ui": {"late_reply_after_s": 5}}, "out_of_bounds", "ui.late_reply_after_s"),
        ({"ui": {"edit_window_s": 3601}}, "out_of_bounds", "ui.edit_window_s"),
    ],
)
def test_a_limit_out_of_its_bounds_is_refused(
    tmp_path: Path, files: dict[str, str], change: dict[str, Any], code: str, path: str
) -> None:
    error = refused(tmp_path, {**valid(files), **change})
    assert (error.code, error.path) == (code, path)


@pytest.mark.parametrize(
    ("marks", "path"),
    [
        ({"failed": "eyes"}, "ui.marks.failed"),
        ({"done": "eyes"}, "ui.marks.done"),
        ({"done": "x"}, "ui.marks.failed"),
    ],
)
def test_marks_that_replace_one_another_are_refused_when_two_share_a_name(
    tmp_path: Path, files: dict[str, str], marks: dict[str, str], path: str
) -> None:
    error = refused(tmp_path, {**valid(files), "ui": {"marks": marks}})
    assert (error.code, error.path) == ("marks_not_distinct", path)


def test_a_canary_outside_the_domains_loads(tmp_path: Path, files: dict[str, str]) -> None:
    data = {
        **valid(files),
        "identity": {"email_domains": [".example.com"], "canary_subject": "canary@example.org"},
    }
    assert load(write(tmp_path, data)).identity.canary_subject == "canary@example.org"


@pytest.mark.parametrize(
    "endpoint",
    [
        "ftp://collector.example.com",
        "http://",
        "collector.example.com:4318",
        # A host that changes under NFKC normalisation, which the URL parser refuses.
        "http://collector\u2100.example.com:4318",
    ],
)
def test_an_otlp_endpoint_that_is_no_http_url_is_refused(
    tmp_path: Path, files: dict[str, str], endpoint: str
) -> None:
    error = refused(tmp_path, {**valid(files), "telemetry": {"otlp_endpoint": endpoint}})
    assert (error.code, error.path) == ("invalid_value", "telemetry.otlp_endpoint")
    assert "collector" not in str(error)


def test_an_otlp_endpoint_loads_without_its_trailing_slash(
    tmp_path: Path, files: dict[str, str]
) -> None:
    data = {**valid(files), "telemetry": {"otlp_endpoint": "https://collector.example.com:4318/"}}
    endpoint = load(write(tmp_path, data)).telemetry.otlp_endpoint
    assert endpoint == "https://collector.example.com:4318"


@pytest.mark.parametrize(
    "pointer", ["", "#help", "#ask-the-search-team", "https://example.com/help"]
)
def test_a_help_pointer_on_one_line_with_no_end_mark_loads(
    tmp_path: Path, files: dict[str, str], pointer: str
) -> None:
    data = {**valid(files), "ui": {"help_pointer": pointer}}
    assert load(write(tmp_path, data)).ui.help_pointer == pointer


@pytest.mark.parametrize("key", ["docs_base_url", "dashboard_url"])
@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "ftp://docs.example.com/loom",
        "docs.example.com/loom",
        "https://",
        "https://reader@docs.example.com/loom",
        "https://docs.example.com/loom?lang=en",
        "https://docs.example.com/loom#top",
        "https://docs.example.com/lo om",
    ],
)
def test_a_link_base_that_is_no_plain_web_url_is_refused(
    tmp_path: Path, files: dict[str, str], key: str, url: str
) -> None:
    error = refused(tmp_path, {**valid(files), "ui": {key: url}})
    assert (error.code, error.path) == ("invalid_value", f"ui.{key}")
    assert url not in str(error)


@pytest.mark.parametrize("key", ["docs_base_url", "dashboard_url"])
def test_a_link_base_loads_without_its_trailing_slash(
    tmp_path: Path, files: dict[str, str], key: str
) -> None:
    data = {**valid(files), "ui": {key: "https://docs.example.com/loom/"}}
    assert getattr(load(write(tmp_path, data)).ui, key) == "https://docs.example.com/loom"


def test_the_platform_adapter_loads_with_both_credential_files(
    tmp_path: Path, files: dict[str, str]
) -> None:
    data = valid(files)
    data["platform"] = {
        "adapter": "slack",
        "credential_files": {"bot_token": files["token"], "app_token": files["key"]},
    }
    assert load(write(tmp_path, data)).platform.adapter == "slack"
    del data["platform"]["credential_files"]["app_token"]
    error = refused(tmp_path, data)
    assert (error.code, error.path) == ("missing_key", "platform.credential_files.app_token")


def test_a_missing_key_and_a_list_are_refused(tmp_path: Path, files: dict[str, str]) -> None:
    data = valid(files)
    del data["loom"]["url"]
    error = refused(tmp_path, data)
    assert (error.code, error.path) == ("missing_key", "loom.url")
    assert refused(tmp_path, [valid(files)]).code == "not_a_mapping"
    assert refused(tmp_path, "loom: [unclosed").code == "unreadable"


@pytest.mark.parametrize(
    ("credential", "code", "path"),
    [
        ({}, "missing_key", "loom.client_id"),
        ({"client_id": "bot-1", "token_file": "token"}, "invalid_value", "loom.token_file"),
        ({"client_id": "bot-1"}, "invalid_value", "loom.key_file"),
        ({"key_file": "key"}, "invalid_value", "loom.client_id"),
    ],
)
def test_the_credential_is_one_of_two_forms(
    tmp_path: Path, files: dict[str, str], credential: dict[str, str], code: str, path: str
) -> None:
    data = valid(files)
    del data["loom"]["token_file"]
    data["loom"].update({k: files.get(v, v) for k, v in credential.items()})
    error = refused(tmp_path, data)
    assert (error.code, error.path) == (code, path)


def test_a_bot_key_loads(tmp_path: Path, files: dict[str, str]) -> None:
    data = valid(files)
    del data["loom"]["token_file"]
    data["loom"].update({"client_id": "bot-1", "key_file": files["key"]})
    assert load(write(tmp_path, data)).loom.client_id == "bot-1"


def test_a_bot_key_takes_the_least_time_left_its_renewal_keeps(
    tmp_path: Path, files: dict[str, str]
) -> None:
    # A bot's hour-long token is renewed halfway at the latest, 60 s before the least
    # time left: 1740 s is the most a key keeps. A token file's renewer is another process.
    data = {**valid(files), "readiness": {"token_min_left_s": 3900}}
    assert load(write(tmp_path, data)).readiness.token_min_left_s == 3900
    del data["loom"]["token_file"]
    data["loom"].update({"client_id": "bot-1", "key_file": files["key"]})
    data["readiness"] = {"token_min_left_s": 1740}
    assert load(write(tmp_path, data)).readiness.token_min_left_s == 1740
    data["readiness"] = {"token_min_left_s": 1741}
    error = refused(tmp_path, data)
    assert (error.code, error.path) == ("out_of_bounds", "readiness.token_min_left_s")
    assert "at most 1740 with a bot key" in str(error)


def keyed(files: dict[str, str], **delegation: Any) -> dict[str, Any]:
    """A valid config on a bot key with `delegation`."""
    data = valid(files)
    del data["loom"]["token_file"]
    data["loom"].update({"client_id": "bot-1", "key_file": files["key"]})
    return {**data, "delegation": delegation}


def test_delegation_loads_off_with_its_defaults(tmp_path: Path, files: dict[str, str]) -> None:
    delegation = load(write(tmp_path, valid(files))).delegation
    assert (delegation.enabled, delegation.return_url, delegation.state_key_file) == (
        False,
        None,
        None,
    )
    assert delegation.prompt_interval_days == 7
    assert (delegation.callback.port, delegation.callback.path) == (8080, "/delegation/callback")
    url = "https://chat.example.com:443/delegation/callback"
    on = keyed(files, enabled=True, return_url=url, state_key_file=files["token"])
    # The redirect URI is kept as written: Loom compares it with the registered one.
    assert load(write(tmp_path, on)).delegation.return_url == url


@pytest.mark.parametrize(
    ("data", "code", "path"),
    [
        (
            lambda f: {**valid(f), "delegation": {"enabled": True}},
            "delegation_needs_key",
            "delegation.enabled",
        ),
        (
            lambda f: keyed(f, enabled=True, state_key_file=f["token"]),
            "delegation_return_url_required",
            "delegation.return_url",
        ),
        (
            lambda f: keyed(f, enabled=True, return_url="https://chat.example.com/cb"),
            "delegation_state_key_required",
            "delegation.state_key_file",
        ),
        (
            lambda f: keyed(f, return_url="http://chat.example.com/cb"),
            "invalid_value",
            "delegation.return_url",
        ),
        (
            lambda f: keyed(f, return_url="https://chat.example.com/cb#done"),
            "invalid_value",
            "delegation.return_url",
        ),
        (
            lambda f: keyed(f, return_url="https://bot@chat.example.com/cb"),
            "invalid_value",
            "delegation.return_url",
        ),
        (
            lambda f: keyed(f, return_url="https://chat\u2100.example.com/delegation/callback"),
            "invalid_value",
            "delegation.return_url",
        ),
        (
            lambda f: keyed(f, return_url="https://chat.example.com/" + "c" * 490),
            "out_of_bounds",
            "delegation.return_url",
        ),
        (
            lambda f: keyed(
                f, enabled=True, return_url="https://chat.example.com/cb", state_key_file=f["token"]
            ),
            "invalid_value",
            "delegation.callback.path",
        ),
        (
            lambda f: keyed(f, prompt_interval_days=0),
            "out_of_bounds",
            "delegation.prompt_interval_days",
        ),
        (
            lambda f: keyed(f, prompt_interval_days=91),
            "out_of_bounds",
            "delegation.prompt_interval_days",
        ),
        (lambda f: keyed(f, callback={"port": 80}), "out_of_bounds", "delegation.callback.port"),
        (lambda f: keyed(f, callback={"path": "cb"}), "invalid_value", "delegation.callback.path"),
    ],
)
def test_delegation_is_refused_by_its_code_and_path(
    tmp_path: Path, files: dict[str, str], data: Any, code: str, path: str
) -> None:
    error = refused(tmp_path, data(files))
    assert (error.code, error.path) == (code, path)
    assert "example.com" not in str(error)


def test_delegation_needs_the_sources_command_and_the_word_alone_may_be_off(
    tmp_path: Path, files: dict[str, str]
) -> None:
    """The sources command is the way to a fresh consent link within the consent line's
    interval, so delegation with the command off is refused; with delegation off the word
    may be empty."""
    url = "https://chat.example.com/delegation/callback"
    on = keyed(files, enabled=True, return_url=url, state_key_file=files["token"])
    off_word = {"commands": {"sources": ""}}
    error = refused(tmp_path, {**on, "ui": off_word})
    assert (error.code, error.path) == ("delegation_needs_sources_command", "ui.commands.sources")
    assert load(write(tmp_path, {**valid(files), "ui": off_word})).ui.commands.sources == ""
    renamed = {"commands": {"sources": "fuentes"}}
    assert load(write(tmp_path, {**on, "ui": renamed})).ui.commands.sources == "fuentes"


@pytest.mark.parametrize("days", [1, 90])
def test_the_prompt_interval_loads_at_its_bounds(
    tmp_path: Path, files: dict[str, str], days: int
) -> None:
    # Read with delegation off too: a renewal line needs it.
    data = {**valid(files), "delegation": {"prompt_interval_days": days}}
    assert load(write(tmp_path, data)).delegation.prompt_interval_days == days


@pytest.mark.parametrize("as_json", [False, True])
def test_the_command_exits_2_and_never_prints_the_value(
    tmp_path: Path, files: dict[str, str], capsys: pytest.CaptureFixture[str], as_json: bool
) -> None:
    data = valid(files)
    data["store"] = {"lease_ttl_s": "/run/secrets/do-not-print"}
    path = write(tmp_path, data)
    argv = ["--config", str(path), *(["--json"] if as_json else []), "replay", "--list"]
    assert cli.main(argv) == 2
    out, err = capsys.readouterr()
    assert out == "" and "do-not-print" not in err
    if as_json:
        assert json.loads(err) == {"refused": "invalid_value", "key": "store.lease_ttl_s"}
    else:
        assert err.startswith("config refused: invalid_value at store.lease_ttl_s: ")


def test_audience_loads_with_its_defaults(tmp_path: Path, files: dict[str, str]) -> None:
    audience = load(write(tmp_path, valid(files))).audience
    assert (audience.workspace, audience.private, audience.map) == ("everyone", "asker", {})
    assert (audience.membership_cache_s, audience.group_check_s) == (600, 3600)
    assert audience.public_while_incomplete == "everyone" and audience.groups() == ()


def test_an_audience_is_kept_as_loom_echoes_it(tmp_path: Path, files: dict[str, str]) -> None:
    data = valid(files)
    data["identity"]["owner_contact"] = "U0OWNER"
    data["audience"] = {
        "workspace": " Group:Staff ",
        "private": "ASKER",
        "map": {"C1": "group:eng", "C2": "group:staff"},
    }
    audience = load(write(tmp_path, data)).audience
    assert (audience.workspace, audience.private) == ("group:staff", "asker")
    assert audience.groups() == ("group:staff",)


@pytest.mark.parametrize(
    ("audience", "code", "path"),
    [
        ({"workspace": "staff"}, "invalid_value", "audience.workspace"),
        ({"private": "group:"}, "invalid_value", "audience.private"),
        # Every member of the conversation reads the answer, not only that person.
        ({"workspace": "user:ana@example.com"}, "audience_names_person", "audience.workspace"),
        ({"private": " User:Ana "}, "audience_names_person", "audience.private"),
        ({"map": {"C1": "user:ana"}}, "audience_names_person", "audience.map.C1"),
        ({"map": {"C1": "everyone"}}, "audience_map_not_group", "audience.map.C1"),
        ({"map": {"C1": "group:has space"}}, "invalid_value", "audience.map.C1"),
        ({"membership_cache_s": 601}, "out_of_bounds", "audience.membership_cache_s"),
        ({"group_check_s": 599}, "out_of_bounds", "audience.group_check_s"),
        ({"public_while_incomplete": "asker"}, "invalid_value", "audience.public_while_incomplete"),
    ],
)
def test_the_audience_section_is_refused_by_its_code_and_path(
    tmp_path: Path, files: dict[str, str], audience: dict[str, Any], code: str, path: str
) -> None:
    data = valid(files)
    data["identity"]["owner_contact"] = "U0OWNER"
    data["audience"] = audience
    error = refused(tmp_path, data)
    assert (error.code, error.path) == (code, path)


@pytest.mark.parametrize(
    "audience",
    [{"workspace": "group:staff"}, {"private": "group:staff"}, {"map": {"C1": "group:eng"}}],
)
def test_an_audience_naming_a_group_needs_the_owner_to_alert(
    tmp_path: Path, files: dict[str, str], audience: dict[str, Any]
) -> None:
    data = valid(files)
    data["audience"] = audience
    error = refused(tmp_path, data)
    assert (error.code, error.path) == ("owner_contact_required", "identity.owner_contact")


@pytest.mark.parametrize(
    ("loom", "path"),
    [
        ({"namespaces": ["eng", "@me"]}, "loom.namespaces.1"),
        ({"namespace": "@me"}, "loom.namespace"),
    ],
)
def test_the_personal_collection_alias_is_refused_as_a_namespace(
    tmp_path: Path, files: dict[str, str], loom: dict[str, Any], path: str
) -> None:
    data = valid(files)
    data["loom"] |= loom
    error = refused(tmp_path, data)
    assert (error.code, error.path) == ("personal_namespace", path)


def test_a_conversation_the_map_lists_twice_is_refused(
    tmp_path: Path, files: dict[str, str]
) -> None:
    data = valid(files)
    data["identity"]["owner_contact"] = "U0OWNER"
    text = yaml.safe_dump(data) + "audience:\n  map:\n    C1: group:eng\n    C1: group:staff\n"
    error = refused(tmp_path, text)
    assert (error.code, error.path) == ("audience_map_duplicate", "audience.map.C1")


def _prompts(n: int, title: str = "Deploys") -> list[dict[str, str]]:
    return [{"title": title, "message": "When are deploys frozen?"}] * n


@pytest.mark.parametrize(
    ("ui", "code", "path"),
    [
        ({"suggested_prompts": _prompts(5)}, "out_of_bounds", "ui.suggested_prompts"),
        (
            {"suggested_prompts": _prompts(1, "x" * 41)},
            "out_of_bounds",
            "ui.suggested_prompts.0.title",
        ),
        (
            {"suggested_prompts": [{"title": "Deploys"}]},
            "missing_key",
            "ui.suggested_prompts.0.message",
        ),
        ({"commands": {"sources": "HELP"}}, "command_word_duplicate", "ui.commands.sources"),
        ({"commands": {"status": "what now"}}, "command_word_space", "ui.commands.status"),
        ({"commands": {"help": "x" * 33}}, "out_of_bounds", "ui.commands.help"),
        ({"commands": {"stop": "stop"}}, "unknown_key", "ui.commands.stop"),
    ],
)
def test_the_commands_and_the_prompts_are_refused_by_their_code_and_path(
    tmp_path: Path, files: dict[str, str], ui: dict[str, Any], code: str, path: str
) -> None:
    error = refused(tmp_path, {**valid(files), "ui": ui})
    assert (error.code, error.path) == (code, path)
    assert "what now" not in str(error)


def test_the_commands_load_with_their_words_and_two_may_be_off(
    tmp_path: Path, files: dict[str, str]
) -> None:
    cfg = load(write(tmp_path, valid(files)))
    words = cfg.ui.commands
    assert (words.help, words.sources, words.status) == ("help", "sources", "status")
    assert cfg.ui.suggested_prompts == []
    off = {**valid(files), "ui": {"commands": {"help": "", "status": ""}}}
    assert load(write(tmp_path, off)).ui.commands.sources == "sources"


TABLE = "| a | b |\n| - | - |\n| 1 | 2 |"


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("x" * 3001, "home_markdown_too_long"),
        # The help command posts it in one message of 50 blocks, with its own line.
        ("\n\n".join(["Ask."] * 50), "home_markdown_too_long"),
        # A message shows one table.
        (f"{TABLE}\n\nAnd:\n\n{TABLE}", "home_markdown_too_long"),
        (b"\xff\xfe", "home_markdown_unreadable"),
        (None, "home_markdown_unreadable"),
    ],
)
def test_a_home_file_too_long_or_unreadable_is_refused(
    tmp_path: Path, files: dict[str, str], text: str | bytes | None, code: str
) -> None:
    home = tmp_path / "home.md"
    if isinstance(text, bytes):
        home.write_bytes(text)
    elif text is not None:
        home.write_text(text, encoding="utf-8")
    error = refused(tmp_path, {**valid(files), "ui": {"home_markdown_file": str(home)}})
    assert (error.code, error.path) == (code, "ui.home_markdown_file")
    assert "xxx" not in str(error)


def table(rows: int, cols: int = 2) -> str:
    return "\n".join(
        "| " + " | ".join(cells) + " |"
        for cells in (["h"] * cols, ["-"] * cols, *[[str(n)] * cols for n in range(rows)])
    )


@pytest.mark.parametrize(("rows", "cols"), [(21, 2), (2, 21)])
def test_a_welcome_table_the_platform_shows_keeps_an_answer_table_s_bounds(
    tmp_path: Path, files: dict[str, str], rows: int, cols: int
) -> None:
    home = tmp_path / "home.md"
    home.write_text(table(rows, cols), encoding="utf-8")
    slack = {
        "adapter": "slack",
        "credential_files": {"bot_token": files["token"], "app_token": files["key"]},
    }
    data = {**valid(files), "platform": slack, "ui": {"home_markdown_file": str(home)}}
    error = refused(tmp_path, data)
    assert (error.code, error.path) == ("home_markdown_too_long", "ui.home_markdown_file")
    home.write_text(table(min(rows, 20), min(cols, 20)), encoding="utf-8")
    assert load(write(tmp_path, data)).ui.welcome_text.startswith("| h |")
    # A platform that shows a table as text bounds none.
    home.write_text(table(rows, cols), encoding="utf-8")
    assert load(write(tmp_path, {**data, "platform": {"adapter": "testing"}}))


@pytest.mark.parametrize(
    "text",
    [
        "x" * (second.TEXT_MAX + 1),  # past one block
        "\n\n".join(["y" * 200] * 3),  # each block fits, the message does not
        # The blocks fit a message, not with the blank lines between them and the help
        # reply's line of commands.
        "\n\n".join(["y" * 240] * 2),
    ],
)
def test_a_welcome_past_the_platform_s_characters_a_block_or_a_message_is_refused(
    tmp_path: Path, files: dict[str, str], text: str
) -> None:
    home = tmp_path / "home.md"
    home.write_text(text, encoding="utf-8")
    data = {**valid(files), "ui": {"home_markdown_file": str(home)}}
    error = refused(tmp_path, {**data, "platform": {"adapter": second.NAME}})
    assert (error.code, error.path) == ("home_markdown_too_long", "ui.home_markdown_file")
    assert str(second.TEXT_MAX) in str(error)
    # The first platform's message holds it.
    assert load(write(tmp_path, data)).ui.welcome_text == text


def test_importing_the_config_reads_no_message_inventory() -> None:
    # A process of its own: this one has read the inventory already.
    code = "import loom_chat_app.config, loom_chat_app.inventory as i; print(i.load.cache_info())"
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert "currsize=0" in run.stdout


def test_the_welcome_is_the_home_file_else_the_default(
    tmp_path: Path, files: dict[str, str]
) -> None:
    assert load(write(tmp_path, valid(files))).ui.welcome_text == (
        "Ask me about your organisation's sources. I answer with dated citations."
    )
    home = tmp_path / "home.md"
    home.write_text("\n" + "é" * 3000 + "\n", encoding="utf-8")
    cfg = load(write(tmp_path, {**valid(files), "ui": {"home_markdown_file": str(home)}}))
    assert cfg.ui.welcome_text == "é" * 3000
    # One message's blocks, one line left for the help command, and one table.
    most = "\n\n".join([TABLE, *["Ask."] * 48])
    home.write_text(most, encoding="utf-8")
    cfg = load(write(tmp_path, {**valid(files), "ui": {"home_markdown_file": str(home)}}))
    assert cfg.ui.welcome_text == most
