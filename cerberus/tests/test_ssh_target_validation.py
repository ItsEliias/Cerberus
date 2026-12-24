"""An SSH host or port must be a plain value: no options, spaces or line breaks."""

import pytest
from fastapi import HTTPException

from core.platform_compat import _ssh_exec_argv
from routes._validators import validate_remote_host
from routes.cookbook_helpers import _validate_include, _validate_repo_id, _validate_token
from routes.shell_routes import _ssh_base_argv, _venv_activate_prefix

BAD_HOSTS = ["", "-V", "-oProxyCommand=id", "u@-V", "box id", "box\nid", "box;id", "a@b@c", "$(id)"]


@pytest.mark.parametrize("host", BAD_HOSTS)
def test_ssh_argv_builders_reject_unsafe_hosts(host):
    for build in (_ssh_exec_argv, _ssh_base_argv):
        with pytest.raises(ValueError):
            build(host, None)


@pytest.mark.parametrize("port", ["0", "70000", "-p", "22 -oX=y", "22\nid"])
def test_ssh_argv_builders_reject_unsafe_ports(port):
    for build in (_ssh_exec_argv, _ssh_base_argv):
        with pytest.raises(ValueError):
            build("box", port)


def test_ordinary_targets_are_unchanged():
    assert _ssh_exec_argv("me@gpu-box.lan", "2222", remote_cmd="ls") == ["ssh", "-p", "2222", "me@gpu-box.lan", "ls"]
    assert _ssh_exec_argv("100.64.0.7", "22") == ["ssh", "100.64.0.7"]
    assert _ssh_base_argv("gpu_box", "22")[-1] == "gpu_box"


@pytest.mark.parametrize("validate,value", [
    (validate_remote_host, "box"),
    (_validate_repo_id, "org/name"),
    (_validate_include, "*.gguf"),
    (_validate_token, "hf_abc"),
])
def test_validators_reject_a_trailing_newline(validate, value):
    assert validate(value) == value
    with pytest.raises(HTTPException):
        validate(value + "\n")


def test_venv_prefix_rejects_a_trailing_newline():
    with pytest.raises(ValueError):
        _venv_activate_prefix("~/venv\n")
