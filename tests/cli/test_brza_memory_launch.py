"""A memória do workstream no lançamento do claude com papel code.

Uma sessão aberta pelo `brza sessions`, e outra pelo wrapper, num repositório de projeto fora de worktree, terminam
com a memória apontando para o `memory/` do workstream. Sem workstream, a memória padrão do `.claude` do projeto
continua e o aviso diz o caminho. Diretório real no lugar do link não é substituído. Ligar de novo não mexe no que
já estava.

    python3 -m unittest tests.cli.test_brza_memory_launch
"""
import io
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent.parent
BIN = ROOT / 'bin'
CLIENT = ROOT / 'packages' / 'client' / 'bin'
BLOCK = ROOT / 'packages' / 'client' / 'shell' / 'brza.zsh'
sys.path.insert(0, str(BIN))
import brza_runtime as runtime  # noqa: E402

SESSIONS = runpy.run_path(str(CLIENT / 'brza-sessions'))
GLOBALS = SESSIONS['main'].__globals__
WRAPPER = runpy.run_path(str(CLIENT / 'claude-brza'))
GIT = {'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'}
FAKE_CLAUDE = (
    f'#!{sys.executable}\nimport json, os, sys\n'
    'print(json.dumps([sys.argv[1:], os.environ.get("BRZA_WORKSPACE")]))\n'
)


def git(*args, cwd: Path):
    subprocess.run(['git', '-C', str(cwd), *args], check=True, capture_output=True, text=True,
                   env={**os.environ, **GIT})


class MemoryLaunchTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.ws, self.code = self.base / 'acme-notes', self.base / 'acme-app'
        self.stream = self.ws / '.worktrees' / 'frente'
        self.registry = self.base / 'registro.toml'
        self._init_workspace()
        self._init_code()
        self.registry.write_text(f'[[workspace]]\nroot = "{self.ws}"\ncode = "{self.code}"\n')
        agents = self.ws / '.claude' / 'agents'
        agents.mkdir(parents=True)
        (agents / 'reviewer.md').write_text(
            '---\ndescription: Revisa\nmodel: opus\nmemory: project\n---\nRevise.\n')
        (self.stream / 'memory').mkdir()
        (self.stream / 'memory' / 'antiga.md').write_text('antiga\n')
        remembered = self.stream / '.claude' / 'agent-memory' / 'reviewer'
        remembered.mkdir(parents=True)
        (remembered / 'antes.md').write_text('antes\n')
        self._install_fakes()
        patcher = patch.dict(os.environ, {'BRZA_REGISTRY': str(self.registry), 'BRZA_WORKSPACE': ''})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _init_workspace(self):
        self.ws.mkdir()
        git('init', '-q', '-b', 'master', cwd=self.ws)
        (self.ws / '.brza').mkdir()
        (self.ws / '.brza' / 'workspace.toml').write_text(
            f'schema = 1\n\n[workspace]\nname = "acme-notes"\n\n[code]\nname = "acme-app"\npath = "{self.code}"\n')
        git('add', '.', cwd=self.ws)
        git('commit', '-qm', 'norma', cwd=self.ws)
        git('worktree', 'add', '-q', '-b', 'workstream/frente', str(self.stream), cwd=self.ws)
        plan = self.stream / 'plans' / 'PLN-001-x' / 'PLN-001-plan.md'
        plan.parent.mkdir(parents=True)
        plan.write_text('# plano\n')
        git('add', '.', cwd=self.stream)
        git('commit', '-qm', 'plano', cwd=self.stream)

    def _init_code(self):
        self.code.mkdir()
        git('init', '-q', '-b', 'feat/pln-001-fora', cwd=self.code)
        git('commit', '-q', '--allow-empty', '-m', 'x', cwd=self.code)

    def _install_fakes(self):
        links, real = self.base / 'links', self.base / 'real'
        links.mkdir()
        real.mkdir()
        (links / 'claude-brza').symlink_to(CLIENT / 'claude-brza')
        (links / 'brza-where').symlink_to(BIN / 'brza-where')
        (links / 'brza-agents').symlink_to(BIN / 'brza-agents')
        (real / 'claude').write_text(FAKE_CLAUDE)
        (real / 'claude').chmod(0o755)

    def memory_path(self) -> Path:
        return self.stream / 'memory'

    def agent_target(self) -> Path:
        return self.stream / '.claude' / 'agent-memory'

    def checkout_link(self) -> Path:
        return self.code / '.claude' / 'agent-memory'

    def settings_path(self) -> Path:
        return self.code / '.claude' / 'settings.local.json'

    def assert_points_at_workstream(self):
        settings = json.loads(self.settings_path().read_text())
        self.assertEqual(settings['autoMemoryDirectory'], str(self.memory_path()))
        link = self.checkout_link()
        self.assertTrue(link.is_symlink(), 'a memória dos agentes do projeto não é um link')
        self.assertEqual(os.path.normcase(os.path.realpath(link)),
                         os.path.normcase(os.path.realpath(self.agent_target())))
        self.assertEqual((link / 'reviewer' / 'antes.md').read_text(), 'antes\n')
        self.assertEqual((self.memory_path() / 'antiga.md').read_text(), 'antiga\n')

    def reset_checkout(self):
        link = self.checkout_link()
        if link.is_symlink() or link.is_file():
            link.unlink()
        elif link.exists():
            shutil.rmtree(link)
        settings = self.settings_path()
        if settings.is_file() and not settings.is_symlink():
            settings.unlink()

    def branch(self, name: str):
        git('checkout', '-q', '-B', name, cwd=self.code)
        self.reset_checkout()

    def open_session(self, *, expect_link: bool, agent: str = 'claude') -> tuple[int, str, str, list]:
        launches = []

        def brza(*args):
            if len(args) > 1 and args[1] == 'worker-start':
                launches.append(args)
                if expect_link:
                    self.assert_points_at_workstream()
                else:
                    self.assertFalse(self.checkout_link().exists())
                return {'dispatchId': 'ctx', 'runId': 'run', 'mode': 'structured', 'terminal': 'term:claude_n'}
            if len(args) > 1 and args[1] == 'worker-show':
                return {'terminalResource': {'endpointIncarnation': 'structured:claude_n'}}
            return {}

        def rpc(method, params=None):
            if method == 'agentSession.history':
                return {'page': {'fence': 1}}
            return {'ok': True}

        out, err = io.StringIO(), io.StringIO()
        session_map = self.ws / '.sessions' / 'sessions.jsonl'
        with patch.dict(os.environ, {'CURSOR_CONVERSATION_ID': ''}):
            with patch.dict(GLOBALS, {'brza': brza, 'rpc': rpc, 'SESSION_MAP': session_map, 'WORKSPACE': self.ws,
                                      'chat_blocker': lambda checkout: None, 'running': lambda name: False,
                                      'mapped_and_open': lambda name: False,
                                      'coordinator_identity': lambda: 'term-test'}):
                argv = ['brza-sessions', 'sessao', '--agent', agent, '--checkout', str(self.code), '--title', 'T']
                with redirect_stdout(out), redirect_stderr(err), patch.object(sys, 'argv', argv):
                    code = SESSIONS['main']()
        return code, out.getvalue(), err.getvalue(), launches

    def run_wrapper(self) -> subprocess.CompletedProcess:
        env = {**os.environ, 'PATH': f'{self.base / "real"}:/usr/bin:/bin', 'PYTHONDONTWRITEBYTECODE': '1',
               'BRZA_WORKSPACE': ''}
        return subprocess.run([str(self.base / 'links' / 'claude-brza'), '-p', 'oi'], cwd=self.code, env=env,
                              capture_output=True, text=True)

    def run_shell(self) -> subprocess.CompletedProcess | None:
        if shutil.which('zsh') is None:
            return None
        env = {'HOME': str(self.base), 'USERPROFILE': str(self.base), 'ZDOTDIR': str(self.base),
               'PATH': f'{self.base / "links"}:{self.base / "real"}:/usr/bin:/bin',
               'BRZA_REGISTRY': str(self.registry), 'BRZA_WORKSPACE': '', 'PYTHONDONTWRITEBYTECODE': '1'}
        script = f'source "{BLOCK}"; claude -p oi'
        return subprocess.run(['zsh', '-f', '-c', script], cwd=self.code, env=env, capture_output=True, text=True)

    def agents_of(self, stdout: str) -> dict:
        argv = json.loads(stdout)[0]
        return json.loads(argv[argv.index('--agents') + 1])

    def command(self) -> tuple[list, str]:
        err = io.StringIO()
        with redirect_stderr(err):
            args, _ = WRAPPER['command']('/x/claude', ['-p', 'oi'], self.code, dict(os.environ))
        return args, err.getvalue()

    def test_a_session_and_a_wrapper_outside_a_worktree_point_at_the_workstream_memory(self):
        code, out, err, launches = self.open_session(expect_link=True)
        self.assertEqual(code, 0, out + err)
        self.assertIn('open:', out)
        self.assertEqual(err, '')
        self.assertTrue(launches)
        self.assert_points_at_workstream()
        self.assertEqual((self.checkout_link() / 'reviewer' / 'antes.md').read_text(), 'antes\n')

        self.reset_checkout()
        wrapped = self.run_wrapper()
        self.assertEqual(wrapped.returncode, 0, wrapped.stderr)
        self.assertEqual(wrapped.stderr, '')
        self.assertEqual(self.agents_of(wrapped.stdout)['reviewer']['memory'], 'project')
        self.assert_points_at_workstream()

        self.reset_checkout()
        shell = self.run_shell()
        if shell is not None:
            self.assertEqual(shell.returncode, 0, shell.stderr)
            self.assertEqual(shell.stderr, '')
            self.assertEqual(self.agents_of(shell.stdout)['reviewer']['memory'], 'project')
            self.assert_points_at_workstream()

    def test_linking_twice_keeps_the_link_the_settings_and_the_memory(self):
        self.settings_path().parent.mkdir(parents=True)
        self.settings_path().write_text('{"enabledPlugins": {"x": true}}\n')
        _, err = self.command()
        self.assertEqual(err, '')
        self.assert_points_at_workstream()
        settings = json.loads(self.settings_path().read_text())
        self.assertEqual(settings['enabledPlugins'], {'x': True})
        link = self.checkout_link()
        stat, mtime, body = os.lstat(link), self.settings_path().stat().st_mtime_ns, self.settings_path().read_bytes()
        (link / 'reviewer' / 'vivo.md').write_text('vivo\n')
        _, err = self.command()
        self.assertEqual(err, '')
        again = os.lstat(link)
        self.assertEqual((again.st_ino, again.st_ctime_ns), (stat.st_ino, stat.st_ctime_ns))
        self.assertEqual(self.settings_path().stat().st_mtime_ns, mtime)
        self.assertEqual(self.settings_path().read_bytes(), body)
        self.assertEqual((link / 'reviewer' / 'vivo.md').read_text(), 'vivo\n')
        self.assertEqual((self.memory_path() / 'antiga.md').read_text(), 'antiga\n')

    def test_without_a_workstream_the_project_claude_dir_stays_the_memory_and_a_warning_names_it(self):
        for branch in ('sem-plano', 'feat/pln-009-nada'):
            with self.subTest(branch=branch):
                self.branch(branch)
                args, err = self.command()
                self.assertIn('memória padrão em uso', err)
                self.assertIn(f'{self.code.name}/.claude', err)
                self.assertNotIn(str(self.code), err)
                self.assertEqual(json.loads(args[args.index('--agents') + 1])['reviewer']['memory'], 'project')
                self.assertFalse(self.checkout_link().exists())
                self.assertFalse(self.settings_path().exists())
                note = self.code / '.claude' / 'agent-memory' / 'reviewer' / 'nota.md'
                note.parent.mkdir(parents=True)
                note.write_text('no projeto\n')
                self.assertFalse(self.checkout_link().is_symlink())
                self.assertEqual(note.read_text(), 'no projeto\n')
                self.assertTrue(note.resolve().is_relative_to(self.code))
                self.assertFalse((self.agent_target() / 'reviewer' / 'nota.md').exists())

        self.branch('sem-plano')
        code, out, err, launches = self.open_session(expect_link=False)
        self.assertEqual(code, 0, out + err)
        self.assertIn('memória padrão em uso', err)
        self.assertIn(f'{self.code.name}/.claude', err)
        self.assertNotIn(str(self.code), err)
        self.assertTrue(launches)
        self.assertFalse(self.checkout_link().is_symlink())

    def test_a_real_agent_memory_directory_is_not_replaced(self):
        link = self.checkout_link()
        (link / 'reviewer').mkdir(parents=True)
        (link / 'reviewer' / 'meu.md').write_text('meu\n')
        for _ in range(2):
            _, err = self.command()
            self.assertIn('não é um link', err)
            self.assertIn(str(self.agent_target()), err)
            self.assertFalse(link.is_symlink())
            self.assertEqual((link / 'reviewer' / 'meu.md').read_text(), 'meu\n')
        settings = json.loads(self.settings_path().read_text())
        self.assertEqual(settings['autoMemoryDirectory'], str(self.memory_path()))
        self.assertEqual((self.memory_path() / 'antiga.md').read_text(), 'antiga\n')

    def test_a_user_symlink_outside_worktrees_is_not_replaced(self):
        other = self.base / 'outra-memoria'
        (other / 'reviewer').mkdir(parents=True)
        (other / 'reviewer' / 'fora.md').write_text('fora\n')
        link = self.checkout_link()
        link.parent.mkdir(parents=True)
        link.symlink_to(other, target_is_directory=True)
        _, err = self.command()
        self.assertIn('não o troquei', err)
        self.assertEqual(os.path.realpath(link), os.path.realpath(other))
        self.assertEqual((other / 'reviewer' / 'fora.md').read_text(), 'fora\n')
        self.assertFalse((self.agent_target() / 'reviewer' / 'fora.md').exists())

    def test_the_directory_symlink_is_marked_as_a_directory(self):
        seen = {}

        def fake(self, target, target_is_directory=False):
            seen['flag'] = target_is_directory
            seen['target'] = target

        with patch.object(Path, 'symlink_to', fake):
            runtime.symlink_directory(Path('link'), Path('target'))
        self.assertIs(seen['flag'], True)
        self.assertEqual(seen['target'], Path('target'))

    def test_switching_plans_relinks_and_main_returns_to_the_default_memory(self):
        _, err = self.command()
        self.assertEqual(err, '')
        (self.checkout_link() / 'reviewer' / 'a.md').write_text('em A\n')
        stream_b = self.ws / '.worktrees' / 'outra'
        git('worktree', 'add', '-q', '-b', 'workstream/outra', str(stream_b), cwd=self.ws)
        plan = stream_b / 'plans' / 'PLN-002-y' / 'PLN-002-plan.md'
        plan.parent.mkdir(parents=True)
        plan.write_text('# dois\n')
        git('add', '.', cwd=stream_b)
        git('commit', '-qm', 'plano 2', cwd=stream_b)
        git('checkout', '-q', '-B', 'feat/pln-002-la', cwd=self.code)
        _, err = self.command()
        self.assertEqual(err, '')
        self.assertEqual(os.path.realpath(self.checkout_link()),
                         os.path.realpath(stream_b / '.claude' / 'agent-memory'))
        settings = json.loads(self.settings_path().read_text())
        self.assertEqual(settings['autoMemoryDirectory'], str(stream_b / 'memory'))
        (self.checkout_link() / 'reviewer').mkdir(parents=True)
        (self.checkout_link() / 'reviewer' / 'b.md').write_text('em B\n')
        self.assertEqual((self.stream / '.claude' / 'agent-memory' / 'reviewer' / 'a.md').read_text(), 'em A\n')
        self.assertFalse((self.stream / '.claude' / 'agent-memory' / 'reviewer' / 'b.md').exists())
        self.assertEqual((stream_b / '.claude' / 'agent-memory' / 'reviewer' / 'b.md').read_text(), 'em B\n')
        git('checkout', '-q', '-B', 'main', cwd=self.code)
        _, err = self.command()
        self.assertIn('memória padrão em uso', err)
        self.assertNotIn(str(self.code), err)
        self.assertFalse(self.checkout_link().is_symlink())
        if self.settings_path().is_file():
            self.assertNotIn('autoMemoryDirectory', json.loads(self.settings_path().read_text()))
        note = self.code / '.claude' / 'agent-memory' / 'reviewer' / 'c.md'
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text('na main\n')
        self.assertEqual(note.read_text(), 'na main\n')
        self.assertFalse((stream_b / '.claude' / 'agent-memory' / 'reviewer' / 'c.md').exists())
        self.assertFalse((self.stream / '.claude' / 'agent-memory' / 'reviewer' / 'c.md').exists())

    def test_notes_role_does_not_link_and_code_role_does(self):
        err = io.StringIO()
        with redirect_stderr(err):
            runtime.ensure_code_memory(self.ws)
        self.assertEqual(err.getvalue(), '')
        self.assertFalse(self.checkout_link().exists())
        self.assertFalse((self.ws / '.claude' / 'agent-memory').exists())
        with redirect_stderr(err):
            runtime.ensure_code_memory(self.code)
        self.assertEqual(err.getvalue(), '')
        self.assert_points_at_workstream()

    def test_a_non_claude_session_does_not_link_memory(self):
        code, out, err, launches = self.open_session(expect_link=False, agent='codex')
        self.assertEqual(code, 0, out + err)
        self.assertEqual(err, '')
        self.assertTrue(launches)
        self.assertEqual(launches[-1][launches[-1].index('--agent') + 1], 'codex')
        self.assertFalse(self.checkout_link().exists())
        self.assertFalse(self.settings_path().exists())

    def test_ensure_memory_flag_links_the_checkout_root_and_without_it_does_not(self):
        agents = runpy.run_path(str(BIN / 'brza-agents'))
        sub = self.code / 'src'
        sub.mkdir()
        here = Path.cwd()
        try:
            os.chdir(sub)
            err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err):
                code = agents['main'](['--workspace', str(self.ws)])
            self.assertEqual(code, 0)
            self.assertFalse(self.checkout_link().exists())
            self.assertFalse((sub / '.claude' / 'agent-memory').exists())
            with redirect_stdout(io.StringIO()), redirect_stderr(err):
                code = agents['main'](['--ensure-memory'])
            self.assertEqual(code, 0, err.getvalue())
        finally:
            os.chdir(here)
        self.assert_points_at_workstream()
        self.assertFalse((sub / '.claude' / 'agent-memory').exists())

    def test_created_memory_is_private_and_a_settings_symlink_is_not_followed(self):
        self.command()
        self.assertEqual(os.stat(self.memory_path()).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(self.agent_target()).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(self.settings_path()).st_mode & 0o777, 0o600)
        target = self.base / 'settings-alvo.json'
        target.write_text('{"keep": 1}\n')
        self.settings_path().unlink()
        self.settings_path().symlink_to(target)
        with self.assertRaises(runtime.BrzaError):
            runtime.set_auto_memory(self.code, self.memory_path())
        self.assertEqual(target.read_text(), '{"keep": 1}\n')

    def test_a_resolved_path_outside_the_workstream_and_worktrees_keeps_the_default_memory(self):
        outside = self.base / 'fora'
        outside.mkdir()
        (outside / 'marcado.txt').write_text('fora\n')
        target = self.agent_target()
        shutil.rmtree(target)
        target.symlink_to(outside, target_is_directory=True)
        memory = self.memory_path()
        shutil.rmtree(memory)
        leaked = self.base / 'mem-fora'
        leaked.mkdir()
        (leaked / 'marcado.txt').write_text('mem\n')
        memory.symlink_to(leaked, target_is_directory=True)
        _, err = self.command()
        self.assertIn('memória padrão em uso', err)
        self.assertIn('fora do memory', err)
        link = self.checkout_link()
        self.assertFalse(link.is_symlink())
        self.assertEqual((outside / 'marcado.txt').read_text(), 'fora\n')
        self.assertEqual((leaked / 'marcado.txt').read_text(), 'mem\n')
        if self.settings_path().is_file():
            self.assertNotIn('autoMemoryDirectory', json.loads(self.settings_path().read_text()))
        note = self.code / '.claude' / 'agent-memory' / 'reviewer' / 'nota.md'
        note.parent.mkdir(parents=True)
        note.write_text('no projeto\n')
        self.assertEqual(note.read_text(), 'no projeto\n')
        self.assertFalse((outside / 'reviewer').exists())
        self.assertFalse((leaked / 'reviewer').exists())

    def test_a_real_agent_memory_on_main_is_not_removed(self):
        git('checkout', '-q', '-B', 'main', cwd=self.code)
        link = self.checkout_link()
        (link / 'reviewer').mkdir(parents=True)
        (link / 'reviewer' / 'meu.md').write_text('meu\n')
        _, err = self.command()
        self.assertIn('memória padrão em uso', err)
        self.assertFalse(link.is_symlink())
        self.assertEqual((link / 'reviewer' / 'meu.md').read_text(), 'meu\n')

    def test_the_warning_says_padrao_only_when_the_default_is_in_use(self):
        git('checkout', '-q', '-B', 'main', cwd=self.code)
        self.reset_checkout()
        _, err = self.command()
        self.assertIn('memória padrão em uso', err)
        self.assertIn('sem workstream resolvível', err)
        self.assertNotIn('destino da memória foi recusado', err)
        self.assertNotIn('permanece', err)
        outside = self.base / 'usuario'
        (outside / 'reviewer').mkdir(parents=True)
        (outside / 'reviewer' / 'x.md').write_text('x\n')
        link = self.checkout_link()
        link.parent.mkdir(parents=True, exist_ok=True)
        if link.is_symlink() or link.is_file():
            link.unlink()
        elif link.exists():
            shutil.rmtree(link)
        link.symlink_to(outside, target_is_directory=True)
        _, err = self.command()
        self.assertIn('permanece', err)
        self.assertNotIn('padrão', err)
        self.assertEqual(os.path.realpath(link), os.path.realpath(outside))
        self.assertEqual((link / 'reviewer' / 'x.md').read_text(), 'x\n')

    def test_a_refused_relink_keeps_the_previous_pointer(self):
        self.command()
        before_link = os.path.realpath(self.checkout_link())
        before_settings = self.settings_path().read_bytes()
        stream_b = self.ws / '.worktrees' / 'outra'
        git('worktree', 'add', '-q', '-b', 'workstream/outra', str(stream_b), cwd=self.ws)
        plan = stream_b / 'plans' / 'PLN-002-y' / 'PLN-002-plan.md'
        plan.parent.mkdir(parents=True)
        plan.write_text('# dois\n')
        git('add', '.', cwd=stream_b)
        git('commit', '-qm', 'plano 2', cwd=stream_b)
        other = stream_b / 'memory'
        other.symlink_to(self.memory_path(), target_is_directory=True)
        git('checkout', '-q', '-B', 'feat/pln-002-la', cwd=self.code)
        _, err = self.command()
        self.assertIn('permanece', err)
        self.assertNotIn('padrão', err)
        self.assertIn('fora do memory', err)
        self.assertEqual(os.path.realpath(self.checkout_link()), before_link)
        self.assertEqual(self.settings_path().read_bytes(), before_settings)
        self.assertEqual((self.memory_path() / 'antiga.md').read_text(), 'antiga\n')

    def _other_workstream(self) -> Path:
        stream_b = self.ws / '.worktrees' / 'outra'
        git('worktree', 'add', '-q', '-b', 'workstream/outra', str(stream_b), cwd=self.ws)
        plan = stream_b / 'plans' / 'PLN-002-y' / 'PLN-002-plan.md'
        plan.parent.mkdir(parents=True)
        plan.write_text('# dois\n')
        git('add', '.', cwd=stream_b)
        git('commit', '-qm', 'plano 2', cwd=stream_b)
        return stream_b

    def test_a_refused_agent_memory_keeps_both_pointers_on_the_previous_workstream(self):
        self.command()
        before_link = os.path.realpath(self.checkout_link())
        before_auto = json.loads(self.settings_path().read_text())['autoMemoryDirectory']
        stream_b = self._other_workstream()
        (stream_b / 'memory').mkdir()
        (stream_b / 'memory' / 'de-b.md').write_text('de B\n')
        agent_b = stream_b / '.claude' / 'agent-memory'
        agent_b.parent.mkdir(parents=True, exist_ok=True)
        agent_b.symlink_to(self.agent_target(), target_is_directory=True)
        git('checkout', '-q', '-B', 'feat/pln-002-la', cwd=self.code)
        _, err = self.command()
        self.assertIn('permanece', err)
        self.assertIn('destino da memória foi recusado', err)
        self.assertIn('fora do memory', err)
        self.assertNotIn('sem workstream resolvível', err)
        self.assertNotIn('padrão', err)
        settings = json.loads(self.settings_path().read_text())
        self.assertEqual(settings['autoMemoryDirectory'], before_auto)
        self.assertEqual(settings['autoMemoryDirectory'], str(self.memory_path()))
        self.assertNotEqual(settings['autoMemoryDirectory'], str(stream_b / 'memory'))
        self.assertEqual(os.path.realpath(self.checkout_link()), before_link)
        self.assertEqual((self.memory_path() / 'antiga.md').read_text(), 'antiga\n')
        self.assertEqual((stream_b / 'memory' / 'de-b.md').read_text(), 'de B\n')

    def test_a_remaining_agent_link_without_auto_memory_is_not_the_default(self):
        self.command()
        before_link = os.path.realpath(self.checkout_link())
        settings = json.loads(self.settings_path().read_text())
        settings.pop('autoMemoryDirectory')
        self.settings_path().write_text(json.dumps(settings, indent=2, ensure_ascii=False) + '\n')
        stream_b = self._other_workstream()
        outside = self.base / 'mem-fora'
        outside.mkdir()
        (stream_b / 'memory').symlink_to(outside, target_is_directory=True)
        git('checkout', '-q', '-B', 'feat/pln-002-la', cwd=self.code)
        _, err = self.command()
        self.assertIn('permanece', err)
        self.assertNotIn('padrão', err)
        self.assertEqual(os.path.realpath(self.checkout_link()), before_link)
        self.assertNotIn('autoMemoryDirectory', json.loads(self.settings_path().read_text()))

    def test_a_memory_symlink_into_another_workstream_is_refused(self):
        stream_b = self.ws / '.worktrees' / 'outra'
        git('worktree', 'add', '-q', '-b', 'workstream/outra', str(stream_b), cwd=self.ws)
        (stream_b / 'memory').mkdir()
        (stream_b / 'memory' / 'de-b.md').write_text('de B\n')
        shutil.rmtree(self.memory_path())
        self.memory_path().symlink_to(stream_b / 'memory', target_is_directory=True)
        _, err = self.command()
        self.assertIn('memória padrão em uso', err)
        self.assertIn('fora do memory', err)
        self.assertFalse(self.checkout_link().exists())
        if self.settings_path().is_file():
            self.assertNotIn('autoMemoryDirectory', json.loads(self.settings_path().read_text()))
        self.assertEqual((stream_b / 'memory' / 'de-b.md').read_text(), 'de B\n')

    def test_a_broken_runtime_import_warns_and_keeps_settings(self):
        real_import = __import__

        def guarded(name, *args, **kwargs):
            if name == 'brza_runtime':
                raise ImportError('runtime ausente')
            return real_import(name, *args, **kwargs)

        err = io.StringIO()
        with patch('builtins.__import__', guarded), redirect_stderr(err):
            args, _ = WRAPPER['command']('/x/claude', ['-p', 'oi'], self.code, dict(os.environ))
        self.assertIn('--settings', args)
        self.assertIn(str(self.ws / '.claude' / 'settings.json'), args)
        text = err.getvalue()
        self.assertIn('aviso:', text)
        self.assertIn('runtime ausente', text)
        self.assertIn('--settings', text)

    def test_the_reviewer_frontmatter_lists_write_and_edit_in_disallowed_tools(self):
        agents = json.loads(runtime.agents_json(ROOT / 'core'))
        self.assertEqual(agents['reviewer']['disallowedTools'], ['Write', 'Edit'])
        self.assertEqual(agents['reviewer']['memory'], 'project')
        self.assertNotIn('disallowedTools', agents['collector'])


if __name__ == '__main__':
    unittest.main()
