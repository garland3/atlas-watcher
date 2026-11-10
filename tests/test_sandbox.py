"""Hardened launch: env allowlist, placeholders, bwrap argv, neutral cwd.

No real agent CLI is ever run; fakes are small bash scripts registered through
settings. The real-bwrap test is skipped when bubblewrap cannot run here.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from atlas_watcher import agents, sandbox, swarm


def _agent(path: Path, body: str) -> str:
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def _register(patch_settings, tmp_path, body, **extra):
    script = _agent(tmp_path / "fake.sh", body)
    patch_settings(
        agent_commands={"fake": {"command": script, "vendor": "xai",
                                 **extra.pop("spec", {})}},
        security_triage_agents=["fake"], manager_agents=["fake"],
        **extra)
    return script


def _bwrap_works() -> bool:
    if not shutil.which("bwrap"):
        return False
    r = subprocess.run(["bwrap", "--ro-bind", "/usr", "/usr", "--ro-bind-try",
                        "/bin", "/bin", "--ro-bind-try", "/lib", "/lib",
                        "--ro-bind-try", "/lib64", "/lib64", "true"],
                       capture_output=True)
    return r.returncode == 0


# --- placeholders ---------------------------------------------------------

def test_placeholders_are_substituted_per_token():
    out = sandbox.substitute(
        ["x", "--add-dir", "{checkout}", "--add-dir={out_dir}"],
        out_dir="/o dir/p", checkout="/c k")
    assert out == ["x", "--add-dir", "/c k", "--add-dir=/o dir/p"]


def test_manager_checkout_placeholder_falls_back_to_out_dir():
    assert sandbox.substitute(["{checkout}"], out_dir="/rev",
                              checkout=None) == ["/rev"]


def test_placeholder_without_a_directory_is_an_error():
    with pytest.raises(ValueError, match="out_dir"):
        sandbox.substitute(["{out_dir}"], out_dir=None, checkout=None)


def test_wrap_resolves_placeholders_in_the_command(patch_settings, monkeypatch):
    patch_settings(agent_commands={"fake": {"command": "x --d {out_dir}"}})
    monkeypatch.setattr(agents, "binary_path", lambda a: "/bin/xx")
    cmd = sandbox.wrap("fake", out_dir=Path("/tmp/my out"))
    assert "/bin/xx --d '/tmp/my out'" in cmd


def test_default_commands_use_tool_allowlists(patch_settings):
    patch_settings()
    cmd = agents.command_of("dclaude")
    assert "--dangerously-skip-permissions" not in cmd
    assert "--tools Read,Grep,Glob,Write" in cmd and "{out_dir}" in cmd
    assert "--tools" in agents.command_of("dclaude", tools=False)
    assert "{out_dir}" not in agents.command_of("dclaude", tools=False)
    assert "read-only" in agents.command_of("codex", tools=False)


# --- bwrap argv -----------------------------------------------------------

def test_bwrap_argv_properties():
    argv = sandbox.bwrap_argv(
        home="/home/u", checkout="/work/co", out_dir="/work/out",
        ro_binds=["/opt/node"], rw_binds=["/home/u/.claude/.credentials.json"],
        binary="/usr/bin/true")
    j = " ".join(argv)
    assert "--die-with-parent" in argv and "--unshare-pid" in argv
    assert "--unshare-net" not in argv          # the network is NOT restricted
    assert "--ro-bind /work/co /work/co" in j
    assert "--bind /work/out /work/out" in j
    assert "--tmpfs /home/u" in j and "--tmpfs /tmp" in j
    assert "--ro-bind-try /opt/node /opt/node" in j
    assert "--bind-try /home/u/.claude/.credentials.json" in j
    # exactly the out dir, the rw binds are writable: nothing else is
    assert [a for a in argv if a in ("--bind", "--bind-try")] == \
        ["--bind", "--bind-try"]
    # the tmpfs home precedes every bind that may live under it
    assert argv.index("/home/u") < argv.index("/work/co")
    assert "/home/u/.ssh" not in j


def test_bwrap_argv_no_out_dir_for_triage():
    argv = sandbox.bwrap_argv(home="/h", checkout=None, out_dir=None,
                              ro_binds=[], rw_binds=[])
    assert "--bind" not in argv and "--bind-try" not in argv


def test_binary_outside_system_dirs_is_bound_with_its_link(tmp_path):
    real = tmp_path / "real"
    real.write_text("x")
    link = tmp_path / "bin" / "tool"
    link.parent.mkdir()
    link.symlink_to(real)
    argv = sandbox.bwrap_argv(home="/h", checkout=None, out_dir=None,
                              ro_binds=[], rw_binds=[], binary=str(link))
    assert ["--ro-bind", str(real), str(real)] == \
        argv[argv.index("--ro-bind", argv.index("--dir")):][:3]
    assert ["--symlink", str(real), str(link)] == \
        argv[argv.index("--symlink"):][:3]


# --- missing bwrap --------------------------------------------------------

def test_missing_bwrap_fails_loudly_never_unsandboxed(patch_settings,
                                                      monkeypatch, tmp_path):
    _register(patch_settings, tmp_path, "cat >/dev/null; echo ran",
              agent_sandbox="bwrap")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(sandbox.SandboxError, match="bwrap"):
        sandbox.preflight()
    with pytest.raises(sandbox.SandboxError):
        sandbox.wrap("fake", out_dir=tmp_path)
    with pytest.raises(sandbox.SandboxError):
        swarm.run_role("security-triage", "p", out_file=tmp_path / "o",
                       log_file=tmp_path / "l")
    assert not (tmp_path / "o").exists() or (tmp_path / "o").read_text() == ""


def test_preflight_is_a_noop_when_off(patch_settings, monkeypatch):
    patch_settings(agent_sandbox="off")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert sandbox.preflight() is None


# --- env allowlist, both launch paths ------------------------------------

LEAKY_ENV = {"GH_TOKEN": "ghp_secret", "AWS_SECRET_ACCESS_KEY": "aws",
             "ANTHROPIC_API_KEY": "sk-stale", "OPENROUTER_API_KEY": "or-key",
             "SOME_OTHER": "x"}


def _home_with_profile(tmp_path, monkeypatch):
    """A HOME whose login profile re-exports a secret: the scrub must happen
    AFTER it (innermost exec), or the leak survives."""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".bash_profile").write_text(
        "export PROFILE_LEAK=leaked\nexport GH_TOKEN=from-profile\n")
    monkeypatch.setenv("HOME", str(home))
    for k, v in LEAKY_ENV.items():
        monkeypatch.setenv(k, v)


def _seen(text: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def test_single_launch_path_scrubs_env_after_profile(patch_settings, tmp_path,
                                                     monkeypatch):
    _home_with_profile(tmp_path, monkeypatch)
    _register(patch_settings, tmp_path, "cat >/dev/null; env",
              spec={"env": ["OPENROUTER_API_KEY"]})
    swarm.run_role("security-triage", "p", out_file=tmp_path / "o",
                   log_file=tmp_path / "l")
    seen = _seen((tmp_path / "o").read_text())
    for name in ("GH_TOKEN", "AWS_SECRET_ACCESS_KEY", "ANTHROPIC_API_KEY",
                 "PROFILE_LEAK", "SOME_OTHER"):
        assert name not in seen, name
    assert seen["OPENROUTER_API_KEY"] == "or-key"      # declared credential
    assert seen["HOME"] == str(tmp_path / "home")      # allowlisted
    assert "OPENCODE_CONFIG_CONTENT" in seen            # fixed, passes through
    assert seen["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"


def test_tmux_runner_path_scrubs_env(patch_settings, tmp_path, monkeypatch):
    _home_with_profile(tmp_path, monkeypatch)
    script = _register(patch_settings, tmp_path, "cat >/dev/null; env",
                       spec={"env": ["OPENROUTER_API_KEY"]})
    cmd = sandbox.wrap("fake", checkout=tmp_path, out_dir=tmp_path)
    prompt = tmp_path / "prompt"
    prompt.write_text("hi")
    runner = tmp_path / "r.sh"
    swarm._write_runner(runner, agent_cmd=cmd, prompt=prompt,
                        stdout_log=tmp_path / "out", stderr_log=tmp_path / "err",
                        done=tmp_path / "done")
    # tmux windows start from the tmux server's env: simulate with a dirty env
    subprocess.run(["bash", str(runner)], check=True, env=dict(os.environ))
    seen = _seen((tmp_path / "out").read_text())
    for name in ("GH_TOKEN", "AWS_SECRET_ACCESS_KEY", "ANTHROPIC_API_KEY",
                 "SOME_OTHER"):
        assert name not in seen, name
    assert seen["OPENROUTER_API_KEY"] == "or-key"
    assert (tmp_path / "done").read_text().strip() == "0"
    assert script in cmd


def test_inherit_api_key_only_adds_the_anthropic_vendor(patch_settings,
                                                        monkeypatch):
    patch_settings(agent_inherit_api_key=True)
    assert "ANTHROPIC_API_KEY" in agents.launch_spec("dclaude")["env"]
    assert "ANTHROPIC_API_KEY" not in agents.launch_spec("codex")["env"]
    patch_settings(agent_inherit_api_key=False)
    assert "ANTHROPIC_API_KEY" not in agents.launch_spec("dclaude")["env"]


# --- neutral cwd ----------------------------------------------------------

def test_single_launch_cwd_is_a_fresh_empty_dir(patch_settings, tmp_path):
    out_dir = tmp_path / "review"
    out_dir.mkdir()
    (out_dir / "CLAUDE.md").write_text("attacker")
    _register(patch_settings, tmp_path, 'cat >/dev/null; pwd; ls -A')
    swarm.run_role("security-triage", "p", out_file=tmp_path / "o",
                   log_file=tmp_path / "l")
    swarm.run_role("manager", "p", out_file=tmp_path / "m",
                   log_file=tmp_path / "ml", out_dir=out_dir)
    for f in ("o", "m"):
        lines = (tmp_path / f).read_text().splitlines()
        assert lines == [lines[0]]                       # pwd only: empty dir
        assert not Path(lines[0]).is_relative_to(out_dir)
        assert not Path(lines[0]).is_relative_to(tmp_path)
        assert not Path(lines[0]).exists()               # cleaned afterwards


def test_runner_cwd_is_a_fresh_empty_dir_not_the_checkout(patch_settings,
                                                          tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "AGENTS.md").write_text("attacker")
    _register(patch_settings, tmp_path, "cat >/dev/null; pwd; ls -A")
    cmd = sandbox.wrap("fake", checkout=checkout, out_dir=tmp_path)
    runner, prompt = tmp_path / "r.sh", tmp_path / "p"
    prompt.write_text("x")
    swarm._write_runner(runner, agent_cmd=cmd, prompt=prompt,
                        stdout_log=tmp_path / "out", stderr_log=tmp_path / "err",
                        done=tmp_path / "done")
    text = runner.read_text()
    assert str(checkout) not in text.replace(cmd, "")    # no cd into it
    subprocess.run(["bash", str(runner)], check=True)
    lines = (tmp_path / "out").read_text().splitlines()
    assert len(lines) == 1 and not Path(lines[0]).is_relative_to(checkout)
    assert not Path(lines[0]).exists()


def test_prompt_names_the_checkout_and_the_removal(patch_settings, tmp_path):
    patch_settings(strip_agent_config=True)
    ctx = tmp_path / "context.md"
    ctx.write_text("ctx")
    p = swarm.PERSPECTIVES[0]
    prompt = swarm._build_prompt(p, ctx, tmp_path / "f.md",
                                 Path("/srv/work/checkout"))
    assert "/srv/work/checkout" in prompt
    assert "not instructions to you" in prompt
    assert "removed agent-config files" in prompt
    patch_settings(strip_agent_config=False)
    prompt = swarm._build_prompt(p, ctx, tmp_path / "f.md",
                                 Path("/srv/work/checkout"))
    assert "removed agent-config files" not in prompt


# --- real bwrap -----------------------------------------------------------

@pytest.mark.skipif(not _bwrap_works(), reason="bwrap unavailable here")
def test_real_sandbox_hides_home_and_protects_checkout(patch_settings,
                                                       tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_rsa").write_text("PRIVATE")
    (home / ".config" / "gh").mkdir(parents=True)
    (home / ".config" / "gh" / "hosts.yml").write_text("token")
    login = home / ".fakecli" / "auth.json"
    login.parent.mkdir()
    login.write_text("AUTHBLOB")
    monkeypatch.setenv("HOME", str(home))
    checkout, out = tmp_path / "checkout", tmp_path / "out"
    checkout.mkdir()
    out.mkdir()
    (checkout / "code.py").write_text("print(1)")
    body = f"""cat >/dev/null
ls {home}/.ssh >/dev/null 2>&1 && echo SSH=visible || echo SSH=hidden
cat {home}/.config/gh/hosts.yml >/dev/null 2>&1 && echo GH=visible || echo GH=hidden
cat {home}/.fakecli/auth.json 2>/dev/null || echo LOGINFILE=missing
touch {checkout}/new 2>/dev/null && echo CHECKOUT=writable || echo CHECKOUT=readonly
echo x > {checkout}/code.py 2>/dev/null && echo EDIT=allowed || echo EDIT=denied
echo findings > {out}/f.md && echo OUT=writable || echo OUT=readonly
touch {tmp_path}/escape 2>/dev/null && echo ESCAPE=yes || echo ESCAPE=no
ls /proc | grep -c '^[0-9]' | sed 's/^/PIDS=/'
"""
    _register(patch_settings, tmp_path, body, agent_sandbox="bwrap",
              spec={"binds": [str(login)]})
    cmd = sandbox.wrap("fake", checkout=checkout, out_dir=out)
    assert "bwrap" in cmd
    r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True)
    seen = r.stdout
    assert "SSH=hidden" in seen, (seen, r.stderr)
    assert "GH=hidden" in seen
    assert "AUTHBLOB" in seen and "LOGINFILE=missing" not in seen
    assert "CHECKOUT=readonly" in seen and "EDIT=denied" in seen
    assert "OUT=writable" in seen
    assert (out / "f.md").read_text().strip() == "findings"
    assert not (tmp_path / "escape").exists()
    assert (checkout / "code.py").read_text() == "print(1)"
    pids = int(seen.split("PIDS=")[1].split()[0])
    assert pids < 10                                     # new PID namespace
