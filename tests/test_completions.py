import os
import subprocess
import sys

import pytest
from click.shell_completion import ShellComplete
from click.testing import CliRunner

from messnet import peers, state
from messnet.cli import cli


def test_completions_command(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "conf"))
    # A broken config must not stop completions from being generated.
    bad = tmp_path / "bad.toml"
    bad.write_text("not [valid toml")
    run = CliRunner().invoke

    res = run(cli, ["-c", str(bad), "completions", "-s", "bash"])
    assert res.exit_code == 0, res.output
    assert "_MESSNET_COMPLETE=bash_complete" in res.output
    assert list(tmp_path.iterdir()) == [bad]     # no store, spool or state made

    out = tmp_path / "x" / "_messnet"
    assert run(cli, ["completions", "-s", "zsh", "-o", str(out)]).exit_code == 0
    assert out.read_text().startswith("#compdef messnet")
    res = run(cli, ["completions", "-s", "zsh", "-o", str(out)])
    assert res.exit_code != 0 and "--force" in res.output
    assert run(cli, ["completions", "-s", "zsh", "-o", str(out), "-f"]).exit_code == 0

    res = run(cli, ["completions", "-s", "fish", "-i"])
    path = tmp_path / "conf" / "fish" / "completions" / "messnet.fish"
    assert res.exit_code == 0 and res.output.strip() == str(path)
    assert "fish_complete" in path.read_text()
    assert run(cli, ["completions", "-s", "fish", "-i"]).exit_code != 0

    res = run(cli, ["completions", "-s", "bash", "-i"])
    assert res.output.strip() == str(tmp_path / "data" / "bash-completion" / "completions" / "messnet")
    assert run(cli, ["completions", "-s", "zsh", "-i"]).exit_code != 0
    assert run(cli, ["completions", "-s", "bash", "-i", "-o", str(out)]).exit_code != 0


def complete(*words):
    """What the program's entry point answers to a shell completing the last of WORDS."""
    code = "import sys; sys.argv = ['messnet']; from messnet import main; main()"
    env = dict(os.environ, _MESSNET_COMPLETE="bash_complete",
               COMP_WORDS=" ".join(("messnet",) + words), COMP_CWORD=str(len(words)))
    res = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert res.returncode == 0 and not res.stderr, res.stderr
    return res.stdout.splitlines()


def test_completion_works():
    assert complete("comp") == ["plain,completions"]


@pytest.fixture
def home(tmp_path, monkeypatch, make_node):
    """A config with peers, networks, secrets and a store; the environment points at it."""
    for var in [v for v in os.environ if v.startswith("MESSNET_")]:
        monkeypatch.delenv(var)
    for var in ("CONFIG", "DATA", "STATE", "CACHE"):
        monkeypatch.setenv(f"XDG_{var}_HOME", str(tmp_path / "xdg" / var))
    node = make_node("alpha")
    for type, subject in (("backup.run.v1", "push"), ("backup.run.v1", "two words"), ("disk.full.v1", "root")):
        node.emit(type, {}, subject=subject)
    state.update(node.store, node.cfg.state)
    node.close()
    peers.publish_peer(node.cfg.etc, {
        "node": "beta", "id": "b1d", "tcp": [{"addr": "beta:7701"}], "ssh": [{"target": "beta-ssh"}],
        "iroh": [{"addrs": ["10.0.0.2:7702", "10.0.0.3:7702"], "relay": "https://relay"}],
        "gonc": [{"mode": "tcp", "secret": "s", "addr": "beta:7703"}]})
    peers.publish_peer(node.cfg.etc, {"node": "gamma", "id": "9d", "ssh": [{"target": "gamma-ssh"}],
                                      "iroh": [{"addrs": ["10.0.0.4:7702"]}]})
    (node.cfg.etc / "peers" / "broken.toml").write_text("not [valid")
    nets = node.cfg.etc / "networks"
    nets.mkdir()
    (nets / "home.toml").write_text('links = ["ssh"]\n')
    (nets / "work.toml").write_text("")
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "alpha-beta").write_text("hush")
    conf = tmp_path / "xdg" / "CONFIG" / "messnet" / "config.toml"
    conf.parent.mkdir(parents=True)
    conf.write_text(f"""
node = "alpha"
db = "{node.cfg.db}"
state = "{node.cfg.state}"
etc = "{node.cfg.etc}"
secrets = "{secrets}"
publish = [{{kind = "tcp", addr = "127.0.0.1:7710"}}]
links = [{{kind = "cmd", peer = "delta", argv = ["gonc", "-p2p", "hush"]}}]
[advertise]
ssh = [{{target = "one"}}, {{target = "two"}}]
[integrate.claude]
disable = ["Stop"]
""")
    return tmp_path


def items(line, incomplete=""):
    return ShellComplete(cli, {}, "messnet", "").get_completions(line.split(), incomplete)


def values(line, incomplete=""):
    return [i.value for i in items(line, incomplete)]


def files(top):
    return {p: p.stat().st_mtime_ns for p in top.rglob("*")}


def test_complete_events(home):
    before = files(home)
    for command in ("tail -t", "validate -t", "subscribe -t", "state get"):
        assert values(command) == ["backup.run.v1", "disk.full.v1"]
        assert values(command, "d") == ["disk.full.v1"]
    assert values("tail -t disk.full.v1 -t") == ["backup.run.v1"]
    assert values("state get disk.full.v1") == ["backup.run.v1"]
    for command in ("tail -o", "validate -o", "subscribe -o", "state get -o"):
        assert values(command) == ["alpha"]
        assert values(command, "b") == []
    assert {"disk.full.v1", "restic.commit.v1"} <= set(values("emit"))
    assert values("emit backup.run.v1 -s") == ["push"]       # the shell would split "two words"
    assert values("emit -s") == []
    assert "restic.commit.v1" in values("schema show") and "disk.full.v1" not in values("schema show")
    assert values("subscribe --connect") == ["127.0.0.1:7710"]
    assert files(home) == before


def test_complete_from_open_store(home, make_node):
    """Events not yet checkpointed are seen too."""
    node = make_node("alpha")
    node.emit("new.thing.v1", {})
    assert values("tail -t", "n") == ["new.thing.v1"]


def test_complete_peers(home):
    assert [(i.value, i.help) for i in items("connect tcp")] == [("beta:7701", "beta")]
    assert values("connect ssh") == ["beta-ssh", "gamma-ssh"]
    assert values("connect iroh") == ["9d", "b1d"]
    assert values("connect iroh 9d -a") == ["10.0.0.4:7702"]
    assert values("connect iroh b1d -a 10.0.0.2:7702 -a") == ["10.0.0.3:7702"]
    assert values("connect iroh --relay") == ["https://relay"]
    assert values("connect gonc --addr") == ["beta:7703"]
    assert values("connect gonc --secret") == ["alpha-beta"]
    assert values("config methods --host") == ["beta", "delta", "gamma"]
    assert values("config add --host gamma ssh") == ["gamma-ssh"]
    assert values("config add --host beta iroh --id") == ["b1d"]
    assert values("config add ssh") == []                    # a new way to reach this node
    assert values("-n") == ["default", "home", "work"]
    assert values("config add ssh x --networks", "home,") == ["home,default", "home,work"]


def test_complete_config(home):
    assert values("config set log_level", "e") == ["error"]
    assert values("config set tcp_auth") == ["false", "true"]
    assert values("config set network", "h") == ["home"]
    assert values("config set peers", "beta,") == ["beta,delta", "beta,gamma"]
    assert [i.type for i in items("config set etc", "x")] == ["dir"]
    assert [i.type for i in items("config set db", "x")] == ["file"]
    assert values("config set node") == []
    assert [(i.value, i.help) for i in items("config remove ssh")] == [("1", "one"), ("2", "two")]
    assert values("config remove ssh --all") == values("config remove tcp") == []
    assert values("config remove cmd --host") == ["delta"] and values("config remove ssh --host") == []
    # Arguments of a command may hold a secret.
    assert [(i.value, i.help) for i in items("config remove --host delta cmd")] == [("1", "gonc")]
    assert "Stop" in values("integrate claude --enable") and "Stop" not in values("integrate claude --disable")


def test_complete_honours_global_options(home, monkeypatch):
    assert values(f"--db {home}/none.db tail -t") == []
    assert values(f"--etc {home}/none connect ssh") == []
    assert values(f"-c {home}/none.toml tail -t") == []
    conf = home / "xdg" / "CONFIG" / "messnet" / "config.toml"
    other = conf.rename(home / "other.toml")
    assert values("tail -t") == []
    assert values(f"-c {other} tail -t", "b") == ["backup.run.v1"]
    monkeypatch.setenv("MESSNET_CONFIG", str(other))
    assert values("tail -t", "b") == ["backup.run.v1"]


LINES = ("tail -t", "tail -o", "emit x.v1 -s", "state get", "state get -o", "connect tcp", "connect gonc --secret",
         "config methods --host", "config remove ssh")


def test_complete_without_or_with_bad_config(home, monkeypatch):
    conf = home / "xdg" / "CONFIG" / "messnet" / "config.toml"
    conf.write_text("not [valid toml")
    before = files(home)
    assert [values(line) for line in (*LINES, "-n", "emit", "schema show")] == [[]] * (len(LINES) + 3)
    assert files(home) == before
    for var in ("CONFIG", "DATA", "STATE", "CACHE"):
        monkeypatch.setenv(f"XDG_{var}_HOME", str(home / "new"))
    assert [values(line) for line in LINES] == [[]] * len(LINES)
    assert not (home / "new").exists() and files(home) == before


def test_complete_is_silent(home):
    """Despite a broken peer file."""
    assert complete("connect", "ssh", "g") == ["plain,gamma-ssh"]
