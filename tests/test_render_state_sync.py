"""Render free-tier state sync: ~/.nanobot <-> private git repo."""

import importlib.util
import json
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).parents[1]
SCRIPT = REPO / "scripts" / "render_state_sync.py"


def load_module():
    spec = importlib.util.spec_from_file_location("render_state_sync", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sync = load_module()


@pytest.fixture(autouse=True)
def state_env(tmp_path, monkeypatch):
    data = tmp_path / "home" / ".nanobot"
    data.mkdir(parents=True)
    monkeypatch.setenv("NANOBOT_DATA_DIR", str(data))
    monkeypatch.setenv("NANOBOT_STATE_DIR", str(tmp_path / "state-repo"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-secret-value")
    monkeypatch.setenv("NANOBOT_WEB_TOKEN", "web-token-test-secret")
    monkeypatch.delenv("NANOBOT_STATE_TOKEN", raising=False)
    monkeypatch.delenv("NANOBOT_STATE_REPO_URL", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    return tmp_path, data


def test_sanitize_replaces_env_secret_values_with_placeholders():
    config = {
        "providers": {"anthropic": {"apiKey": "sk-ant-test-secret-value"}},
        "channels": {"websocket": {"tokenIssueSecret": "web-token-test-secret"}},
        "agents": {"defaults": {"model": "anthropic/claude-opus-4-8"}},
        "mixed": "prefix-sk-ant-test-secret-valuesuffix",
    }
    sanitized = sync.sanitize_value(config, sync.secret_placeholders())
    assert sanitized["providers"]["anthropic"]["apiKey"] == "${ANTHROPIC_API_KEY}"
    assert sanitized["channels"]["websocket"]["tokenIssueSecret"] == "${NANOBOT_WEB_TOKEN}"
    assert sanitized["agents"]["defaults"]["model"] == "anthropic/claude-opus-4-8"
    assert sanitized["mixed"] == "prefix-${ANTHROPIC_API_KEY}suffix"


def test_sanitize_scrubs_credentialed_uris_by_value_even_with_plain_names(monkeypatch):
    monkeypatch.setenv(
        "MDB_MCP_CONNECTION_STRING",
        "mongodb+srv://dbuser:s3cr3tpass@cluster0.example.net/mydb",
    )
    config = {
        "tools": {
            "mcpServers": {
                "mongodb": {
                    "env": {
                        "MDB_MCP_CONNECTION_STRING": (
                            "mongodb+srv://dbuser:s3cr3tpass@cluster0.example.net/mydb"
                        )
                    }
                }
            }
        }
    }
    sanitized = sync.sanitize_value(config, sync.secret_placeholders())
    env_value = sanitized["tools"]["mcpServers"]["mongodb"]["env"]["MDB_MCP_CONNECTION_STRING"]
    assert env_value == "${MDB_MCP_CONNECTION_STRING}"


def test_push_restore_roundtrip_through_bare_remote(state_env):
    tmp_path, data = state_env
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "--quiet", str(remote)], check=True)
    remote_url = f"file://{remote}"
    os.environ["NANOBOT_STATE_REPO_URL"] = remote_url

    # Simulate a running instance: resolved secrets in config, a session
    # file, a live sqlite DB (with WAL sidecars that must not be synced),
    # and logs that must stay local.
    (data / "config.json").write_text(json.dumps({
        "providers": {"anthropic": {"apiKey": "sk-ant-test-secret-value"}},
        "channels": {"websocket": {"tokenIssueSecret": "web-token-test-secret"}},
    }))
    (data / "sessions").mkdir()
    (data / "sessions" / "s1.json").write_text('{"messages": []}')
    conn = sqlite3.connect(data / "llm_usage.sqlite3")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t (x TEXT)")
    conn.execute("INSERT INTO t VALUES ('hello')")
    conn.commit()
    conn.close()
    (data / "logs").mkdir()
    (data / "logs" / "gateway.log").write_text("noisy")

    assert sync.push_once() is True

    # The remote must hold placeholders, never literal secrets, and must not
    # contain WAL sidecars or logs.
    head_config = subprocess.run(
        ["git", "-C", str(remote), "show", "main:config.json"],
        capture_output=True, text=True, check=True,
    ).stdout
    assert "${ANTHROPIC_API_KEY}" in head_config
    assert "sk-ant-test-secret-value" not in head_config
    assert "web-token-test-secret" not in head_config
    files = subprocess.run(
        ["git", "-C", str(remote), "ls-tree", "-r", "--name-only", "main"],
        capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    assert "sessions/s1.json" in files
    assert "llm_usage.sqlite3" in files
    assert not any(name.endswith(("-wal", "-shm")) for name in files)
    assert not any(name.startswith("logs/") for name in files)

    # Wipe the data dir (Render restart) and restore from the remote.
    for path in sorted(data.rglob("*"), reverse=True):
        if path.is_file():
            path.unlink()
    for path in sorted(data.rglob("*"), reverse=True):
        if path.is_dir():
            path.rmdir()
    os.environ["NANOBOT_STATE_DIR"] = str(tmp_path / "state-repo-2")
    assert sync.restore() == 0

    restored = json.loads((data / "config.json").read_text())
    assert restored["providers"]["anthropic"]["apiKey"] == "${ANTHROPIC_API_KEY}"
    assert (data / "sessions" / "s1.json").read_text() == '{"messages": []}'
    restored_conn = sqlite3.connect(data / "llm_usage.sqlite3")
    rows = restored_conn.execute("SELECT x FROM t").fetchall()
    restored_conn.close()
    assert rows == [("hello",)]


def test_restore_without_repo_url_is_a_noop(state_env):
    assert sync.restore() == 0


def test_push_without_repo_url_fails_cleanly(state_env):
    assert sync.push_once() is False


def test_authed_url_embeds_token_for_https_only(state_env, monkeypatch):
    monkeypatch.setenv("NANOBOT_STATE_TOKEN", "tok12345678")
    assert "x-access-token:tok12345678@github.com" in sync.authed_url(
        "https://github.com/someone/state.git"
    )
    assert sync.authed_url("file:///tmp/remote.git") == "file:///tmp/remote.git"
    assert "tok12345678" not in sync.redact("leaked tok12345678 here")
