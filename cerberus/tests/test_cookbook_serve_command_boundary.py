"""The serve runner is a shell script. It must run the command that was checked,
as one invocation of an allowlisted binary, and nothing else."""

import asyncio
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import routes.cookbook_routes as cookbook_routes
from routes.cookbook_helpers import (
    ServeRequest,
    _powershell_serve_statement,
    _ps_squote,
    _safe_env_prefix,
    _validate_serve_cmd,
)

BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(os.name == "nt" or not BASH, reason="needs bash")
STUBS = "".join(
    f'{name}() {{ printf "<%s>" "{name}" "$@"; echo; }}\n'
    for name in ("vllm", "llama-server", "python", "python3", "node", "npx", "ollama", "sglang")
)


def argv(cmd, *, home="/home/me", setup=""):
    """Each command bash runs for ``cmd``, with the serve binaries stubbed out."""
    proc = subprocess.run(
        [BASH, "-c", STUBS + setup + cmd],
        env={"HOME": home, "PATH": os.defpath, "MODEL_FILE": "/m/a b.gguf", "LC_ALL": "C"},
        capture_output=True, text=True, timeout=30,
    )
    return proc.stdout + proc.stderr


FOUND = '&& { [ -n "$MODEL_FILE" ] && [ -f "$MODEL_FILE" ]; } || { echo "ERROR: none here, it\'s gone."; exit 1; } && '
FIND = (
    "$({ find DIR -name '*-00001-of-*.gguf' 2>/dev/null | sort; "
    "find DIR -name '*.gguf' 2>/dev/null | sort; } | head -1)"
)

# Everything static/js/cookbook*.js and people paste today.
WORKING = [
    "CUDA_VISIBLE_DEVICES=0,1 VLLM_ATTENTION_BACKEND=x vllm serve org/m --host 0.0.0.0 --port 8000 --dtype auto",
    "vllm serve \"/data/My Models/m\" --speculative-config '{\"method\":\"mtp\",\"num_speculative_tokens\":3}'",
    "/opt/v env/bin/vllm serve x".replace("v env", "venv"),
    "~/venv/bin/python3 -m sglang.launch_server --model-path ~/models/x --port 30000",
    "python3 -um llama_cpp.server --model \"$MODEL_FILE\" -c 8192",
    "python3 -Wdefault -X dev -m llama_cpp.server --model $HOME/m.gguf",
    "python3 $HOME/serve.py --port 1",
    "CUDA_VISIBLE_DEVICES=0 python3 scripts/diffusion_server.py --model a/b --port 8100",
    "LD_PRELOAD=/usr/lib/libtcmalloc.so vllm serve x",
    "OLLAMA_HOST=0.0.0.0:11435 ollama serve",
    'python3 -m pip install -U "transformers>=4.57,<6" \'vllm[all]\'',
    "node --max-old-space-size 4096 server.js -p 8080 -e prod",
    "npx -y some-server --port 8080",
    "llama-server --model /m/a.gguf --mmproj \"$(find '/m/My Dir' -iname 'mmproj*.gguf' 2>/dev/null | sort | head -1)\"",
    "llama-server --model \"$(printf %s ${HOME}'/.cache/x (1)/a.gguf')\" --port 8080",
    "llama-server --model $(printf %s '/m/it'\\''s/a.gguf')",
]


@needs_bash
@pytest.mark.parametrize("cmd", WORKING)
def test_working_commands_keep_their_arguments(cmd):
    checked = _validate_serve_cmd(cmd)
    assert argv(checked) == argv(cmd)
    # Checking is stable: a checked command passes again unchanged.
    assert _validate_serve_cmd(checked) == checked


@needs_bash
def test_glob_in_a_model_path_still_expands(tmp_path):
    (tmp_path / "models" / "snap 1").mkdir(parents=True)
    (tmp_path / "models" / "snap 1" / "a.gguf").touch()
    for path in ("~/models/*/a.gguf", "$HOME/models/*/?.gguf", f"{tmp_path}/models/*/a.gguf"):
        out = argv(_validate_serve_cmd(f"llama-server --model {path}"), home=str(tmp_path))
        assert out == f"<llama-server><--model><{tmp_path}/models/snap 1/a.gguf>\n"


@needs_bash
@pytest.mark.parametrize("where", ["'DIR'", '"$HOME/models"'])
def test_gguf_launcher_finds_and_serves_the_model(where, tmp_path):
    folder = tmp_path / "models" / "it (big)"
    folder.mkdir(parents=True)
    model = folder / "m-00001-of-00002.gguf"
    model.touch()
    (folder / "a.gguf").touch()
    lookup = FIND.replace("DIR", where.replace("DIR", str(tmp_path / "models")))
    cmd = f"MODEL_FILE={lookup} {FOUND}CUDA_VISIBLE_DEVICES=0 llama-server --model \"$MODEL_FILE\" -ngl 99 || python3 -m llama_cpp.server --model \"$MODEL_FILE\""
    assert argv(_validate_serve_cmd(cmd), home=str(tmp_path)) == f"<llama-server><--model><{model}><-ngl><99>\n"


@pytest.mark.parametrize("cmd", [
    "vllm serve x & id",
    "vllm serve x | sh",
    "vllm serve x > /tmp/y",
    "vllm serve x < /etc/passwd",
    "vllm serve x; id",
    "vllm serve x\nid",
    "vllm serve $(id)",
    "vllm serve \"$(id)\"",
    "vllm serve (id)",
    "bash -c id",
    "X=1 sh",
    "vllm serve 'x",
    # Lookups that do more than find or print a path.
    "llama-server --model $(printf %s x; id)",
    "llama-server --mmproj $(find /m -exec id + -iname 'mmproj*.gguf' | sort | head -1)",
    "llama-server --mmproj $(find '-delete' -iname 'mmproj*.gguf' | sort | head -1)",
    "MODEL_FILE=$(id) " + FOUND + "llama-server",
    f"MODEL_FILE={FIND.replace('DIR', '/m -delete')} {FOUND}llama-server",
    f"MODEL_FILE={FIND.replace('DIR', '/m')} {FOUND}llama-server; id",
    f"MODEL_FILE={FIND.replace('DIR', '/m')} {FOUND}llama-server && id",
    f"MODEL_FILE={FIND.replace('DIR', '/m')} {FOUND}llama-server & id",
    "MODEL_FILE=$(printf %s '/m') && { id; } || { echo \"x\"; exit 1; } && llama-server",
    # Inline code.
    "python3 -c 'print(1)'",
    "python3 -Iuc 'print(1)'",
    "python3 -W ignore -c 'print(1)'",
    "python3 --check-hash-based-pycs default -c 'print(1)'",
    "python3 -",
    "node -pe 1",
    "node --eval=1",
    "node --title t --eval 1",
    "node --import ./x.mjs s.js",
    "node --inspect=0.0.0.0 s.js",
    "npx -yc id",
    "npx --call id",
    "npx -- node -e 1",
    "npx -p python python3 -c 'print(1)'",
    # Words bash would expand into an option after the check.
    "python3 {-c,'print(1)'}",
    "python3 $X-c 'print(1)'",
    "python3 \"${X}-c\" 'print(1)'",
    "python3 $'-c' 'print(1)'",
    "NODE_OPTIONS='--import data:text/javascript,1' node s.js",
    "BASH_ENV=/tmp/x npx y",
    "PYTHONSTARTUP=/tmp/x python3",
])
def test_unsafe_commands_are_refused(cmd):
    with pytest.raises(HTTPException) as exc:
        _validate_serve_cmd(cmd)
    assert exc.value.status_code == 400


# shlex reads each of these as plain arguments; bash reads a second command.
REPARSED = [
    "vllm serve \\' ; touch {marker} ; '\\'",
    "vllm serve $'a\\' b' ; touch {marker} ; '\\'",
    'vllm serve "${{ touch {marker}; }}"',
    'vllm serve "${{| touch {marker}; }}"',
    "vllm serve '\"' \\\" ; touch {marker} ; \\\" '\"'",
]


@needs_bash
@pytest.mark.parametrize("payload", REPARSED)
def test_bash_runs_only_the_checked_words(payload, tmp_path):
    marker = tmp_path / "ran"
    try:
        checked = _validate_serve_cmd(payload.format(marker=marker))
    except HTTPException:
        return
    out = argv(checked)
    assert not marker.exists()
    assert out.startswith("<vllm><serve>") and out.count("\n") == 1


# ── remote Windows hosts ──

def _windows(cmd):
    return _powershell_serve_statement(_validate_serve_cmd(cmd, windows_text=True))


@pytest.mark.parametrize("cmd,expected", [
    (r"python -m llama_cpp.server --model D:\models\x.gguf", r"& 'python' '-m' 'llama_cpp.server' '--model' 'D:\models\x.gguf'"),
    (r'python -m llama_cpp.server --model "D:\My Models\x.gguf"', r"& 'python' '-m' 'llama_cpp.server' '--model' 'D:\My Models\x.gguf'"),
    (r"llama-server --model '\\nas\m\x.gguf'", r"& 'llama-server' '--model' '\\nas\m\x.gguf'"),
    (r"llama-server --model $env:USERPROFILE\m\x.gguf", r"& 'llama-server' '--model' ('' + $env:USERPROFILE + '\m\x.gguf')"),
    ("OLLAMA_HOST=0.0.0.0:11434 ollama serve", "$env:OLLAMA_HOST = '0.0.0.0:11434'; & 'ollama' 'serve'"),
    ("python -m x --model \"$(printf %s ${HOME}'/.cache/a.gguf')\"", "& 'python' '-m' 'x' '--model' ('' + $HOME + '/.cache/a.gguf')"),
    ("python -m x --model \"$(printf %s 'D:/m/a.gguf')\"", "& 'python' '-m' 'x' '--model' 'D:/m/a.gguf'"),
    ("llama-server --alias \"x\u2019y\"", "& 'llama-server' '--alias' 'x\u2019\u2019y'"),
    ('python -m pip install "vllm[all]"', "& 'python' '-m' 'pip' 'install' 'vllm[all]'"),
])
def test_windows_statement_is_one_call_with_literal_arguments(cmd, expected):
    assert _windows(cmd) == expected


@pytest.mark.parametrize("cmd", [
    'llama-server --model "a\\" ; New-Item x | Out-Null ; "\\"',
    "llama-server --model x; calc",
    "llama-server --mmproj $(find /m -iname 'mmproj*.gguf' | sort | head -1)",
    f"MODEL_FILE={FIND.replace('DIR', '/m')} {FOUND}llama-server",
])
def test_windows_refuses_other_statements(cmd):
    with pytest.raises(HTTPException):
        _windows(cmd)


def test_powershell_quoting_covers_typographic_quotes():
    assert _ps_squote("a'b\u2018c\u2019d") == "a''b\u2018\u2018c\u2019\u2019d"
    assert _safe_env_prefix("& 'C:/v\u2019x/Activate.ps1'") == "& 'C:/v\u2019\u2019x/Activate.ps1'"


@needs_bash
def test_env_prefix_path_cannot_close_its_quotes(tmp_path):
    prefix = _safe_env_prefix("source 'x\\\" -o -n \"y'")
    out = subprocess.run([BASH, "-c", prefix + "; echo done"], capture_output=True, text=True, cwd=tmp_path)
    assert (out.stdout, out.stderr) == ("done\n", "")
    assert _safe_env_prefix("source ~/venv/bin/activate") == (
        '[ -f "$HOME/venv/bin/activate" ] && source "$HOME/venv/bin/activate" || true'
    )


# ── what the route writes to the runner ──

def _serve(monkeypatch, tmp_path, **body):
    """Call /api/model/serve and return the runner script it would launch."""
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setattr(cookbook_routes, "TMUX_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(cookbook_routes, "COOKBOOK_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(cookbook_routes.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cookbook_routes, "IS_WINDOWS", False)

    async def _launch(*args, **kwargs):
        async def _read():
            return b"launch intercepted"

        async def _wait():
            return 1

        return SimpleNamespace(returncode=1, wait=_wait, stderr=SimpleNamespace(read=_read))

    monkeypatch.setattr(asyncio, "create_subprocess_shell", _launch)
    endpoint = next(
        r.endpoint for r in cookbook_routes.setup_cookbook_routes().routes if r.path == "/api/model/serve"
    )
    request = SimpleNamespace(headers={}, state=SimpleNamespace(), app=SimpleNamespace(state=SimpleNamespace()))
    result = asyncio.run(endpoint(request, ServeRequest(repo_id="org/m", **body)))
    assert result["error"] == "launch intercepted"
    return next((tmp_path / "logs").glob("*_run.*"))


def test_runner_holds_the_checked_command(monkeypatch, tmp_path):
    script = _serve(monkeypatch, tmp_path, cmd="vllm serve $'a b' --port 8000").read_text(encoding="utf-8")
    assert "vllm serve '$a b' --port 8000" in script.splitlines()


def test_windows_runner_has_a_bom_and_a_literal_call(monkeypatch, tmp_path):
    runner = _serve(
        monkeypatch, tmp_path, cmd="python -m llama_cpp.server --model D:\\m\\\u0451.gguf",
        remote_host="winbox", platform="windows",
    )
    assert runner.read_bytes().startswith(b"\xef\xbb\xbf")
    assert "& 'python' '-m' 'llama_cpp.server' '--model' 'D:\\m\\\u0451.gguf'" in runner.read_text(encoding="utf-8-sig")


@needs_bash
def test_missing_ollama_prints_a_hint_and_runs_nothing(monkeypatch, tmp_path):
    script = _serve(monkeypatch, tmp_path, cmd="OLLAMA_HOST=127.0.0.1:11999 ollama serve").read_text(encoding="utf-8")
    hint = next(line for line in script.splitlines() if "Ollama not found" in line)
    out = argv(hint, setup="curl() { echo CURL RAN >&2; }\n")
    assert "install.sh" in out and "CURL RAN" not in out


@pytest.mark.parametrize("tail", [" 2>&1", " &", " 2>&1 &", "  2>&1  "])
def test_saved_commands_with_a_redirect_or_ampersand_tail_still_launch(tail):
    cmd = "vllm serve org/model --port 8000"
    assert _validate_serve_cmd(cmd + tail) == _validate_serve_cmd(cmd)


@pytest.mark.parametrize("cmd", [
    "vllm serve org/model & id", "vllm serve org/model && id &", "vllm serve org/model 2>&1 | sh",
    "vllm serve org/model > /tmp/x 2>&1",
])
def test_only_the_tail_is_dropped(cmd):
    with pytest.raises(HTTPException):
        _validate_serve_cmd(cmd)
