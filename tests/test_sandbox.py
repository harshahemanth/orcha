"""Opt-in kernel/container checks. ORCHA_TEST_DOCKER_IMAGE must already be local."""
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from orcha.config import Config
from orcha.daemon import Daemon
from tests.test_daemon import Echo

IMAGE = os.environ.get('ORCHA_TEST_DOCKER_IMAGE')
pytestmark = pytest.mark.skipif(not IMAGE, reason='Set ORCHA_TEST_DOCKER_IMAGE to an installed Docker image')


def cfg(path):
    return Config(data_dir=str(path), sandbox={'image': IMAGE, 'memory_mb': 128, 'pids': 32, 'cpus': 0.5})


async def test_real_container_confinement_network_env_and_readonly(tmp_path, monkeypatch):
    monkeypatch.setenv('ORCHA_TOKEN', 'do-not-leak')
    secret = tmp_path / 'outside-secret'
    secret.write_text('HOST_ONLY')
    daemon = Daemon(cfg(tmp_path / 'data'), lambda _: Echo())
    await daemon.start()
    try:
        assert daemon.sandbox.status['available'], daemon.sandbox.status
        daemon.spawn('a')
        daemon.workdir('a').joinpath('escape').symlink_to(secret)
        command = '''set -eu
[ "$(id -u)" != 0 ]
[ -z "${ORCHA_TOKEN:-}" ]
[ ! -e /var/run/docker.sock ]
[ ! -e /workspace/escape ]
[ ! -e /workspace/../state.json ]
[ "$(wc -l < /proc/net/route)" -eq 1 ]
! timeout 2 /bin/bash -c ': > /dev/tcp/1.1.1.1/80' 2>/dev/null
! timeout 2 /bin/bash -c ': > /dev/tcp/127.0.0.1/7331' 2>/dev/null
! sh -c 'echo fail > /etc/orcha-escape' 2>/dev/null
printf 'SANDBOX_OK' > result.txt
cat result.txt
grep -E 'CapEff:|NoNewPrivs:|Seccomp:' /proc/self/status
'''
        result = await daemon.tools.call('a', 'run_shell', {'command': command}, 'isolation')
        assert result['exit_code'] == 0, result
        output = result['stdout']['text']
        assert 'SANDBOX_OK' in output and '0000000000000000' in output
        assert 'NoNewPrivs:\t1' in output and 'Seccomp:\t2' in output
        assert (daemon.workdir('a') / 'result.txt').read_text() == 'SANDBOX_OK'
        assert secret.read_text() == 'HOST_ONLY'
        daemon.set_permissions('a', {'files': 'read-only'})
        result = await daemon.tools.call('a', 'run_shell', {'command': "printf bad > result.txt"}, 'read-only')
        assert result['exit_code'] != 0
        assert (daemon.workdir('a') / 'result.txt').read_text() == 'SANDBOX_OK'
        assert not (await daemon.sandbox.control('ps', '-aq', '--filter', 'label=' + daemon.sandbox.label))['stdout']['text'].strip()
    finally:
        await daemon.close()


async def test_real_sandbox_timeout_and_cancel_remove_containers(tmp_path):
    daemon = Daemon(cfg(tmp_path), lambda _: Echo())
    await daemon.start()
    try:
        assert daemon.sandbox.status['available'], daemon.sandbox.status
        daemon.spawn('a')
        with pytest.raises(asyncio.TimeoutError):
            await daemon.tools.call('a', 'run_shell', {'command': 'sleep 60', 'timeout': 1}, 'timeout')
        task = asyncio.create_task(daemon.tools.call('a', 'run_shell', {'command': 'touch started; sleep 60'}, 'cancel'))
        for _ in range(100):
            if (daemon.workdir('a') / 'started').exists():
                break
            await asyncio.sleep(0.05)
        assert (daemon.workdir('a') / 'started').exists()
        with pytest.raises(ValueError, match='running sandbox'):
            await daemon.sandbox.start(cleanup=False)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not (await daemon.sandbox.control('ps', '-aq', '--filter', 'label=' + daemon.sandbox.label))['stdout']['text'].strip()
    finally:
        await daemon.close()


def test_sigkill_sandbox_is_reaped_before_agent_recovery(tmp_path):
    code = '''import asyncio,sys
from orcha.config import Config
from orcha.daemon import Daemon
async def main():
 d=Daemon(Config(data_dir=sys.argv[1],sandbox={'image':sys.argv[2]}))
 await d.start()
 if not d.sandbox.status['available']: raise RuntimeError(d.sandbox.status)
 d.spawn('a')
 await d.tools.call('a','run_shell',{'command':'touch started; sleep 120'},'crash')
asyncio.run(main())
'''
    process = subprocess.Popen([sys.executable, '-c', code, str(tmp_path), IMAGE], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        for _ in range(200):
            if (tmp_path / 'agents/a/work/started').exists() or process.poll() is not None:
                break
            time.sleep(0.05)
        assert process.poll() is None, process.stderr.read().decode()
        assert (tmp_path / 'agents/a/work/started').exists()
        process.kill()
        process.wait(timeout=5)
        async def verify():
            daemon = Daemon(cfg(tmp_path), lambda _: Echo())
            await daemon.start()
            try:
                assert daemon.sandbox.status['available'], daemon.sandbox.status
                assert not (await daemon.sandbox.control('ps', '-aq', '--filter', 'label=' + daemon.sandbox.label))['stdout']['text'].strip()
            finally:
                await daemon.close()
        asyncio.run(verify())
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        process.stderr.close()
