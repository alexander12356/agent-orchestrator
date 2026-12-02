import asyncio
import hashlib
import importlib.util
import json
import os
import signal
import subprocess
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace

import pytest


spec = importlib.util.spec_from_file_location('unity_worker', Path(__file__).with_name('unity_worker.py'))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_parse_structured_usage():
    result = module.extract_usage('{"usage":{"input_tokens":20,"output_tokens":5}}')
    assert result['input_tokens'] == 20
    assert result['estimated'] is False


def test_kimi_implementer_uses_model_and_low_effort(monkeypatch, tmp_path):
    node = tmp_path / "node.exe"
    entry = tmp_path / "main.mjs"
    node.write_text("node", encoding="utf-8")
    entry.write_text("entry", encoding="utf-8")
    monkeypatch.setattr(module, "KIMI_NODE", node)
    monkeypatch.setattr(module, "KIMI_ENTRY", entry)
    monkeypatch.setattr(module.os, "name", "posix")
    command = module.kimi_command({"model": "kimi-code/k3.1-pro", "reasoning_effort": "low"}, "implement")
    assert command[:2] == [str(node), str(entry)]
    assert module.windows_path(Path("/mnt/e/WSL/ZelyaKimiWindows/node_modules/@moonshot-ai/kimi-code/dist/main.mjs")) == "E:\\WSL\\ZelyaKimiWindows\\node_modules\\@moonshot-ai\\kimi-code\\dist\\main.mjs"
    assert command[command.index("-m") + 1] == "kimi-code/k3.1-pro"
    assert command[-2:] == ["-p", "implement"]
    assert module.kimi_environment({"reasoning_effort": "low"})["KIMI_MODEL_THINKING_EFFORT"] == "low"


def test_missing_usage_is_unknown():
    assert module.extract_usage('plain output') == {}


def test_zcode_implementer_runs_a_headless_yolo_prompt(monkeypatch):
    monkeypatch.setattr(module, 'zcode_launcher', lambda: ['zcode'])
    assert module.zcode_command('implement') == ['zcode', '-p', 'implement', '--mode', 'yolo', '--no-color']


def test_zcode_node_launcher_sets_provider_and_credential_paths(monkeypatch, tmp_path):
    node = tmp_path / 'node.exe'
    node.write_text('node', encoding='utf-8')
    entry = tmp_path / 'resources' / 'glm' / 'zcode.cjs'
    entry.parent.mkdir(parents=True)
    entry.write_text('entry', encoding='utf-8')
    monkeypatch.setattr(module, 'zcode_launcher', lambda: [str(node), str(entry)])
    environment = module.zcode_environment()
    assert environment['ZCODE_BUILTIN_PROVIDER_CONFIG_FILE'].endswith('zcode-builtin.json')
    assert environment['ZCODE_CREDENTIALS_FILE'].endswith('credentials.json')
    assert environment['NO_COLOR'] == '1'


def make_worker(tmp_path):
    worker = module.UnityWorker(SimpleNamespace(
        server='', token='', repo=str(tmp_path), worktrees=str(tmp_path / 'worktrees'),
        library=str(tmp_path / 'reference-library'), unity=None,
    ))
    return worker


def test_merge_cleanup_removes_git_worktree_and_both_branches(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    origin = tmp_path / "origin.git"

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True, stderr=subprocess.STDOUT).strip()

    git("init", "--bare", str(origin))
    git("init", "-b", "main")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "initial")
    git("remote", "add", "origin", str(origin))
    worker = make_worker(tmp_path)
    worker.repo = repo
    path = worker.worktrees / "task-23"
    branch = "Agent-Orchestrator/ZEL-23"
    git("worktree", "add", "-b", branch, str(path))
    git("push", "origin", branch)
    message = {"task_id": 23, "worktree_path": str(path), "branch_name": branch, "head_sha": git("rev-parse", branch)}

    draft = path / "draft.txt"
    draft.write_text("local edits", encoding="utf-8")
    with pytest.raises(RuntimeError, match="незакоммиченные изменения"):
        asyncio.run(worker.cleanup(message))
    assert draft.exists()
    assert git("ls-remote", "--heads", "origin", branch)

    draft.unlink()
    with pytest.raises(RuntimeError, match="изменилась после merge"):
        asyncio.run(worker.cleanup({**message, "head_sha": "a" * 40}))
    assert path.exists()
    assert git("ls-remote", "--heads", "origin", branch)

    asyncio.run(worker.cleanup(message))
    asyncio.run(worker.cleanup(message))
    assert not path.exists()
    assert "ZEL-23" not in git("worktree", "list")
    assert not git("branch", "--list", branch)
    assert not git("ls-remote", "--heads", "origin", branch)


def test_pi_cleanup_uses_pi_task_directory_and_removes_task_journals(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    origin = tmp_path / "origin.git"

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True, stderr=subprocess.STDOUT).strip()

    git("init", "--bare", str(origin))
    git("init", "-b", "main")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "initial")
    git("remote", "add", "origin", str(origin))
    worker = make_worker(tmp_path)
    worker.repo = repo
    branch = "Agent-Orchestrator/task-23"
    path = worker.worktrees / "pi-task-23"
    git("worktree", "add", "-b", branch, str(path))
    git("push", "origin", branch)

    runs = worker.worktrees / ".pi-runs"
    runs.mkdir(parents=True)
    (runs / "run-a.json").write_text(json.dumps({"task_id": 23, "run_id": "run-a"}), encoding="utf-8")
    (runs / "run-a.tmp").write_text("tmp", encoding="utf-8")
    (runs / "run-a-unity.log").write_text("unity", encoding="utf-8")
    (runs / "run-a-blocked-paths.txt").write_text("blocked", encoding="utf-8")
    (runs / "run-other.json").write_text(json.dumps({"task_id": 24, "run_id": "run-other"}), encoding="utf-8")

    message = {"type": "CLEANUP_WORKTREE", "pi": True, "task_id": 23, "branch_name": branch,
               "worktree_path": str(path), "head_sha": git("rev-parse", branch)}
    asyncio.run(worker.cleanup(message))
    assert not path.exists()
    assert not git("branch", "--list", branch)
    assert not git("ls-remote", "--heads", "origin", branch)
    assert not (runs / "run-a.json").exists()
    assert not (runs / "run-a.tmp").exists()
    assert not (runs / "run-a-unity.log").exists()
    assert not (runs / "run-a-blocked-paths.txt").exists()
    assert (runs / "run-other.json").exists()


def test_pi_cleanup_keeps_everything_when_worktree_is_dirty(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    origin = tmp_path / "origin.git"

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True, stderr=subprocess.STDOUT).strip()

    git("init", "--bare", str(origin))
    git("init", "-b", "main")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "initial")
    git("remote", "add", "origin", str(origin))
    worker = make_worker(tmp_path)
    worker.repo = repo
    branch = "Agent-Orchestrator/task-23"
    path = worker.worktrees / "pi-task-23"
    git("worktree", "add", "-b", branch, str(path))
    git("push", "origin", branch)
    runs = worker.worktrees / ".pi-runs"
    runs.mkdir(parents=True)
    journal = runs / "run-a.json"
    journal.write_text(json.dumps({"task_id": 23, "run_id": "run-a"}), encoding="utf-8")
    (path / "draft.txt").write_text("dirty", encoding="utf-8")

    message = {"type": "CLEANUP_WORKTREE", "pi": True, "task_id": 23, "branch_name": branch,
               "worktree_path": str(path), "head_sha": git("rev-parse", branch)}
    with pytest.raises(RuntimeError, match="незакоммиченные изменения"):
        asyncio.run(worker.cleanup(message))
    assert path.exists()
    assert (path / "draft.txt").exists()
    assert journal.exists()
    assert git("ls-remote", "--heads", "origin", branch)


def test_pi_cleanup_deletes_stale_local_branch_so_the_task_can_be_rerun(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    origin = tmp_path / "origin.git"

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True, stderr=subprocess.STDOUT).strip()

    git("init", "--bare", str(origin))
    git("init", "-b", "main")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "initial")
    git("remote", "add", "origin", str(origin))
    worker = make_worker(tmp_path)
    worker.repo = repo
    branch = "Agent-Orchestrator/task-23"
    path = worker.worktrees / "pi-task-23"
    git("branch", branch)

    message = {"type": "CLEANUP_WORKTREE", "pi": True, "task_id": 23, "branch_name": branch,
               "worktree_path": str(path), "head_sha": git("rev-parse", branch)}
    asyncio.run(worker.cleanup(message))
    assert not git("branch", "--list", branch)
    assert not path.exists()
    # A fresh Pi run must be able to create the same branch/worktree again.
    git("worktree", "add", "-b", branch, str(path))
    assert path.exists()


def windows_registered_pi_worktree(tmp_path):
    """Temporary repo whose Pi worktree is registered by the host Git (Windows Git)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    origin = tmp_path / "origin.git"

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True, stderr=subprocess.STDOUT).strip()

    git("init", "--bare", str(origin))
    git("init", "-b", "main")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "initial")
    git("remote", "add", "origin", str(origin))
    worker = make_worker(tmp_path)
    worker.repo = repo
    branch = "Agent-Orchestrator/task-23"
    path = worker.worktrees / "pi-task-23"
    git("worktree", "add", "-b", branch, str(path))
    git("push", "origin", branch)
    runs = worker.worktrees / ".pi-runs"
    runs.mkdir(parents=True)
    journal = runs / "run-a.json"
    journal.write_text(json.dumps({"task_id": 23, "run_id": "run-a"}), encoding="utf-8")
    message = {"type": "CLEANUP_WORKTREE", "pi": True, "task_id": 23, "branch_name": branch,
               "worktree_path": str(path), "head_sha": git("rev-parse", branch)}
    return SimpleNamespace(worker=worker, git=git, message=message, path=path, journal=journal,
                           registered=lambda: any(
                               module.same_worktree_path(line.removeprefix("worktree "), path)
                               for line in git("worktree", "list", "--porcelain").splitlines()
                               if line.startswith("worktree ")
                           ))


def test_windows_git_location_matches_the_wsl_path_of_the_same_worktree():
    path = PurePosixPath("/mnt/d/projects/app/worktrees/pi-task-82")
    # Windows Git prints the backlink location with a drive letter; WSL Path reads
    # it as a relative name, so the comparison has to go through windows_path.
    assert module.same_worktree_path("D:/projects/app/worktrees/pi-task-82", path)
    assert module.same_worktree_path("d:/Projects/App/worktrees/pi-task-82", path)
    assert not module.same_worktree_path("D:/projects/app/worktrees/pi-task-81", path)
    assert not module.same_worktree_path("D:/elsewhere/pi-task-82", path)
    assert not module.same_worktree_path("relative/pi-task-82", path)
    assert not module.same_worktree_path("/mnt/d/projects/app/worktrees/pi-task-82", PurePosixPath("/mnt/e/other"))


@pytest.mark.skipif(sys.platform != "win32", reason="Needs a drive-letter worktree registration from Windows Git")
def test_pi_cleanup_uses_windows_git_for_a_registered_windows_worktree(tmp_path, monkeypatch):
    setup = windows_registered_pi_worktree(tmp_path)
    location = next(
        line.removeprefix("worktree ") for line in setup.git("worktree", "list", "--porcelain").splitlines()
        if line.startswith("worktree ") and line.endswith("pi-task-23")
    )
    assert module.windows_style_path(location)  # the D:/... backlink WSL Git cannot read
    # Simulate the WSL worker: its own Git has to be replaced by the Windows Git
    # that registered the worktree, for the whole cleanup conversation.
    monkeypatch.setattr(module, "cleanup_needs_windows_git", lambda windows_style: windows_style)
    commands = []
    execute = setup.worker.execute

    async def recording(command, cwd=None, **kwargs):
        commands.append(command)
        return await execute(command, cwd, **kwargs)

    monkeypatch.setattr(setup.worker, "execute", recording)

    asyncio.run(setup.worker.cleanup(setup.message))

    windows_git = module.windows_git_executable()
    assert windows_git
    # Only the discovery of the registration uses the host Git; everything that
    # reads or removes the worktree goes through the Windows Git that owns it.
    assert commands[0] == ["git", "worktree", "list", "--porcelain", "-z"]
    assert all(command[0] == windows_git for command in commands[1:])
    assert [command[1] for command in commands[1:]] == [
        "worktree", "rev-parse", "status", "rev-parse", "ls-remote", "push", "worktree", "branch",
    ]
    assert not setup.path.exists()
    assert not setup.git("branch", "--list", setup.message["branch_name"])
    assert not setup.git("ls-remote", "--heads", "origin", setup.message["branch_name"])
    assert not setup.journal.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Needs a drive-letter worktree registration from Windows Git")
def test_pi_cleanup_refuses_dirty_registered_windows_worktree(tmp_path, monkeypatch):
    setup = windows_registered_pi_worktree(tmp_path)
    (setup.path / "draft.txt").write_text("dirty", encoding="utf-8")
    monkeypatch.setattr(module, "cleanup_needs_windows_git", lambda windows_style: windows_style)

    with pytest.raises(RuntimeError, match="незакоммиченные изменения"):
        asyncio.run(setup.worker.cleanup(setup.message))

    assert setup.path.exists()
    assert (setup.path / "draft.txt").exists()
    assert setup.journal.exists()
    assert setup.registered()
    assert setup.git("ls-remote", "--heads", "origin", setup.message["branch_name"])


def test_pi_cleanup_fails_closed_without_windows_git(tmp_path, monkeypatch):
    setup = windows_registered_pi_worktree(tmp_path)
    monkeypatch.setattr(module, "cleanup_needs_windows_git", lambda windows_style: True)
    monkeypatch.setattr(module, "windows_git_executable", lambda: None)

    with pytest.raises(RuntimeError, match="Windows Git"):
        asyncio.run(setup.worker.cleanup(setup.message))

    assert setup.path.exists()
    assert setup.journal.exists()
    assert setup.registered()
    assert setup.git("ls-remote", "--heads", "origin", setup.message["branch_name"])


def test_cleanup_pi_journals_ignores_broken_json(tmp_path):
    worker = make_worker(tmp_path)
    runs = worker.worktrees / ".pi-runs"
    runs.mkdir(parents=True)
    broken = runs / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    good = runs / "good.json"
    good.write_text(json.dumps({"task_id": 7, "run_id": "good"}), encoding="utf-8")

    worker.cleanup_pi_journals(7)

    assert broken.exists()
    assert not good.exists()


def test_unity_command_uses_windows_project_and_log_paths(tmp_path):
    worker = make_worker(tmp_path)
    worker.unity = 'Unity.exe'
    command = worker.unity_command(Path('/mnt/d/projects/Project_3/zelya-worktrees/task-63'))
    assert command[command.index('-projectPath') + 1] == 'D:\\projects\\Project_3\\zelya-worktrees\\task-63'
    assert command[command.index('-logFile') + 1] == 'D:\\projects\\Project_3\\zelya-worktrees\\task-63\\unity-build.log'


def test_prepare_library_is_local_to_the_worktree(tmp_path):
    worker = make_worker(tmp_path)
    first = tmp_path / 'worktrees' / 'task-1'
    second = tmp_path / 'worktrees' / 'task-2'
    asyncio.run(worker.prepare_library(first))
    asyncio.run(worker.prepare_library(second))
    assert (first / 'Library').is_dir()
    assert (second / 'Library').is_dir()
    assert not (first / 'Library').is_symlink()
    assert first / 'Library' != second / 'Library'


def test_existing_worktree_is_not_reset(tmp_path):
    worker = make_worker(tmp_path)
    path = tmp_path / 'worktrees' / 'task-1'

    def git(*args):
        subprocess.run(['git', *args], cwd=tmp_path, check=True, capture_output=True)

    git('init', '-b', 'main')
    git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '--allow-empty', '-m', 'initial')
    git('worktree', 'add', '-b', 'feat/task-1', str(path))
    marker = path / 'changes.txt'
    marker.write_text('keep', encoding='utf-8')

    async def checked(command, cwd=None):
        if command != ['git', 'fetch', 'origin', 'main']:
            raise AssertionError(f'Неожиданная команда: {command}')
        return ''

    worker.checked = checked
    result = asyncio.run(worker.prepare_worktree(1, 'feat/task-1'))
    assert result == path
    assert marker.read_text(encoding='utf-8') == 'keep'
    with pytest.raises(RuntimeError, match='не является рабочей копией ветки'):
        asyncio.run(worker.prepare_worktree(1, 'feat/task-2'))


def test_incomplete_worktree_preserves_files_and_fails_before_preparing_library(tmp_path):
    worker = make_worker(tmp_path)
    path = worker.worktrees / 'task-1'
    path.mkdir(parents=True)
    marker = path / 'changes.txt'
    marker.write_text('keep', encoding='utf-8')

    async def checked(command, cwd=None):
        assert command == ['git', 'fetch', 'origin', 'main']
        return ''

    worker.checked = checked
    with pytest.raises(RuntimeError, match='существует без метаданных Git worktree'):
        asyncio.run(worker.prepare_worktree(1, 'feat/task-1'))
    assert marker.read_text(encoding='utf-8') == 'keep'
    assert not (path / 'Library').exists()


@pytest.mark.skipif(sys.platform == 'win32', reason='Exercises the WSL Git pointer')
def test_portable_worktree_gitfile_preserves_git_discovery_and_registration(tmp_path, monkeypatch):
    repo = tmp_path / 'repo'
    repo.mkdir()
    path = tmp_path / 'worktrees' / 'task-1'

    def git(cwd, *args):
        return subprocess.check_output(['git', *args], cwd=cwd, text=True, stderr=subprocess.STDOUT).strip()

    git(repo, 'init', '-b', 'main')
    git(repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '--allow-empty', '-m', 'initial')
    git(repo, 'worktree', 'add', '-b', 'feat/task-1', str(path))
    monkeypatch.setattr(module, 'windows_path', lambda local: 'D:/' + local.relative_to(tmp_path).as_posix())

    module.make_gitfile_portable(path)
    module.make_gitfile_portable(path)

    assert (path / '.git').read_text(encoding='utf-8').strip() == 'gitdir: ../../repo/.git/worktrees/task-1'
    assert git(path, 'symbolic-ref', '--short', 'HEAD') == 'feat/task-1'
    assert f'worktree {path}' in git(repo, 'worktree', 'list', '--porcelain')


def test_worktree_is_created_on_issue_key_branch(tmp_path):
    worker = make_worker(tmp_path)
    commands = []

    async def checked(command, cwd=None):
        commands.append(command)
        return ''

    async def execute(command, cwd=None):
        commands.append(command)
        return 1, ''

    worker.checked = checked
    worker.execute = execute
    result = asyncio.run(worker.prepare_worktree(23, 'Agent-Orchestrator/ZEL-23'))
    assert result == worker.worktrees / 'task-23'
    assert commands == [
        ['git', 'fetch', 'origin', 'main'],
        ['git', 'show-ref', '--verify', 'refs/heads/Agent-Orchestrator/ZEL-23'],
        ['git', 'worktree', 'add', '-b', 'Agent-Orchestrator/ZEL-23', str(result), 'origin/main'],
    ]


def test_worktree_rejects_branch_names_outside_the_naming(tmp_path):
    worker = make_worker(tmp_path)

    async def unexpected(command, cwd=None):
        raise AssertionError(f'Неожиданная команда: {command}')

    worker.checked = worker.execute = unexpected
    for branch in ('main', 'codex/zelya-1', 'Agent-Orchestrator/-main', 'Agent-Orchestrator/ZEL-23/extra'):
        with pytest.raises(ValueError):
            asyncio.run(worker.prepare_worktree(23, branch))


def test_terminate_process_escalates_to_kill(tmp_path):
    worker = make_worker(tmp_path)

    class Process:
        returncode = None
        terminated = False
        killed = False

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.killed = True
            self.returncode = -9

        async def wait(self):
            while self.returncode is None:
                await asyncio.sleep(0)
            return self.returncode

    process = Process()
    asyncio.run(worker.terminate_process(process, timeout=0.01))
    assert process.terminated
    assert process.killed
    assert process.returncode == -9


def test_cancel_waits_for_worker_command_to_stop(tmp_path, monkeypatch):
    worker = make_worker(tmp_path)

    async def scenario():
        launched = asyncio.Event()
        start_process = worker.start_process
        process = None

        async def record_process(*args, **kwargs):
            nonlocal process
            process = await start_process(*args, **kwargs)
            launched.set()
            return process

        monkeypatch.setattr(worker, "start_process", record_process)
        job = asyncio.create_task(worker.execute([sys.executable, "-c", "import time; time.sleep(60)"]))
        worker.jobs[1] = job
        await asyncio.wait_for(launched.wait(), timeout=5)
        await worker.cancel(1)

        assert job.cancelled()
        assert process is not None and process.returncode is not None

    asyncio.run(scenario())


def test_finish_consumer_cancels_a_stuck_reader(tmp_path):
    worker = make_worker(tmp_path)

    async def scenario():
        consumer = asyncio.create_task(asyncio.Event().wait())
        await worker.finish_consumer(consumer, timeout=0.01)
        assert consumer.cancelled()

    asyncio.run(scenario())


def agent_result(exit_code=0, *, timed_out=False, rate_limited=False, output=''):
    return {
        'exit_code': exit_code, 'output': output, 'rate_limited': rate_limited,
        'timed_out': timed_out, 'input_tokens': 0, 'output_tokens': 0, 'cache_tokens': 0, 'estimated': True,
    }


def fallback_worker(tmp_path, answers):
    worker = make_worker(tmp_path)
    worker.logs = []
    calls = []

    async def run_agent(task_id, path, config, prompt, timeout, run_id=None, publish_usage=None):
        calls.append(config)
        answer = answers[len(calls) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def log(task_id, text):
        worker.logs.append(text)

    worker.run_agent = run_agent
    worker.log = log
    return worker, calls


def run_fallback(worker, config, triggers=None):
    triggers = triggers or {'rate_limit': True, 'exit_code': True, 'timeout': True, 'timeout_minutes': 20}
    return asyncio.run(worker.run_with_fallback(1, Path('.'), 'prompt', config, triggers))


KIMI = {'cli': 'kimi', 'model': 'kimi-code/k3.1-pro'}
ZCODE = {'cli': 'zcode', 'model': 'account:zai/GLM-5.4'}


def test_failed_primary_switches_to_fallback(tmp_path):
    worker, calls = fallback_worker(tmp_path, [{**agent_result(1), "input_tokens": 5, "estimated": False}, {**agent_result(0), "input_tokens": 12, "estimated": False}])
    models = []

    async def send(message):
        if message['type'] == 'TASK_MODEL':
            models.append((len(calls), message['model_used'], message['is_fallback']))

    worker.send = send
    selected, result = asyncio.run(worker.run_with_fallback(1, tmp_path, 'prompt', {'primary': KIMI, 'fallback': [ZCODE]}, {}, run_id=4))
    assert [call['cli'] for call in calls] == ['kimi', 'zcode']
    assert models == [(0, KIMI['model'], False), (1, ZCODE['model'], True)]
    assert selected == ZCODE
    assert result['exit_code'] == 0
    assert result['input_tokens'] == 17
    assert any('kimi (kimi-code/k3.1-pro): код возврата 1. Переключаюсь на fallback: zcode (account:zai/GLM-5.4)' in line for line in worker.logs)


def test_unlaunchable_fallback_does_not_abort_the_stage(tmp_path):
    worker, calls = fallback_worker(tmp_path, [ValueError('Для Custom CLI укажите command'), agent_result(0)])
    selected, result = run_fallback(worker, {'primary': KIMI, 'fallback': [ZCODE]})
    assert [call['cli'] for call in calls] == ['kimi', 'zcode']
    assert selected == ZCODE
    assert any('не удалось запустить CLI' in line and 'zcode' in line for line in worker.logs)


def test_all_configs_failed_reports_each_reason(tmp_path):
    worker, _ = fallback_worker(tmp_path, [agent_result(1), ValueError('boom')])
    with pytest.raises(RuntimeError) as error:
        run_fallback(worker, {'primary': KIMI, 'fallback': [ZCODE]})
    message = str(error.value)
    assert 'kimi (kimi-code/k3.1-pro): код возврата 1' in message
    assert 'zcode (account:zai/GLM-5.4): boom' in message


def test_timeout_is_reported_with_the_limit(tmp_path):
    worker, _ = fallback_worker(tmp_path, [agent_result(-15, timed_out=True), agent_result(0)])
    run_fallback(worker, {'primary': KIMI, 'fallback': [ZCODE]}, {'timeout': True, 'timeout_minutes': 7})
    assert any('таймаут 7 мин' in line for line in worker.logs)


def test_limit_is_reported_only_by_error_lines():
    assert module.rate_limited_line("ERROR: You've hit your usage limit.")
    assert module.rate_limited_line('{"type":"error","message":"rate limit exceeded"}')
    assert not module.rate_limited_line('HTTP 429 means the rate limit is exceeded.')
    assert not module.rate_limited_line('{"type":"assistant","message":{"content":[{"type":"text","text":"rate limit"}]}}')


def test_pi_failure_reason_is_exact_signal_not_duration():
    from pi_adapter import PiError, PiResult

    assert module.pi_failure_reason(exc=PiError("deadline exceeded", reason="timeout")) == "timeout"
    assert module.pi_failure_reason(exc=TimeoutError()) == "timeout"
    assert module.pi_failure_reason(result=PiResult("started", "", "aborted", None, ())) == "aborted"
    assert module.pi_failure_reason(result=PiResult("started", "", "error", "provider failure", ())) == "provider"
    assert module.pi_failure_reason(exc=RuntimeError("boom")) == "unknown"
    assert module.sanitize_pi_failure_reason("timeout") == "timeout"
    assert module.sanitize_pi_failure_reason("duration") == "unknown"


def run_cli(tmp_path, body, messages=None, run_id=None):
    worker = make_worker(tmp_path)
    script = tmp_path / 'cli.py'
    script.write_text('import sys, time\n' + body, encoding='utf-8')
    async def send(message):
        if messages is not None:
            messages.append(message)

    worker.send = send
    config = {'cli': 'custom', 'command': f'"{sys.executable}" "{script}"'}
    return asyncio.run(worker.run_agent(1, tmp_path, config, 'implement', 1, run_id))


def test_worker_reports_the_prompt_passed_to_cli(tmp_path):
    messages = []
    result = run_cli(tmp_path, "sys.stdout.write(sys.argv[1])\n", messages, run_id=7)

    assert result['exit_code'] == 0
    assert messages == [{'type': 'TASK_PROMPT', 'task_id': 1, 'run_id': 7, 'prompt': result['output']}]
    assert result['output'].startswith('implement\n\nДля Live Logs')


def test_kimi_worker_reports_live_and_final_windows_usage(monkeypatch, tmp_path):
    worker = make_worker(tmp_path)
    cwd = PureWindowsPath(r'D:\worktrees\task-1')
    monkeypatch.setattr(worker, 'kimi_usage_location', lambda *args: asyncio.sleep(0, result=(tmp_path, cwd)))
    script = tmp_path / 'kimi.py'
    script.write_text(
        'import json, time\n'
        'from pathlib import Path\n'
        'session = Path("sessions/worktree/session_12345678-1234-1234-1234-123456789abc")\n'
        'wire = session / "agents/main/wire.jsonl"\n'
        'wire.parent.mkdir(parents=True)\n'
        f'(session / "state.json").write_text(json.dumps(dict(cwd={str(cwd).lower()!r}, createdAt=time.time_ns() // 1000000)))\n'
        'record = json.dumps(dict(type="usage.record", usage=dict(inputOther=10, inputCacheRead=20, output=3))) + "\\n"\n'
        'wire.write_text(record)\n'
        'for _ in range(200):\n'
        '    if Path("reported").exists():\n'
        '        break\n'
        '    time.sleep(.05)\n'
        'else:\n'
        '    raise SystemExit("usage did not arrive while the CLI was running")\n'
        'with wire.open("a") as stream:\n'
        '    stream.write(record)\n'
        'print(json.dumps(dict(type="session.resume_hint", session_id=session.name)))\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(worker, 'command', lambda *args: [sys.executable, str(script)])
    updates = []

    async def send(message):
        if message['type'] == 'TASK_USAGE':
            updates.append(tuple(message[key] for key in module.FIELDS))
            (tmp_path / 'reported').touch()

    worker.send = send
    _, result = asyncio.run(worker.run_with_fallback(
        1, tmp_path, 'implement', {'primary': KIMI}, {}, run_id=7,
        previous_usage={'input_tokens': 5, 'cache_tokens': 8, 'output_tokens': 2},
    ))

    assert updates == [(15, 28, 5), (25, 48, 8)]
    assert tuple(result[key] for key in module.FIELDS) == updates[-1]
    assert result['usage_partial'] is False


def test_kimi_worker_reuses_the_session_saved_on_cancel(monkeypatch, tmp_path):
    worker = make_worker(tmp_path)
    worker.worktrees.mkdir()
    session_id = "session_12345678-1234-1234-1234-123456789abc"
    script = tmp_path / "kimi.py"
    script.write_text(
        "import json, sys, time\n"
        "from pathlib import Path\n"
        f"session_id = {session_id!r}\n"
        "if '--session' in sys.argv:\n"
        "    assert sys.argv[-2:] == ['--session', session_id]\n"
        "    Path('resumed').touch()\n"
        "    print(json.dumps(dict(type='session.resume_hint', session_id=session_id)))\n"
        "else:\n"
        "    session = Path('sessions/worktree') / session_id\n"
        "    session.mkdir(parents=True)\n"
        "    temp = session / 'state.tmp'\n"
        "    temp.write_text(json.dumps(dict(cwd=str(Path.cwd()), createdAt=time.time_ns() // 1000000)))\n"
        "    temp.rename(session / 'state.json')\n"
        "    Path('started').touch()\n"
        "    time.sleep(30)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(worker, "command", lambda *args: [sys.executable, str(script)])
    monkeypatch.setattr(worker, "kimi_usage_location", lambda *args: asyncio.sleep(0, result=(tmp_path, tmp_path)))

    async def scenario():
        async def send(message):
            pass

        worker.send = send
        config = {"primary": KIMI}
        job = asyncio.create_task(worker.run_with_fallback(1, tmp_path, "implement", config, {}, run_id=7))
        worker.jobs[1] = job
        async with asyncio.timeout(5):
            while not (tmp_path / "started").exists():
                await asyncio.sleep(0.02)
        await worker.cancel(1)
        assert job.cancelled()
        _, result = await worker.run_with_fallback(
            1, tmp_path, "implement", config, {}, run_id=8, paused_run_id=7,
        )
        assert result["exit_code"] == 0
        assert (tmp_path / "resumed").exists()

    asyncio.run(scenario())


def test_run_agent_reads_long_lines_and_ignores_limit_words_in_prose(tmp_path):
    messages = []
    result = run_cli(
        tmp_path,
        "from pathlib import Path\n"
        "next(Path.cwd().glob('.orchestrator-progress-*/updates.txt')).write_text('Проверки прошли.\\n', encoding='utf-8')\n"
        "sys.stdout.write('x' * 200_000 + '\\n')\n"
        "sys.stdout.write('HTTP 429 means the rate limit is exceeded.\\n')\n",
        messages,
    )
    assert result['exit_code'] == 0
    assert result['rate_limited'] is False
    assert result['output'] == 'x' * 200_000 + '\nHTTP 429 means the rate limit is exceeded.\n'
    assert messages == [
        {'type': 'LOG_CHUNK', 'task_id': 1, 'chunk': 'Проверки прошли.\n', 'format': 'activity'},
    ]


def test_run_agent_reports_a_limit_of_a_failed_cli(tmp_path):
    result = run_cli(tmp_path, "print(\"You've hit your usage limit. Try again later.\")\nsys.exit(1)\n")
    assert (result['exit_code'], result['rate_limited']) == (1, True)


def test_run_agent_stops_a_cli_that_reports_a_limit(tmp_path):
    result = run_cli(tmp_path, "print('ERROR: rate limit exceeded', flush=True)\ntime.sleep(30)\n")
    assert result['rate_limited'] is True
    assert result['timed_out'] is False
    assert result['exit_code'] != 0


def implementation_details():
    return {
        'purpose': 'Сохранять прогресс после перезапуска игры.',
        'changes': ['Добавлено сохранение прогресса в файл.'],
        'implementation': ['SaveSystem сериализует состояние перед выходом.'],
        'before': 'После перезапуска прогресс терялся.',
        'after': 'Сохранённое состояние восстанавливается при запуске.',
        'validation': ['pytest tests/test_save.py — успешно'],
        'review_focus': ['Проверить обработку повреждённого файла.'],
    }


def test_pr_body_contains_implementation_and_verified_results(tmp_path):
    path = tmp_path / module.PR_DETAILS_FILE
    path.write_text(json.dumps(implementation_details()), encoding='utf-8')
    details = module.read_pr_details(path)
    body = module.format_pr_body(
        details, 42, 'Unity batchmode завершился успешно.', 'SaveSystem.cs | 20 +++',
        'ZEL-42', 'https://tracker.example/ZEL-42',
    )
    for heading in ('## Цель', '## Что сделано', '## Как реализовано', '## Было', '## Стало', '## Проверка', '## Область изменений', '## На что обратить внимание при ревью'):
        assert heading in body
    assert 'Добавлено сохранение прогресса в файл.' in body
    assert 'Unity batchmode завершился успешно.' in body
    assert 'pytest tests/test_save.py — успешно' in body
    assert 'SaveSystem.cs | 20 ++' in body
    assert '[ZEL-42](https://tracker.example/ZEL-42)' in body
    assert 'Задача оркестратора №42' in body


def test_pr_details_require_specific_content_and_omit_empty_review_focus(tmp_path):
    path = tmp_path / module.PR_DETAILS_FILE
    details = implementation_details()
    details['changes'] = []
    path.write_text(json.dumps(details), encoding='utf-8')
    with pytest.raises(RuntimeError, match='changes'):
        module.read_pr_details(path)

    details = implementation_details()
    details['review_focus'] = []
    details['validation'] = []
    body = module.format_pr_body(details, 1, 'Сборка не запускалась.', '')
    assert '## На что обратить внимание при ревью' not in body
    assert 'Нет изменений относительно origin/main.' in body


@pytest.mark.parametrize("repair,resume", [(False, False), (True, False), (False, True)])
def test_assign_creates_pr_from_summary_and_keeps_service_files_out_of_commit(tmp_path, repair, resume):
    worker = make_worker(tmp_path)
    path = tmp_path / 'task-worktree'
    path.mkdir()
    worker.worktrees.mkdir()
    commands = []
    prompts = []
    sent = []

    async def prepare_worktree(task_id, branch):
        return path

    async def run_with_fallback(task_id, worktree, prompt, config, triggers, run_id, previous_usage=None):
        if prompts:
            assert previous_usage is not None
            assert "Test.cs(3,2): error CS0161" in prompt
        prompts.append(prompt)
        (path / module.PR_DETAILS_FILE).write_text(json.dumps(implementation_details()), encoding='utf-8')
        return KIMI, agent_result(output='raw CLI output')

    async def run_unity(worktree, task_id):
        if repair and len(prompts) == 1:
            raise module.UnityCompilationError("Test.cs(3,2): error CS0161")
        return 'Unity batchmode завершился успешно.'

    create_attempts = 0
    body = ""

    async def checked(command, cwd=None):
        nonlocal create_attempts, body
        commands.append(command)
        if command[:2] == ['git', 'rev-parse']:
            return 'validated-head'
        if command == ['git', 'status', '--porcelain']:
            return '' if create_attempts else ' M SaveSystem.cs'
        if command == ['git', 'add', '-A']:
            assert not (path / 'orchestrator-tech-doc.md').exists()
            assert not (path / module.PR_DETAILS_FILE).exists()
        if command[:3] == ['git', 'diff', '--stat']:
            return 'SaveSystem.cs | 20 +++\n'
        if command[:3] == ['gh', 'pr', 'list']:
            return ''
        if command[:3] == ['gh', 'pr', 'create']:
            create_attempts += 1
            if resume and create_attempts == 1:
                raise RuntimeError('remote unavailable')
            body = Path(command[-1]).read_text(encoding='utf-8')
            return 'https://github.example/org/repo/pull/42\n'
        return ''

    async def send(message):
        sent.append(message)

    worker.prepare_worktree = prepare_worktree
    worker.run_with_fallback = run_with_fallback
    worker.run_unity = run_unity
    worker.checked = checked
    worker.send = send
    message = {
        'task_id': 42,
        'run_id': 7,
        'branch_name': 'Agent-Orchestrator/ZEL-42',
        'task_title': 'Сохранение прогресса',
        'task_description': 'Прогресс должен переживать перезапуск.',
        'external_issue_key': 'ZEL-42',
        'external_issue_url': 'https://tracker.example/ZEL-42',
        'tech_doc_content': '# Технический документ',
        'review_comments_content': '',
        'agent_config': {'primary': KIMI, 'fallback': [], 'triggers': {}, 'role_prompt': 'Unity developer'},
    }
    asyncio.run(worker.assign(message))
    if resume:
        assert sent[-1]['type'] == 'TASK_FAILED'
        asyncio.run(worker.assign({**message, 'run_id': 8}))
        assert len(prompts) == 1
        assert not list(worker.worktrees.glob('*.json'))

    commits = [command for command in commands if command[:2] == ['git', 'commit']]
    assert commits == [[
        'git', 'commit', '-m',
        'ZEL-42 https://tracker.example/ZEL-42 Сохранять прогресс после перезапуска игры.',
    ]]
    create = next(command for command in commands if command[:3] == ['gh', 'pr', 'create'])
    assert create[create.index('--title') + 1] == 'Сохранение прогресса'
    assert '## Что сделано' in body
    assert 'SaveSystem сериализует состояние перед выходом.' in body
    assert 'raw CLI output' not in body
    assert 'Прогресс должен переживать перезапуск.' in prompts[0]
    assert module.PR_DETAILS_CONTRACT in prompts[0]
    completed = next(message for message in sent if message['type'] == 'TASK_COMPLETED')
    assert completed['pr_url'] == 'https://github.example/org/repo/pull/42'
    assert body in completed['report']
    assert completed['pr_url'] in completed['report']
    assert 'raw CLI output' not in completed['report']


def test_existing_pr_is_updated_instead_of_reused_unchanged(tmp_path):
    worker = make_worker(tmp_path)
    commands = []

    async def checked(command, cwd=None):
        commands.append(command)
        if command[:3] == ['gh', 'pr', 'list']:
            return 'https://github.example/org/repo/pull/42\n'
        assert command[:3] == ['gh', 'api', '--hostname']
        assert 'repos/org/repo/pulls/42' in command
        assert json.loads(Path(command[command.index('--input') + 1]).read_text()) == {
            'title': 'Title', 'body': 'Updated body',
        }
        return ''

    worker.checked = checked
    url = asyncio.run(worker.upsert_pr(tmp_path, 'Agent-Orchestrator/ZEL-42', 'Title', 'Updated body'))
    assert url == 'https://github.example/org/repo/pull/42'
    assert len(commands) == 2


@pytest.mark.parametrize("first_output,close_code,expected", [
    ("another Unity instance is running with this project open", 0, ["unity", "close", "unity"]),
    ("another Unity instance is running with this project open", 2, ["unity", "close"]),
    ("compilation failed", 0, ["unity"]),
])
def test_unity_retries_only_after_editor_closes(tmp_path, first_output, close_code, expected):
    worker = make_worker(tmp_path)
    worker.unity = "Unity.exe"
    calls = []

    async def execute(command):
        if "-EncodedCommand" in command:
            calls.append("close")
            return close_code, ""
        calls.append("unity")
        return (1, first_output) if len(calls) == 1 else (0, "")

    worker.execute = execute
    if expected[-1] == "unity" and len(expected) > 1:
        asyncio.run(worker.run_unity(tmp_path, 59))
    else:
        with pytest.raises(RuntimeError):
            asyncio.run(worker.run_unity(tmp_path, 59))
    assert calls == expected


def test_compiler_error_includes_unique_diagnostics(tmp_path):
    worker = make_worker(tmp_path)
    worker.unity = "Unity.exe"
    diagnostic = "Assets/Test.cs(3,2): error CS0161: missing return"
    (tmp_path / "unity-build.log").write_text((diagnostic + "\n") * 2)

    async def execute(command):
        return 1, "Scripts have compiler errors."

    worker.execute = execute
    with pytest.raises(module.UnityCompilationError) as error:
        asyncio.run(worker.run_unity(tmp_path, 59))
    assert str(error.value).count(diagnostic) == 1


@pytest.mark.parametrize("failure", [None, "unity", "push", "active"])
def test_pi_assign_checks_unity_and_publishes_sha_without_pr(tmp_path, monkeypatch, failure):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from pi_adapter import ActiveAgent, PiResult, RootSnapshot, Subagent, SubagentUsage

    async def scenario():
        worker = module.UnityWorker(SimpleNamespace(server="ws://example/ws/worker", token="fake",
                                                    repo=tmp_path, worktrees=tmp_path / "worktrees",
                                                    unity="fake-unity", pi_config=module.PiConfig()))
        checkout = tmp_path / "checkout"
        worker.prepare_pi_worktree = AsyncMock(return_value=(checkout, "a" * 40))
        worker.check_pi_checkout = AsyncMock()
        worker.upsert_pr = AsyncMock(side_effect=AssertionError("No Draft PR"))
        worker.publish = AsyncMock(side_effect=AssertionError("No legacy publish"))
        worker.send = AsyncMock()
        commands = []

        async def fake_pi(path, prompt, *, config, on_active_agents, on_subagents=None, on_root_snapshot=None, containment_id=None, **kwargs):
            assert path == checkout and config is worker.pi_config
            assert "approved plan body" in prompt and "review body" in prompt
            agent = ActiveAgent("one", "worker", "parent")
            on_active_agents((agent,))
            if on_subagents is not None:
                on_subagents((Subagent("one", "worker", parent_id="parent", status="running",
                                       usage=SubagentUsage(7, 2, 1, 1, 11, "messages")),))
            if on_root_snapshot is not None:
                on_root_snapshot(RootSnapshot(status="completed", model="fake/model", thinking="low",
                                              usage=SubagentUsage(30, 5, 4, 3, 42, "terminal")))
            await asyncio.sleep(0)
            return PiResult("started", "implemented", "stop", None, (agent,) if failure == "active" else ())

        async def execute(argv):
            commands.append(argv[0])
            return (1 if failure == "unity" else 0), ""

        async def checked(argv, cwd):
            assert cwd == checkout
            if argv[1] in ("diff", "ls-files"):
                return ""
            if argv[1] == "status":
                if "--porcelain=v1" in argv:
                    return " M file"
                commands.append(argv[1])
                return " M file"
            commands.append(argv[1])
            if argv[1] == "rev-parse":
                return "b" * 40
            if argv[1] == "push":
                assert argv == ["git", "push", "origin", f"{'b' * 40}:refs/heads/{request['branch_name']}"]
                if failure == "push":
                    raise RuntimeError("connection lost")
            return ""

        worker.execute = execute
        worker.checked = checked
        monkeypatch.setattr(module, "run_pi", fake_pi)
        request = dict(type="PI_UNITY_ASSIGN", version=1, task_id=1, run_id=uuid4().hex, request_id=uuid4().hex,
                       branch_name="Agent-Orchestrator/task-1", approved_plan="approved plan body", review_notes="review body")
        await worker.assign_pi({**request, "version": 2})
        worker.send.assert_not_awaited()
        await worker.assign_pi(request)
        messages = [call.args[0] for call in worker.send.call_args_list]
        assert [message["type"] for message in messages] == ["PI_UNITY_ROSTER", "PI_UNITY_ROSTER", "PI_UNITY_RESULT"]
        assert all(module.correlation(message) == module.correlation(request) for message in messages)
        assert messages[0]["active_agents"] == [{"id": "one", "type": "worker", "parent_id": "parent"}]
        assert messages[0]["subagents"][0]["id"] == "one"
        assert messages[0]["subagents"][0]["usage"]["total_tokens"] == 11
        assert messages[0]["root"]["status"] == "completed"
        assert messages[0]["root"]["usage"]["total_tokens"] == 42
        assert messages[1]["active_agents"] == []
        assert messages[1]["subagents"] == messages[0]["subagents"]
        assert messages[1]["root"] == messages[0]["root"]
        result = messages[-1]
        if failure == "active":
            assert commands == [] and result["status"] == "failed"
            assert result["reason"] == "unknown"
        elif failure == "unity":
            assert commands == ["fake-unity"] and result["status"] == "failed"
            assert result["reason"] == "unknown"
        else:
            assert commands == ["fake-unity", "status", "add", "commit", "rev-parse", "push"]
            assert result["sha"] == "b" * 40
            assert result["status"] == ("uncertain" if failure else "completed")
            if failure:
                assert result["reason"] == "unknown"
            else:
                assert "reason" not in result
        journal = worker.worktrees / ".pi-runs" / f"{request['run_id']}.json"
        saved = json.loads(journal.read_text(encoding="utf-8"))
        assert saved["status"] == result["status"]
        assert saved.get("reason") == result.get("reason")
        worker.publish.assert_not_awaited()
        worker.upsert_pr.assert_not_awaited()
        # A fresh worker instance still must not execute a reused run ID.
        fresh = module.UnityWorker(SimpleNamespace(server=worker.server, token=worker.token, repo=worker.repo,
                                                   worktrees=worker.worktrees, unity=worker.unity, pi_config=worker.pi_config))
        fresh.prepare_pi_worktree = AsyncMock()
        fresh.send = AsyncMock()
        await fresh.assign_pi({**request, "request_id": uuid4().hex})
        fresh.prepare_pi_worktree.assert_not_awaited()
        assert fresh.send.call_args.args[0]["status"] == "uncertain"

    asyncio.run(scenario())


@pytest.mark.parametrize("mode,reason", [
    ("aborted", "aborted"), ("provider", "provider"), ("timeout", "timeout"),
])
def test_pi_assign_reports_sanitized_reason_and_prompt_rules(tmp_path, monkeypatch, mode, reason):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from pi_adapter import PiError, PiResult

    async def scenario():
        worker = module.UnityWorker(SimpleNamespace(server="ws://example/ws/worker", token="fake",
                                                    repo=tmp_path, worktrees=tmp_path / "worktrees",
                                                    unity="fake-unity", pi_config=module.PiConfig()))
        checkout = tmp_path / "checkout"
        worker.prepare_pi_worktree = AsyncMock(return_value=(checkout, "a" * 40))
        worker.check_pi_checkout = AsyncMock()
        worker.checked = AsyncMock(return_value="")
        worker.send = AsyncMock()
        seen_prompt = {}

        async def fake_pi(path, prompt, *, config, on_active_agents, on_subagents=None, on_root_snapshot=None, containment_id=None, **kwargs):
            seen_prompt["prompt"] = prompt
            if mode == "timeout":
                raise PiError("Pi RPC deadline exceeded", reason="timeout")
            if mode == "aborted":
                return PiResult("started", "", "aborted", None, ())
            return PiResult("started", "", "error", "provider failure", ())

        monkeypatch.setattr(module, "run_pi", fake_pi)
        request = dict(type="PI_UNITY_ASSIGN", version=1, task_id=1, run_id=uuid4().hex,
                       request_id=uuid4().hex, branch_name="Agent-Orchestrator/task-1",
                       approved_plan="approved plan body", review_notes="review body")
        await worker.assign_pi(request)
        result = worker.send.call_args.args[0]
        assert result["type"] == "PI_UNITY_RESULT"
        assert result["status"] == "failed"
        assert result["reason"] == reason
        assert "YouGile" in seen_prompt["prompt"]
        assert "blocker" in seen_prompt["prompt"]
        journal = worker.worktrees / ".pi-runs" / f"{request['run_id']}.json"
        saved = json.loads(journal.read_text(encoding="utf-8"))
        assert saved["reason"] == reason

    asyncio.run(scenario())


def test_pi_socket_ignores_legacy_and_cancels_local_job_on_disconnect(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    async def scenario():
        worker = module.UnityWorker(SimpleNamespace(server="ws://example/ws/worker", token="fake",
                                                    repo=tmp_path, worktrees=tmp_path, unity="unity",
                                                    pi_config=module.PiConfig()))
        worker.assign = AsyncMock()
        started, stopped = asyncio.Event(), asyncio.Event()
        request = dict(type="PI_UNITY_ASSIGN", version=1, task_id=1, run_id=uuid4().hex, request_id=uuid4().hex,
                       branch_name="Agent-Orchestrator/task-1", approved_plan="plan", review_notes="")

        async def assign_pi(message):
            assert message == request
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        class Socket:
            subprotocol = module.PI_SUBPROTOCOL

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def __aiter__(self):
                yield json.dumps({"type": "ASSIGN_TASK", "task_id": 1})
                yield json.dumps(request)
                await asyncio.wait_for(started.wait(), timeout=1)
                yield json.dumps(request)  # Duplicate while active is ignored.

        def connect(url, *, additional_headers, subprotocols, ping_interval):
            assert url == "ws://example/ws/worker/pi-v1"
            assert subprotocols == [module.PI_SUBPROTOCOL]
            return Socket()

        worker.assign_pi = AsyncMock(side_effect=assign_pi)
        monkeypatch.setattr(module.websockets, "connect", connect)
        await worker.connect_pi()
        worker.assign.assert_not_awaited()
        worker.assign_pi.assert_awaited_once_with(request)
        assert stopped.is_set()
        assert worker.websocket is None

    asyncio.run(scenario())


def test_pi_socket_handles_cleanup_and_rejects_cleanup_of_active_assignment(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    async def scenario():
        worker = module.UnityWorker(SimpleNamespace(server="ws://example/ws/worker", token="fake",
                                                    repo=tmp_path, worktrees=tmp_path, unity="unity",
                                                    pi_config=module.PiConfig()))
        worker.send = AsyncMock()
        worker.cleanup = AsyncMock()
        started = asyncio.Event()
        request = dict(type="PI_UNITY_ASSIGN", version=1, task_id=1, run_id=uuid4().hex, request_id=uuid4().hex,
                       branch_name="Agent-Orchestrator/task-1", approved_plan="plan", review_notes="")
        cleanup = dict(type="CLEANUP_WORKTREE", pi=True, task_id=1,
                       branch_name="Agent-Orchestrator/task-1", worktree_path=None)

        async def assign_pi(message):
            assert message == request
            started.set()
            try:
                await asyncio.Future()
            finally:
                pass

        class Socket:
            subprotocol = module.PI_SUBPROTOCOL

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def __aiter__(self):
                yield json.dumps(cleanup)
                yield json.dumps(request)
                await asyncio.wait_for(started.wait(), timeout=1)
                yield json.dumps(cleanup)

        def connect(url, *, additional_headers, subprotocols, ping_interval):
            assert url == "ws://example/ws/worker/pi-v1"
            assert subprotocols == [module.PI_SUBPROTOCOL]
            return Socket()

        worker.assign_pi = AsyncMock(side_effect=assign_pi)
        monkeypatch.setattr(module.websockets, "connect", connect)
        await worker.connect_pi()
        worker.cleanup.assert_awaited_once_with(cleanup)
        types = [call.args[0]["type"] for call in worker.send.await_args_list]
        assert types == ["WORKTREE_CLEANED", "WORKTREE_CLEANUP_FAILED"]
        assert worker.websocket is None

    asyncio.run(scenario())


@pytest.mark.parametrize('origin_matches', [True, False])
def test_guarded_pi_worker_checks_push_url_and_leases_the_approved_base(tmp_path, monkeypatch, origin_matches):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    worker = module.UnityWorker(SimpleNamespace(server='ws://example/ws/worker', token='fake', repo=tmp_path,
        worktrees=tmp_path / 'worktrees', unity='unity', pi_config=module.PiConfig()))
    base, sha = 'a' * 40, 'b' * 40
    request = dict(type='PI_UNITY_ASSIGN', version=1, task_id=1, run_id=uuid4().hex, request_id=uuid4().hex,
                   branch_name='Agent-Orchestrator/task-1', approved_plan='plan', review_notes='fix',
                   guard=dict(repo='owner/unity', base=base, branch_exists=True))
    worker.prepare_pi_worktree = AsyncMock(return_value=(tmp_path, base))
    worker.check_pi_checkout = AsyncMock()
    worker.send = AsyncMock()
    worker.execute = AsyncMock(return_value=(0, ''))
    from pi_adapter import PiResult

    model = AsyncMock(return_value=PiResult('started', 'done', 'stop', None, ()))
    monkeypatch.setattr(module, 'run_pi', model)

    async def checked(argv, path):
        if argv[1] == 'remote':
            return 'git@github.com:Other/Repo.git' if '--push' in argv and not origin_matches else 'git@github.com:Owner/Unity.git'
        return sha if argv[1] == 'rev-parse' else ''

    worker.checked = AsyncMock(side_effect=checked)
    asyncio.run(worker.assign_pi(request))
    ref = 'refs/heads/' + request['branch_name']
    pushes = [call.args[0] for call in worker.checked.await_args_list if call.args[0][1] == 'push']
    if origin_matches:
        assert pushes == [['git', 'push', f'--force-with-lease={ref}:{base}', 'origin', f'{sha}:{ref}']]
        assert worker.send.call_args.args[0]['status'] == 'completed'
    else:
        model.assert_not_awaited()
        worker.prepare_pi_worktree.assert_not_awaited()
        assert not pushes and worker.send.call_args.args[0]['status'] == 'failed'


def test_pi_soft_deadline_and_fingerprint_helpers(tmp_path):
    assert module.pi_soft_deadline(1800) == 1770.0
    assert module.pi_soft_deadline(10) == 9.0
    assert module.pi_soft_deadline(7200) == 7170.0
    assert module.split_nul_paths('a\0b\0') == ['a', 'b']
    file = tmp_path / 'file.txt'
    file.write_text('data', encoding='utf-8')
    assert module.file_sha256(file) == hashlib.sha256(b'data').hexdigest()
    assert module.file_sha256(tmp_path / 'missing') is None


def write_proc_stat(proc_root, pid, state='S', pgrp=None, session=None, starttime=1234):
    pgrp = pid if pgrp is None else pgrp
    session = pid if session is None else session
    directory = proc_root / str(pid)
    directory.mkdir(parents=True, exist_ok=True)
    fields = [state, '1', str(pgrp), str(session), '0', '0', '0', '0', '0', '0',
              '0', '0', '0', '0', '0', '0', '0', '0', '0', str(starttime)]
    (directory / 'stat').write_text(f"{pid} (fake) {' '.join(fields)}\n", encoding='utf-8')


def posix_ident(run_id='r' * 32, request_id='q' * 32, pid=10, pgid=10, sid=10, starttime=1234):
    return {'pid': pid, 'pgid': pgid, 'sid': sid, 'starttime': starttime,
            'run_id': run_id, 'request_id': request_id}


def test_read_proc_stat_parses_comm_with_parens_and_spaces(tmp_path):
    stat = tmp_path / 'stat'
    stat.write_text("123 (comm ) with (spaces) S 1 123 123 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 42\n",
                    encoding='utf-8')
    parsed = module.read_proc_stat(stat)
    assert parsed == {'state': 'S', 'pgrp': 123, 'session': 123, 'starttime': 42}


def test_posix_tree_proof_returns_proof_when_group_is_gone(tmp_path):
    proc_root = tmp_path / 'proc'
    proc_root.mkdir()
    proof = asyncio.run(module.posix_tree_proof(
        posix_ident(), proc_root=proc_root, own_pgrp=999, killpg=lambda pgid, sig: None))
    assert proof['verified'] == 'zero-live-processes'
    assert proof['pgid'] == 10 and proof['sid'] == 10 and proof['pid'] == 10
    assert proof['starttime'] == 1234


def test_posix_tree_proof_kills_live_identity_survivors_and_returns_proof(tmp_path):
    proc_root = tmp_path / 'proc'
    proc_root.mkdir()
    write_proc_stat(proc_root, 10, state='S', pgrp=10, session=10, starttime=1234)
    write_proc_stat(proc_root, 20, state='S', pgrp=10, session=10, starttime=5678)
    killed = []

    def fake_killpg(pgid, sig):
        killed.append((pgid, sig))
        write_proc_stat(proc_root, 10, state='Z', pgrp=10, session=10, starttime=1234)
        write_proc_stat(proc_root, 20, state='Z', pgrp=10, session=10, starttime=5678)

    proof = asyncio.run(module.posix_tree_proof(
        posix_ident(), proc_root=proc_root, own_pgrp=999, allow_kill=True, killpg=fake_killpg))
    assert killed == [(10, getattr(signal, 'SIGKILL', 9))]
    assert proof['verified'] == 'zero-live-processes'


def test_posix_tree_proof_fails_closed_when_survivor_persists(tmp_path):
    proc_root = tmp_path / 'proc'
    proc_root.mkdir()
    write_proc_stat(proc_root, 10, state='S', pgrp=10, session=10, starttime=1234)
    write_proc_stat(proc_root, 20, state='S', pgrp=10, session=10, starttime=5678)
    proof = asyncio.run(module.posix_tree_proof(
        posix_ident(), proc_root=proc_root, own_pgrp=999, poll_seconds=0.0, allow_kill=True,
        killpg=lambda pgid, sig: None))
    assert proof is None


def test_posix_tree_proof_journal_identity_never_kills_survivors(tmp_path):
    proc_root = tmp_path / 'proc'
    proc_root.mkdir()
    write_proc_stat(proc_root, 20, state='S', pgrp=10, session=10, starttime=5678)
    called = []
    proof = asyncio.run(module.posix_tree_proof(
        posix_ident(), proc_root=proc_root, own_pgrp=999, allow_kill=False,
        killpg=lambda pgid, sig: called.append((pgid, sig))))
    assert proof is None
    assert called == []


def test_posix_tree_proof_treats_zombies_as_stopped(tmp_path):
    proc_root = tmp_path / 'proc'
    proc_root.mkdir()
    write_proc_stat(proc_root, 10, state='Z', pgrp=10, session=10, starttime=1234)
    called = []
    proof = asyncio.run(module.posix_tree_proof(
        posix_ident(), proc_root=proc_root, own_pgrp=999,
        killpg=lambda pgid, sig: called.append((pgid, sig))))
    assert proof['verified'] == 'zero-live-processes'
    assert called == []


def test_posix_tree_proof_refuses_own_process_group(tmp_path):
    proc_root = tmp_path / 'proc'
    proc_root.mkdir()
    write_proc_stat(proc_root, 10, state='S', pgrp=10, session=10, starttime=1234)
    proof = asyncio.run(module.posix_tree_proof(
        posix_ident(), proc_root=proc_root, own_pgrp=10,
        killpg=lambda pgid, sig: (_ for _ in ()).throw(AssertionError('must not kill'))))
    assert proof is None


def test_posix_tree_proof_ignores_reused_leader_pid(tmp_path):
    proc_root = tmp_path / 'proc'
    proc_root.mkdir()
    write_proc_stat(proc_root, 10, state='S', pgrp=10, session=10, starttime=9999)
    proof = asyncio.run(module.posix_tree_proof(
        posix_ident(), proc_root=proc_root, own_pgrp=999,
        killpg=lambda pgid, sig: (_ for _ in ()).throw(AssertionError('must not kill'))))
    assert proof is None


def test_posix_tree_proof_returns_none_without_proc(tmp_path):
    proof = asyncio.run(module.posix_tree_proof(
        posix_ident(), proc_root=tmp_path / 'missing-proc', own_pgrp=999,
        killpg=lambda pgid, sig: None))
    assert proof is None


def test_posix_tree_proof_fails_closed_on_unreadable_proc(tmp_path, monkeypatch):
    proc_root = tmp_path / 'proc'
    proc_root.mkdir()

    def denied(path):
        raise PermissionError('denied')

    monkeypatch.setattr(module, 'read_proc_stat', denied)
    proof = asyncio.run(module.posix_tree_proof(
        posix_ident(), proc_root=proc_root, own_pgrp=999, allow_kill=True,
        killpg=lambda pgid, sig: (_ for _ in ()).throw(AssertionError('must not kill'))))
    assert proof is None


@pytest.mark.skipif(os.name != 'posix', reason='posix-only')
def test_confirm_pi_process_tree_stopped_posix_uses_journal_identity(tmp_path):
    from uuid import uuid4

    worker = make_worker(tmp_path)
    proc_root = tmp_path / 'proc'
    proc_root.mkdir()
    worker.proc_root = proc_root
    run_id, request_id = uuid4().hex, uuid4().hex
    worker.write_pi_journal(run_id, {
        'version': 1, 'run_id': run_id, 'request_id': request_id, 'task_id': 1,
        'status': 'pi_timeout', 'process': {'pid': 10, 'pgid': 10, 'sid': 10, 'starttime': 1234},
    })
    proof = asyncio.run(worker.confirm_pi_process_tree_stopped(
        Path('unused'), run_id=run_id, request_id=request_id))
    assert proof['pid'] == 10 and proof['pgid'] == 10 and proof['sid'] == 10
    assert proof['run_id'] == run_id and proof['request_id'] == request_id
    assert proof['verified'] == 'zero-live-processes'


@pytest.mark.skipif(os.name != 'posix', reason='posix-only')
def test_confirm_pi_process_tree_stopped_posix_falls_back_to_checkpoint_process_tree(tmp_path):
    from uuid import uuid4

    worker = make_worker(tmp_path)
    proc_root = tmp_path / 'proc'
    proc_root.mkdir()
    worker.proc_root = proc_root
    run_id, request_id = uuid4().hex, uuid4().hex
    worker.write_pi_journal(run_id, {
        'version': 1, 'run_id': run_id, 'request_id': request_id, 'task_id': 1,
        'status': 'pi_timeout',
        'checkpoint': {'process_tree': {'pid': 10, 'pgid': 10, 'sid': 10, 'starttime': 1234,
                                         'run_id': run_id, 'request_id': request_id,
                                         'verified': 'zero-live-processes'}},
    })
    proof = asyncio.run(worker.confirm_pi_process_tree_stopped(
        Path('unused'), run_id=run_id, request_id=request_id))
    assert proof['pid'] == 10 and proof['pgid'] == 10 and proof['sid'] == 10
    assert proof['starttime'] == 1234
    assert proof['verified'] == 'zero-live-processes'


def test_pi_worktree_snapshot_groups_staged_tracked_untracked(tmp_path):
    worker = make_worker(tmp_path)
    path = tmp_path / 'wt'
    path.mkdir()
    (path / 'Staged.cs').write_text('staged', encoding='utf-8')
    (path / 'Tracked.cs').write_text('tracked', encoding='utf-8')
    (path / 'New.cs').write_text('new', encoding='utf-8')

    async def checked(argv, cwd):
        assert cwd == path
        if argv[1] == 'diff' and '--cached' in argv:
            return 'Staged.cs\0'
        if argv[1] == 'diff':
            return 'Tracked.cs\0'
        if argv[1] == 'ls-files':
            return 'New.cs\0'
        if argv[1] == 'status':
            return ' M Tracked.cs\n?? New.cs\n'
        return ''

    worker.checked = checked
    snapshot = asyncio.run(worker.pi_worktree_snapshot(path))
    assert snapshot['staged'] == {'Staged.cs': hashlib.sha256(b'staged').hexdigest()}
    assert snapshot['tracked'] == {'Tracked.cs': hashlib.sha256(b'tracked').hexdigest()}
    assert snapshot['untracked'] == {'New.cs': hashlib.sha256(b'new').hexdigest()}
    assert snapshot['status'] == ' M Tracked.cs\n?? New.cs\n'


def test_pi_commit_path_policy_helpers():
    assert module.safe_pi_path('Assets/Scripts/Player.cs')
    for unsafe in ('', '/etc/passwd', 'C:/secrets.txt', 'Assets\\Player.cs', 'Assets/../Secret.cs',
                   'Assets/.git/config', 'Assets//Player.cs', 'Assets/Player.cs\n', None, 5):
        assert not module.safe_pi_path(unsafe)
    assert module.pi_local_path('Library/Artifact')
    assert module.pi_local_path('Temp/obj/Player.cs')
    assert not module.pi_local_path('Assets/Library/Player.cs')
    assert module.pi_denied_path('00_yougile_chat.md')
    assert module.pi_denied_path('Exports/YouGile-board.json')
    assert module.pi_denied_path('chat-export.md')
    assert module.pi_denied_path('.env')
    assert module.pi_denied_path('Assets/Keys/server.pem')
    assert module.pi_denied_path('orchestrator-pr.json')
    assert not module.pi_denied_path('Assets/Scripts/Player.cs')
    assert module.pi_path_violation('M', 'Assets/Scripts/Player.cs') is None
    assert module.pi_path_violation('D', 'Assets/Scripts/Player.cs') is None
    assert module.pi_path_violation('T', 'Assets/Scripts/Player.cs') is None
    assert module.pi_path_violation('A', 'Assets/Scripts/New.cs') == 'not tracked at the base commit'
    assert module.pi_path_violation('?', 'Assets/Scripts/New.cs') == 'not tracked at the base commit'
    assert module.pi_path_violation('M', 'Library/Artifact') == 'local generated path'
    assert module.pi_path_violation('M', 'Assets/Keys/server.pem') == 'denied tracker/secret/local path'
    assert module.pi_path_violation('M', '../Secret.cs') == 'unsafe path'


def test_commit_pi_worktree_stages_tracked_changes_only(tmp_path):
    worker = make_worker(tmp_path)
    path = tmp_path / 'wt'
    path.mkdir()
    (path / 'Tracked.cs').write_text('tracked', encoding='utf-8')
    library = path / 'Library'
    library.mkdir()
    (library / 'Artifact').write_text('generated', encoding='utf-8')
    checkpoint = {'run_id': 'a' * 32, 'fingerprint': {'untracked': {}}}
    commands = []
    staged = {'value': ''}

    async def checked(argv, cwd):
        commands.append(argv)
        if argv[1] == 'status':
            return ' M Tracked.cs\n?? Library/Artifact\n'
        if argv[1] == 'diff' and '--cached' in argv:
            return staged['value']
        if argv[1] == 'add':
            assert argv == ['git', 'add', '-u']
            staged['value'] = 'M\0Tracked.cs\0'
            return ''
        return ''

    worker.checked = checked
    asyncio.run(worker.commit_pi_worktree(path, checkpoint, 42))
    assert ['git', 'add', '-A'] not in commands
    assert ['git', 'add', '-u'] in commands
    assert ['git', 'commit', '-m', 'feat: implement task 42'] in commands
    assert not any(argv[:2] == ['git', 'add'] and argv[2:] != ['-u'] for argv in commands)
    assert not any('Library' in arg for argv in commands for arg in argv)


def test_commit_pi_worktree_blocks_tracker_export_left_untracked(tmp_path):
    worker = make_worker(tmp_path)
    path = tmp_path / 'wt'
    path.mkdir()
    (path / 'Tracked.cs').write_text('tracked', encoding='utf-8')
    export = path / '00_yougile_chat.md'
    export.write_text('tracker chat', encoding='utf-8')
    checkpoint = {'run_id': 'b' * 32, 'fingerprint': {'untracked': {'00_yougile_chat.md': 'x'}}}
    commands = []

    async def checked(argv, cwd):
        commands.append(argv)
        if argv[1] == 'status':
            return ' M Tracked.cs\n?? 00_yougile_chat.md\n'
        if argv[1] == 'ls-files':
            return '00_yougile_chat.md\0'
        return ''

    worker.checked = checked
    with pytest.raises(module.PiPathPolicyError, match='00_yougile_chat.md'):
        asyncio.run(worker.commit_pi_worktree(path, checkpoint, 42))
    assert [argv for argv in commands if argv[1] in ('add', 'commit')] == []
    assert export.read_text(encoding='utf-8') == 'tracker chat'
    report = worker.worktrees / '.pi-runs' / f"{'b' * 32}-blocked-paths.txt"
    assert '00_yougile_chat.md' in report.read_text(encoding='utf-8')


def test_commit_pi_worktree_blocks_pre_staged_undeclared_path(tmp_path):
    worker = make_worker(tmp_path)
    path = tmp_path / 'wt'
    path.mkdir()
    (path / 'Tracked.cs').write_text('tracked', encoding='utf-8')
    new = path / 'New.cs'
    new.write_text('new', encoding='utf-8')
    commands = []

    async def checked(argv, cwd):
        commands.append(argv)
        if argv[1] == 'status':
            return 'A  New.cs\n M Tracked.cs\n'
        if argv[1] == 'diff' and '--cached' in argv:
            return 'A\0New.cs\0'
        return ''

    worker.checked = checked
    with pytest.raises(module.PiPathPolicyError, match='pre-staged') as blocked:
        asyncio.run(worker.commit_pi_worktree(path, {'run_id': 'c' * 32}, 42))
    assert 'New.cs' in str(blocked.value)
    assert [argv for argv in commands if argv[1] in ('add', 'commit')] == []
    assert new.read_text(encoding='utf-8') == 'new'


def test_commit_pi_worktree_rechecks_final_staged_diff(tmp_path):
    worker = make_worker(tmp_path)
    path = tmp_path / 'wt'
    path.mkdir()
    (path / 'Tracked.cs').write_text('tracked', encoding='utf-8')
    commands = []
    staged = {'value': ''}

    async def checked(argv, cwd):
        commands.append(argv)
        if argv[1] == 'status':
            return ' M Tracked.cs\n'
        if argv[1] == 'diff' and '--cached' in argv:
            return staged['value']
        if argv[1] == 'add':
            staged['value'] = 'A\0Assets/Injected.cs\0'
        return ''

    worker.checked = checked
    with pytest.raises(module.PiPathPolicyError, match='staged'):
        asyncio.run(worker.commit_pi_worktree(path, {}, 42))
    assert ['git', 'commit', '-m', 'feat: implement task 42'] not in commands


def test_pi_assign_stops_before_commit_on_untracked_tracker_export(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from pi_adapter import PiResult

    async def scenario():
        worker = module.UnityWorker(SimpleNamespace(server="ws://example/ws/worker", token="fake",
                                                    repo=tmp_path, worktrees=tmp_path / "worktrees",
                                                    unity="fake-unity", pi_config=module.PiConfig()))
        path = worker.worktrees / "pi-task-1"
        path.mkdir(parents=True)
        (path / "Tracked.cs").write_text("tracked", encoding="utf-8")
        (path / "00_yougile_chat.md").write_text("tracker chat", encoding="utf-8")
        worker.prepare_pi_worktree = AsyncMock(return_value=(path, "a" * 40))
        worker.check_pi_checkout = AsyncMock()
        worker.check_pi_origin = AsyncMock()
        worker.send = AsyncMock()
        worker.execute = AsyncMock(return_value=(0, ""))
        commands = []

        async def checked(argv, cwd):
            commands.append(argv)
            if argv[1] == "status":
                return " M Tracked.cs\n?? 00_yougile_chat.md\n"
            if argv[1] == "ls-files":
                return "00_yougile_chat.md\0"
            return ""

        worker.checked = checked
        run_id = uuid4().hex

        async def fake_pi(path, prompt, *, config, on_active_agents, on_subagents=None, on_root_snapshot=None, containment_id=None, **kwargs):
            return PiResult("started", "implemented", "stop", None, ())

        monkeypatch.setattr(module, "run_pi", fake_pi)
        request = dict(type="PI_UNITY_ASSIGN", version=1, task_id=1, run_id=run_id,
                       request_id=uuid4().hex, branch_name="Agent-Orchestrator/task-1",
                       approved_plan="approved plan body", review_notes="",
                       guard=dict(repo="owner/unity", base="a" * 40, branch_exists=True))
        await worker.assign_pi(request)
        result = worker.send.call_args.args[0]
        assert result["type"] == "PI_UNITY_RESULT"
        assert result["status"] == "failed"
        assert result["error"] == "Pi Unity phase failed: commit"
        assert all(argv[:2] not in (["git", "add"], ["git", "commit"], ["git", "push"])
                   for argv in commands)
        assert (path / "00_yougile_chat.md").read_text(encoding="utf-8") == "tracker chat"
        report = worker.worktrees / ".pi-runs" / f"{run_id}-blocked-paths.txt"
        assert "00_yougile_chat.md" in report.read_text(encoding="utf-8")

    asyncio.run(scenario())


def _write_pi_checkpoint(worker, run_id, status='pi_finished', *, checkpoint=None, guard=True,
                         pi_session=None, process=None):
    from uuid import uuid4

    directory = worker.worktrees / '.pi-runs'
    directory.mkdir(parents=True, exist_ok=True)
    base = 'a' * 40
    path = worker.worktrees / 'pi-task-1'
    path.mkdir(parents=True, exist_ok=True)
    (path / '.git').write_text('gitdir: test', encoding='utf-8')
    checkpoint = checkpoint or {
        'phase': 'pi_finished', 'task_id': 1, 'run_id': run_id, 'request_id': uuid4().hex,
        'branch_name': 'Agent-Orchestrator/task-1', 'repo': 'owner/unity',
        'ref': 'refs/heads/Agent-Orchestrator/task-1', 'base': base, 'head': base,
        'worktree': str(path), 'prior_run': None,
        'lease': {'branch_exists': True, 'base': base}, 'fingerprint': {'marker': 'fp'},
    }
    data = {
        'version': 1, 'run_id': run_id, 'request_id': checkpoint['request_id'],
        'task_id': 1, 'branch_name': 'Agent-Orchestrator/task-1',
        'status': status, 'checkpoint': checkpoint,
    }
    if pi_session is not None:
        data['pi_session'] = pi_session
    if process is not None:
        data['process'] = process
    if guard:
        data['guard'] = {'repo': 'owner/unity', 'base': base, 'branch_exists': True}
    journal = directory / f'{run_id}.json'
    journal.write_text(json.dumps(data), encoding='utf-8')
    return checkpoint


def test_reconcile_pi_fails_closed_on_unknown_identity_fingerprint_and_lease(tmp_path):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    worker = make_worker(tmp_path)
    run_id = uuid4().hex
    base = 'a' * 40
    checkpoint = _write_pi_checkpoint(worker, run_id)
    worker.check_pi_checkout = AsyncMock()
    worker.check_pi_origin = AsyncMock()
    worker.pi_worktree_snapshot = AsyncMock(return_value={'marker': 'fp'})

    _write_pi_checkpoint(worker, run_id, status='started', checkpoint=checkpoint)
    with pytest.raises(RuntimeError, match='no safe continuation'):
        asyncio.run(worker.reconcile_pi(run_id))

    _write_pi_checkpoint(worker, run_id, checkpoint={**checkpoint, 'run_id': '0' * 32})
    with pytest.raises(RuntimeError, match='run identity mismatch'):
        asyncio.run(worker.reconcile_pi(run_id))

    _write_pi_checkpoint(worker, run_id, checkpoint={**checkpoint, 'task_id': 2})
    with pytest.raises(RuntimeError, match='task identity mismatch'):
        asyncio.run(worker.reconcile_pi(run_id, task_id=1))

    _write_pi_checkpoint(worker, run_id, checkpoint={**checkpoint, 'lease': None})
    with pytest.raises(RuntimeError, match='no valid push lease'):
        asyncio.run(worker.reconcile_pi(run_id))

    _write_pi_checkpoint(worker, run_id, checkpoint=checkpoint)
    worker.pi_worktree_snapshot = AsyncMock(return_value={'marker': 'changed'})
    with pytest.raises(RuntimeError, match='fingerprint changed'):
        asyncio.run(worker.reconcile_pi(run_id))


def test_resume_pi_dry_run_and_execute_commit_push(tmp_path):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    worker = make_worker(tmp_path)
    worker.unity = 'fake-unity'
    run_id = uuid4().hex
    base, sha = 'a' * 40, 'b' * 40
    checkpoint = _write_pi_checkpoint(worker, run_id)
    worker.check_pi_checkout = AsyncMock()
    worker.check_pi_origin = AsyncMock()
    worker.pi_worktree_snapshot = AsyncMock(return_value={'marker': 'fp'})
    worker.execute = AsyncMock(return_value=(0, ''))
    commands = []

    async def checked(argv, cwd):
        commands.append(argv)
        if argv[1] == 'rev-parse':
            return sha
        return ''

    worker.checked = checked
    plan = asyncio.run(worker.resume_pi(run_id, task_id=1))
    assert plan['action'] == 'commit-and-push'
    assert commands == []

    result = asyncio.run(worker.resume_pi(run_id, task_id=1, execute=True))
    assert result['status'] == 'completed'
    assert result['sha'] == sha
    ref = 'refs/heads/Agent-Orchestrator/task-1'
    assert ['git', 'push', f'--force-with-lease={ref}:{base}', 'origin', f'{sha}:{ref}'] in commands
    journal = json.loads((worker.worktrees / '.pi-runs' / f'{run_id}.json').read_text(encoding='utf-8'))
    assert journal['status'] == 'completed'
    assert journal['sha'] == sha


def test_parse_pi_questions_strict_and_bounded():
    assert module.parse_pi_questions('{"questions":["Which asset?"]}') == ["Which asset?"]
    assert module.parse_pi_questions('{"questions":["  a  ","b"]}') == ["a", "b"]
    assert module.parse_pi_questions("implemented") is None
    assert module.parse_pi_questions('{"questions":[]}') is None
    assert module.parse_pi_questions('{"questions":[""]}') is None
    assert module.parse_pi_questions('{"questions":["x" * 2001]}') is None
    assert module.parse_pi_questions('{"questions":["a"],"extra":1}') is None
    assert module.parse_pi_questions('{"questions":["a"]} trailing') is None


def test_pi_question_link_is_safe():
    guard = {"repo": "owner/unity", "base": "a" * 40, "branch_exists": True}
    assert module.pi_question_link(guard, "Agent-Orchestrator/task-1") == \
        "https://github.com/owner/unity/tree/Agent-Orchestrator/task-1"
    assert module.pi_question_link(None, "Agent-Orchestrator/task-1") is None
    assert module.pi_question_link({"repo": "../bad"}, "Agent-Orchestrator/task-1") is None


def test_pi_assign_question_emits_terminal_question_and_checkpoints_without_unity(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from pi_adapter import PiResult

    async def scenario():
        worker = module.UnityWorker(SimpleNamespace(server="ws://example/ws/worker", token="fake",
                                                    repo=tmp_path, worktrees=tmp_path / "worktrees",
                                                    unity="fake-unity", pi_config=module.PiConfig()))
        checkout = tmp_path / "checkout"
        base = "a" * 40
        worker.prepare_pi_worktree = AsyncMock(return_value=(checkout, base))
        worker.check_pi_checkout = AsyncMock()
        worker.check_pi_origin = AsyncMock()
        worker.send = AsyncMock()
        worker.execute = AsyncMock()

        async def checked(argv, cwd):
            return ""

        worker.checked = checked

        async def fake_pi(path, prompt, *, config, on_active_agents, on_subagents=None, on_root_snapshot=None, containment_id=None, **kwargs):
            assert "YouGile" in prompt and "blocker" in prompt
            return PiResult("started", '{"questions":["Which asset?"]}', "stop", None, ())

        monkeypatch.setattr(module, "run_pi", fake_pi)
        request = dict(type="PI_UNITY_ASSIGN", version=1, task_id=1, run_id=uuid4().hex,
                       request_id=uuid4().hex, branch_name="Agent-Orchestrator/task-1",
                       approved_plan="plan", review_notes="", accept=["question"],
                       guard=dict(repo="owner/unity", base=base, branch_exists=True))
        await worker.assign_pi(request)
        messages = [call.args[0] for call in worker.send.call_args_list]
        assert [message["type"] for message in messages] == ["PI_UNITY_ROSTER", "PI_UNITY_QUESTION"]
        question = messages[-1]
        assert question["questions"] == ["Which asset?"]
        assert question["link"] == "https://github.com/owner/unity/tree/Agent-Orchestrator/task-1"
        assert "worktree" not in json.dumps(question)
        worker.execute.assert_not_awaited()
        journal = worker.worktrees / ".pi-runs" / f"{request['run_id']}.json"
        saved = json.loads(journal.read_text(encoding="utf-8"))
        assert saved["status"] == "pi_question"
        assert saved["checkpoint"]["phase"] == "pi_question"
        assert saved["checkpoint"]["head"] == base
        assert saved["questions"] == ["Which asset?"]

    asyncio.run(scenario())


def test_pi_assign_timeout_checkpointed_fails_closed_without_process_gate(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from pi_adapter import PiError

    async def scenario():
        worker = module.UnityWorker(SimpleNamespace(server="ws://example/ws/worker", token="fake",
                                                    repo=tmp_path, worktrees=tmp_path / "worktrees",
                                                    unity="fake-unity", pi_config=module.PiConfig()))
        checkout = tmp_path / "checkout"
        base = "a" * 40
        worker.prepare_pi_worktree = AsyncMock(return_value=(checkout, base))
        worker.check_pi_checkout = AsyncMock()
        worker.check_pi_origin = AsyncMock()
        worker.send = AsyncMock()
        worker.checked = AsyncMock(return_value="")
        worker.confirm_pi_process_tree_stopped = AsyncMock(return_value=False)

        async def fake_pi(path, prompt, *, config, on_active_agents, on_subagents=None, on_root_snapshot=None, containment_id=None, **kwargs):
            raise PiError("Pi RPC deadline exceeded", reason="timeout")

        monkeypatch.setattr(module, "run_pi", fake_pi)
        request = dict(type="PI_UNITY_ASSIGN", version=1, task_id=1, run_id=uuid4().hex,
                       request_id=uuid4().hex, branch_name="Agent-Orchestrator/task-1",
                       approved_plan="plan", review_notes="", accept=["timeout_checkpointed"],
                       guard=dict(repo="owner/unity", base=base, branch_exists=True))
        await worker.assign_pi(request)
        messages = [call.args[0] for call in worker.send.call_args_list]
        assert messages[-1]["type"] == "PI_UNITY_RESULT"
        assert messages[-1]["status"] == "failed"
        assert messages[-1]["reason"] == "timeout"
        journal = worker.worktrees / ".pi-runs" / f"{request['run_id']}.json"
        saved = json.loads(journal.read_text(encoding="utf-8"))
        assert saved["status"] == "failed"
        assert saved["checkpoint"]["phase"] == "clean_base"

    asyncio.run(scenario())


def test_pi_assign_timeout_checkpointed_builds_durable_checkpoint_when_confirmed(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from pi_adapter import PiError

    async def scenario():
        worker = module.UnityWorker(SimpleNamespace(server="ws://example/ws/worker", token="fake",
                                                    repo=tmp_path, worktrees=tmp_path / "worktrees",
                                                    unity="fake-unity", pi_config=module.PiConfig()))
        checkout = tmp_path / "checkout"
        base = "a" * 40
        worker.prepare_pi_worktree = AsyncMock(return_value=(checkout, base))
        worker.check_pi_checkout = AsyncMock()
        worker.check_pi_origin = AsyncMock()
        worker.pi_worktree_snapshot = AsyncMock(return_value={"marker": "fp"})
        worker.send = AsyncMock()
        worker.checked = AsyncMock(return_value="")
        worker.confirm_pi_process_tree_stopped = AsyncMock(return_value={
            "pgid": 2222, "sid": 2222, "pid": 1111,
            "run_id": None, "request_id": None, "verified": "zero-live-processes"})
        session_id = "11111111-1111-4111-8111-111111111111"

        async def fake_pi(path, prompt, *, config, on_active_agents, on_subagents=None, on_root_snapshot=None, containment_id=None, **kwargs):
            on_session = kwargs.get("on_session")
            if on_session is not None:
                on_session(session_id)
            raise PiError("Pi RPC deadline exceeded", reason="timeout")

        monkeypatch.setattr(module, "run_pi", fake_pi)
        request = dict(type="PI_UNITY_ASSIGN", version=1, task_id=1, run_id=uuid4().hex,
                       request_id=uuid4().hex, branch_name="Agent-Orchestrator/task-1",
                       approved_plan="plan", review_notes="", accept=["timeout_checkpointed"],
                       guard=dict(repo="owner/unity", base=base, branch_exists=True))
        await worker.assign_pi(request)
        messages = [call.args[0] for call in worker.send.call_args_list]
        result = next(message for message in messages if message["type"] == "PI_UNITY_RESULT")
        assert result["status"] == "timeout_checkpointed"
        assert result["reason"] == "timeout"
        journal = worker.worktrees / ".pi-runs" / f"{request['run_id']}.json"
        saved = json.loads(journal.read_text(encoding="utf-8"))
        assert saved["status"] == "pi_timeout"
        assert saved["pi_session"] == session_id
        assert saved["checkpoint"]["phase"] == "pi_timeout"
        assert saved["checkpoint"]["head"] == base
        assert saved["checkpoint"]["process_tree"]["pgid"] == 2222

    asyncio.run(scenario())


def test_pi_assign_timeout_checkpoint_requires_persisted_session(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from pi_adapter import PiError

    async def scenario():
        worker = module.UnityWorker(SimpleNamespace(server="ws://example/ws/worker", token="fake",
                                                    repo=tmp_path, worktrees=tmp_path / "worktrees",
                                                    unity="fake-unity", pi_config=module.PiConfig()))
        checkout = tmp_path / "checkout"
        base = "a" * 40
        worker.prepare_pi_worktree = AsyncMock(return_value=(checkout, base))
        worker.check_pi_checkout = AsyncMock()
        worker.check_pi_origin = AsyncMock()
        worker.send = AsyncMock()
        worker.checked = AsyncMock(return_value="")
        worker.confirm_pi_process_tree_stopped = AsyncMock(return_value=True)

        async def fake_pi(path, prompt, *, config, on_active_agents, on_subagents=None, on_root_snapshot=None, containment_id=None, **kwargs):
            raise PiError("Pi RPC deadline exceeded", reason="timeout")

        monkeypatch.setattr(module, "run_pi", fake_pi)
        request = dict(type="PI_UNITY_ASSIGN", version=1, task_id=1, run_id=uuid4().hex,
                       request_id=uuid4().hex, branch_name="Agent-Orchestrator/task-1",
                       approved_plan="plan", review_notes="", accept=["timeout_checkpointed"],
                       guard=dict(repo="owner/unity", base=base, branch_exists=True))
        await worker.assign_pi(request)
        result = worker.send.call_args.args[0]
        assert result["type"] == "PI_UNITY_RESULT"
        assert result["status"] == "failed"
        assert result["reason"] == "timeout"
        worker.confirm_pi_process_tree_stopped.assert_not_awaited()
        journal = worker.worktrees / ".pi-runs" / f"{request['run_id']}.json"
        saved = json.loads(journal.read_text(encoding="utf-8"))
        assert saved["status"] == "failed"
        assert "pi_session" not in saved
        assert saved["checkpoint"]["phase"] == "clean_base"

    asyncio.run(scenario())


@pytest.mark.skipif(os.name != "posix", reason="posix-only")
def test_pi_assign_persists_session_and_journals_process_identity(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from pi_adapter import PiResult

    async def scenario():
        worker = module.UnityWorker(SimpleNamespace(server="ws://example/ws/worker", token="fake",
                                                    repo=tmp_path, worktrees=tmp_path / "worktrees",
                                                    unity="fake-unity", pi_config=module.PiConfig()))
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        base = "a" * 40
        worker.prepare_pi_worktree = AsyncMock(return_value=(checkout, base))
        worker.check_pi_checkout = AsyncMock()
        worker.check_pi_origin = AsyncMock()
        worker.pi_worktree_snapshot = AsyncMock(return_value={"marker": "fp"})
        worker.commit_pi_worktree = AsyncMock()
        worker.send = AsyncMock()
        worker.execute = AsyncMock(return_value=(0, ""))
        journal_calls = []
        worker.write_pi_journal = lambda run_id, data: journal_calls.append(data)

        async def checked(argv, cwd):
            if argv[1] == "rev-parse":
                return "b" * 40
            return ""

        worker.checked = checked
        proc_root = tmp_path / "proc"
        proc_root.mkdir()
        worker.proc_root = proc_root
        pid, pgid = 12345, 12345
        write_proc_stat(proc_root, pid, state="S", pgrp=pgid, session=pgid, starttime=42)
        session_id = "11111111-1111-4111-8111-111111111111"

        async def fake_pi(path, prompt, *, config, on_active_agents, on_subagents=None, on_root_snapshot=None, containment_id=None, **kwargs):
            kwargs["on_session"](session_id)
            kwargs["on_process_start"](pid, pgid)
            return PiResult("started", "implemented", "stop", None, ())

        monkeypatch.setattr(module, "run_pi", fake_pi)
        request = dict(type="PI_UNITY_ASSIGN", version=1, task_id=1, run_id=uuid4().hex,
                       request_id=uuid4().hex, branch_name="Agent-Orchestrator/task-1",
                       approved_plan="plan", review_notes="",
                       guard=dict(repo="owner/unity", base=base, branch_exists=True))
        await worker.assign_pi(request)
        running = [call for call in journal_calls if call.get("status") == "pi_running"][-1]
        assert running["pi_session"] == session_id
        assert running["process"] == {"pid": pid, "pgid": pgid, "sid": pgid, "starttime": 42}
        result = worker.send.call_args.args[0]
        assert result["status"] == "completed"

    asyncio.run(scenario())


@pytest.mark.skipif(os.name != "posix", reason="posix-only")
def test_pi_timeout_resume_uses_real_posix_proof_and_continues_session(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from pi_adapter import PiError, PiResult

    async def scenario():
        worker = module.UnityWorker(SimpleNamespace(server="ws://example/ws/worker", token="fake",
                                                    repo=tmp_path, worktrees=tmp_path / "worktrees",
                                                    unity="fake-unity", pi_config=module.PiConfig()))
        run_id = uuid4().hex
        request_id = uuid4().hex
        base, sha = "a" * 40, "b" * 40
        path = worker.worktrees / "pi-task-1"
        path.mkdir(parents=True, exist_ok=True)
        (path / ".git").write_text("gitdir: test", encoding="utf-8")
        worker.prepare_pi_worktree = AsyncMock(return_value=(path, base))
        worker.check_pi_checkout = AsyncMock()
        worker.check_pi_origin = AsyncMock()
        worker.pi_worktree_snapshot = AsyncMock(return_value={"marker": "fp"})
        worker.commit_pi_worktree = AsyncMock()
        worker.send = AsyncMock()
        worker.execute = AsyncMock(return_value=(0, ""))

        async def checked(argv, cwd):
            if argv[1] == "rev-parse":
                return sha
            return ""

        worker.checked = checked
        proc_root = tmp_path / "proc"
        proc_root.mkdir()
        worker.proc_root = proc_root
        pid, pgid, starttime = 12345, 12345, 42
        write_proc_stat(proc_root, pid, state="Z", pgrp=pgid, session=pgid, starttime=starttime)
        session_id = "11111111-1111-4111-8111-111111111111"
        resume_seen = []

        async def fake_pi(path, prompt, *, config, on_active_agents, on_subagents=None, on_root_snapshot=None, containment_id=None, **kwargs):
            if kwargs.get("session_id") is None:
                kwargs["on_session"](session_id)
                kwargs["on_process_start"](pid, pgid)
                raise PiError("Pi RPC deadline exceeded", reason="timeout")
            resume_seen.append(kwargs["session_id"])
            return PiResult("started", "implemented", "stop", None, ())

        monkeypatch.setattr(module, "run_pi", fake_pi)
        request = dict(type="PI_UNITY_ASSIGN", version=1, task_id=1, run_id=run_id,
                       request_id=request_id, branch_name="Agent-Orchestrator/task-1",
                       approved_plan="plan", review_notes="", accept=["timeout_checkpointed"],
                       guard=dict(repo="owner/unity", base=base, branch_exists=True))
        await worker.assign_pi(request)
        messages = [call.args[0] for call in worker.send.call_args_list]
        first = next(message for message in messages if message["type"] == "PI_UNITY_RESULT")
        assert first["status"] == "timeout_checkpointed"

        journal = worker.worktrees / ".pi-runs" / f"{run_id}.json"
        saved = json.loads(journal.read_text(encoding="utf-8"))
        assert saved["status"] == "pi_timeout"
        assert saved["pi_session"] == session_id
        assert saved["process"]["starttime"] == starttime
        assert saved["checkpoint"]["process_tree"]["starttime"] == starttime

        worker.send.reset_mock()
        resume_message = dict(type="PI_UNITY_ASSIGN", version=1, task_id=1, run_id=run_id,
                              request_id=uuid4().hex, branch_name="Agent-Orchestrator/task-1",
                              approved_plan="plan", review_notes="", accept=["progress"],
                              prior_run=run_id, prior_request_id=request_id,
                              guard=dict(repo="owner/unity", base=base, branch_exists=True))
        await worker.assign_pi_resume(resume_message)
        result = worker.send.call_args.args[0]
        assert result["type"] == "PI_UNITY_RESULT"
        assert result["status"] == "completed"
        assert resume_seen == [session_id]

    asyncio.run(scenario())


def test_pi_assign_progress_only_with_accept_and_question_without_capability_fails(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from pi_adapter import PiResult

    async def scenario():
        worker = module.UnityWorker(SimpleNamespace(server="ws://example/ws/worker", token="fake",
                                                    repo=tmp_path, worktrees=tmp_path / "worktrees",
                                                    unity="fake-unity", pi_config=module.PiConfig()))
        checkout = tmp_path / "checkout"
        base = "a" * 40
        worker.prepare_pi_worktree = AsyncMock(return_value=(checkout, base))
        worker.check_pi_checkout = AsyncMock()
        worker.check_pi_origin = AsyncMock()
        worker.send = AsyncMock()
        worker.checked = AsyncMock(return_value="")

        async def fake_pi(path, prompt, *, config, on_active_agents, on_subagents=None, on_root_snapshot=None, containment_id=None, **kwargs):
            return PiResult("started", '{"questions":["Which asset?"]}', "stop", None, ())

        monkeypatch.setattr(module, "run_pi", fake_pi)
        request = dict(type="PI_UNITY_ASSIGN", version=1, task_id=1, run_id=uuid4().hex,
                       request_id=uuid4().hex, branch_name="Agent-Orchestrator/task-1",
                       approved_plan="plan", review_notes="", accept=["progress"],
                       guard=dict(repo="owner/unity", base=base, branch_exists=True))
        await worker.assign_pi(request)
        messages = [call.args[0] for call in worker.send.call_args_list]
        progress = [message for message in messages if message["type"] == "PI_UNITY_PROGRESS"]
        assert [message["phase"] for message in progress] == ["prepare", "pi"]
        assert not any(message["type"] == "PI_UNITY_QUESTION" for message in messages)
        assert messages[-1]["type"] == "PI_UNITY_RESULT"
        assert messages[-1]["status"] == "failed"
        assert messages[-1]["reason"] == "unknown"

    asyncio.run(scenario())


def test_pi_ack_marks_question_journal_acked(tmp_path):
    from uuid import uuid4

    worker = make_worker(tmp_path)
    run_id = uuid4().hex
    base = "a" * 40
    checkpoint = {
        "phase": "pi_question", "task_id": 1, "run_id": run_id, "request_id": uuid4().hex,
        "branch_name": "Agent-Orchestrator/task-1", "repo": "owner/unity",
        "ref": "refs/heads/Agent-Orchestrator/task-1", "base": base, "head": base,
        "worktree": str(worker.worktrees / "pi-task-1"), "prior_run": None,
        "lease": {"branch_exists": True, "base": base}, "fingerprint": {"marker": "fp"},
    }
    _write_pi_checkpoint(worker, run_id, status="pi_question", checkpoint=checkpoint)
    journal = worker.worktrees / ".pi-runs" / f"{run_id}.json"
    saved = json.loads(journal.read_text(encoding="utf-8"))
    assert "acked" not in saved
    worker.acknowledge_pi({"version": 1, "type": "PI_UNITY_ACK", "run_id": run_id,
                           "request_id": checkpoint["request_id"], "task_id": 1})
    saved = json.loads(journal.read_text(encoding="utf-8"))
    assert saved["acked"] is True


def test_pi_assign_resume_validates_question_checkpoint_and_continues(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from pi_adapter import PiResult

    async def scenario():
        worker = module.UnityWorker(SimpleNamespace(server="ws://example/ws/worker", token="fake",
                                                    repo=tmp_path, worktrees=tmp_path / "worktrees",
                                                    unity="fake-unity", pi_config=module.PiConfig()))
        run_id = uuid4().hex
        request_id = uuid4().hex
        base, sha = "a" * 40, "b" * 40
        path = worker.worktrees / "pi-task-1"
        path.mkdir(parents=True, exist_ok=True)
        (path / ".git").write_text("gitdir: test", encoding="utf-8")
        checkpoint = {
            "phase": "pi_question", "task_id": 1, "run_id": run_id, "request_id": request_id,
            "branch_name": "Agent-Orchestrator/task-1", "repo": "owner/unity",
            "ref": "refs/heads/Agent-Orchestrator/task-1", "base": base, "head": base,
            "worktree": str(path), "prior_run": None,
            "lease": {"branch_exists": True, "base": base}, "fingerprint": {"marker": "fp"},
        }
        _write_pi_checkpoint(worker, run_id, status="pi_question", checkpoint=checkpoint)
        worker.check_pi_checkout = AsyncMock()
        worker.check_pi_origin = AsyncMock()
        worker.pi_worktree_snapshot = AsyncMock(return_value={"marker": "fp"})
        worker.send = AsyncMock()
        worker.execute = AsyncMock(return_value=(0, ""))
        worker.prepare_pi_worktree = AsyncMock()

        async def checked(argv, cwd):
            if argv[1] == "rev-parse":
                return sha
            return ""

        worker.checked = checked

        async def fake_pi(path, prompt, *, config, on_active_agents, on_subagents=None, on_root_snapshot=None, containment_id=None, **kwargs):
            assert "Continue this Unity task" in prompt
            assert "Q: Which asset?" in prompt and "A: Use the cabin." in prompt
            return PiResult("started", "implemented", "stop", None, ())

        monkeypatch.setattr(module, "run_pi", fake_pi)
        message = dict(type="PI_UNITY_ASSIGN", version=1, task_id=1, run_id=run_id,
                       request_id=uuid4().hex, branch_name="Agent-Orchestrator/task-1",
                       approved_plan="plan\n\n# Accepted answers\nQ: Which asset?\nA: Use the cabin.",
                       review_notes="", accept=["question", "progress"],
                       prior_run=run_id, prior_request_id=request_id,
                       guard=dict(repo="owner/unity", base=base, branch_exists=True))
        await worker.assign_pi(message)
        messages = [call.args[0] for call in worker.send.call_args_list]
        assert any(item["type"] == "PI_UNITY_ROSTER" for item in messages)
        assert messages[-1]["type"] == "PI_UNITY_RESULT"
        assert messages[-1]["status"] == "completed"
        worker.prepare_pi_worktree.assert_not_awaited()
        journal = worker.worktrees / ".pi-runs" / f"{run_id}.json"
        saved = json.loads(journal.read_text(encoding="utf-8"))
        assert saved["status"] == "completed"
        assert saved["sha"] == sha

    asyncio.run(scenario())


def test_pi_ack_requires_full_correlation(tmp_path):
    from uuid import uuid4

    worker = make_worker(tmp_path)
    run_id = uuid4().hex
    checkpoint = _write_pi_checkpoint(worker, run_id, status="pi_question")
    journal = worker.worktrees / ".pi-runs" / f"{run_id}.json"
    good = {"version": 1, "type": "PI_UNITY_ACK", "run_id": run_id,
            "request_id": checkpoint["request_id"], "task_id": checkpoint["task_id"]}
    worker.acknowledge_pi(good)
    saved = json.loads(journal.read_text(encoding="utf-8"))
    assert saved["acked"] is True

    for bad in (dict(good, request_id=uuid4().hex), dict(good, task_id=checkpoint["task_id"] + 1),
                dict(good, version=2)):
        _write_pi_checkpoint(worker, run_id, status="pi_question", checkpoint=checkpoint)
        worker.acknowledge_pi(bad)
        saved = json.loads(journal.read_text(encoding="utf-8"))
        assert "acked" not in saved


def test_consume_pi_question_is_single_use(tmp_path):
    from uuid import uuid4

    worker = make_worker(tmp_path)
    run_id = uuid4().hex
    request_id = uuid4().hex
    base = "a" * 40
    checkpoint = {
        "phase": "pi_question", "task_id": 1, "run_id": run_id, "request_id": request_id,
        "branch_name": "Agent-Orchestrator/task-1", "repo": "owner/unity",
        "ref": "refs/heads/Agent-Orchestrator/task-1", "base": base, "head": base,
        "worktree": str(worker.worktrees / "pi-task-1"), "prior_run": None,
        "lease": {"branch_exists": True, "base": base}, "fingerprint": {"marker": "fp"},
    }
    _write_pi_checkpoint(worker, run_id, status="pi_question", checkpoint=checkpoint)
    resume_request_id = uuid4().hex
    data = worker.consume_pi_question(run_id, task_id=1, prior_request_id=request_id,
                                      resume_request_id=resume_request_id)
    assert data["status"] == "resuming"
    assert data["resume_request_id"] == resume_request_id
    with pytest.raises(module.PiQuestionUnavailable):
        worker.consume_pi_question(run_id, task_id=1, prior_request_id=request_id,
                                   resume_request_id=uuid4().hex)


def test_consume_pi_timeout_is_single_use(tmp_path):
    from uuid import uuid4

    worker = make_worker(tmp_path)
    run_id = uuid4().hex
    request_id = uuid4().hex
    base = "a" * 40
    checkpoint = {
        "phase": "pi_timeout", "task_id": 1, "run_id": run_id, "request_id": request_id,
        "branch_name": "Agent-Orchestrator/task-1", "repo": "owner/unity",
        "ref": "refs/heads/Agent-Orchestrator/task-1", "base": base, "head": base,
        "worktree": str(worker.worktrees / "pi-task-1"), "prior_run": None,
        "lease": {"branch_exists": True, "base": base}, "fingerprint": {"marker": "fp"},
    }
    _write_pi_checkpoint(worker, run_id, status="pi_timeout", checkpoint=checkpoint,
                         pi_session="11111111-1111-4111-8111-111111111111")
    resume_request_id = uuid4().hex
    data = worker.consume_pi_timeout(run_id, task_id=1, prior_request_id=request_id,
                                     resume_request_id=resume_request_id)
    assert data["status"] == "resuming_timeout"
    assert data["resume_request_id"] == resume_request_id
    with pytest.raises(module.PiTimeoutUnavailable):
        worker.consume_pi_timeout(run_id, task_id=1, prior_request_id=request_id,
                                  resume_request_id=uuid4().hex)


def test_consume_pi_timeout_requires_persisted_session(tmp_path):
    from uuid import uuid4

    worker = make_worker(tmp_path)
    run_id = uuid4().hex
    request_id = uuid4().hex
    base = "a" * 40
    checkpoint = {
        "phase": "pi_timeout", "task_id": 1, "run_id": run_id, "request_id": request_id,
        "branch_name": "Agent-Orchestrator/task-1", "repo": "owner/unity",
        "ref": "refs/heads/Agent-Orchestrator/task-1", "base": base, "head": base,
        "worktree": str(worker.worktrees / "pi-task-1"), "prior_run": None,
        "lease": {"branch_exists": True, "base": base}, "fingerprint": {"marker": "fp"},
    }
    _write_pi_checkpoint(worker, run_id, status="pi_timeout", checkpoint=checkpoint)
    journal = worker.worktrees / ".pi-runs" / f"{run_id}.json"
    before = journal.read_text(encoding="utf-8")
    with pytest.raises(module.PiTimeoutUnavailable):
        worker.consume_pi_timeout(run_id, task_id=1, prior_request_id=request_id,
                                  resume_request_id=uuid4().hex)
    assert journal.read_text(encoding="utf-8") == before


def test_pi_timeout_resume_continues_the_same_session(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from pi_adapter import PiResult

    async def scenario():
        worker = module.UnityWorker(SimpleNamespace(server="ws://example/ws/worker", token="fake",
                                                    repo=tmp_path, worktrees=tmp_path / "worktrees",
                                                    unity="fake-unity", pi_config=module.PiConfig()))
        run_id = uuid4().hex
        prior_request_id = uuid4().hex
        base, sha = "a" * 40, "b" * 40
        path = worker.worktrees / "pi-task-1"
        path.mkdir(parents=True, exist_ok=True)
        (path / ".git").write_text("gitdir: test", encoding="utf-8")
        session_id = "11111111-1111-4111-8111-111111111111"
        checkpoint = {
            "phase": "pi_timeout", "task_id": 1, "run_id": run_id, "request_id": prior_request_id,
            "branch_name": "Agent-Orchestrator/task-1", "repo": "owner/unity",
            "ref": "refs/heads/Agent-Orchestrator/task-1", "base": base, "head": base,
            "worktree": str(path), "prior_run": None,
            "lease": {"branch_exists": True, "base": base}, "fingerprint": {"marker": "fp"},
        }
        _write_pi_checkpoint(worker, run_id, status="pi_timeout", checkpoint=checkpoint,
                             pi_session=session_id)
        worker.check_pi_checkout = AsyncMock()
        worker.check_pi_origin = AsyncMock()
        worker.pi_worktree_snapshot = AsyncMock(return_value={"marker": "fp"})
        worker.send = AsyncMock()
        worker.execute = AsyncMock(return_value=(0, ""))
        worker.prepare_pi_worktree = AsyncMock()
        worker.confirm_pi_process_tree_stopped = AsyncMock(return_value=True)

        async def checked(argv, cwd):
            if argv[1] == "rev-parse":
                return sha
            return ""

        worker.checked = checked
        seen = {}

        async def fake_pi(path, prompt, *, config, on_active_agents, on_subagents=None, on_root_snapshot=None, containment_id=None, **kwargs):
            seen["session_id"] = kwargs.get("session_id")
            seen["new_session"] = kwargs.get("new_session")
            assert "continuation of the same session" in prompt
            return PiResult("started", "implemented", "stop", None, ())

        monkeypatch.setattr(module, "run_pi", fake_pi)
        message = dict(type="PI_UNITY_ASSIGN", version=1, task_id=1, run_id=run_id,
                       request_id=uuid4().hex, branch_name="Agent-Orchestrator/task-1",
                       approved_plan="plan", review_notes="", accept=["progress"],
                       prior_run=run_id, prior_request_id=prior_request_id,
                       guard=dict(repo="owner/unity", base=base, branch_exists=True))
        await worker.assign_pi_resume(message)
        result = worker.send.call_args.args[0]
        assert result["type"] == "PI_UNITY_RESULT"
        assert result["status"] == "completed"
        assert seen["session_id"] == session_id and seen["new_session"] is True
        worker.prepare_pi_worktree.assert_not_awaited()
        journal = json.loads((worker.worktrees / ".pi-runs" / f"{run_id}.json").read_text(encoding="utf-8"))
        assert journal["pi_session"] == session_id
        assert journal["resume_request_id"] == message["request_id"]

    asyncio.run(scenario())


def test_pi_timeout_resume_refuses_checkpoint_without_session(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    async def scenario():
        worker = module.UnityWorker(SimpleNamespace(server="ws://example/ws/worker", token="fake",
                                                    repo=tmp_path, worktrees=tmp_path / "worktrees",
                                                    unity="fake-unity", pi_config=module.PiConfig()))
        run_id = uuid4().hex
        prior_request_id = uuid4().hex
        base = "a" * 40
        path = worker.worktrees / "pi-task-1"
        path.mkdir(parents=True, exist_ok=True)
        (path / ".git").write_text("gitdir: test", encoding="utf-8")
        checkpoint = {
            "phase": "pi_timeout", "task_id": 1, "run_id": run_id, "request_id": prior_request_id,
            "branch_name": "Agent-Orchestrator/task-1", "repo": "owner/unity",
            "ref": "refs/heads/Agent-Orchestrator/task-1", "base": base, "head": base,
            "worktree": str(path), "prior_run": None,
            "lease": {"branch_exists": True, "base": base}, "fingerprint": {"marker": "fp"},
        }
        _write_pi_checkpoint(worker, run_id, status="pi_timeout", checkpoint=checkpoint)
        journal = worker.worktrees / ".pi-runs" / f"{run_id}.json"
        before = journal.read_text(encoding="utf-8")
        worker.check_pi_checkout = AsyncMock()
        worker.check_pi_origin = AsyncMock()
        worker.pi_worktree_snapshot = AsyncMock(return_value={"marker": "fp"})
        worker.prepare_pi_worktree = AsyncMock()
        worker.execute = AsyncMock()
        run_pi_mock = AsyncMock()
        monkeypatch.setattr(module, "run_pi", run_pi_mock)

        message = dict(type="PI_UNITY_ASSIGN", version=1, task_id=1, run_id=run_id,
                       request_id=uuid4().hex, branch_name="Agent-Orchestrator/task-1",
                       approved_plan="plan", review_notes="", accept=["progress"],
                       prior_run=run_id, prior_request_id=prior_request_id,
                       guard=dict(repo="owner/unity", base=base, branch_exists=True))
        worker.send = AsyncMock()
        await worker.assign_pi_resume(message)
        result = worker.send.call_args.args[0]
        assert result["type"] == "PI_UNITY_RESULT"
        assert result["status"] == "failed"
        assert result["error"] == "Pi Unity resume preflight failed"
        run_pi_mock.assert_not_awaited()
        worker.prepare_pi_worktree.assert_not_awaited()
        assert journal.read_text(encoding="utf-8") == before

    asyncio.run(scenario())


@pytest.mark.skipif(os.name != "posix", reason="posix-only")
@pytest.mark.skipif(os.name != "posix", reason="posix-only")
def test_pi_timeout_resume_fails_closed_when_journal_group_has_survivors(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    async def scenario():
        worker = module.UnityWorker(SimpleNamespace(server="ws://example/ws/worker", token="fake",
                                                    repo=tmp_path, worktrees=tmp_path / "worktrees",
                                                    unity="fake-unity", pi_config=module.PiConfig()))
        run_id = uuid4().hex
        prior_request_id = uuid4().hex
        base = "a" * 40
        path = worker.worktrees / "pi-task-1"
        path.mkdir(parents=True, exist_ok=True)
        (path / ".git").write_text("gitdir: test", encoding="utf-8")
        session_id = "11111111-1111-4111-8111-111111111111"
        checkpoint = {
            "phase": "pi_timeout", "task_id": 1, "run_id": run_id, "request_id": prior_request_id,
            "branch_name": "Agent-Orchestrator/task-1", "repo": "owner/unity",
            "ref": "refs/heads/Agent-Orchestrator/task-1", "base": base, "head": base,
            "worktree": str(path), "prior_run": None,
            "lease": {"branch_exists": True, "base": base}, "fingerprint": {"marker": "fp"},
        }
        _write_pi_checkpoint(worker, run_id, status="pi_timeout", checkpoint=checkpoint,
                             pi_session=session_id,
                             process={"pid": 10, "pgid": 10, "sid": 10, "starttime": 1234})
        proc_root = tmp_path / "proc"
        proc_root.mkdir()
        worker.proc_root = proc_root
        write_proc_stat(proc_root, 10, state="S", pgrp=10, session=10, starttime=1234)
        write_proc_stat(proc_root, 20, state="S", pgrp=10, session=10, starttime=5678)
        monkeypatch.setattr(
            module.os, "killpg",
            lambda pgid, sig: (_ for _ in ()).throw(AssertionError("journal identity must not kill")))
        worker.check_pi_checkout = AsyncMock()
        worker.check_pi_origin = AsyncMock()
        worker.pi_worktree_snapshot = AsyncMock(return_value={"marker": "fp"})
        worker.send = AsyncMock()
        worker.execute = AsyncMock(return_value=(0, ""))
        worker.prepare_pi_worktree = AsyncMock()
        run_pi_mock = AsyncMock()
        monkeypatch.setattr(module, "run_pi", run_pi_mock)

        message = dict(type="PI_UNITY_ASSIGN", version=1, task_id=1, run_id=run_id,
                       request_id=uuid4().hex, branch_name="Agent-Orchestrator/task-1",
                       approved_plan="plan", review_notes="", accept=["progress"],
                       prior_run=run_id, prior_request_id=prior_request_id,
                       guard=dict(repo="owner/unity", base=base, branch_exists=True))
        await worker.assign_pi_resume(message)
        result = worker.send.call_args.args[0]
        assert result["type"] == "PI_UNITY_RESULT"
        assert result["status"] == "uncertain"
        assert result["error"] == "Pi resume checkpoint is not available for this resume"
        run_pi_mock.assert_not_awaited()
        worker.prepare_pi_worktree.assert_not_awaited()

    asyncio.run(scenario())


def test_pi_resume_consumes_prior_before_pi_and_rejects_duplicate(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from pi_adapter import PiResult

    async def scenario():
        worker = module.UnityWorker(SimpleNamespace(server="ws://example/ws/worker", token="fake",
                                                    repo=tmp_path, worktrees=tmp_path / "worktrees",
                                                    unity="fake-unity", pi_config=module.PiConfig()))
        run_id = uuid4().hex
        prior_request_id = uuid4().hex
        base, sha = "a" * 40, "b" * 40
        path = worker.worktrees / "pi-task-1"
        path.mkdir(parents=True, exist_ok=True)
        (path / ".git").write_text("gitdir: test", encoding="utf-8")
        checkpoint = {
            "phase": "pi_question", "task_id": 1, "run_id": run_id, "request_id": prior_request_id,
            "branch_name": "Agent-Orchestrator/task-1", "repo": "owner/unity",
            "ref": "refs/heads/Agent-Orchestrator/task-1", "base": base, "head": base,
            "worktree": str(path), "prior_run": None,
            "lease": {"branch_exists": True, "base": base}, "fingerprint": {"marker": "fp"},
        }
        _write_pi_checkpoint(worker, run_id, status="pi_question", checkpoint=checkpoint)
        worker.check_pi_checkout = AsyncMock()
        worker.check_pi_origin = AsyncMock()
        worker.pi_worktree_snapshot = AsyncMock(return_value={"marker": "fp"})
        worker.send = AsyncMock()
        worker.execute = AsyncMock(return_value=(0, ""))
        worker.prepare_pi_worktree = AsyncMock()
        launches = []

        async def checked(argv, cwd):
            if argv[1] == "rev-parse":
                return sha
            return ""

        worker.checked = checked

        async def fake_pi(path, prompt, *, config, on_active_agents, on_subagents=None, on_root_snapshot=None, containment_id=None, **kwargs):
            launches.append(path)
            return PiResult("started", "implemented", "stop", None, ())

        monkeypatch.setattr(module, "run_pi", fake_pi)

        def resume_message(request_id):
            return dict(type="PI_UNITY_ASSIGN", version=1, task_id=1, run_id=run_id,
                        request_id=request_id, branch_name="Agent-Orchestrator/task-1",
                        approved_plan="plan\n\n# Accepted answers\nQ: Which asset?\nA: Use the cabin.",
                        review_notes="", accept=["question", "progress"],
                        prior_run=run_id, prior_request_id=prior_request_id,
                        guard=dict(repo="owner/unity", base=base, branch_exists=True))

        await asyncio.gather(
            worker.assign_pi_resume(resume_message(uuid4().hex)),
            worker.assign_pi_resume(resume_message(uuid4().hex)),
        )

        assert len(launches) == 1
        journal = worker.worktrees / ".pi-runs" / f"{run_id}.json"
        saved = json.loads(journal.read_text(encoding="utf-8"))
        assert saved["status"] == "completed"
        assert saved["sha"] == sha

    asyncio.run(scenario())



def test_pi_ack_rejects_mistyped_correlation(tmp_path):
    from uuid import uuid4

    worker = make_worker(tmp_path)
    run_id = uuid4().hex
    checkpoint = _write_pi_checkpoint(worker, run_id, status='pi_question')
    journal = worker.worktrees / '.pi-runs' / f'{run_id}.json'
    good = {'version': 1, 'type': 'PI_UNITY_ACK', 'run_id': run_id,
            'request_id': checkpoint['request_id'], 'task_id': checkpoint['task_id']}

    # ``True == 1`` in Python: a bool must never confirm the int identity of the journal.
    for bad in (dict(good, task_id=True), dict(good, version=True),
                dict(good, task_id=1.0), dict(good, run_id=run_id.upper()),
                {key: value for key, value in good.items() if key != 'request_id'}):
        worker.acknowledge_pi(bad)
        saved = json.loads(journal.read_text(encoding='utf-8'))
        assert 'acked' not in saved, bad

    worker.acknowledge_pi(good)
    assert json.loads(journal.read_text(encoding='utf-8'))['acked'] is True


def test_pi_resume_requires_same_run_and_a_new_request_before_consuming(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    async def scenario():
        worker = module.UnityWorker(SimpleNamespace(server='ws://example/ws/worker', token='fake',
                                                    repo=tmp_path, worktrees=tmp_path / 'worktrees',
                                                    unity='fake-unity', pi_config=module.PiConfig()))
        run_id = uuid4().hex
        prior_request_id = uuid4().hex
        base = 'a' * 40
        path = worker.worktrees / 'pi-task-1'
        path.mkdir(parents=True, exist_ok=True)
        (path / '.git').write_text('gitdir: test', encoding='utf-8')
        checkpoint = {
            'phase': 'pi_question', 'task_id': 1, 'run_id': run_id, 'request_id': prior_request_id,
            'branch_name': 'Agent-Orchestrator/task-1', 'repo': 'owner/unity',
            'ref': 'refs/heads/Agent-Orchestrator/task-1', 'base': base, 'head': base,
            'worktree': str(path), 'prior_run': None,
            'lease': {'branch_exists': True, 'base': base}, 'fingerprint': {'marker': 'fp'},
        }
        _write_pi_checkpoint(worker, run_id, status='pi_question', checkpoint=checkpoint)
        journal = worker.worktrees / '.pi-runs' / f'{run_id}.json'
        before = journal.read_text(encoding='utf-8')
        worker.check_pi_checkout = AsyncMock()
        worker.check_pi_origin = AsyncMock()
        worker.pi_worktree_snapshot = AsyncMock(return_value={'marker': 'fp'})
        worker.prepare_pi_worktree = AsyncMock()
        worker.execute = AsyncMock()
        launches = []

        async def fake_pi(*args, **kwargs):
            launches.append(args)
            raise AssertionError('Pi must not start')

        monkeypatch.setattr(module, 'run_pi', fake_pi)

        def resume_message(**overrides):
            message = dict(type='PI_UNITY_ASSIGN', version=1, task_id=1, run_id=run_id,
                           request_id=uuid4().hex, branch_name='Agent-Orchestrator/task-1',
                           approved_plan='plan\n\n# Accepted answers\nQ: Which asset?\nA: Use the cabin.',
                           review_notes='', accept=['question', 'progress'],
                           prior_run=run_id, prior_request_id=prior_request_id,
                           guard=dict(repo='owner/unity', base=base, branch_exists=True))
            message.update(overrides)
            return message

        for message in (resume_message(prior_run=uuid4().hex),
                        resume_message(request_id=prior_request_id)):
            worker.send = AsyncMock()
            await worker.assign_pi_resume(message)
            result = worker.send.call_args.args[0]
            assert result['type'] == 'PI_UNITY_RESULT'
            assert result['status'] == 'failed'
            assert result['error'] == 'Pi Unity resume preflight failed'
            # The legitimate checkpoint stays consumable and nothing is launched.
            assert journal.read_text(encoding='utf-8') == before

        assert launches == []
        worker.prepare_pi_worktree.assert_not_awaited()
        worker.execute.assert_not_awaited()

    asyncio.run(scenario())


def test_pi_worktree_snapshot_includes_index_mode_blob_stage(tmp_path):
    worker = make_worker(tmp_path)
    path = tmp_path / 'wt'
    path.mkdir()

    def git(*args, stdin=None):
        return subprocess.run(['git', *args], cwd=path, input=stdin, text=True, capture_output=True,
                              check=True).stdout.strip()

    git('init', '-b', 'main')
    (path / 'Tracked.cs').write_text('base\n', encoding='utf-8')
    git('add', 'Tracked.cs')
    git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-m', 'base')
    (path / 'Tracked.cs').write_text('staged\n', encoding='utf-8')
    git('add', 'Tracked.cs')
    (path / 'Tracked.cs').write_text('worktree\n', encoding='utf-8')
    staged_once = asyncio.run(worker.pi_worktree_snapshot(path))
    assert staged_once['status'] == 'MM Tracked.cs\n'
    assert staged_once['index'] == module.pi_index_digest(git('ls-files', '--stage', '-z'))

    # Restage a different blob while the worktree keeps the same bytes: the
    # porcelain status string and every content hash stay identical.
    blob = git('hash-object', '-w', '--stdin', stdin='restaged\n')
    git('update-index', '--cacheinfo', f'100644,{blob},Tracked.cs')
    restaged = asyncio.run(worker.pi_worktree_snapshot(path))
    assert restaged['status'] == staged_once['status']
    assert restaged['staged'] == staged_once['staged']
    assert restaged['tracked'] == staged_once['tracked']
    assert restaged['untracked'] == staged_once['untracked']
    assert restaged['index'] != staged_once['index']

    # A mode-only index change is visible too.
    git('update-index', '--chmod=+x', 'Tracked.cs')
    remoded = asyncio.run(worker.pi_worktree_snapshot(path))
    assert remoded['index'] not in (staged_once['index'], restaged['index'])
    assert module.pi_index_digest('') == hashlib.sha256(b'').hexdigest()

    # Newly staged paths stay unauthorised for the commit itself.
    (path / 'New.cs').write_text('new\n', encoding='utf-8')
    git('add', 'New.cs')
    assert module.pi_path_violation('A', 'New.cs') == 'not tracked at the base commit'


def test_pi_question_contract_separates_summary_from_invalid_payload():
    assert module.pi_question_contract('{"questions":["Which asset?"]}')
    assert module.pi_question_contract('{"questions":[]}')
    assert module.pi_question_contract(json.dumps({'questions': ['x' * 2001]}))
    assert module.pi_question_contract('{"questions":["a"],"extra":1}')
    assert not module.pi_question_contract('implemented')
    assert not module.pi_question_contract('{"summary":"done"}')
    assert not module.pi_question_contract('{"questions":["a"]} trailing')
    assert not module.pi_question_contract('not json')


def test_pi_assign_invalid_question_payload_fails_before_unity(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from pi_adapter import PiResult

    async def scenario():
        worker = module.UnityWorker(SimpleNamespace(server='ws://example/ws/worker', token='fake',
                                                    repo=tmp_path, worktrees=tmp_path / 'worktrees',
                                                    unity='fake-unity', pi_config=module.PiConfig()))
        path = tmp_path / 'checkout'
        path.mkdir()
        worker.prepare_pi_worktree = AsyncMock(return_value=(path, 'a' * 40))
        worker.check_pi_checkout = AsyncMock()
        worker.check_pi_origin = AsyncMock()
        worker.pi_worktree_snapshot = AsyncMock(return_value={'marker': 'fp'})
        worker.commit_pi_worktree = AsyncMock()
        worker.send = AsyncMock()
        worker.execute = AsyncMock(return_value=(0, ''))

        async def checked(argv, cwd):
            return ''

        worker.checked = checked
        run_id = uuid4().hex

        async def fake_pi(*args, **kwargs):
            return PiResult('started', '{"questions":[]}', 'stop', None, ())

        monkeypatch.setattr(module, 'run_pi', fake_pi)
        request = dict(type='PI_UNITY_ASSIGN', version=1, task_id=1, run_id=run_id,
                       request_id=uuid4().hex, branch_name='Agent-Orchestrator/task-1',
                       approved_plan='approved plan body', review_notes='',
                       accept=['question', 'progress'],
                       guard=dict(repo='owner/unity', base='a' * 40, branch_exists=True))
        await worker.assign_pi(request)
        messages = [call.args[0] for call in worker.send.call_args_list]
        assert not any(item['type'] == 'PI_UNITY_QUESTION' for item in messages)
        result = messages[-1]
        assert result['type'] == 'PI_UNITY_RESULT'
        assert result['status'] == 'failed'
        assert result['reason'] == 'unknown'
        worker.execute.assert_not_awaited()
        worker.commit_pi_worktree.assert_not_awaited()
        journal = json.loads((worker.worktrees / '.pi-runs' / f'{run_id}.json').read_text(encoding='utf-8'))
        assert journal['status'] == 'failed'

    asyncio.run(scenario())


def test_pi_resume_invalid_question_payload_fails_before_unity(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from pi_adapter import PiResult

    async def scenario():
        worker = module.UnityWorker(SimpleNamespace(server='ws://example/ws/worker', token='fake',
                                                    repo=tmp_path, worktrees=tmp_path / 'worktrees',
                                                    unity='fake-unity', pi_config=module.PiConfig()))
        run_id = uuid4().hex
        prior_request_id = uuid4().hex
        base = 'a' * 40
        path = worker.worktrees / 'pi-task-1'
        path.mkdir(parents=True, exist_ok=True)
        (path / '.git').write_text('gitdir: test', encoding='utf-8')
        checkpoint = {
            'phase': 'pi_question', 'task_id': 1, 'run_id': run_id, 'request_id': prior_request_id,
            'branch_name': 'Agent-Orchestrator/task-1', 'repo': 'owner/unity',
            'ref': 'refs/heads/Agent-Orchestrator/task-1', 'base': base, 'head': base,
            'worktree': str(path), 'prior_run': None,
            'lease': {'branch_exists': True, 'base': base}, 'fingerprint': {'marker': 'fp'},
        }
        _write_pi_checkpoint(worker, run_id, status='pi_question', checkpoint=checkpoint)
        worker.check_pi_checkout = AsyncMock()
        worker.check_pi_origin = AsyncMock()
        worker.pi_worktree_snapshot = AsyncMock(return_value={'marker': 'fp'})
        worker.commit_pi_worktree = AsyncMock()
        worker.send = AsyncMock()
        worker.execute = AsyncMock(return_value=(0, ''))

        async def checked(argv, cwd):
            return ''

        worker.checked = checked

        async def fake_pi(*args, **kwargs):
            return PiResult('started', json.dumps({'questions': ['x' * 2001]}), 'stop', None, ())

        monkeypatch.setattr(module, 'run_pi', fake_pi)
        request = dict(type='PI_UNITY_ASSIGN', version=1, task_id=1, run_id=run_id,
                       request_id=uuid4().hex, branch_name='Agent-Orchestrator/task-1',
                       approved_plan='plan\n\n# Accepted answers\nQ: Which asset?\nA: Use the cabin.',
                       review_notes='', accept=['question', 'progress'],
                       prior_run=run_id, prior_request_id=prior_request_id,
                       guard=dict(repo='owner/unity', base=base, branch_exists=True))
        await worker.assign_pi_resume(request)
        result = worker.send.call_args.args[0]
        assert result['type'] == 'PI_UNITY_RESULT'
        assert result['status'] == 'failed'
        assert result['error'] == 'Pi Unity phase failed: pi'
        worker.execute.assert_not_awaited()
        worker.commit_pi_worktree.assert_not_awaited()
        journal = json.loads((worker.worktrees / '.pi-runs' / f'{run_id}.json').read_text(encoding='utf-8'))
        assert journal['status'] == 'failed'

    asyncio.run(scenario())
