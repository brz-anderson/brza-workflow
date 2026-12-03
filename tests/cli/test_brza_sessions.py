"""Testes do brza-sessions.

    python3 -m unittest discover -s tests/cli
"""
import hashlib
import io
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

os.environ['BRZA_REGISTRY'] = '/nonexistent/brza/workspaces.toml'  # nada aqui lê o registro real da máquina
SESSIONS = runpy.run_path(str(Path(__file__).resolve().parent.parent.parent / 'packages' / 'client' / 'bin' / 'brza-sessions'))
# As funções leem os globais do módulo em que nasceram, não da cópia que o run_path devolve.
GLOBALS = SESSIONS['main'].__globals__


def fake_workspace(case: unittest.TestCase):
    """Põe nos globais do script um workspace de mentira, com manifesto, e devolve a raiz dele: sem o legado de nome fixo
    (A5 do P9), o `WORKSPACE` do processo de teste é None, que não tem o que ler."""
    temp = tempfile.TemporaryDirectory()
    case.addCleanup(temp.cleanup)
    root = Path(temp.name).resolve() / 'ws'
    (root / '.brza').mkdir(parents=True)
    (root / '.brza' / 'workspace.toml').write_text('schema = 1\n[workspace]\nname = "ws"\n')
    patcher = patch.dict(GLOBALS, {'WORKSPACE': root})
    patcher.start()
    case.addCleanup(patcher.stop)
    return root


class SessionMapEncodingTest(unittest.TestCase):
    """O mapa de sessões é UTF-8 em qualquer sistema: no Windows, o padrão era o cp1252, e o `brza note commit` com
    PYTHONUTF8=1 caía no primeiro acento do mapa."""

    def test_the_map_is_written_and_read_in_utf8(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / '.sessions' / 'sessions.jsonl'
        with patch.dict(GLOBALS, {'SESSION_MAP': path}):
            SESSIONS['record']('open', chat='c1', name='pln-042-ação', title='Revisão → fechamento')
            self.assertEqual(SESSIONS['session_map']()['c1']['title'], 'Revisão → fechamento')
        self.assertIn('Revisão → fechamento'.encode('utf-8'), path.read_bytes())

    def test_an_old_map_out_of_utf8_still_reads(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / 'sessions.jsonl'
        path.write_bytes('{"event": "open", "chat": "c1", "name": "revisão"}\n'.encode('cp1252'))
        with patch.dict(GLOBALS, {'SESSION_MAP': path}):
            self.assertIn('c1', SESSIONS['session_map']())


class RunningTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.sessions = Path(temp.name) / 'sessions'
        self.sessions.mkdir()
        self.dirs = patch.dict(GLOBALS, {'config_dirs': lambda: [Path(temp.name)]})
        self.dirs.start()
        self.addCleanup(self.dirs.stop)

    def write(self, name: str, pid: int):
        (self.sessions / f'{pid}.json').write_text(json.dumps({'pid': pid, 'name': name}))

    def test_a_live_session_with_the_name_is_running(self):
        self.write('pln-001-p44-p50', os.getpid())
        self.assertTrue(SESSIONS['running']('pln-001-p44-p50'))
        self.assertFalse(SESSIONS['running']('outra'))

    def test_a_dead_session_is_not_running(self):
        self.write('pln-001-p44-p50', 2 ** 22 + 1)
        self.assertFalse(SESSIONS['running']('pln-001-p44-p50'))


class ChatBlockerTest(unittest.TestCase):
    def setUp(self):
        self.workspace = fake_workspace(self)

    def blocker(self, checkout: Path, override):
        settings = {'settings': {'agentCmdOverrides': {'claude': override} if override else {}}}
        with patch.dict(GLOBALS, {'rpc': lambda method, params=None: settings}):
            return SESSIONS['chat_blocker'](checkout)

    def test_the_workspace_reads_its_own_settings(self):
        workspace = self.workspace
        self.assertIsNone(self.blocker(workspace, None))
        self.assertIsNone(self.blocker(workspace / 'plans', None))

    def test_another_checkout_needs_the_wrapper(self):
        studio = Path('/x/brza-studio')
        self.assertIn('vazio', self.blocker(studio, None))
        self.assertIn('não o claude-brza', self.blocker(studio, '/usr/local/bin/claude'))
        self.assertIsNone(self.blocker(studio, '/Users/x/.local/bin/claude-brza'))


class SendTest(unittest.TestCase):
    def test_canonical_json_sorts_keys_and_keeps_accents(self):
        self.assertEqual(SESSIONS['canonicalize']({'b': [1, 'ã'], 'a': None}), '{"a":null,"b":[1,"ã"]}')

    def test_the_message_is_queued_with_the_app_fingerprint(self):
        calls = []

        def rpc(method, params=None):
            calls.append((method, params))
            return {'page': {'fence': 7}} if method == 'agentSession.history' else {}

        with patch.object(sys.modules['brza_runtime'], 'rpc', rpc):
            SESSIONS['send_to_chat']('claude_1', 'faça a tarefa')
        method, params = calls[-1]
        fields = {'body': {'kind': 'message', 'role': 'user', 'blocks': [{'type': 'text', 'text': 'faça a tarefa'}]},
                  'delivery': 'queue-if-active'}
        payload = SESSIONS['canonicalize']({'method': 'agentSession.send', 'sessionId': 'claude_1', 'fields': fields})
        self.assertEqual(method, 'agentSession.send')
        self.assertEqual({k: params[k] for k in fields}, fields)
        self.assertEqual(params['envelope']['expectedRuntimeFence'], 7)
        self.assertEqual(params['envelope']['payloadFingerprint'], hashlib.sha256(payload.encode()).hexdigest())
        self.assertRegex(params['envelope']['clientOperationId'], r'^\d{13}-[0-9a-f]{32}$')



WORKTREE = '15bf3484::/Users/x/brza-workspace'


def tab(chat: str, title: str, state: str | None = 'done') -> dict:
    return {'type': 'agent-session', 'id': f'agent-session:{chat}', 'title': title, 'sessionId': chat,
            **({'chatStatus': {'state': state}} if state else {})}


def worker_reply(chat, args):
    return {'dispatchId':'ctx_fake','taskId':'task_fake','runId':'run_fake','mode':'structured','state':'ready',
            'terminal':'orca_session_id:'+chat,'terminalResource':{'endpointIncarnation':'structured:'+chat}}


class FakeApp:
    """O runtime do app: as abas do listAll, o providerSession de cada chat e as chamadas recebidas."""

    def __init__(self, tabs: list[dict], providers: dict[str, str]):
        self.tabs, self.providers, self.calls = tabs, providers, []

    def rpc(self, method, params=None):
        self.calls.append((method, params))
        if method == 'session.tabs.listAll':
            return {'snapshots': [{'worktree': WORKTREE, 'tabs': [*self.tabs, {'type': 'terminal', 'id': 't1'}]}]}
        if method == 'agentSession.history':
            chat = params['sessionId']
            provider = {'providerSession': {'key': 'session_id', 'id': self.providers[chat]}} \
                if chat in self.providers else {}
            return {'page': {'fence': 3}, **provider}
        if method == 'agentSession.send':
            return {'ok':True,'value':{'submission':{'dispatchState':'accepted'}}}
        return {'ok': True, 'closed': True}

    def methods(self) -> list[str]:
        return [method for method, _ in self.calls]


class CommandTest(unittest.TestCase):
    """O list, o send e o close sobre um app falso e transcripts num config temporário."""

    def setUp(self):
        self.workspace = fake_workspace(self)
        # O pod de cloud traz CURSOR_CONVERSATION_ID. Sem isto, o list destes testes cairia no CloudRuntime.
        conversation = patch.dict(os.environ, {'CURSOR_CONVERSATION_ID': ''})
        conversation.start()
        self.addCleanup(conversation.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = Path(temp.name)
        self.app = FakeApp([tab('claude_a', 'PLN-002 P7: renomear chat', 'working'), tab('claude_b', 'Config'),
                            tab('claude_c', 'Sem nome', None)],
                           {'claude_a': 'uuid-a', 'claude_b': 'uuid-b', 'claude_c': 'uuid-c'})
        self.transcript('uuid-a', 'primeiro', 'pln-002-p7')
        self.transcript('uuid-b', 'pln-003')
        self.transcript('uuid-c')
        self.map = self.config / '.sessions' / 'sessions.jsonl'
        self.launches = []
        patcher = patch.dict(GLOBALS, {'config_dirs': lambda: [self.config], 'rpc': self.app.rpc,
                                       'SESSION_MAP': self.map, 'brza': self.launch})
        patcher.start()
        self.addCleanup(patcher.stop)
        sent = patch.object(sys.modules['brza_runtime'], 'rpc', self.app.rpc)
        sent.start()
        self.addCleanup(sent.stop)

    def transcript(self, claude_id: str, *names: str):
        folder = self.config / 'projects' / '-Users-x-brza-workspace'
        folder.mkdir(parents=True, exist_ok=True)
        lines = [{'type': 'user', 'message': {'content': 'custom-title no texto não conta'}}]
        lines += [{'type': 'custom-title', 'customTitle': name, 'sessionId': claude_id} for name in names]
        (folder / f'{claude_id}.jsonl').write_text(''.join(json.dumps(line) + '\n' for line in lines))

    def launch(self, *args):
        if args[1] == 'worker-start':self.launches.append(args)
        return worker_reply('claude_n',args)

    def write_map(self, *events: dict):
        self.map.parent.mkdir(parents=True, exist_ok=True)
        with self.map.open('a') as f:
            for event in events:
                f.write(json.dumps({'at': '2026-10-29T12:00:00-03:00', **event}) + '\n')

    def read_map(self) -> list[dict]:
        return [json.loads(line) for line in self.map.read_text().splitlines()] if self.map.exists() else []

    def calls(self, method: str) -> list[dict]:
        return [params for m, params in self.app.calls if m == method]

    def run_main(self, *argv) -> tuple[int, str]:
        out = io.StringIO()
        with patch.object(sys, 'argv', ['brza-sessions', *argv]), redirect_stdout(out):
            code = SESSIONS['main']()
        return code, out.getvalue()

    def test_list_names_each_chat_by_the_last_rename_in_its_transcript(self):
        code, out = self.run_main('list', '--json')
        self.assertEqual(code, 0)
        sessions = json.loads(out)['sessions']
        self.assertEqual([s['name'] for s in sessions], ['pln-002-p7', 'pln-003', None])
        self.assertEqual({k:v for k,v in sessions[0].items() if k not in ('agent','model','effort','dispatch','updated_at','last_latency_s','last_turn_at')}, {'name': 'pln-002-p7', 'title': 'PLN-002 P7: renomear chat', 'chat': 'claude_a',
                                       'claude_session': 'uuid-a', 'provider_session': 'uuid-a',
                                       'worktree': '/Users/x/brza-workspace',
                                       'state': 'working', 'source': 'transcript', 'opened': None})
        self.assertIsNone(sessions[2]['state'])

    def test_list_prints_one_line_per_chat_with_a_dash_for_no_name(self):
        code, out = self.run_main('list')
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[1].startswith('pln-003'))
        self.assertTrue(lines[2].startswith('- '))

    def test_a_chat_without_provider_session_is_listed_without_name(self):
        del self.app.providers['claude_c']
        sessions = json.loads(self.run_main('list', '--json')[1])['sessions']
        self.assertEqual((sessions[2]['name'], sessions[2]['claude_session']), (None, None))

    def test_send_queues_the_text_to_the_chat_found_by_name(self):
        code, out = self.run_main('send', 'pln-003', 'faça o P1', '--json')
        self.assertEqual(code, 0)
        self.assertEqual({k:json.loads(out)[k] for k in ('sent','name','chat')}, {'sent': True, 'name': 'pln-003', 'chat': 'claude_b'})
        self.assertEqual(json.loads(out)['status'],'accepted')
        method, params = self.app.calls[-1]
        self.assertEqual(method, 'agentSession.send')
        self.assertEqual(params['envelope']['sessionId'], 'claude_b')
        self.assertEqual(params['body']['blocks'][0]['text'], 'faça o P1')

    def test_close_calls_both_rpcs_with_the_user_reason_and_never_resumes(self):
        code, out = self.run_main('close', 'pln-003', '--json')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {'closed': True, 'name': 'pln-003', 'chat': 'claude_b'})
        calls = [(m, p) for m, p in self.app.calls if m in ('agentSession.close', 'session.tabs.close')]
        self.assertEqual(calls, [('agentSession.close', {'sessionId': 'claude_b'}),
                                 ('session.tabs.close', {'worktree': 'path:/Users/x/brza-workspace',
                                                         'tabId': 'agent-session:claude_b', 'reason': 'user'})])
        self.assertFalse(any('resume' in m.lower() or 'restart' in m.lower() for m in self.app.methods()))

    def test_close_refuses_a_working_chat_without_force(self):
        code, out = self.run_main('close', 'pln-002-p7', '--json')
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out), {'closed': False, 'name': 'pln-002-p7', 'chat': 'claude_a',
                                           'state': 'working'})
        self.assertNotIn('agentSession.close', self.app.methods())
        code, _ = self.run_main('close', 'pln-002-p7', '--force')
        self.assertEqual(code, 0)
        self.assertIn('session.tabs.close', self.app.methods())

    def test_an_absent_name_exits_one_with_the_error(self):
        for argv in (('send', 'nenhuma', 'x'), ('close', 'nenhuma')):
            code, out = self.run_main(*argv, '--json')
            self.assertEqual(code, 1)
            self.assertIn('nenhuma', json.loads(out)['error'])
        self.assertNotIn('agentSession.send', self.app.methods())

    def test_a_repeated_name_exits_one_and_lists_the_chats(self):
        self.transcript('uuid-c', 'pln-003')
        code, out = self.run_main('close', 'pln-003')
        self.assertEqual(code, 1)
        self.assertIn('claude_b', out)
        self.assertIn('claude_c', out)
        self.assertNotIn('agentSession.close', self.app.methods())

    def test_an_app_that_does_not_answer_exits_one(self):
        def down(method, params=None):
            raise GLOBALS['BrzaError']('session.tabs.listAll: o runtime não respondeu')

        with patch.dict(GLOBALS, {'rpc': down}):
            code, out = self.run_main('list', '--json')
        self.assertEqual(code, 1)
        self.assertIn('não respondeu', json.loads(out)['error'])

    def test_open_stays_the_default_and_takes_the_explicit_verb(self):
        for argv in (('c3-prova', '--dry-run'), ('open', 'c3-prova', '--dry-run')):
            code, out = self.run_main(*argv)
            self.assertEqual(code, 0)
            self.assertIn('abriria:  c3-prova', out)

    # O --checkout relativo parte da raiz do workspace, e não do cwd (pedido da sessão workspace, 2026-10-31).

    def workspace_clone(self) -> Path:
        """Um workspace de outro nome (`acme-notes`), com o manifesto, num repositório temporário, com o worktree
        `.worktrees/workspace`."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name).resolve()
        root = self.temp / 'acme-notes'
        (root / '.brza').mkdir(parents=True)
        (root / '.brza' / 'workspace.toml').write_text('schema = 1\n[workspace]\nname = "acme-notes"\n')
        env = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't',
               'GIT_COMMITTER_EMAIL': 't@t'}
        for args in (('init', '-q', '-b', 'master'), ('add', '.'), ('commit', '-qm', 'norma'),
                     ('worktree', 'add', '-q', '-b', 'workstream/workspace', '.worktrees/workspace')):
            subprocess.run(['git', '-C', str(root), *args], check=True, capture_output=True, env=env)
        return root

    def run_in(self, cwd: Path, *argv) -> tuple[int, str]:
        here = Path.cwd()
        os.chdir(cwd)
        try:
            with patch.dict(GLOBALS, {'chat_blocker': lambda checkout: None}):
                return self.run_main(*argv)
        finally:
            os.chdir(here)

    def test_a_relative_checkout_from_a_code_worktree_outside_its_directory_starts_at_the_workspace_root(self):
        root = self.workspace_clone()
        code = self.temp / 'acme-app'
        code.mkdir()
        env = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't',
               'GIT_COMMITTER_EMAIL': 't@t'}
        for args in (('init', '-q', '-b', 'main'), ('commit', '-q', '--allow-empty', '-m', 'x'),
                     ('worktree', 'add', '-q', '-b', 'feat/pln-001-x', str(self.temp / 'elsewhere' / 'feat'))):
            subprocess.run(['git', '-C', str(code), *args], check=True, capture_output=True, env=env)
        registry = self.temp / 'registry.toml'
        registry.write_text(f'[[workspace]]\nroot = "{root}"\ncode = "{code}"\n')
        with patch.dict(os.environ, {'BRZA_REGISTRY': str(registry)}):
            code_exit, out = self.run_in(self.temp / 'elsewhere' / 'feat', 'tools-kit-shot', '--checkout',
                                         '.worktrees/tools-kit')
        self.assertEqual(code_exit, 0, out)
        self.assertEqual(self.read_map()[0]['checkout'], str(root / '.worktrees' / 'tools-kit'))

    def test_a_relative_checkout_from_a_worktree_starts_at_the_workspace_root(self):
        root = self.workspace_clone()
        code, out = self.run_in(root / '.worktrees' / 'workspace', 'tools-kit-shot', '--checkout',
                                '.worktrees/tools-kit')
        self.assertEqual(code, 0)
        (launch,) = self.launches
        self.assertIn(f'path:{root / ".worktrees" / "tools-kit"}', launch)
        self.assertEqual(self.read_map()[0]['checkout'], str(root / '.worktrees' / 'tools-kit'))

    def test_a_relative_checkout_outside_the_workspace_starts_at_the_workspace_variable(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        code, out = self.run_in(Path(temp.name), 'fora', '--checkout', '.worktrees/tools-kit', '--dry-run')
        self.assertEqual(code, 0)
        self.assertIn(f'(chat, {(self.workspace / ".worktrees" / "tools-kit").resolve()})', out)

    def test_open_without_any_workspace_refuses_and_launches_nothing(self):  # A5: sem o legado de nome fixo
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        with patch.dict(GLOBALS, {'WORKSPACE': None, 'SESSION_MAP': None}), \
                patch.object(sys.modules['brza_runtime'], 'WORKSPACE', None):
            code, out = self.run_in(Path(temp.name), 'sem-ws', '--dry-run')
        self.assertEqual(code, 1)
        self.assertIn('recusado: nenhum workspace achado', out)
        self.assertEqual(self.launches, [])

    def test_an_absolute_checkout_stays_as_given(self):
        root = self.workspace_clone()
        target = Path(tempfile.gettempdir()).resolve() / 'outro-checkout'
        code, out = self.run_in(root / '.worktrees' / 'workspace', 'abs', '--checkout', str(target), '--dry-run')
        self.assertEqual(code, 0)
        self.assertIn(f'(chat, {target})', out)

    # O pedido 8 (PLN-002/P9): o /rename opcional, o título da aba e o mapa de sessões.

    def test_open_without_rename_titles_the_tab_and_records_the_map(self):
        code, out = self.run_main('open', 'pln-009', '--title', 'PLN-002 P9: prova')
        self.assertEqual(code, 0)
        self.assertIn('open:     pln-009', out)
        (launch,) = self.launches
        self.assertIn('--spec', launch)
        self.assertEqual(self.calls('agentSession.rename'), [{'sessionId': 'claude_n', 'name': 'PLN-002 P9: prova'}])
        (event,) = self.read_map()
        self.assertEqual({k: v for k, v in event.items() if k not in ('at','agent','dispatch','run','sender','coordinator','model','effort','operation','round_id','provider_session','claude_session')},
                         {'event': 'open', 'name': 'pln-009', 'title': 'PLN-002 P9: prova', 'chat': 'claude_n',
                          'checkout': str(self.workspace), 'renamed': False})
        self.assertRegex(event['at'], r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}[+-]\d{2}:\d{2}$')
        self.assertEqual(launch[launch.index('--agent') + 1], 'claude')

    def test_an_accented_prompt_file_reaches_the_spec_whole(self):
        prompt = self.config / 'tarefa.md'
        text = 'Ação no núcleo, ç 😀'
        prompt.write_bytes((text + '\n').encode('utf-8'))
        with patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'term-test'}):
            code, out = self.run_main('correcao', '--agent', 'grok', '--prompt-file', str(prompt),
                                      '--title', 'Ação no núcleo, ç')
        self.assertEqual(code, 0, out)
        spec = self.launches[-1][self.launches[-1].index('--spec') + 1]
        self.assertTrue(spec.startswith(text))
        self.assertNotIn('nÃºcleo', spec)
        self.assertNotIn('Ã§', spec)
        self.assertEqual(self.calls('agentSession.rename')[-1]['name'], 'Ação no núcleo, ç')
        self.assertEqual(self.read_map()[-1]['title'], 'Ação no núcleo, ç')

    def test_non_claude_launch_passes_agent_prompt_checkout_and_title_without_claude_checks(self):
        def forbidden(*args):
            self.fail('contrato Claude aplicado a outro agente')

        for requested, canonical in (('codex', 'codex'), ('grok', 'grok'), ('agy', 'antigravity'),
                                     ('antigravity', 'antigravity')):
            with self.subTest(agent=requested), patch.dict(GLOBALS, {'running': forbidden, 'chat_blocker': forbidden,
                                                                    'wait_for_session': forbidden}):
                code, out = self.run_main('correcao', '--agent', requested, '--checkout', '/tmp/checkout com espaço',
                                         '--title', 'Correção do CLI', '--prompt', 'Faça a correção')
                self.assertEqual(code, 0, out)
                launch = self.launches[-1]
                self.assertEqual(launch[:2],('orchestration','worker-start'))
                self.assertEqual(launch[launch.index('--agent')+1],canonical)
                self.assertEqual(launch[launch.index('--worktree')+1],f'path:{Path("/tmp/checkout com espaço").resolve()}')
                self.assertTrue(launch[launch.index('--spec')+1].startswith('Faça a correção'))
                self.assertEqual(self.read_map()[-1]['agent'], canonical)
                self.assertEqual(self.calls('agentSession.rename')[-1]['name'], 'Correção do CLI')
                self.assertFalse(self.read_map()[-1]['renamed'])
                self.assertEqual(self.calls('agentSession.send'), [])

    def test_non_claude_wait_records_the_provider_session(self):
        for requested, canonical in (('codex', 'codex'), ('grok', 'grok'), ('agy', 'antigravity')):
            with self.subTest(agent=requested):
                self.app.providers.clear()
                self.app.calls.clear()
                self.launches.clear()
                if self.map.exists():
                    self.map.unlink()
                chat = f'{canonical}_n'
                self.app.providers[chat] = f'provider-{canonical}'
                with patch.dict(GLOBALS, {'brza': lambda *args, **kwargs: worker_reply(chat,args)}):
                    code, out = self.run_main('correcao', '--agent', requested, '--wait')
                    self.assertEqual(code, 0, out)
                    self.assertIn(f'open:     correcao  (chat, {self.workspace}, {chat})', out)
                    events = self.read_map()
                    self.assertEqual(len(events), 2)
                    self.assertEqual(events[0]['event'], 'open')
                    self.assertEqual(events[0].get('agent'), canonical)
                    self.assertEqual(events[1]['event'], 'session')
                    self.assertEqual(events[1].get('provider_session'), f'provider-{canonical}')
                    self.assertNotIn('claude_session', events[1])

    def test_rename_codex_sets_the_tab_title_and_waits_for_thread_name(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        codex_dir = Path(temp.name)
        index_file = codex_dir / 'session_index.jsonl'
        index_file.write_text(json.dumps({'id': 'uuid-codex-1', 'thread_name': 'correcao'}) + '\n')

        self.app.providers['codex_n'] = 'uuid-codex-1'
        chat = 'codex_n'
        with patch.dict(os.environ, {'CODEX_HOME': str(codex_dir)}), \
                patch.dict(GLOBALS, {'brza': lambda *args, **kwargs: (self.launches.append(args) if args[1]=='worker-start' else None) or worker_reply(chat,args)}):
            code, out = self.run_main('correcao', '--agent', 'codex', '--title', 'Título Antigo', '--rename',
                                     '--wait', '--prompt', 'tarefa do codex')
            self.assertEqual(code, 0, out)
            self.assertIn('CHECK:    correcao: o --title foi trocado pelo nome', out)
            self.assertIn(f'open:     correcao  (chat, {self.workspace}, {chat})', out)

            # Não manda o /rename: o prompt no launch é a tarefa, sem chamada extra a send.
            launch = self.launches[-1]
            self.assertTrue(launch[launch.index('--spec') + 1].startswith('tarefa do codex'))
            self.assertEqual(self.calls('agentSession.send'), [])

            # O título da aba é o nome, e não o --title passado.
            rename_calls = [c for c in self.calls('agentSession.rename') if c['sessionId'] == chat]
            self.assertEqual(rename_calls[-1]['name'], 'correcao')

            # O mapa gravou open com o nome no title e renamed=True, e session com provider_session.
            events = self.read_map()
            self.assertEqual(events[0]['title'], 'correcao')
            self.assertTrue(events[0]['renamed'])
            self.assertEqual(events[1]['provider_session'], 'uuid-codex-1')

        # Vencendo o prazo com thread_name diferente ou ausente, sai com erro após consultar o leitor.
        index_file.write_text(json.dumps({'id': 'uuid-codex-1', 'thread_name': 'outro_nome'}) + '\n')
        read_threads = []
        real_thread_name = GLOBALS['codex_thread_name']

        def spy_thread_name(sid):
            read_threads.append(sid)
            return real_thread_name(sid)

        with patch.dict(os.environ, {'CODEX_HOME': str(codex_dir)}), \
                patch.dict(GLOBALS, {'WAIT_SECONDS': 0,
                                     'codex_thread_name': spy_thread_name,
                                     'brza': lambda *args, **kwargs: (self.launches.append(args) if args[1]=='worker-start' else None) or worker_reply(chat,args)}):
            code, out = self.run_main('correcao', '--agent', 'codex', '--rename', '--wait')
            self.assertEqual(code, 1)
            self.assertIn('CHECK:    correcao não registrou o nome em 0 s; confira a aba', out)
            self.assertEqual(read_threads, ['uuid-codex-1'])

    def test_rename_without_a_reader_gives_tab_and_map_and_a_check_line(self):
        for requested, canonical in (('grok', 'grok'), ('antigravity', 'antigravity'), ('agy', 'antigravity')):
            with self.subTest(agent=requested):
                self.app.providers.clear()
                self.app.calls.clear()
                self.launches.clear()
                if self.map.exists():
                    self.map.unlink()
                chat = f'{canonical}_n'
                self.app.providers[chat] = f'provider-{canonical}'
                with patch.dict(GLOBALS, {'brza': lambda *args, **kwargs: (self.launches.append(args) if args[1]=='worker-start' else None) or worker_reply(chat,args)}):
                    code, out = self.run_main('correcao', '--agent', requested, '--rename', '--wait',
                                             '--prompt', 'tarefa sem slash')
                    self.assertEqual(code, 0, out)
                    self.assertIn(f'CHECK:    correcao: o {canonical} não recebe o /rename pelo chat do app; '
                                  'o nome ficou na aba e no mapa', out)
                    self.assertIn(f'open:     correcao  (chat, {self.workspace}, {chat})', out)

                    # Não manda o /rename no launch nem depois.
                    launch = self.launches[-1]
                    self.assertTrue(launch[launch.index('--spec') + 1].startswith('tarefa sem slash'))
                    self.assertEqual(self.calls('agentSession.send'), [])

                    # Título da aba e mapa registrados com o nome.
                    rename_calls = [c for c in self.calls('agentSession.rename') if c['sessionId'] == chat]
                    self.assertEqual(rename_calls[-1]['name'], 'correcao')
                    events = self.read_map()
                    self.assertEqual(len(events), 2)
                    self.assertEqual(events[0]['event'], 'open')
                    self.assertEqual(events[0]['title'], 'correcao')
                    self.assertEqual(events[0]['agent'], canonical)
                    self.assertTrue(events[0]['renamed'])
                    self.assertEqual(events[1]['event'], 'session')
                    self.assertEqual(events[1]['provider_session'], f'provider-{canonical}')

    def test_the_session_map_reads_the_provider_session(self):
        chat = 'codex_1'
        self.app.tabs = [tab(chat, 'Codex')]
        self.write_map({'event': 'open', 'name': 'correcao', 'chat': chat, 'agent': 'codex'},
                       {'event': 'session', 'name': 'correcao', 'chat': chat, 'provider_session': 'uuid-provider-1'})
        code, out = self.run_main('list', '--json')
        self.assertEqual(code, 0)
        sessions = json.loads(out)['sessions']
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]['provider_session'], 'uuid-provider-1')
        self.assertIsNone(sessions[0]['claude_session'])

    def test_list_reads_the_agent_key_of_real_tabs(self):
        chat = 'session_sem_prefixo'
        self.app.tabs = [{**tab(chat, 'Chat Claude'), 'agent': 'claude'}]
        self.app.providers[chat] = 'uuid-b'
        code, out = self.run_main('list', '--json')
        self.assertEqual(code, 0)
        sessions = json.loads(out)['sessions']
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]['name'], 'pln-003')
        self.assertEqual(sessions[0]['claude_session'], 'uuid-b')
        self.assertEqual(sessions[0]['provider_session'], 'uuid-b')
        self.assertEqual(sessions[0]['source'], 'transcript')

    def test_non_claude_dry_run_shows_canonical_agent_and_does_not_launch(self):
        for agent, canonical in (('codex', 'codex'), ('grok', 'grok'), ('agy', 'antigravity')):
            with self.subTest(agent=agent):
                code, out = self.run_main('correcao', '--agent', agent, '--dry-run')
                self.assertEqual(code, 0)
                self.assertIn(f'agente {canonical}', out)
        self.assertEqual(self.launches, [])
        self.assertEqual(self.read_map(), [])

    def test_unknown_agent_is_refused_before_any_side_effect(self):
        def forbidden(*args, **kwargs):
            self.fail('agente desconhecido deve ser recusado antes de qualquer efeito colateral')

        with patch.dict(GLOBALS, {
            'running': forbidden,
            'mapped_and_open': forbidden,
            'resolve_checkout': forbidden,
            'brza': forbidden,
        }):
            code, out = self.run_main('correcao', '--agent', 'cursor')
            self.assertEqual(code, 1)
            self.assertIn(
                'CHECK:    correcao: --agent cursor não é claude, codex, grok nem antigravity (agy); nada foi aberto',
                out,
            )
        self.assertEqual(self.launches, [])
        self.assertEqual(self.app.calls, [])
        self.assertEqual(self.read_map(), [])

    def test_non_claude_mapped_chat_preserves_all_public_json_contracts(self):
        for agent in ('codex', 'antigravity'):
            with self.subTest(agent=agent):
                chat = f'{agent}_1'
                self.app.tabs = [tab(chat, 'Correção')]
                # Mesmo id no provider e num transcript Claude: jamais deve ser usado como nome ou claude_session.
                self.app.providers[chat] = 'uuid-b'
                self.write_map({'event': 'open', 'name': 'correcao', 'chat': chat, 'agent': agent},
                               {'event': 'session', 'name': 'correcao', 'chat': chat, 'provider_session': f'provider-{agent}'})
                code, out = self.run_main('list', '--json')
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out), {'sessions': [{
                    'name': 'correcao', 'title': 'Correção', 'chat': chat, 'claude_session': None,
                    'provider_session': f'provider-{agent}',
                    'worktree': '/Users/x/brza-workspace', 'state': 'done', 'source': 'map',
                    'opened': '2026-10-29T12:00:00-03:00', 'agent':agent,'model':None,'effort':None,
                    'dispatch':None,'updated_at':None,'last_latency_s':None,'last_turn_at':None,
                }]})
                self.assertEqual(self.run_main('correcao', '--agent', agent), (0, 'running:  correcao\n'))
                self.assertEqual({k:v for k,v in json.loads(self.run_main('send', 'correcao', 'oi', '--json')[1]).items() if k in ('sent','name','chat')},
                                 {'sent': True, 'name': 'correcao', 'chat': chat})
                self.assertEqual(json.loads(self.run_main('title', 'correcao', 'Novo', '--json')[1]),
                                 {'titled': True, 'name': 'correcao', 'chat': chat, 'title': 'Novo'})
                self.assertEqual(json.loads(self.run_main('close', 'correcao', '--json')[1]),
                                 {'closed': True, 'name': 'correcao', 'chat': chat})
                self.assertEqual(self.launches, [])

    def test_non_claude_unmapped_tabs_do_not_discover_names_in_claude_transcripts(self):
        self.app.tabs = [tab('codex_1', 'Codex'),
                         {**tab('claude_legacy', 'Antigravity'), 'agentSessionAgent': 'antigravity'},
                         tab('antigravity_1', 'Antigravity'), tab('unknown_1', 'Desconhecido')]
        self.app.providers = {t['sessionId']: 'uuid-b' for t in self.app.tabs}
        code, out = self.run_main('list', '--json')
        self.assertEqual(code, 0)
        for session in json.loads(out)['sessions']:
            self.assertIsNone(session['name'])
            self.assertIsNone(session['claude_session'])
            self.assertIsNone(session['provider_session'])
            self.assertIsNone(session['source'])
        self.assertEqual(self.calls('agentSession.history'), [])

    def test_provider_session_returns_id_for_non_claude_and_list_does_not_put_it_in_claude_session(self):
        with patch.dict(GLOBALS, {'rpc': lambda *args: {'agent': 'codex', 'providerSession': {'id': 'uuid-b'}}}):
            self.assertEqual(SESSIONS['provider_session']('codex_1'), 'uuid-b')
        self.app.tabs = [tab('codex_1', 'Codex')]
        self.app.providers = {'codex_1': 'uuid-b'}
        code, out = self.run_main('list', '--json')
        self.assertEqual(code, 0)
        session = json.loads(out)['sessions'][0]
        self.assertIsNone(session['claude_session'])
        self.assertIsNone(session['provider_session'])
        self.assertEqual(self.calls('agentSession.history'), [])

    def test_open_without_title_titles_the_tab_with_the_name(self):
        self.run_main('pln-009')
        self.assertEqual(self.calls('agentSession.rename'), [{'sessionId': 'claude_n', 'name': 'pln-009'}])
        self.assertEqual(self.read_map()[0]['title'], 'pln-009')

    def test_open_without_rename_launches_with_the_task_prompt(self):
        self.run_main('pln-009', '--prompt', 'faça o P9')
        (launch,) = self.launches
        self.assertTrue(launch[launch.index('--spec') + 1].startswith('faça o P9'))
        self.assertEqual(self.calls('agentSession.send'), [])

    def test_open_with_rename_keeps_the_task_and_queues_the_rename(self):
        code, _ = self.run_main('pln-009', '--rename', '--prompt', 'faça o P9')
        self.assertEqual(code, 0)
        (launch,) = self.launches
        self.assertTrue(launch[launch.index('--spec') + 1].startswith('faça o P9'))
        (sent,) = self.calls('agentSession.send')
        self.assertEqual(sent['body']['blocks'][0]['text'], '/rename pln-009')
        self.assertTrue(self.read_map()[0]['renamed'])

    def test_wait_records_the_claude_session(self):
        self.app.providers['claude_n'] = 'uuid-n'
        code, _ = self.run_main('pln-009', '--wait')
        self.assertEqual(code, 0)
        self.assertEqual([(e['event'], e.get('claude_session'), e.get('provider_session')) for e in self.read_map()],
                         [('open', 'uuid-n', 'uuid-n'), ('session', 'uuid-n', 'uuid-n')])

    def test_wait_with_rename_also_waits_for_the_name(self):
        self.app.providers['claude_n'] = 'uuid-n'
        waited = []
        with patch.dict(GLOBALS, {'wait_for_name': lambda name, agent, sid: waited.append((name, agent, sid)) or True}):
            code, _ = self.run_main('pln-009', '--rename', '--wait')
        self.assertEqual((code, waited), (0, [('pln-009', 'claude', 'uuid-n')]))

    def test_rename_preserves_title_flag_on_claude_and_others(self):
        """P10/A1: a troca do título da aba pelo nome vale só no Codex; Claude e outros mantêm o --title."""
        self.app.providers['claude_n'] = 'uuid-claude-1'
        code, out = self.run_main('pln-010', '--title', 'Título do Claude', '--rename', '--prompt', 'tarefa')
        self.assertEqual(code, 0, out)
        self.assertNotIn('o --title foi trocado pelo nome', out)
        rename_calls = [c for c in self.calls('agentSession.rename') if c['sessionId'] == 'claude_n']
        self.assertEqual(rename_calls[-1]['name'], 'Título do Claude')
        self.assertEqual(self.read_map()[0]['title'], 'Título do Claude')

        for agent in ('grok', 'antigravity'):
            with self.subTest(agent=agent):
                self.app.calls.clear()
                self.launches.clear()
                if self.map.exists():
                    self.map.unlink()
                chat = f'{agent}_n'
                with patch.dict(GLOBALS, {'brza': lambda *args, **kwargs: (self.launches.append(args) if args[1]=='worker-start' else None) or worker_reply(chat,args)}):
                    code, out = self.run_main('correcao', '--agent', agent, '--title', 'Título Customizado', '--rename')
                self.assertEqual(code, 0, out)
                self.assertNotIn('o --title foi trocado pelo nome', out)
                rename_calls = [c for c in self.calls('agentSession.rename') if c['sessionId'] == chat]
                self.assertEqual(rename_calls[-1]['name'], 'Título Customizado')
                self.assertEqual(self.read_map()[0]['title'], 'Título Customizado')
                self.assertIn('a aba ficou com o título "Título Customizado"; o nome ficou no mapa', out)
                self.assertNotIn('o nome ficou na aba e no mapa', out)

    def test_dry_run_says_with_slash_rename_only_for_claude(self):
        """P10/A3: dry-run diz 'com /rename' no Claude e 'com rename' nos outros agentes."""
        code, out = self.run_main('pln-claude', '--rename', '--dry-run')
        self.assertEqual(code, 0)
        self.assertIn('com /rename', out)

        for agent in ('codex', 'grok', 'antigravity', 'agy'):
            with self.subTest(agent=agent):
                code, out = self.run_main('correcao', '--agent', agent, '--rename', '--dry-run')
                self.assertEqual(code, 0)
                self.assertIn('com rename', out)
                self.assertNotIn('com /rename', out)

    def test_codex_dry_run_with_title_and_rename_does_not_warn_about_title_swap(self):
        """P11/A1: o CHECK de troca do --title pelo nome não sai no --dry-run do Codex nem quando já running."""
        code, out = self.run_main('correcao', '--agent', 'codex', '--title', 'Outro Título', '--rename', '--dry-run')
        self.assertEqual(code, 0)
        self.assertNotIn('o --title foi trocado pelo nome', out)
        self.assertIn('título "correcao"', out)
        self.assertIn('com rename', out)
        self.assertEqual(self.launches, [])

        chat = 'codex_1'
        self.app.tabs = [tab(chat, 'correcao')]
        self.write_map({'event': 'open', 'name': 'correcao', 'chat': chat, 'agent': 'codex'})
        code, out = self.run_main('correcao', '--agent', 'codex', '--title', 'Outro Título', '--rename')
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), 'running:  correcao')
        self.assertNotIn('o --title foi trocado pelo nome', out)
        self.assertEqual(self.launches, [])

    def test_wait_without_the_claude_session_in_time_exits_one(self):
        with patch.dict(GLOBALS, {'WAIT_SECONDS': 0}):
            code, out = self.run_main('pln-009', '--wait')
        self.assertEqual(code, 1)
        self.assertIn('CHECK:', out)
        self.assertEqual([e['event'] for e in self.read_map()], ['open'])

    def test_open_skips_a_name_the_map_holds_with_the_chat_still_open(self):
        self.write_map({'event': 'open', 'name': 'pln-coord', 'title': 'PLN-001: Coordenador', 'chat': 'claude_c',
                        'checkout': '/x', 'renamed': False},
                       {'event': 'open', 'name': 'pln-velho', 'title': 'x', 'chat': 'claude_fechado',
                        'checkout': '/x', 'renamed': False})
        code, out = self.run_main('pln-coord')
        self.assertEqual((code, out.strip()), (0, 'running:  pln-coord'))
        self.assertEqual(self.launches, [])
        code, out = self.run_main('pln-velho', '--dry-run')
        self.assertIn('abriria:  pln-velho', out)

        def down(method, params=None):
            raise GLOBALS['BrzaError']('session.tabs.listAll: o runtime não respondeu')

        with patch.dict(GLOBALS, {'rpc': down}):
            code, out = self.run_main('pln-coord', '--dry-run')
        self.assertIn('abriria:  pln-coord', out)

    def test_list_takes_the_name_from_the_map_before_the_transcript(self):
        self.write_map({'event': 'open', 'name': 'pln-coord', 'title': 'PLN-001: Coordenador', 'chat': 'claude_c',
                        'checkout': '/x', 'renamed': False},
                       {'event': 'open', 'name': 'outro', 'title': 'Config', 'chat': 'claude_b', 'checkout': '/x',
                        'renamed': True})
        sessions = json.loads(self.run_main('list', '--json')[1])['sessions']
        self.assertEqual([(s['name'], s['source'], s['opened']) for s in sessions],
                         [('pln-002-p7', 'transcript', None), ('outro', 'map', '2026-10-29T12:00:00-03:00'),
                          ('pln-coord', 'map', '2026-10-29T12:00:00-03:00')])

    def test_send_title_and_close_find_the_chat_by_the_map(self):
        self.write_map({'event': 'open', 'name': 'pln-coord', 'title': 'Sem nome', 'chat': 'claude_c',
                        'checkout': '/x', 'renamed': False})
        self.assertEqual(self.run_main('send', 'pln-coord', 'oi')[0], 0)
        self.assertEqual(self.calls('agentSession.send')[-1]['envelope']['sessionId'], 'claude_c')
        code, out = self.run_main('title', 'pln-coord', 'PLN-001: Coordenador', '--json')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {'titled': True, 'name': 'pln-coord', 'chat': 'claude_c',
                                           'title': 'PLN-001: Coordenador'})
        self.assertEqual(self.calls('agentSession.rename'),
                         [{'sessionId': 'claude_c', 'name': 'PLN-001: Coordenador'}])
        self.assertEqual(self.run_main('close', 'pln-coord')[0], 0)
        self.assertEqual([(e['event'], e.get('title')) for e in self.read_map()],
                         [('open', 'Sem nome'), ('send', None), ('title', 'PLN-001: Coordenador'), ('close', None)])

    def test_the_map_folds_a_name_reopened_after_a_close(self):
        self.write_map({'event': 'open', 'name': 'x', 'title': 'x', 'chat': 'claude_velho', 'checkout': '/x',
                        'renamed': False},
                       {'event': 'close', 'name': 'x', 'chat': 'claude_velho'},
                       {'event': 'open', 'name': 'x', 'title': 'x', 'chat': 'claude_b', 'checkout': '/x',
                        'renamed': False},
                       {'event': 'title', 'name': 'x', 'chat': 'claude_b', 'title': 'X novo'},
                       {'event': 'session', 'name': 'x', 'chat': 'claude_b', 'claude_session': 'uuid-b'})
        folded = SESSIONS['session_map']()
        self.assertEqual(list(folded), ['claude_b'])
        self.assertEqual((folded['claude_b']['title'], folded['claude_b']['claude_session']), ('X novo', 'uuid-b'))

    def test_a_broken_map_line_is_skipped(self):
        self.map.parent.mkdir(parents=True)
        self.map.write_text('{quebrada\n' + json.dumps({'event': 'open', 'at': 'a', 'name': 'pln-coord', 'title': 't',
                                                         'chat': 'claude_c', 'checkout': '/x', 'renamed': False}) + '\n')
        self.assertEqual(list(SESSIONS['session_map']()), ['claude_c'])


class CloudPortTest(unittest.TestCase):
    """A porta na cloud: list da run, dry-run, e falha que nomeia runtime e capacidade."""

    setUp = CommandTest.setUp
    transcript = CommandTest.transcript
    write_map = CommandTest.write_map
    read_map = CommandTest.read_map
    calls = CommandTest.calls
    run_main = CommandTest.run_main
    launch = CommandTest.launch

    def empty_user_data(self) -> str:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return temp.name

    def cloud_env(self, **extra):
        values = {'CURSOR_CONVERSATION_ID': 'bc-teste', 'CURSOR_API_KEY': '', 'BRZA_CURSOR_API_KEY': ''}
        values.update(extra)
        return patch.dict(os.environ, values)

    def test_list_json_without_the_socket_returns_the_cloud_run_and_writes_nothing(self):
        data = self.empty_user_data()
        sentinel = Path(data) / 'tabs.json'
        sentinel.write_text('{"tabs":[]}')
        seen = []
        for cid in ('bc-aaa', 'bc-bbb'):
            with self.cloud_env(ORCA_USER_DATA_PATH=data, CURSOR_CONVERSATION_ID=cid):
                before = {key: os.environ[key] for key in os.environ if key.startswith('ORCA_')}
                code, out = self.run_main('list', '--json')
                during = {key: os.environ[key] for key in os.environ if key.startswith('ORCA_')}
            self.assertEqual(code, 0, out)
            sessions = json.loads(out)['sessions']
            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0]['id'], cid)
            seen.append(sessions[0]['id'])
            self.assertEqual(sessions[0]['source'], 'cloud')
            self.assertEqual(sessions[0]['agent'], 'cursor')
            self.assertEqual(sessions[0]['status'], 'running')
            self.assertEqual(sessions[0]['metrics']['cost_usd'], {'value': 'ausente', 'origin': 'ausente'})
            self.assertEqual(sessions[0]['metrics']['tokens'], {'value': 'ausente', 'origin': 'ausente'})
            self.assertNotEqual(sessions[0]['metrics']['cost_usd']['value'], 0)
            self.assertNotEqual(sessions[0]['metrics']['tokens']['value'], 0)
            self.assertEqual({key: value for key, value in during.items() if key != 'ORCA_USER_DATA_PATH'},
                             {key: value for key, value in before.items() if key != 'ORCA_USER_DATA_PATH'})
            self.assertNotIn('ORCA_AGENT_SESSION_ID', during)
        self.assertEqual(sentinel.read_text(), '{"tabs":[]}')
        self.assertFalse(self.map.exists())
        self.assertEqual(self.launches, [])
        self.assertEqual(self.app.calls, [])
        self.assertNotEqual(seen[0], seen[1])

    def test_a_present_socket_keeps_the_studio_tab_json_free_of_cloud_records(self):
        data = self.empty_user_data()
        (Path(data) / 'orca-runtime.json').write_text('{}')
        with self.cloud_env(ORCA_USER_DATA_PATH=data):
            code, out = self.run_main('list', '--json')
        self.assertEqual(code, 0, out)
        sessions = json.loads(out)['sessions']
        self.assertEqual([item['name'] for item in sessions], ['pln-002-p7', 'pln-003', None])
        self.assertTrue(all(item.get('source') != 'cloud' for item in sessions))
        self.assertNotIn('bc-teste', out)

    def test_runtime_cloud_lists_only_the_cloud_run_even_when_the_socket_exists(self):
        data = self.empty_user_data()
        (Path(data) / 'orca-runtime.json').write_text('{}')
        with self.cloud_env(ORCA_USER_DATA_PATH=data):
            code, out = self.run_main('list', '--json', '--runtime', 'cloud')
        self.assertEqual(code, 0, out)
        sessions = json.loads(out)['sessions']
        self.assertEqual([item['id'] for item in sessions], ['bc-teste'])
        self.assertEqual(sessions[0]['source'], 'cloud')
        self.assertEqual(self.app.calls, [])

    def block_process_start(self):
        """O dry-run não pode chegar em subprocess, os.system nem os.exec*."""
        def forbidden(*args, **kwargs):
            self.fail(f'diag-cloud executou: {args!r}')

        names = (
            'subprocess.run', 'subprocess.call', 'subprocess.check_call', 'subprocess.check_output',
            'subprocess.Popen', 'subprocess.getoutput', 'subprocess.getstatusoutput',
            'os.system', 'os.execl', 'os.execle', 'os.execlp', 'os.execlpe',
            'os.execv', 'os.execve', 'os.execvp', 'os.execvpe',
        )
        stack = ExitStack()
        for name in names:
            stack.enter_context(patch(name, forbidden))
        return stack

    def test_help_in_the_cloud_without_a_socket_exits_zero_with_the_same_usage(self):
        data = self.empty_user_data()
        captured = {}

        def grab(flag):
            out = io.StringIO()
            with patch.object(sys, 'argv', ['brza-sessions', flag]), redirect_stdout(out):
                with self.assertRaises(SystemExit) as caught:
                    SESSIONS['main']()
            self.assertIn(caught.exception.code, (0, None))
            return out.getvalue()

        with patch.dict(os.environ, {'CURSOR_CONVERSATION_ID': '', 'ORCA_USER_DATA_PATH': data}):
            captured['studio'] = grab('--help')
        for flag in ('--help', '-h'):
            with self.cloud_env(ORCA_USER_DATA_PATH=data):
                captured[flag] = grab(flag)
        self.assertIn('usage: brza sessions', captured['--help'])
        self.assertNotIn('capacidade open', captured['--help'])
        self.assertEqual(captured['--help'], captured['studio'])
        self.assertEqual(captured['-h'], captured['studio'])

    def test_diag_cloud_dry_run_prints_abriria_and_does_not_start_a_worker(self):
        with self.block_process_start(), self.cloud_env():
            code, out = self.run_main('diag-cloud', '--agent', 'cursor', '--dry-run', '--model', 'grok-4.7',
                                      '--workspace', '/tmp/reuniao')
        self.assertEqual(code, 0, out)
        self.assertIn('abriria', out)
        self.assertIn('--trust', out)
        self.assertIn('--model grok-4.7', out)
        self.assertIn('--workspace /tmp/reuniao', out)
        self.assertNotIn('--resume', out)
        self.assertNotIn('--force', out)
        self.assertEqual(self.launches, [])
        self.assertEqual(self.app.calls, [])
        self.assertFalse(self.map.exists())

    def test_diag_cloud_dry_run_prints_ask_mode(self):
        with self.block_process_start(), self.cloud_env():
            code, out = self.run_main(
                'diag-cloud', '--agent', 'cursor', '--dry-run', '--mode', 'ask', '--model', 'grok-4.7')
        self.assertEqual(code, 0, out)
        self.assertIn('--mode ask', out)
        self.assertIn('abriria', out)
        self.assertEqual(self.launches, [])

    def test_diag_cloud_without_dry_run_names_the_cloud_runtime_and_open(self):
        def forbidden(*args, **kwargs):
            self.fail(f'diag-cloud executou: {args}')

        with patch('subprocess.run', forbidden), self.cloud_env():
            code, out = self.run_main('diag-cloud', '--agent', 'cursor')
        self.assertNotEqual(code, 0)
        self.assertIn('cloud', out)
        self.assertIn('open', out)
        self.assertNotIn('abriria', out)
        self.assertEqual(self.launches, [])

    def cloud_agent(self):
        """Chave falsa e um `agent` falso. O `cloud_env` zera as chaves, e sem isto o caso some."""
        import cloud_runtime
        root = Path(self.empty_user_data())
        home = root / 'home'
        home.mkdir()
        bindir = root / 'bin'
        bindir.mkdir()
        capture = root / 'capture.json'
        capture.write_text('[]')
        agent = bindir / 'agent'
        agent.write_text(
            '#!/usr/bin/env python3\n'
            'import json, os, sys\n'
            'from pathlib import Path\n'
            'key = os.environ["CURSOR_API_KEY"]\n'
            'if key in sys.argv:\n'
            '    raise SystemExit("a chave foi para o argv")\n'
            'path = Path(os.environ["BRZA_CAPTURE"])\n'
            'seen = json.loads(path.read_text(encoding="utf-8"))\n'
            'seen.append(sys.argv)\n'
            'path.write_text(json.dumps(seen), encoding="utf-8")\n'
            'chat = Path(os.environ["HOME"]) / ".config" / "cursor" / "chats" / "bucket" / "sess-1"\n'
            'chat.mkdir(parents=True, exist_ok=True)\n'
            '(chat / "agent.json").write_text("agent", encoding="utf-8")\n'
            'print(json.dumps({"session_id": "sess-1", "result": "ok"}))\n'
        )
        agent.chmod(0o755)
        env = {
            'HOME': str(home),
            'USERPROFILE': str(home),
            'PATH': f'{bindir}{os.pathsep}/usr/bin',
            'BRZA_CURSOR_API_KEY': 'brza-test-key-not-real',
            'CURSOR_API_KEY': '',
            'BRZA_CAPTURE': str(capture),
            'ORCA_USER_DATA_PATH': str(root),
        }
        return cloud_runtime, root, capture, env

    def test_diag_cloud_with_a_key_and_an_agent_does_not_call_open(self):
        _runtime, _root, capture, env = self.cloud_agent()
        with self.cloud_env(**env):
            before = capture.read_text()
            code, out = self.run_main('diag-cloud', '--agent', 'cursor')
        self.assertNotEqual(code, 0, out)
        self.assertIn('cloud', out)
        self.assertIn('não chama open', out)
        self.assertEqual(capture.read_text(), before)

    def test_cloud_send_calls_cloud_runtime_send(self):
        cloud_runtime, root, capture, env = self.cloud_agent()
        with self.cloud_env(**env):
            runtime = cloud_runtime.CloudRuntime(keep_home=True)
            turn = runtime.open({
                'persona': 'p7', 'model': 'grok-4.7-low', 'workspace': str(root),
                'mode': 'ask', 'prompt': 'abre',
            })
            runtime.close()
            self.assertEqual(turn.session_id, 'sess-1')
            code, out = self.run_main('--runtime', 'cloud', 'send', 'sess-1', 'continua')
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)['session_id'], 'sess-1')
        resumed = json.loads(capture.read_text())[-1]
        self.assertIn('--resume', resumed)
        self.assertIn('sess-1', resumed)
        self.assertNotIn('brza-test-key-not-real', resumed)
        self.assertNotIn('brza-test-key-not-real', out)

    def test_two_cloud_sends_keep_the_persona_and_drop_chats_and_credentials(self):
        sentinel = 'brza-test-key-not-real'
        cloud_runtime, root, capture, env = self.cloud_agent()
        agent = Path(env['PATH'].split(os.pathsep)[0]) / 'agent'
        agent.write_text(
            '#!/usr/bin/env python3\n'
            'import json, os, sys\n'
            'from pathlib import Path\n'
            'key = os.environ["CURSOR_API_KEY"]\n'
            'if key in sys.argv or "BRZA_CURSOR_API_KEY" in os.environ:\n'
            '    raise SystemExit("vazou")\n'
            'home = Path(os.environ["HOME"])\n'
            'chats = home / ".cursor" / "chats"\n'
            'chats.mkdir(parents=True, exist_ok=True)\n'
            '(chats / "store.db").write_text("conversa")\n'
            'auth = home / ".config" / "cursor" / "auth.json"\n'
            'auth.parent.mkdir(parents=True, exist_ok=True)\n'
            'auth.write_text("credencial-local")\n'
            '(home / ".cursor" / "auth.json").write_text("credencial-local")\n'
            'path = Path(os.environ["BRZA_CAPTURE"])\n'
            'seen = json.loads(path.read_text(encoding="utf-8"))\n'
            'seen.append(sys.argv)\n'
            'path.write_text(json.dumps(seen), encoding="utf-8")\n'
            'chat = home / ".config" / "cursor" / "chats" / "bucket" / "sess-1"\n'
            'chat.mkdir(parents=True, exist_ok=True)\n'
            '(chat / "agent.json").write_text("agent", encoding="utf-8")\n'
            'if os.environ.get("BRZA_FAKE_FAIL") == "1":\n'
            '    print(json.dumps({"is_error": True, "result": "falhou", "session_id": "sess-1"}))\n'
            '    raise SystemExit(1)\n'
            'print(json.dumps({"session_id": "sess-1", "result": "ok"}))\n'
        )
        agent.chmod(0o755)
        persona = Path(env['HOME']) / '.local' / 'share' / 'brza' / 'cloud-runtime' / 'p7'
        with self.cloud_env(**env):
            opened = cloud_runtime.CloudRuntime(keep_home=True).open({
                'persona': 'p7', 'model': 'grok-4.7-low', 'workspace': str(root),
                'mode': 'ask', 'prompt': 'abre',
            })
            first, out = self.run_main('--runtime', 'cloud', 'send', opened.session_id, 'um')
            second, out2 = self.run_main('--runtime', 'cloud', 'send', opened.session_id, 'dois')
            with patch.dict(os.environ, {'BRZA_FAKE_FAIL': '1'}):
                failed, out3 = self.run_main('--runtime', 'cloud', 'send', opened.session_id, 'falha')
        self.assertEqual(first, 0, out)
        self.assertEqual(second, 0, out2)
        self.assertEqual(json.loads(out2)['session_id'], opened.session_id)
        self.assertNotEqual(failed, 0)
        for text in (out, out2, out3):
            self.assertNotIn(sentinel, text)
        self.assertTrue((persona / 'persona.json').is_file())
        self.assertFalse((persona / '.cursor' / 'chats').exists())
        self.assertFalse((persona / '.cursor' / 'auth.json').exists())
        self.assertFalse((persona / '.config' / 'cursor' / 'auth.json').exists())
        resumed = json.loads(capture.read_text())[-1]
        self.assertIn('--resume', resumed)
        self.assertIn(opened.session_id, resumed)

    def test_diag_cloud_refuses_an_agent_other_than_cursor(self):
        code, out = self.run_main('diag-cloud', '--agent', 'grok', '--dry-run')
        self.assertNotEqual(code, 0)
        self.assertNotIn('abriria', out)
        self.assertEqual(self.launches, [])

    def test_undeclared_cloud_capabilities_name_the_runtime_and_the_capability(self):
        data = self.empty_user_data()
        cases = (('usage',), ('send', 'nome', 'oi'), ('open', 'nome'), ('persona',))
        with self.cloud_env(ORCA_USER_DATA_PATH=data):
            for argv in cases:
                with self.subTest(argv=argv):
                    code, out = self.run_main('--runtime', 'cloud', *argv)
                    capability = 'open' if argv[0] not in ('usage', 'send') else argv[0]
                    self.assertNotEqual(code, 0, out)
                    self.assertIn('cloud', out)
                    self.assertIn(capability, out)
                    self.assertEqual(self.launches, [])

    def test_cloud_read_exits_zero_and_marks_the_transcript_ausente(self):
        data = self.empty_user_data()
        with self.cloud_env(ORCA_USER_DATA_PATH=data):
            code, out = self.run_main('--runtime', 'cloud', 'read', 'nome', '--last', '--json')
        self.assertEqual(code, 0, out)
        payload = json.loads(out)
        self.assertEqual(payload['transcript'], 'ausente')
        self.assertEqual(payload['id'], 'nome')
        self.assertEqual(payload['source'], 'cloud')
        self.assertNotEqual(payload['transcript'], 0)
        self.assertEqual(self.app.calls, [])
        self.assertEqual(self.launches, [])
        self.assertFalse(self.map.exists())

    def test_runtime_studio_still_refuses_cursor_before_any_side_effect(self):
        data = self.empty_user_data()
        with self.cloud_env(ORCA_USER_DATA_PATH=data):
            code, out = self.run_main('correcao', '--agent', 'cursor', '--runtime', 'studio')
        self.assertEqual(code, 1)
        self.assertIn(
            'CHECK:    correcao: --agent cursor não é claude, codex, grok nem antigravity (agy); nada foi aberto',
            out)
        self.assertEqual(self.launches, [])
        self.assertEqual(self.app.calls, [])
        self.assertEqual(self.read_map(), [])


if __name__ == '__main__':
    unittest.main()

# PLN-017: contratos novos sobre o runtime sondado em 2026-11-09.
class MeetingCommandsTest(unittest.TestCase):
    setUp = CommandTest.setUp
    transcript = CommandTest.transcript
    write_map = CommandTest.write_map
    read_map = CommandTest.read_map
    calls = CommandTest.calls
    run_main = CommandTest.run_main
    launch = CommandTest.launch

    def mapped(self, name='persona', dispatch=None, state='done', agent='codex', **fields):
        chat = agent + '_persona'
        self.app.tabs = [{**tab(chat, name, state), 'agent': agent,
                          'chatStatus': {'state': state, 'updatedAt': 2000000000000}}]
        self.write_map({'event': 'open', 'name': name, 'chat': chat, 'agent': agent,
                        **({'dispatch': dispatch, 'run': 'run_probe', 'sender': 'structworker_probe',
                            'coordinator': GLOBALS['coordinator_identity']()} if dispatch else {}), **fields})
        return chat

    def sent(self, chat, receipt=None, **fields):
        self.write_map({'event': 'send', 'chat': chat, 'operation': 'op_round', 'round_id': 'op_round',
                        'at': '2026-01-01T12:00:00+00:00', 'receipt': receipt or {'status': 'accepted'}, **fields})

    def orchestration(self, messages=None, state='succeeded', stop='stopped', release='released'):
        self.orch_calls = []
        def call(*args):
            self.orch_calls.append(args)
            if args[1] == 'check':
                return {'messages': messages or []}
            if args[1] == 'worker-show':
                return {'dispatch': {'status': state, 'runId': 'run_probe',
                                     'assigneeHandle': 'structworker_probe'},
                        'worker': {'state': state}, 'autoReleaseAt': '2026-01-01T12:02:00Z',
                        'terminalResource': {'endpointIncarnation': 'structured:codex_new'}}
            if args[1] == 'worker-stop':
                return {'state': stop, 'outcome': stop}
            if args[1] == 'worker-release':
                return {'state': release, 'terminalState': release}
            if args[1] == 'worker-start':
                return {'dispatchId': 'ctx_new', 'taskId': 'task_new', 'runId': 'run_probe',
                        'state': 'ready', 'mode': 'structured', 'terminal': 'structworker_probe'}
            if args[1] == 'run-create':
                return {'runId': 'run_probe'}
            return {'messageId': 'msg_new'}
        return patch.dict(GLOBALS, {'brza': call})

    def test_open_worker_uses_model_effort_and_explicit_checkout_and_records_dispatch(self):
        with self.orchestration(), patch.dict(GLOBALS, {'running': lambda _: False}):
            code, out = self.run_main('nova', '--agent', 'codex', '--model', 'gpt-6.1-sol',
                                     '--effort', 'high', '--checkout', '/tmp/código', '--prompt', 'tarefa')
        self.assertEqual(code, 0, out)
        start = next(c for c in self.orch_calls if c[1] == 'worker-start')
        self.assertIn('path:/private/tmp/código', start)
        self.assertIn('--model', start)
        self.assertIn('gpt-6.1-sol', start)
        self.assertIn('--effort', start)
        self.assertIn('worker_done', start[start.index('--spec')+1])
        opened = next(e for e in self.read_map() if e['event'] == 'open')
        self.assertEqual((opened['dispatch'], opened['chat'], opened['model'], opened['effort']),
                         ('ctx_new', 'codex_new', 'gpt-6.1-sol', 'high'))

    def test_effort_without_model_refuses_before_launch(self):
        code, _ = self.run_main('nova', '--effort', 'high')
        self.assertEqual(code, 1)
        self.assertEqual(self.launches, [])

    def test_send_returns_the_real_rejection_and_records_it(self):
        self.mapped()
        with patch.dict(GLOBALS, {'send_to_chat': lambda *a, **kw: {'ok': False, 'refusal': {'code': 'denied'}}}):
            code, out = self.run_main('send', 'persona', '--text', 'oi', '--json')
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)['status'], 'rejected')
        self.assertFalse(json.loads(out)['sent'])
        self.assertEqual(self.read_map()[-1]['event'], 'send')

    def test_send_pending_is_75_and_never_claims_sent(self):
        self.mapped()
        with patch.dict(GLOBALS, {'send_to_chat': lambda *a, **kw: {'ok': True, 'value': {
                'submission': {'dispatchState': 'pending', 'clientMessageId': 'm1'}}}}):
            code, out = self.run_main('send', 'persona', '--text', 'oi', '--json')
        self.assertEqual(code, 75)
        self.assertEqual(json.loads(out)['status'], 'pending')
        self.assertFalse(json.loads(out)['sent'])

    def test_send_prefix_and_file_reads_many_names_and_operation_requires_one(self):
        self.app.tabs = [tab('codex_a','a'), tab('codex_b','b')]
        for c,n in [('codex_a','grupo-a'),('codex_b','grupo-b')]:
            self.write_map({'event':'open','chat':c,'name':n,'agent':'codex'})
        f = self.config / 'prompt.txt'; f.write_text('texto do arquivo')
        received=[]
        with patch.dict(GLOBALS, {'send_to_chat': lambda chat,text,**kw: received.append(text) or
                                {'ok':True,'value':{'queued':{'messageId':'q1','position':1}}}}):
            code,out = self.run_main('send','--prefix','grupo-','--file',str(f),'--json')
            self.assertEqual(code,0,out)
            self.assertEqual(received,['texto do arquivo']*2)
            code,_ = self.run_main('send','--prefix','grupo-','--text','x','--operation','op','--json')
            self.assertEqual(code,1)
            self.assertEqual(len(received),2)

    def test_send_replay_keeps_the_original_send_time(self):
        chat=self.mapped(); self.sent(chat, operation='1790000000000-0123456789abcdef0123456789abcdef')
        op=self.read_map()[-1]['operation']; received=[]
        with patch.dict(GLOBALS, {'send_to_chat': lambda chat,text,**kw: received.append(kw.get('operation')) or
                {'ok':True,'replayed':True,'value':{'submission':{'dispatchState':'accepted'}}}}):
            code,out=self.run_main('send','persona','--text','oi','--operation',op,'--json')
        self.assertEqual(code,0,out);self.assertEqual(received,[op])
        self.assertEqual(GLOBALS['session_map']()[chat]['last_send']['at'],'2026-01-01T12:00:00+00:00')

    def test_wait_ignores_done_older_than_send(self):
        chat=self.mapped();self.sent(chat)
        self.app.tabs[0]['chatStatus']['updatedAt']=1
        code,out=self.run_main('wait','persona','--timeout','0','--json')
        self.assertEqual(code,75);self.assertTrue(json.loads(out)['timed_out'])

    def test_wait_checks_queued_message_even_when_status_is_done(self):
        chat=self.mapped();self.sent(chat,{'status':'queued','message_id':'q1'})
        base=self.app.rpc
        def rpc(method,params=None):
            if method=='agentSession.history':return {'page':{'fence':1,'queuedMessages':[{'id':'q1'}]}}
            return base(method,params)
        with patch.dict(GLOBALS,{'rpc':rpc}):
            code,out=self.run_main('wait','persona','--timeout','0','--json')
        self.assertEqual(code,75);self.assertEqual(len(json.loads(out)['pending']),1)

    def test_wait_records_latency_and_missing_marker(self):
        chat=self.mapped();self.sent(chat)
        code,out=self.run_main('wait','persona','--timeout','0','--marker',str(self.config/'absent')+':OK','--json')
        self.assertEqual(code,0,out)
        self.assertEqual(json.loads(out)['done'][0]['outcome'],'ended_without_marker')
        self.assertEqual(self.read_map()[-1]['event'],'turn')
        self.assertGreater(self.read_map()[-1]['latency_s'],0)

    def message(self, dispatch='ctx_probe', round_id='op_round', sender='structworker_probe', kind='status'):
        return {'id':'msg1','type':kind,'from':sender,'payload':{'dispatchId':dispatch,'round_id':round_id}}

    def test_wait_requires_dispatch_round_sender_and_recovers_delivered_messages(self):
        chat=self.mapped(dispatch='ctx_probe');self.sent(chat)
        for message in [self.message(dispatch='ctx_other'),self.message(round_id='old'),
                        self.message(sender='someone'),{'type':'status','from':'structworker_probe','payload':{}}]:
            with self.orchestration([message]):
                code,out=self.run_main('wait','persona','--timeout','0','--json')
            self.assertEqual(code,75,out)
        with self.orchestration([self.message()]):
            code,out=self.run_main('wait','persona','--timeout','0','--json')
        self.assertEqual(code,0,out)
        self.assertIn('--all',self.orch_calls[0]);self.assertIn('run_probe',self.orch_calls[0])
        self.assertFalse(any('--ack' in c for c in self.orch_calls))
        self.assertEqual(json.loads(out)['done'][0]['latency_source'],'mailbox')

    def test_wait_returns_other_events_without_consuming_them(self):
        chat=self.mapped(dispatch='ctx_probe');self.sent(chat)
        question={'id':'q','type':'question','from':'someone','body':'decisão?','payload':{}}
        with self.orchestration([question,self.message()]):
            code,out=self.run_main('wait','persona','--timeout','0','--json')
        self.assertEqual(code,0,out)
        self.assertIn(question,json.loads(out)['events'])
        self.assertTrue(all('--all' in c or '--peek' in c for c in self.orch_calls if c[1]=='check'))

    def test_wait_blocked_is_reported_without_counting_a_generic_status(self):
        chat=self.mapped(dispatch='ctx_probe',state='blocked');self.sent(chat)
        with self.orchestration([]):code,out=self.run_main('wait','persona','--timeout','0','--json')
        self.assertEqual(code,0,out);self.assertEqual(json.loads(out)['done'][0]['outcome'],'blocked')

    def test_read_last_uses_last_assistant_or_pending_question(self):
        self.mapped(state='blocked')
        base=self.app.rpc
        items=[{'itemId':'a','observedAt':1,'body':{'kind':'message','role':'assistant','blocks':[{'type':'text','text':'resposta'}]}},
               {'itemId':'q','observedAt':2,'body':{'kind':'question','question':'Qual opção?','options':[],'resolution':{'state':'pending'}}}]
        def rpc(method,params=None):
            return {'page':{'items':items,'actionablePromptIds':['q'],'queuedMessages':[]}} if method=='agentSession.history' else base(method,params)
        with patch.dict(GLOBALS,{'rpc':rpc}):code,out=self.run_main('read','persona','--last','--json')
        self.assertEqual(code,0,out);self.assertEqual(json.loads(out)['last']['text'],'Qual opção?')
        self.app.tabs[0]['chatStatus']['state']='done'
        with patch.dict(GLOBALS,{'rpc':rpc}):code,out=self.run_main('read','persona','--last','--json')
        self.assertEqual(json.loads(out)['last']['text'],'resposta')

    def test_close_active_dispatch_requests_worker_done_and_returns_closing(self):
        self.mapped(dispatch='ctx_probe',state='working')
        with self.orchestration(state='ready'):code,out=self.run_main('close','persona','--json')
        self.assertEqual(code,0,out);self.assertEqual(json.loads(out)['status'],'closing')
        self.assertFalse(json.loads(out)['closed'])
        self.assertTrue(any(c[1]=='send' and 'dispatch:ctx_probe' in c for c in self.orch_calls))
        self.assertFalse(any(c[1] in ['worker-stop','worker-release'] for c in self.orch_calls))

    def test_close_release_retained_is_not_closed(self):
        self.mapped(dispatch='ctx_probe')
        with self.orchestration(release='retained'):code,out=self.run_main('close','persona','--json')
        self.assertEqual(code,1,out);self.assertFalse(json.loads(out)['closed'])
        self.assertNotIn('close',[e['event'] for e in self.read_map()])

    def test_close_force_unknown_never_releases_or_abandons(self):
        self.mapped(dispatch='ctx_probe',state='working')
        with self.orchestration(state='ready',stop='stop_unknown'):
            code,out=self.run_main('close','persona','--force','--json')
        self.assertEqual(code,75,out);self.assertFalse(json.loads(out)['closed'])
        self.assertEqual(sum(c[1]=='worker-stop' for c in self.orch_calls),1)
        self.assertFalse(any(c[1] in ['worker-release','worker-abandon'] for c in self.orch_calls))

    def test_close_prefix_legacy_keeps_working_chat_without_force(self):
        self.app.tabs=[tab('codex_a','a'),tab('codex_b','b','working')]
        for c,n in [('codex_a','grupo-a'),('codex_b','grupo-b')]:self.write_map({'event':'open','chat':c,'name':n,'agent':'codex'})
        code,out=self.run_main('close','--prefix','grupo-','--json')
        self.assertEqual(code,1,out);self.assertEqual(len(json.loads(out)['closed']),1)
        self.assertEqual(len(json.loads(out)['refused']),1)

    def test_list_adds_metadata_without_removing_legacy_keys(self):
        chat=self.mapped(model='gpt-6.1-sol',effort='high');self.sent(chat)
        self.write_map({'event':'turn','chat':chat,'latency_s':3.25,'ended_at':'2026-01-01T12:00:04Z'})
        code,out=self.run_main('list','--prefix','per','--json');self.assertEqual(code,0,out)
        row=json.loads(out)['sessions'][0]
        self.assertEqual((row['agent'],row['model'],row['effort'],row['last_latency_s']),('codex','gpt-6.1-sol','high',3.25))
        self.assertIn('updated_at',row);self.assertIn('claude_session',row)

    def test_model_sets_model_then_effort_with_host_fingerprint(self):
        self.mapped()
        with patch.object(sys.modules['brza_runtime'],'rpc',self.app.rpc):
            code,out=self.run_main('model','persona','novo','--effort','high','--json')
        self.assertEqual(code,0,out)
        calls=self.calls('agentSession.setOption')
        self.assertEqual([(c['key'],c['value']) for c in calls],[('model','novo'),('effort','high')])
        for c in calls:
            fields={'key':c['key'],'value':c['value']}
            expected=GLOBALS['canonicalize']({'method':'agentSession.setOption','sessionId':'codex_persona','fields':fields})
            self.assertEqual(c['envelope']['payloadFingerprint'],hashlib.sha256(expected.encode()).hexdigest())
        self.assertEqual(self.read_map()[-1]['event'],'model')

    def test_refused_model_records_nothing(self):
        self.mapped();before=self.read_map()
        base=self.app.rpc
        def rpc(method,params=None):
            return {'ok':False,'refusal':{'code':'unsupported'}} if method=='agentSession.setOption' else base(method,params)
        with patch.dict(GLOBALS,{'rpc':rpc}):code,out=self.run_main('model','persona','novo','--json')
        self.assertEqual(code,1,out);self.assertEqual(self.read_map(),before)

    def test_usage_codex_ignores_info_null_and_returns_last_totals(self):
        chat=self.mapped();self.write_map({'event':'session','chat':chat,'provider_session':'provider-1'})
        home=self.config/'codex';home.mkdir()
        rollout=home/'sessions'/'2026';rollout.mkdir(parents=True)
        rows=[{'type':'event_msg','payload':{'type':'token_count','info':{'total_token_usage':{'input_tokens':10}}}},
              {'type':'event_msg','payload':{'type':'token_count','info':None}},
              {'type':'event_msg','payload':{'type':'token_count','info':{'total_token_usage':{'input_tokens':25,'cached_input_tokens':7,'output_tokens':4,'reasoning_output_tokens':2}}}}]
        (rollout/'rollout-test-provider-1.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in rows))
        with patch.dict(os.environ,{'CODEX_HOME':str(home)}):code,out=self.run_main('usage','persona','--json')
        self.assertEqual(code,0,out);r=json.loads(out)['sessions'][0]
        self.assertEqual(r['tokens']['input_tokens'],25);self.assertNotIn('cost_usd',r)

    def test_usage_claude_sums_only_hook_turns_of_the_session(self):
        chat=self.mapped(agent='claude');self.app.providers[chat]='uuid-provider'
        f=self.workspace/'.measurements'/'measurements.jsonl';f.parent.mkdir()
        rows=[{'event':'turn','session_id':'uuid-provider','estimated_cost_usd':0.3,'tokens':{'input':10,'output':2}},
              {'event':'run','session_id':'uuid-provider','estimated_cost_usd':9},
              {'event':'turn','session_id':'other','estimated_cost_usd':9},
              {'event':'turn','session_id':'uuid-provider','estimated_cost_usd':0.2,'tokens':{'input':4,'output':1}}]
        f.write_text(''.join(json.dumps(r)+'\n' for r in rows))
        with patch.dict(GLOBALS,{'workspace_root':lambda *a:self.workspace}):
            code,out=self.run_main('usage','persona','--json')
        self.assertEqual(code,0,out)
        row=json.loads(out)['sessions'][0];self.assertAlmostEqual(row['cost_usd'],0.5)
        self.assertEqual(row['tokens']['input'],14)

    def test_usage_grok_and_antigravity_are_unmeasured(self):
        for agent in ['grok','antigravity']:
            self.app.tabs=[];self.map.unlink(missing_ok=True);self.mapped(agent=agent)
            code,out=self.run_main('usage','persona','--json');self.assertEqual(code,0,out)
            row=json.loads(out)['sessions'][0];self.assertFalse(row['measured']);self.assertEqual(row['reason'],'unmeasured')

    def grok_home(self):
        home = self.config / 'home'
        (home / '.grok' / 'sessions').mkdir(parents=True)
        return home

    def test_usage_grok_sums_turns_from_usage_json_and_not_the_session_object(self):
        chat = self.mapped(agent='grok')
        sid = 'grok-provider-1'
        self.write_map({'event': 'session', 'chat': chat, 'provider_session': sid})
        home = self.grok_home()
        root = home / '.grok' / 'sessions'
        real = root / 'encoded-cwd' / sid
        real.mkdir(parents=True)
        decoy = root / 'other-cwd' / sid
        decoy.mkdir(parents=True)
        child = real / 'subagents' / 'kid'
        child.mkdir(parents=True)
        def turn(number, inp, cached, write, output, ticks):
            return {'turnNumber': number, 'inputTokens': inp, 'cachedReadTokens': cached,
                    'cacheCreationTokens': write, 'outputTokens': output, 'costUsdTicks': ticks}
        (real / 'usage.json').write_text(json.dumps({
            'sessionId': sid,
            'session': {'inputTokens': 999999, 'cachedReadTokens': 1, 'outputTokens': 1, 'costUsdTicks': 99900000000000},
            'turns': [turn(1, 1000, 400, 10, 5, 15000000000), turn(2, 200, 50, 0, 7, 25000000000),
                      {'inputTokens': 1, 'costUsdTicks': 10000000000}],
        }))
        (decoy / 'usage.json').write_text(json.dumps({
            'sessionId': 'not-the-session', 'turns': [turn(1, 1, 0, 0, 1, 50000000000000)],
        }))
        (child / 'usage.json').write_text(json.dumps({
            'sessionId': 'kid', 'turns': [turn(9, 5000, 0, 0, 0, 80000000000000)],
        }))
        with patch.object(Path, 'home', return_value=home):
            code, out = self.run_main('usage', 'persona', '--json')
        self.assertEqual(code, 0, out)
        row = json.loads(out)['sessions'][0]
        self.assertTrue(row['measured'])
        self.assertEqual(row['turns'], 2)
        self.assertEqual(row['cost_usd'], 1.5 + 2.5)
        self.assertEqual(row['tokens'], {'input': (1000 - 400) + (200 - 50), 'cache_read': 450,
                                         'cache_write': 10, 'output': 12})
        self.assertNotIn('reason', row)

    def test_usage_grok_without_usage_json_stays_unmeasured(self):
        chat = self.mapped(agent='grok')
        self.write_map({'event': 'session', 'chat': chat, 'provider_session': 'missing-provider'})
        home = self.grok_home()
        with patch.object(Path, 'home', return_value=home):
            code, out = self.run_main('usage', 'persona', '--json')
        self.assertEqual(code, 0, out)
        row = json.loads(out)['sessions'][0]
        self.assertFalse(row['measured'])
        self.assertEqual(row['reason'], 'unmeasured')

    def test_usage_grok_cost_is_null_when_a_turn_has_no_cost(self):
        chat = self.mapped(agent='grok')
        sid = 'grok-provider-null'
        self.write_map({'event': 'session', 'chat': chat, 'provider_session': sid})
        home = self.grok_home()
        folder = home / '.grok' / 'sessions' / 'encoded' / sid
        folder.mkdir(parents=True)
        (folder / 'usage.json').write_text(json.dumps({
            'sessionId': sid,
            'session': {'costUsdTicks': 100000000000},
            'turns': [{'turnNumber': 1, 'inputTokens': 10, 'cachedReadTokens': 4, 'cacheCreationTokens': 1,
                       'outputTokens': 2, 'costUsdTicks': 10000000000},
                      {'turnNumber': 2, 'inputTokens': 6, 'cachedReadTokens': 1, 'outputTokens': 1}],
        }))
        with patch.object(Path, 'home', return_value=home):
            code, out = self.run_main('usage', 'persona', '--json')
        self.assertEqual(code, 0, out)
        row = json.loads(out)['sessions'][0]
        self.assertTrue(row['measured'])
        self.assertIsNone(row['cost_usd'])
        self.assertEqual(row['turns'], 2)
        self.assertEqual(row['tokens'], {'input': 11, 'cache_read': 5, 'cache_write': 1, 'output': 3})

    def test_close_force_confirms_stop_and_settlement_before_release(self):
        self.mapped(dispatch='ctx_probe',state='working');self.orch_calls=[];stopped=False
        def brza(*args):
            nonlocal stopped
            self.orch_calls.append(args)
            if args[1]=='worker-show':return {'dispatch':{'status':'stopped' if stopped else 'ready'}}
            if args[1]=='worker-stop':stopped=True;return {'state':'stopped'}
            if args[1]=='worker-release':return {'state':'released'}
            self.fail(args)
        with patch.dict(GLOBALS,{'brza':brza}):code,out=self.run_main('close','persona','--force','--json')
        self.assertEqual(code,0,out);self.assertTrue(json.loads(out)['closed'])
        self.assertEqual([c[1] for c in self.orch_calls],
                         ['worker-show','worker-stop','worker-show','worker-release','worker-show'])

    def residual_brza(self, close_fails=False):
        """O worker de chat do caso manual de 2026-12-03: parado, o release diz already_released, e o terminal do
        agente fica em residualResources."""
        self.orch_calls = []
        handle = 'structworker_probe'
        def brza(*args):
            self.orch_calls.append(args)
            if args[1] == 'worker-show':
                return {'dispatch': {'status': 'failed'},
                        'worker': {'state': 'stopped', 'agentTerminalHandle': handle, 'residualResources': [
                            {'kind': 'terminal', 'role': 'agent', 'id': handle},
                            {'kind': 'terminal', 'role': 'setup', 'id': 'outro'}]}}
            if args[1] == 'worker-release':
                return {'state': 'already_released'}
            if args[:2] == ('terminal', 'close'):
                if close_fails:
                    raise GLOBALS['BrzaError']('brza terminal close falhou: terminal_not_found')
                return {'closed': True}
            self.fail(args)
        return patch.dict(GLOBALS, {'brza': brza})

    def test_close_force_closes_the_agent_terminal_left_after_already_released(self):
        self.mapped(dispatch='ctx_probe')
        with self.residual_brza():
            code, out = self.run_main('close', 'persona', '--force', '--json')
        self.assertEqual(code, 0, out)
        result = json.loads(out)
        self.assertTrue(result['closed'])
        self.assertEqual(result['residual_closed'], ['structworker_probe'])
        closes = [c for c in self.orch_calls if c[:2] == ('terminal', 'close')]
        self.assertEqual(closes, [('terminal', 'close', '--terminal', 'structworker_probe', '--tab')])  # só o do agente
        self.assertIn('close', [e['event'] for e in self.read_map()])

    def test_close_force_with_the_residual_terminal_still_open_is_not_closed(self):
        self.mapped(dispatch='ctx_probe')
        with self.residual_brza(close_fails=True):
            code, out = self.run_main('close', 'persona', '--force', '--json')
        self.assertEqual(code, 75, out)
        result = json.loads(out)
        self.assertEqual((result['status'], result['closed']), ('residual', False))
        self.assertEqual(result['residual'][0]['terminal'], 'structworker_probe')
        self.assertNotIn('close', [e['event'] for e in self.read_map()])

    def test_close_force_stop_unknown_cli_failure_preserves_receipt_and_inspects(self):
        self.mapped(dispatch='ctx_probe',state='working');calls=[]
        def brza(*args):
            calls.append(args)
            if args[1]=='worker-show':return {'dispatch':{'status':'ready'}}
            if args[1]=='worker-stop':
                raise GLOBALS['BrzaError']('incerto',body={'ok':False,'result':{'state':'stop_unknown'},'error':{'code':'stop_unknown'}})
            self.fail('liberação indevida')
        with patch.dict(GLOBALS,{'brza':brza}):code,out=self.run_main('close','persona','--force','--json')
        self.assertEqual(code,75,out);self.assertEqual(json.loads(out)['status'],'stop_unknown')
        self.assertEqual([c[1] for c in calls],['worker-show','worker-stop','worker-show'])

    def test_close_force_respects_custody_and_keep_open_refusals(self):
        for reason in ['terminal_kept_open','worker_identity_unproven','worker_not_owned']:
            self.app.tabs=[];self.map.unlink(missing_ok=True);self.mapped(dispatch='ctx_probe',state='working');calls=[]
            def brza(*args):
                calls.append(args)
                if args[1]=='worker-show':return {'dispatch':{'status':'ready'}}
                raise GLOBALS['BrzaError'](reason)
            with patch.dict(GLOBALS,{'brza':brza}):code,out=self.run_main('close','persona','--force','--json')
            self.assertEqual(code,1,out);self.assertNotIn('worker-release',[c[1] for c in calls])

    def test_close_keep_open_uses_worker_keep_open_without_releasing(self):
        self.mapped(dispatch='ctx_probe')
        with self.orchestration():code,out=self.run_main('close','persona','--keep-open','--json')
        self.assertEqual(code,0,out);self.assertFalse(json.loads(out)['closed'])
        self.assertEqual(json.loads(out)['status'],'kept_open')
        self.assertIn('worker-keep-open',[c[1] for c in self.orch_calls])

    def test_wait_any_returns_one_and_names_the_pending(self):
        self.app.tabs=[{**tab('codex_a','a'),'chatStatus':{'state':'done','updatedAt':2000000000000}},tab('codex_b','b','working')]
        for c,n in [('codex_a','a'),('codex_b','b')]:
            self.write_map({'event':'open','chat':c,'name':n,'agent':'codex'});self.sent(c)
        code,out=self.run_main('wait','a','b','--any','--timeout','0','--json');self.assertEqual(code,0,out)
        result=json.loads(out);self.assertEqual([r['name'] for r in result['done']],['a'])
        self.assertEqual([r['name'] for r in result['pending']],['b']);self.assertFalse(result['timed_out'])

    def test_wait_codex_quota_failure_is_failed_but_old_error_is_ignored(self):
        chat=self.mapped();self.sent(chat)
        with patch.dict(GLOBALS,{'codex_usage':lambda sid:{'error':'quota','error_at':'2026-01-01T12:00:01Z'}}):
            code,out=self.run_main('wait','persona','--timeout','0','--json')
        self.assertEqual(code,1,out);self.assertEqual(json.loads(out)['done'][0]['outcome'],'failed')
        with patch.dict(GLOBALS,{'codex_usage':lambda sid:{'error':'quota','error_at':'2025-01-01T12:00:01Z'}}):
            code,out=self.run_main('wait','persona','--timeout','0','--json')
        self.assertEqual(code,0,out);self.assertEqual(json.loads(out)['done'][0]['outcome'],'done')

    def test_wait_other_coordinator_cannot_read_the_run_mailbox(self):
        chat=self.mapped(dispatch='ctx_probe');self.sent(chat)
        with patch.dict(GLOBALS,{'coordinator_identity':lambda:'orca_session_id:other'}),self.orchestration():
            code,out=self.run_main('wait','persona','--timeout','0','--json')
        self.assertEqual(code,1,out);self.assertEqual(self.orch_calls,[])

    def test_model_effort_refusal_preserves_the_model_that_was_applied(self):
        chat=self.mapped();base=self.app.rpc
        def rpc(method,params=None):
            if method=='agentSession.setOption':return {'ok':params['key']=='model','refusal':{'code':'unsupported'}}
            return base(method,params)
        with patch.dict(GLOBALS,{'rpc':rpc}):code,out=self.run_main('model','persona','novo','--effort','bad','--json')
        self.assertEqual(code,1,out);self.assertEqual(GLOBALS['session_map']()[chat]['model'],'novo')
        self.assertIsNone(GLOBALS['session_map']()[chat]['effort'])

    def test_usage_still_reads_the_worker_after_automatic_tab_release(self):
        chat=self.mapped(agent='grok',dispatch='ctx_probe');self.app.tabs=[]
        code,out=self.run_main('usage','persona','--json')
        self.assertEqual(code,0,out);self.assertEqual(json.loads(out)['sessions'][0]['reason'],'unmeasured')

    def test_send_timeout_does_not_claim_rejection_or_success(self):
        self.mapped()
        with patch.dict(GLOBALS,{'send_to_chat':lambda *a,**kw:(_ for _ in ()).throw(GLOBALS['BrzaError']('timeout'))}):
            code,out=self.run_main('send','persona','--text','oi','--json')
        self.assertEqual(code,75,out);self.assertEqual(json.loads(out)['status'],'unknown')

    def test_read_last_without_assistant_returns_null(self):
        self.mapped();code,out=self.run_main('read','persona','--last','--json')
        self.assertEqual(code,0,out);self.assertIsNone(json.loads(out)['last'])

    def test_open_initial_round_demands_the_round_id_in_the_payload(self):
        with self.orchestration(),patch.dict(GLOBALS,{'running':lambda _:False}):
            code,out=self.run_main('nova','--agent','codex','--prompt','tarefa')
        self.assertEqual(code,0,out)
        start=next(c for c in self.orch_calls if c[1]=='worker-start');spec=start[start.index('--spec')+1]
        self.assertIn('\"dispatchId\": \"SEU_DISPATCH_ID\"',spec)
        entry=GLOBALS['session_map']()['codex_new'];self.assertEqual(entry['last_send']['round_id'],entry['last_send']['operation'])

    def test_unknown_open_cannot_be_relaunched_as_a_new_worker(self):
        count=[]
        def brza(*args):
            count.append(args)
            raise GLOBALS['BrzaError']('resultado incerto',body={'result':{'state':'outcome_unknown','dispatchId':'ctx_unknown'}})
        with patch.dict(GLOBALS,{'brza':brza,'running':lambda _:False}):
            code,out=self.run_main('incerta','--agent','codex');self.assertEqual(code,1,out)
            code,out=self.run_main('incerta','--agent','codex');self.assertEqual(code,1,out)
        self.assertEqual(len(count),1)
        pending=list(self.map.parent.glob('pending-*.json'));self.assertEqual(len(pending),1)
        self.assertIn('ctx_unknown',pending[0].read_text())

    def test_queue_replays_returned_and_withdrawn_are_not_success(self):
        self.mapped()
        for state,expected in [('waiting',0),('returned',1),('withdrawn',1),('dispatched',75)]:
            response={'ok':True,'replayed':True,'value':{'queued':{'messageId':'q','position':0,'state':state}}}
            with patch.dict(GLOBALS,{'send_to_chat':lambda *a,**kw:response}):
                code,out=self.run_main('send','persona','--text','oi','--json')
            self.assertEqual(code,expected,out)
            self.assertEqual(json.loads(out)['sent'],state=='waiting')

    def test_marker_regex_can_contain_colons(self):
        f=self.config/'marker';f.write_text('round:done')
        self.assertTrue(GLOBALS['marker_present']([str(f)+':^round:done$']))

    def test_wait_can_finish_after_the_worker_tab_is_auto_released(self):
        chat=self.mapped(dispatch='ctx_probe',model='modelo',effort='high');self.sent(chat);self.app.tabs=[]
        with self.orchestration([self.message()]):code,out=self.run_main('wait','persona','--timeout','0','--json')
        self.assertEqual(code,0,out);self.assertEqual(json.loads(out)['done'][0]['model'],'modelo')

    def test_wait_recovers_a_round_hidden_by_the_host_100_row_history_limit(self):
        chat=self.mapped(dispatch='ctx_probe');self.sent(chat)
        old=[{'id':str(i),'type':'status','from':'other','payload':{}} for i in range(100)]
        seen=[]
        def brza(*args):
            seen.append(args)
            if args[1]=='check':return {'messages':old}
            if args[1]=='inbox':return {'messages':[{'id':'actual','run_id':'run_probe','from_handle':'structworker_probe',
                'type':'status','payload':json.dumps({'dispatchId':'ctx_probe','round_id':'op_round'}),
                'created_at':'2026-01-01T12:00:01Z'}]}
            self.fail(args)
        with patch.dict(GLOBALS,{'brza':brza}):code,out=self.run_main('wait','persona','--timeout','0','--json')
        self.assertEqual(code,0,out);self.assertTrue(any(c[1]=='inbox' and 'run:run_probe' in c for c in seen))
        self.assertTrue(all('--all' in c or c[1]=='inbox' for c in seen))

    def test_wait_observes_a_stopped_dispatch_without_worker_done(self):
        chat=self.mapped(dispatch='ctx_probe');self.sent(chat)
        with self.orchestration([],state='stopped'):code,out=self.run_main('wait','persona','--timeout','0','--json')
        self.assertEqual(code,1,out);self.assertEqual(json.loads(out)['done'][0]['outcome'],'failed')

    def test_wait_quota_uses_provider_session_even_without_wait_at_open(self):
        chat=self.mapped(dispatch='ctx_probe');self.sent(chat);self.app.providers[chat]='quota-provider'
        home=self.config/'codex';rollout=home/'sessions';rollout.mkdir(parents=True)
        (rollout/'rollout-fixture-quota-provider.jsonl').write_text(json.dumps({'timestamp':'2026-01-01T12:00:01Z',
            'type':'event_msg','payload':{'type':'task_complete','error':{'message':'quota'}}})+'\n')
        with patch.dict(os.environ,{'CODEX_HOME':str(home)}),self.orchestration([],state='ready'):
            code,out=self.run_main('wait','persona','--timeout','0','--json')
        self.assertEqual(code,1,out);self.assertEqual(json.loads(out)['done'][0]['outcome'],'failed')
        self.assertEqual(GLOBALS['session_map']()[chat]['provider_session'],'quota-provider')

    def test_list_preserves_other_personas_when_a_dispatch_cannot_be_read(self):
        self.mapped(dispatch='ctx_probe')
        with patch.dict(GLOBALS,{'brza':lambda *a:(_ for _ in ()).throw(GLOBALS['BrzaError']('dispatch_not_found'))}):
            code,out=self.run_main('list','--json')
        self.assertEqual(code,0,out)
        row=json.loads(out)['sessions'][0];self.assertIsNone(row['auto_release_at']);self.assertIn('dispatch_not_found',row['lifecycle_error'])

    def test_close_prefix_reports_the_first_success_and_the_second_refusal(self):
        self.app.tabs=[tab('codex_a','a'),tab('codex_b','b')]
        for c,n,d in [('codex_a','grupo-a','ctx_a'),('codex_b','grupo-b','ctx_b')]:
            self.write_map({'event':'open','chat':c,'name':n,'agent':'codex','dispatch':d,'run':'run_probe',
                            'coordinator':GLOBALS['coordinator_identity']()})
        def brza(*args):
            if args[1]=='worker-show':return {'dispatch':{'status':'succeeded'}}
            if args[-1]=='ctx_b':raise GLOBALS['BrzaError']('worker_not_owned')
            return {'state':'released'}
        with patch.dict(GLOBALS,{'brza':brza}):code,out=self.run_main('close','--prefix','grupo-','--json')
        self.assertEqual(code,1,out);result=json.loads(out)
        self.assertEqual([r['name'] for r in result['closed']],['grupo-a'])
        self.assertEqual([r['name'] for r in result['refused']],['grupo-b'])

    def test_stop_unknown_cli_without_error_object_is_still_uncertain(self):
        self.mapped(dispatch='ctx_probe',state='working');calls=[]
        def brza(*args):
            calls.append(args)
            if args[1]=='worker-show':return {'dispatch':{'status':'ready'}}
            raise GLOBALS['BrzaError']('stop_unknown',body={'ok':False,'result':{'state':'stop_unknown'}})
        with patch.dict(GLOBALS,{'brza':brza}):code,out=self.run_main('close','persona','--force','--json')
        self.assertEqual(code,75,out);self.assertEqual(json.loads(out)['status'],'stop_unknown')
        self.assertNotIn('worker-release',[c[1] for c in calls])

    def test_release_unknown_cli_without_error_object_does_not_claim_closed(self):
        self.mapped(dispatch='ctx_probe')
        def brza(*args):
            if args[1]=='worker-show':return {'dispatch':{'status':'succeeded'}}
            raise GLOBALS['BrzaError']('release_unknown',body={'ok':False,'result':{'state':'release_unknown'}})
        with patch.dict(GLOBALS,{'brza':brza}):code,out=self.run_main('close','persona','--json')
        self.assertEqual(code,75,out);self.assertFalse(json.loads(out)['closed'])

    def test_open_without_wait_preserves_measured_provider_for_after_release(self):
        for agent in ['claude','codex']:
            self.map.unlink(missing_ok=True);self.app.tabs=[];self.app.providers={'codex_new':'persist-provider'}
            home=self.config/('codex-'+agent);rollout=home/'sessions';rollout.mkdir(parents=True)
            (rollout/'rollout-fixture-persist-provider.jsonl').write_text(json.dumps({'type':'event_msg','payload':{'type':'token_count',
                'info':{'total_token_usage':{'input_tokens':123}}}})+'\n')
            hook=self.workspace/'.measurements'/'measurements.jsonl';hook.parent.mkdir(exist_ok=True)
            hook.write_text(json.dumps({'event':'turn','session_id':'persist-provider','estimated_cost_usd':0.3,
                                       'tokens':{'input':123},'duration_s':1})+'\n')
            with self.orchestration(),patch.dict(GLOBALS,{'running':lambda _:False}):
                code,out=self.run_main('persist-'+agent,'--agent',agent)
            self.assertEqual(code,0,out)
            self.assertEqual(self.read_map()[0]['provider_session'],'persist-provider')
            self.assertEqual(len([r for r in self.read_map() if r['event']=='session']),0)
            def no_history(method,params=None):
                if method=='agentSession.history':raise GLOBALS['BrzaError']('chat liberado')
                return self.app.rpc(method,params)
            with patch.dict(GLOBALS,{'rpc':no_history,'workspace_root':lambda *a:self.workspace}),patch.dict(os.environ,{'CODEX_HOME':str(home)}):
                code,out=self.run_main('usage','persist-'+agent,'--json')
            self.assertEqual(code,0,out);self.assertTrue(json.loads(out)['sessions'][0]['measured'])

    def test_open_rechecks_the_name_under_the_launch_lock(self):
        answers=iter([False,True])
        with self.orchestration(),patch.dict(GLOBALS,{'running':lambda _:False,'mapped_and_open':lambda _:next(answers)}):
            code,out=self.run_main('mesmo-nome','--agent','codex')
        self.assertEqual(code,0,out);self.assertIn('running:',out)
        self.assertFalse(any(c[1]=='worker-start' for c in self.orch_calls))

    def test_stop_unknown_survives_a_failed_followup_observation(self):
        self.mapped(dispatch='ctx_probe',state='working');calls=[]
        def brza(*args):
            calls.append(args)
            if len(calls)==1:return {'dispatch':{'status':'ready'}}
            if args[1]=='worker-stop':raise GLOBALS['BrzaError']('incerto',body={'ok':False,'result':{'state':'stop_unknown'}})
            raise GLOBALS['BrzaError']('app sem resposta')
        with patch.dict(GLOBALS,{'brza':brza}):code,out=self.run_main('close','persona','--force','--json')
        self.assertEqual(code,75,out);r=json.loads(out);self.assertEqual(r['status'],'stop_unknown')
        self.assertEqual(r['receipt']['result']['state'],'stop_unknown');self.assertIn('observation_error',r)

    def test_wait_poll_failure_preserves_events_and_pending_persona(self):
        chat=self.mapped(dispatch='ctx_probe');self.sent(chat)
        event={'id':'question','type':'question','from':'other','payload':{},'body':'ajuda?'}
        def brza(*args):
            if args[1]=='check':return {'messages':[event]}
            raise GLOBALS['BrzaError']('app sem resposta')
        with patch.dict(GLOBALS,{'brza':brza}):code,out=self.run_main('wait','persona','--timeout','0','--json')
        self.assertEqual(code,75,out);r=json.loads(out);self.assertIn(event,r['events'])
        self.assertIn('app sem resposta',r['pending'][0]['lifecycle_error'])

    def test_worker_done_failed_cannot_be_overwritten_by_an_older_status(self):
        chat=self.mapped(dispatch='ctx_probe');self.sent(chat)
        failed=self.message(kind='worker_done');failed['payload']['outcome']='failed'
        def brza(*args):
            if args[1]=='check':return {'messages':[failed,self.message()]}
            return {'dispatch':{'status':'failed','completedAt':'2026-01-01T12:00:01Z'}}
        with patch.dict(GLOBALS,{'brza':brza}):code,out=self.run_main('wait','persona','--timeout','0','--json')
        self.assertEqual(code,1,out);self.assertEqual(json.loads(out)['done'][0]['outcome'],'failed')

    def test_wait_persists_a_claude_provider_that_was_not_ready_at_open(self):
        chat=self.mapped(dispatch='ctx_probe',agent='claude');self.sent(chat);self.app.providers[chat]='late-claude'
        with self.orchestration([self.message()]):code,out=self.run_main('wait','persona','--timeout','0','--json')
        self.assertEqual(code,0,out)
        entry=GLOBALS['session_map']()[chat]
        self.assertEqual(entry['claude_session'],'late-claude');self.assertEqual(entry['provider_session'],'late-claude')

    def test_wait_worker_done_observation_failure_keeps_pending_and_events(self):
        chat=self.mapped(dispatch='ctx_probe');self.sent(chat)
        event=self.message(kind='worker_done');event['payload']['outcome']='succeeded'
        def brza(*args):
            if args[1]=='check':return {'messages':[event]}
            raise GLOBALS['BrzaError']('inspeção indisponível')
        with patch.dict(GLOBALS,{'brza':brza}):code,out=self.run_main('wait','persona','--timeout','0','--json')
        self.assertEqual(code,75,out);result=json.loads(out)
        self.assertIn(event,result['events']);self.assertIn('inspeção indisponível',result['pending'][0]['lifecycle_error'])


TITLE_TEXT = 'Ação no núcleo, ç 😀'

TITLE_DRIVER = r'''
import os, runpy, sys
from pathlib import Path
os.environ["BRZA_REGISTRY"] = "/nonexistent/brza/workspaces.toml"
mod = runpy.run_path(os.environ["SESSIONS"], run_name="brza_sessions_under_test")
g = mod["main"].__globals__
g["configure_stdio"]()
text = g["read_utf8"](Path(os.environ["PROMPT"])).strip()
g["SESSION_MAP"] = Path(os.environ["MAP"])
g["record"]("open", name="nucleo", title=text, chat="c1", checkout=os.environ["WS"])
sys.argv = [
    "brza-sessions", "nucleo", "--agent", "grok", "--dry-run",
    "--prompt-file", os.environ["PROMPT"], "--checkout", os.environ["WS"],
]
code = mod["main"]()
sys.stdout.write("CODE %s\n" % code)
sys.stdout.write(text)
'''


class TitleEncodingTest(unittest.TestCase):
    def test_configure_stdio_reconfigures_every_stream(self):
        class Stream:
            def __init__(self):
                self.encoding = 'cp1252'

            def reconfigure(self, encoding=None, **_kwargs):
                self.encoding = encoding

        streams = [Stream(), Stream(), Stream()]
        with patch.object(sys, 'stdin', streams[0]), patch.object(sys, 'stdout', streams[1]), \
                patch.object(sys, 'stderr', streams[2]):
            GLOBALS['configure_stdio']()
        for stream in streams:
            self.assertEqual(stream.encoding, 'utf-8')

    def test_read_utf8_returns_the_accented_title_under_cp1252_io(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        prompt = root / 'titulo.txt'
        prompt.write_bytes('Ação no núcleo, ç\n'.encode('utf-8'))
        out = root / 'out.txt'
        driver = (
            'import os, runpy\n'
            'from pathlib import Path\n'
            'mod = runpy.run_path(os.environ["SESSIONS"], run_name="brza_sessions_under_test")\n'
            'g = mod["main"].__globals__\n'
            'Path(os.environ["OUT"]).write_bytes(g["read_utf8"](Path(os.environ["PROMPT"])).encode("utf-8"))\n'
        )
        env = os.environ.copy()
        env.update({
            'LC_ALL': 'C',
            'LANG': 'C',
            'LC_CTYPE': 'C',
            'PYTHONIOENCODING': 'cp1252',
            'PYTHONUTF8': '0',
            'SESSIONS': str(Path(__file__).resolve().parent.parent.parent / 'packages' / 'client' / 'bin' / 'brza-sessions'),
            'PROMPT': str(prompt),
            'OUT': str(out),
            'HOME': str(root),
            'BRZA_REGISTRY': '/nonexistent/brza/workspaces.toml',
        })
        for name in ('CURSOR_CONVERSATION_ID', 'BRZA_CLOUD_ORPHAN_TTL', 'BRZA_CURSOR_API_KEY', 'CURSOR_API_KEY'):
            env.pop(name, None)
        proc = subprocess.run([sys.executable, '-c', driver], env=env, cwd=root, capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode('utf-8', 'replace'))
        self.assertEqual(out.read_bytes(), 'Ação no núcleo, ç\n'.encode('utf-8'))

    def test_prompt_file_and_stdio_stay_utf8_under_cp1252_io(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        prompt = root / 'tarefa.md'
        prompt.write_bytes((TITLE_TEXT + '\n').encode('utf-8'))
        recorded = root / 'sessions.jsonl'
        env = os.environ.copy()
        env.update({
            'LC_ALL': 'C',
            'LANG': 'C',
            'LC_CTYPE': 'C',
            'PYTHONIOENCODING': 'cp1252',
            'PYTHONUTF8': '0',
            'SESSIONS': str(Path(__file__).resolve().parent.parent.parent / 'packages' / 'client' / 'bin' / 'brza-sessions'),
            'PROMPT': str(prompt),
            'MAP': str(recorded),
            'WS': str(root),
            'HOME': str(root),
            'ORCA_USER_DATA_PATH': str(root / 'user-data'),
            'BRZA_REGISTRY': '/nonexistent/brza/workspaces.toml',
        })
        for name in ('CURSOR_CONVERSATION_ID', 'BRZA_CLOUD_ORPHAN_TTL', 'BRZA_CURSOR_API_KEY', 'CURSOR_API_KEY'):
            env.pop(name, None)
        proc = subprocess.run(
            [sys.executable, '-c', TITLE_DRIVER], env=env, cwd=root,
            capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode('utf-8', 'replace'))
        out = proc.stdout.decode('utf-8')
        self.assertIn('CODE 0', out)
        self.assertIn('com prompt', out)
        self.assertIn(TITLE_TEXT, out)
        self.assertNotIn('nÃºcleo', out)
        self.assertNotIn('Ã§', out)
        row = json.loads(recorded.read_text(encoding='utf-8'))
        self.assertEqual(row['title'], TITLE_TEXT)
        self.assertEqual(recorded.read_bytes().decode('utf-8').count(TITLE_TEXT), 1)

    def test_a_stored_mojibake_title_is_left_as_stored(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / 'sessions.jsonl'
        title = 'Mudar o nÃºcleo comum'
        path.write_text(json.dumps({
            'event': 'open', 'chat': 'c1', 'name': 'nucleo', 'title': title,
        }, ensure_ascii=False) + '\n', encoding='utf-8')
        before = path.read_bytes()
        with patch.dict(GLOBALS, {'SESSION_MAP': path}):
            got = SESSIONS['session_map']()['c1']['title']
        self.assertEqual(got, title)
        self.assertEqual(path.read_bytes(), before)

    def test_cloud_list_refuses_a_bad_ttl_on_one_line(self):
        err = io.StringIO()
        out = io.StringIO()
        with patch.dict(os.environ, {'BRZA_CLOUD_ORPHAN_TTL': 'abc'}), \
                patch.object(sys, 'argv', ['brza-sessions', '--runtime', 'cloud', 'list']), \
                redirect_stdout(out), redirect_stderr(err):
            code = SESSIONS['main']()
        text = out.getvalue().strip()
        self.assertEqual(code, 1)
        self.assertNotIn('\n', text)
        self.assertIn('CHECK:', text)
        self.assertIn('1 hora', text)
        self.assertNotIn('Traceback', out.getvalue())
        self.assertNotIn('Traceback', err.getvalue())
        self.assertEqual(err.getvalue(), '')
