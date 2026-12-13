from importlib import import_module
import shlex
import socket
import tomllib
from unittest.mock import Mock

import pytest

from backend.server import blink
from backend.server.manager import ServerManager


def test_config_keeps_java_arguments_and_uses_absolute_server_directory(tmp_path):
    cwd = tmp_path / "Créate server"
    command = ["/opt/Java Runtime/bin/java", "-Dexample=it's a value", "@loader/unix_args.txt", "nogui"]
    config = tomllib.loads(blink.config_text(
        {"port": 25571, "serverIp": "::1", "blinkSleepSeconds": 30},
        str(cwd), command, 35571,
    ))

    assert shlex.split(config["server"]["command"]) == command
    assert config["server"]["directory"] == str(cwd.resolve())
    assert config["public"]["address"] == "[::1]:25571"
    assert config["server"]["address"] == "127.0.0.1:35571"
    assert config["server"]["freeze_process"] is True
    assert config["server"]["save_before_freeze"] is True
    assert config["time"]["sleep_after"] == 30
    assert config["advanced"]["usage_stats"] is False


def test_sleeping_motd_preserves_the_configured_text(tmp_path):
    motd = "§eMy server\nSecond line"
    config = tomllib.loads(blink.config_text(
        {"port": 25571, "motd": motd}, str(tmp_path), ["java"], 35571,
    ))

    assert config["motd"]["sleeping"] == motd


def test_automatic_port_is_free_and_busy_explicit_port_is_rejected():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        busy = sock.getsockname()[1]
        assert blink.backend_port({busy}) != busy
        with pytest.raises(blink.BlinkError, match="Could not bind"):
            blink.backend_port(set(), busy)


@pytest.mark.parametrize("version, supported", [
    ("blink 2.2.0", False), ("blink 2.3.0", True), ("blink 2.4.1", True),
    ("blink 3.0.0", False), ("something else 2.3.0", False),
])
def test_reclaim_compatible_binary_version(monkeypatch, version, supported):
    monkeypatch.setattr(blink.subprocess, "run", Mock(return_value=Mock(stdout=version)))

    if supported:
        blink.check_version("/usr/local/bin/blink")
    else:
        with pytest.raises(blink.BlinkError, match="requires Blink 2.3.0"):
            blink.check_version("/usr/local/bin/blink")


def test_properties_preflight_refuses_invalid_utf8_and_missing_symlink_target(tmp_path):
    settings = tmp_path / "server.properties"
    settings.write_bytes(b"motd=\xff\n")
    with pytest.raises(blink.BlinkError, match="writable UTF-8"):
        blink.check_server_properties(tmp_path)

    settings.unlink()
    blink.check_server_properties(tmp_path)
    assert not settings.exists()
    settings.symlink_to(tmp_path / "missing.properties")
    with pytest.raises(blink.BlinkError, match="cannot create"):
        blink.check_server_properties(tmp_path)


def test_proxy_without_a_jvm_can_be_stopped_and_has_no_jvm_metrics(monkeypatch):
    manager = ServerManager(cwd=".", command=["java"])
    manager._process = Mock(poll=lambda: None)
    manager._blink_run = Mock(port=35571, jvm_exit_error=None)
    monkeypatch.setattr(manager, "_get_psutil_process", lambda: None)

    status = manager.status()

    assert status["status"] == "running"
    assert status["blinkWaiting"] is True
    assert status["sleeping"] is False
    assert "blinkJvmExit" not in status
    assert "pid" not in status
    assert "ram" not in status
    assert manager.send_command("list")["success"] is False


def test_blink_reports_an_unexpected_jvm_exit_until_minecraft_recovers(monkeypatch):
    manager = ServerManager(cwd=".", command=["java"])
    manager._process = Mock(poll=lambda: None)
    run = blink.BlinkRun.__new__(blink.BlinkRun)
    run.port = 35571
    run.jvm_exit_error = None
    manager._blink_run = run
    monkeypatch.setattr(manager, "_get_psutil_process", lambda: None)

    run.observe_stderr("[23:22:25] WARN  blink > Server process stopped with error code (signal: 9 (SIGKILL))\n")
    status = manager.status()
    assert status["status"] == "running"
    assert status["blinkWaiting"] is True
    assert status["blinkJvmExit"] == "signal: 9 (SIGKILL)"
    assert "fresh start" in status["message"]

    run.observe_stderr("[23:22:31] INFO  blink::monitor > Server is now online\n")
    assert run.jvm_exit_error is None
    assert "blinkJvmExit" not in manager.status()


@pytest.fixture
def server(client):
    from backend.server import storage

    return storage.create_server({
        "name": "Test server",
        "loader": "vanilla",
        "version": "1.21.1",
        "port": 25571,
        "pauseWhenEmptySeconds": 42,
    })


@pytest.fixture
def runtime_blink(client):
    # App-factory tests can evict backend modules before this client's app loads.
    return import_module("backend.server.blink")


def test_blink_settings_are_opt_in_and_disabling_restores_native_pause(
    client, server, tmp_servers_root, monkeypatch, runtime_blink,
):
    server_id = server["id"]
    url = f"/api/servers/{server_id}"
    properties = tmp_servers_root / "servers" / server_id / "server.properties"
    monkeypatch.setattr(runtime_blink, "unavailable_reason", lambda: None)

    settings = client.get(url).get_json()
    assert settings["blinkAvailable"] is True
    assert "blinkEnabled" not in settings
    response = client.put(f"{url}/settings", json={"blinkEnabled": True, "blinkSleepSeconds": 30})
    assert response.status_code == 200
    assert response.get_json()["blinkEnabled"] is True
    assert "pause-when-empty-seconds=0\n" in properties.read_text()
    assert "server-port=25571\n" in properties.read_text()

    response = client.put(f"{url}/settings", json={"blinkEnabled": False})
    assert response.status_code == 200
    assert "pause-when-empty-seconds=42\n" in properties.read_text()


@pytest.mark.parametrize("patch", [
    {"blinkEnabled": "true"},
    {"blinkEnabled": True, "blinkSleepSeconds": False},
    {"blinkEnabled": True, "blinkSleepSeconds": 0},
    {"blinkEnabled": True, "blinkBackendPort": 25571},
    {"blinkEnabled": True, "blinkBackendPort": 25572},
    {"blinkEnabled": True, "enableQuery": True},
])
def test_invalid_blink_settings_do_not_change_server(client, server, monkeypatch, runtime_blink, patch):
    from backend.server import storage

    storage.create_server({"name": "Other server", "port": 25572})
    monkeypatch.setattr(runtime_blink, "unavailable_reason", lambda: None)
    server_id = server["id"]

    response = client.put(f"/api/servers/{server_id}/settings", json=patch)

    assert response.status_code == 400
    assert storage.get_server(server_id) == server


def test_enabling_blink_on_an_unconfigured_host_fails(client, server, monkeypatch, runtime_blink):
    monkeypatch.setattr(runtime_blink, "unavailable_reason", lambda: "Delegate the memory controller")

    response = client.put(f"/api/servers/{server['id']}/settings", json={"blinkEnabled": True})

    assert response.status_code == 400
    assert response.get_json()["error"] == "Delegate the memory controller"
