"""Dependency checks must never take over a running console."""
import pytest

from harness.tools import cli


@pytest.mark.parametrize('force', [[], ['--force'], ['--no-force']])
@pytest.mark.parametrize('pid,alive,free,expected', [
    (123, True, False, 0),
    (123, True, True, 0),
    (123, False, True, 0),
    (123, False, False, 1),
    (None, False, False, 1),
    (None, False, True, 0),
])
def test_check_preserves_instance_and_lock(tmp_path, monkeypatch, force, pid, alive, free, expected):
    lock = tmp_path / 'console.lock'
    if pid:
        lock.write_text(str(pid), encoding='utf-8')
    monkeypatch.setattr(cli, 'lock_path', lambda port: lock)
    monkeypatch.setattr(cli, 'pid_running', lambda value: alive)
    def probe_port(host, port):
        assert not alive, 'do not bind the port of a running console'
        return free

    monkeypatch.setattr(cli, 'port_free', probe_port)
    monkeypatch.setattr(cli, 'gateway_reachable', lambda url: (False, 'offline'))
    monkeypatch.setattr(cli, '_load_local_env', lambda: None)
    for name in ('_stop', 'release_lock', 'write_lock'):
        monkeypatch.setattr(cli, name, lambda *a, **kw: pytest.fail('unexpected process management'))
    args = cli.build_parser().parse_args(['--check', '--workspace', str(tmp_path),
                                          '--base-url', 'http://localhost', *force])
    assert cli.run(args) == expected
    assert cli.read_lock(args.port) == pid


def test_check_conflicts_with_stop():
    with pytest.raises(SystemExit) as error:
        cli.build_parser().parse_args(['--check', '--stop'])
    assert error.value.code == 2
