"""Testes do turno cloud com um `agent` falso no PATH.

O binário falso grava o argv e escreve a chave em `auth.json`, como o CLI real.
Nada aqui chama o `agent` de verdade nem lê `BRZA_CURSOR_API_KEY` do ambiente.

    PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.cli.test_cloud_runtime
"""
import errno
import fcntl
import hashlib
import io
import json
import os
import runpy
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / 'bin'))
sys.path.insert(0, str(ROOT / 'packages' / 'client' / 'bin'))
import cloud_runtime  # noqa: E402

SECRET = 'brza-test-key-not-real'
NONCE = 'nonce-transcript-planted'
PROMPT = 'Responda apenas: P7-OK'
MODEL = 'grok-4.7-low'

FAKE = r'''#!/usr/bin/env python3
import hashlib, json, os, sys, time
from pathlib import Path

behavior = os.environ.get("BRZA_FAKE_BEHAVIOR", "ok")
key = os.environ.get("CURSOR_API_KEY") or ""
if behavior == "hold":
    home = Path(os.environ["HOME"])
    cursor = home / ".config" / "cursor"
    cursor.mkdir(parents=True, exist_ok=True)
    (cursor / "auth.json").write_text(json.dumps({"apiKey": key}))
    (cursor / "session-state").write_text("held-state")
    (home / "repo.json").write_text("held-repo")
    ready = os.environ.get("BRZA_FAKE_READY")
    if ready:
        Path(ready).write_text("ready")
    release = os.environ.get("BRZA_FAKE_RELEASE")
    if release:
        deadline = time.time() + 20
        while not Path(release).exists() and time.time() < deadline:
            time.sleep(0.05)
    else:
        time.sleep(30)

capture = Path(os.environ["BRZA_FAKE_CAPTURE"])
home = Path(os.environ["HOME"])
cursor = home / ".config" / "cursor"
cursor.mkdir(parents=True, exist_ok=True)
auth = cursor / "auth.json"
existed = auth.exists()
capture.write_text(json.dumps({
    "argv": sys.argv,
    "cursor_key_set": bool(key),
    "brza_absent": "BRZA_CURSOR_API_KEY" not in os.environ,
    "key_sha256": hashlib.sha256(key.encode()).hexdigest() if key else "",
    "auth_present_at_start": existed,
}, ensure_ascii=False))
auth.write_text(json.dumps({"apiKey": key}))
state = os.environ.get("BRZA_FAKE_STATE", "")
(cursor / "session-state").write_text(key if state == "key" else "kept")
plugins = home / ".cursor" / "plugins"
plugins.mkdir(parents=True, exist_ok=True)
(plugins / "marker").write_text("cache")
leak = os.environ.get("BRZA_LEAK_WS")
if leak:
    path = Path(leak)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(key)
leak_cache = os.environ.get("BRZA_LEAK_CACHE")
if leak_cache:
    path = Path(leak_cache)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"b" * 65533 + key.encode())
if behavior == "timeout":
    time.sleep(30)
session = os.environ.get("BRZA_FAKE_SESSION", "sess-p7")
chat_dir = home / ".config" / "cursor" / "chats" / "bucket" / session
chat_dir.mkdir(parents=True, exist_ok=True)
marker = chat_dir / "agent.json"
if not marker.exists():
    marker.write_text("agent")
body = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "duration_ms": 42,
    "result": "P7-OK",
    "session_id": session,
    "usage": {
        "inputTokens": 11,
        "outputTokens": 7,
        "cacheReadTokens": 3,
        "cacheWriteTokens": 2,
        "reasoningTokens": 1,
    },
}
raw_error = os.environ.get("BRZA_FAKE_IS_ERROR")
if raw_error is not None:
    body["is_error"] = json.loads(raw_error)
    body["result"] = "falhou"
number = os.environ.get("BRZA_FAKE_NUMBER")
if number == "integral":
    body["duration_ms"] = 42.0
    body["usage"]["inputTokens"] = 11.0
elif number == "fraction":
    body["duration_ms"] = 42.5
    body["usage"]["inputTokens"] = 11.5
elif behavior == "partial":
    body["usage"] = {"inputTokens": 0, "outputTokens": 1}
elif behavior == "no-usage":
    del body["usage"]
elif behavior == "badjson":
    print("nao-e-json")
    sys.exit(0)
print(json.dumps(body))
sys.exit(1 if behavior == "exit1" else 0)
'''


def files_with(root, secret):
    found = []
    path = Path(root) if root else None
    if path is None or not path.exists():
        return found
    targets = [path] if path.is_file() else []
    if path.is_dir():
        for dirpath, dirnames, filenames in os.walk(path):
            dirnames[:] = [name for name in dirnames if not os.path.islink(os.path.join(dirpath, name))]
            for name in filenames:
                targets.append(Path(dirpath) / name)
    for candidate in targets:
        if candidate.is_symlink() or not candidate.is_file():
            continue
        try:
            blob = candidate.read_bytes()
        except OSError:
            continue
        if secret.encode() in blob:
            found.append(str(candidate))
    return found


class CloudRuntimeTest(unittest.TestCase):
    def setUp(self):
        self.locked = []
        self.runtime = None
        self.tmp = Path(tempfile.mkdtemp(prefix='brza-cloud-test-'))
        self.addCleanup(lambda: __import__('shutil').rmtree(self.tmp, ignore_errors=True))
        bindir = self.tmp / 'bin'
        bindir.mkdir()
        agent = bindir / 'agent'
        agent.write_text(FAKE)
        agent.chmod(agent.stat().st_mode | stat.S_IEXEC)
        (self.tmp / 'real-home').mkdir()
        (self.tmp / 'workspace').mkdir()
        self.log = self.tmp / 'measurements.jsonl'

    def tearDown(self):
        for path, mode in self.locked:
            try:
                os.chmod(path, mode)
            except OSError:
                pass
        if self.runtime is not None:
            self.runtime.close()

    def lock_directory(self, path):
        self.lock_mode(path, 0o500)

    def lock_mode(self, path, mode):
        path = Path(path)
        current = path.stat().st_mode & 0o777
        self.locked.append((path, current))
        os.chmod(path, mode)

    def unlock_directories(self):
        while self.locked:
            path, mode = self.locked.pop()
            os.chmod(path, mode)

    def env(self, **extra):
        base = {
            'PATH': str(self.tmp / 'bin') + os.pathsep + os.environ.get('PATH', '/usr/bin:/bin'),
            'HOME': str(self.tmp / 'real-home'),
            'USERPROFILE': str(self.tmp / 'real-home'),
            'BRZA_FAKE_CAPTURE': str(self.tmp / 'capture.json'),
            'BRZA_FAKE_BEHAVIOR': 'ok',
            'BRZA_FAKE_SESSION': 'sess-p7',
            'BRZA_CURSOR_API_KEY': SECRET,
        }
        base.update(extra)
        base.pop('CURSOR_API_KEY', None)
        return base

    def runtime_for(self, **extra):
        timeout = extra.pop('timeout_s', 2)
        keep_home = extra.pop('keep_home', False)
        orphan_ttl_s = extra.pop('orphan_ttl_s', None)
        self.runtime = cloud_runtime.CloudRuntime(
            env=self.env(**extra), log_path=str(self.log), timeout_s=timeout,
            keep_home=keep_home, orphan_ttl_s=orphan_ttl_s)
        return self.runtime

    def spec(self, mode='agent', prompt=PROMPT, persona=None):
        return {
            'persona': persona or ('revisor' if mode == 'ask' else 'p7'),
            'model': MODEL,
            'workspace': str(self.tmp / 'workspace'),
            'mode': mode,
            'prompt': prompt,
        }

    def capture(self):
        return json.loads((self.tmp / 'capture.json').read_text())

    def flags(self):
        argv = self.capture()['argv']
        self.assertEqual(os.path.basename(argv[0]), 'agent')
        return argv[1:]

    def assert_secret_gone(self):
        roots = [self.tmp / 'real-home', self.log]
        if self.runtime is not None:
            roots.extend(self.runtime._homes.values())
        leaked = []
        for root in roots:
            leaked.extend(files_with(root, SECRET))
        capture = self.tmp / 'capture.json'
        if capture.exists() and SECRET.encode() in capture.read_bytes():
            leaked.append(str(capture))
        self.assertEqual(leaked, [])

    def test_open_returns_the_session_and_records_usage_with_absent_cost(self):
        runtime = self.runtime_for()
        turn = runtime.open(self.spec())
        self.assertEqual(turn.session_id, 'sess-p7')
        self.assertEqual(turn.result, 'P7-OK')
        self.assertEqual(self.flags(), [
            '-p', '--output-format', 'json', '--model', MODEL,
            '--workspace', str(self.tmp / 'workspace'), '--trust', '--', PROMPT,
        ])
        self.assertNotIn('--resume', self.flags())
        self.assertNotIn('--force', self.flags())
        self.assertNotIn('--api-key', self.flags())
        self.assertNotIn(SECRET, self.flags())
        line = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual(line['event'], 'execution')
        self.assertEqual(line['runtime'], 'cloud')
        self.assertEqual(line['capability'], 'open')
        self.assertEqual(line['tokens'], {
            'input': 11, 'output': 7, 'cache_read': 3, 'cache_write': 2, 'reasoning': 1,
        })
        self.assertEqual(line['estimated_cost_usd'], 'ausente')
        self.assertIsInstance(line['estimated_cost_usd'], str)
        got = self.capture()
        self.assertTrue(got['cursor_key_set'])
        self.assertTrue(got['brza_absent'])
        self.assertEqual(got['key_sha256'], hashlib.sha256(SECRET.encode()).hexdigest())
        self.assertNotIn('CURSOR_API_KEY', runtime.env)
        home = next(iter(runtime._homes.values()))
        session_state = Path(home) / '.config' / 'cursor' / 'session-state'
        self.assertEqual(session_state.read_text(), 'kept')
        self.assertFalse(cloud_runtime._contains_key(session_state, SECRET))
        plugins = Path(home) / '.cursor' / 'plugins'
        self.assertTrue(plugins.is_symlink())
        self.assertEqual((plugins / 'marker').read_text(), 'cache')
        self.assertEqual(os.stat(home).st_mode & 0o777, 0o700)
        self.assertTrue(str(home).endswith(os.path.join('.local', 'share', 'brza', 'cloud-runtime', 'p7')))
        self.assert_secret_gone()

    def test_files_with_reads_a_regular_file(self):
        self.log.write_text(SECRET)
        self.assertEqual(files_with(self.log, SECRET), [str(self.log)])

    def test_partial_usage_keeps_a_measured_zero_and_marks_the_rest_absent(self):
        self.runtime_for(BRZA_FAKE_BEHAVIOR='partial').open(self.spec())
        tokens = json.loads(self.log.read_text())['tokens']
        self.assertEqual(tokens['input'], 0)
        self.assertEqual(tokens['output'], 1)
        self.assertEqual(tokens['cache_read'], 'ausente')

    def test_integral_float_becomes_int_and_a_fraction_is_absent(self):
        runtime = self.runtime_for(BRZA_FAKE_NUMBER='integral')
        turn = runtime.open(self.spec())
        self.assertEqual(turn.duration_ms, 42)
        self.assertIsInstance(turn.duration_ms, int)
        self.assertEqual(turn.usage['input'], 11)
        self.assertIsInstance(turn.usage['input'], int)
        runtime.close()
        runtime = self.runtime_for(BRZA_FAKE_NUMBER='fraction')
        turn = runtime.open(self.spec())
        self.assertEqual(turn.duration_ms, 'ausente')
        self.assertEqual(turn.usage['input'], 'ausente')

    def test_is_error_counts_truthy_and_non_boolean_values(self):
        for raw in ('true', '1', '"sim"', '0'):
            with self.subTest(raw=raw):
                with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
                    self.runtime_for(BRZA_FAKE_IS_ERROR=raw).open(self.spec())
                self.assertIn('is_error', str(caught.exception))

    def test_boolean_false_is_not_an_error(self):
        turn = self.runtime_for(BRZA_FAKE_IS_ERROR='false').open(self.spec())
        self.assertFalse(turn.measurement['is_error'])

    def test_timeout_names_the_runtime_and_records_absent_tokens(self):
        started = time.monotonic()
        with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
            self.runtime_for(BRZA_FAKE_BEHAVIOR='timeout', timeout_s=0.4).open(self.spec())
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn('cloud', str(caught.exception))
        line = json.loads(self.log.read_text())
        self.assertEqual(line['tokens']['input'], 'ausente')
        self.assertEqual(line['estimated_cost_usd'], 'ausente')
        self.assert_secret_gone()

    def test_missing_key_is_not_declared_and_the_call_names_it(self):
        runtime = self.runtime_for(BRZA_CURSOR_API_KEY='')
        self.assertNotIn('open', runtime.capabilities())
        with self.assertRaises(cloud_runtime.MissingCapability) as caught:
            runtime.open(self.spec())
        message = str(caught.exception)
        self.assertIn('cloud', message)
        self.assertIn('open', message)
        self.assertIn('BRZA_CURSOR_API_KEY', message)
        self.assertFalse((self.tmp / 'capture.json').exists())

    def test_cursor_api_key_alone_declares_the_turn(self):
        env = self.env()
        env.pop('BRZA_CURSOR_API_KEY')
        env['CURSOR_API_KEY'] = SECRET
        runtime = cloud_runtime.CloudRuntime(env=env, log_path=str(self.log), timeout_s=2)
        self.runtime = runtime
        self.assertEqual(runtime.capabilities(), frozenset({'list', 'read', 'open', 'send'}))

    def test_missing_binary_is_not_declared_and_the_message_says_how_to_install(self):
        empty = self.tmp / 'empty'
        empty.mkdir()
        runtime = self.runtime_for(PATH=str(empty))
        self.assertEqual(runtime.capabilities(), frozenset({'list', 'read'}))
        with self.assertRaises(cloud_runtime.MissingCapability) as caught:
            runtime.send('sess-p7', 'de novo')
        message = str(caught.exception)
        self.assertIn('cloud', message)
        self.assertIn('send', message)
        self.assertIn('curl https://cursor.com/install', message)

    def test_ask_mode_is_a_flag_and_force_never_is(self):
        runtime = self.runtime_for()
        runtime.open(self.spec('ask'))
        flags = self.flags()
        self.assertEqual(flags[flags.index('--mode') + 1], 'ask')
        self.assertNotIn('--force', flags)
        self.assertNotIn('--resume', flags)
        runtime.send('sess-p7', 'de novo')
        flags = self.flags()
        self.assertEqual(flags[flags.index('--mode') + 1], 'ask')
        self.assertEqual(flags[flags.index('--resume') + 1], 'sess-p7')

    def test_a_prompt_that_starts_with_a_dash_stays_after_the_separator(self):
        self.runtime_for().open(self.spec(prompt='--probe-dash'))
        flags = self.flags()
        self.assertEqual(flags[flags.index('--') + 1], '--probe-dash')

    def test_send_resumes_the_same_session(self):
        runtime = self.runtime_for()
        opened = runtime.open(self.spec())
        home_after_open = runtime._homes['p7']
        sent = runtime.send(opened.session_id, 'Qual foi a sua resposta anterior?')
        self.assertEqual(sent.session_id, opened.session_id)
        flags = self.flags()
        self.assertEqual(flags[flags.index('--resume') + 1], 'sess-p7')
        self.assertEqual(flags[flags.index('--workspace') + 1], str(self.tmp / 'workspace'))
        self.assertEqual(flags[flags.index('--model') + 1], MODEL)
        self.assertEqual(runtime._homes['p7'], home_after_open)
        self.assert_secret_gone()

    def test_send_without_metadata_does_not_spawn(self):
        runtime = self.runtime_for()
        with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
            runtime.send('sess-p7', 'de novo')
        self.assertIn('cloud', str(caught.exception))
        self.assertFalse((self.tmp / 'capture.json').exists())

    def test_cold_ask_send_keeps_the_mode_from_the_persona_file(self):
        first = self.runtime_for(keep_home=True)
        opened = first.open(self.spec('ask'))
        home = first._homes['revisor']
        meta = json.loads((Path(home) / 'persona.json').read_text())
        self.assertEqual(meta['mode'], 'ask')
        self.assertNotIn(SECRET, json.dumps(meta))
        first.close()
        self.runtime = None
        self.assertTrue(Path(home).is_dir())
        second = cloud_runtime.CloudRuntime(env=self.env(), log_path=str(self.log), timeout_s=2, keep_home=True)
        self.runtime = second
        second.send(opened.session_id, 'de novo')
        flags = self.flags()
        self.assertEqual(flags[flags.index('--mode') + 1], 'ask')
        self.assertEqual(flags[flags.index('--model') + 1], MODEL)
        self.assertEqual(flags[flags.index('--resume') + 1], 'sess-p7')
        self.assertEqual(flags[flags.index('--workspace') + 1], str(self.tmp / 'workspace'))
        self.assertEqual(second._homes['revisor'], home)

    def test_an_explicit_mode_overrides_the_stored_one(self):
        runtime = self.runtime_for(keep_home=True)
        opened = runtime.open(self.spec('ask'))
        runtime.override_meta(opened.session_id, mode='plan')
        runtime.send(opened.session_id, 'de novo')
        self.assertEqual(self.flags()[self.flags().index('--mode') + 1], 'plan')

    def test_a_persona_name_cannot_escape_and_the_neighbor_stays(self):
        base = self.tmp / 'real-home' / '.local' / 'share' / 'brza'
        sibling = base / 'cloud-runtime' / 'irma'
        sibling.mkdir(parents=True)
        (sibling / 'marker.txt').write_text('fica')
        cache = base / 'cloud-runtime-cache'
        cache.mkdir()
        (cache / 'marker.txt').write_text('cache')
        before_mode = sibling.stat().st_mode
        runtime = self.runtime_for()
        for name in ('..', '.', ' .. ', '../x'):
            with self.subTest(name=name):
                with self.assertRaises(cloud_runtime.CloudTurnError):
                    runtime.open(self.spec(persona=name))
                self.assertFalse((self.tmp / 'capture.json').exists())
        runtime._homes['..'] = str(sibling)
        runtime._homes['../x'] = str(cache)
        with self.assertRaises(cloud_runtime.CloudTurnError):
            runtime.close()
        self.runtime = None
        self.assertEqual((sibling / 'marker.txt').read_text(), 'fica')
        self.assertEqual((cache / 'marker.txt').read_text(), 'cache')
        self.assertEqual(sibling.stat().st_mode, before_mode)

    def test_an_old_cache_file_is_not_read_and_a_new_leak_is_removed(self):
        leak = (self.tmp / 'real-home' / '.local' / 'share' / 'brza'
                / 'cloud-runtime-cache' / 'xdg' / 'leak.bin')
        runtime = self.runtime_for(BRZA_LEAK_CACHE=str(leak))
        cache = Path(runtime._shared_cache())
        old = cache / 'old.bin'
        old.write_bytes(b'a' * (cloud_runtime.READ_BLOCK + 50))
        opened = []
        real_open = open

        def tracking(path, *args, **kwargs):
            if os.path.basename(str(path)) == 'old.bin':
                opened.append(str(path))
            return real_open(path, *args, **kwargs)

        with patch('cloud_runtime.open', tracking):
            runtime.open(self.spec())
        self.assertEqual(opened, [])
        self.assertTrue(old.is_file())
        self.assertFalse(leak.exists())

    def test_close_scrubs_a_key_planted_after_the_turn(self):
        runtime = self.runtime_for(keep_home=True)
        runtime.open(self.spec())
        home = Path(runtime._homes['p7'])
        auth = home / '.config' / 'cursor' / 'auth.json'
        auth.parent.mkdir(parents=True, exist_ok=True)
        auth.write_text(SECRET)
        runtime.close()
        self.runtime = None
        self.assertTrue(home.is_dir())
        self.assertFalse(auth.exists())
        self.assertEqual((home / 'persona.json').is_file(), True)

    def plant_locked_leftover(self, home, kind):
        home = Path(home)
        if kind == 'chats':
            chats = home / '.cursor' / 'chats'
            chats.mkdir(parents=True)
            store = chats / 'store.db'
            store.write_text('conversa')
            self.lock_directory(chats)
            return store
        if kind == 'auth.json':
            cursor = home / '.config' / 'cursor'
            cursor.mkdir(parents=True, exist_ok=True)
            auth = cursor / 'auth.json'
            auth.write_text('credential-sem-chave')
            self.lock_directory(cursor)
            return auth
        sealed = home / 'sealed'
        sealed.mkdir(exist_ok=True)
        note = sealed / 'note.txt'
        note.write_text('prefixo-' + SECRET)
        self.lock_directory(sealed)
        return note

    def clear_planted_leftovers(self, home):
        self.unlock_directories()
        home = Path(home)
        chats = home / '.cursor' / 'chats'
        if chats.is_symlink() or chats.is_file():
            chats.unlink()
        elif chats.is_dir():
            for child in chats.iterdir():
                child.unlink()
            chats.rmdir()
        auth = home / '.config' / 'cursor' / 'auth.json'
        if auth.is_symlink() or auth.is_file():
            auth.unlink()
        note = home / 'sealed' / 'note.txt'
        if note.is_file():
            note.unlink()
        sealed = home / 'sealed'
        if sealed.is_dir() and not any(sealed.iterdir()):
            sealed.rmdir()
        capture = self.tmp / 'capture.json'
        if capture.exists():
            capture.unlink()

    def assert_leftover_refuses(self, action, planted, spawned, remains=True):
        with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
            action()
        message = str(caught.exception)
        self.assertIn('havia', message)
        self.assertNotIn(SECRET, message)
        self.assertNotIn(str(planted), message)
        if remains:
            self.assertTrue(planted.exists())
        else:
            self.assertFalse(planted.exists())
        if spawned is not None:
            self.assertFalse(spawned.exists())

    def test_close_refuses_credentials_kept_by_a_directory_without_write(self):
        for kind in ('chats', 'auth.json', 'key'):
            with self.subTest(kind=kind):
                runtime = self.runtime_for(keep_home=True)
                runtime.open(self.spec())
                home = runtime._homes['p7']
                planted = self.plant_locked_leftover(home, kind)
                try:
                    self.assert_leftover_refuses(runtime.close, planted, None)
                    self.assertEqual(runtime._homes, {})
                finally:
                    self.clear_planted_leftovers(home)

    def test_close_without_keep_home_refuses_when_the_home_cannot_be_removed(self):
        runtime = self.runtime_for()
        runtime.open(self.spec())
        home = Path(runtime._homes['p7'])
        planted = self.plant_locked_leftover(home, 'auth.json')
        try:
            self.assert_leftover_refuses(runtime.close, planted, None)
            self.assertTrue(home.is_dir())
        finally:
            self.clear_planted_leftovers(home)

    def test_open_refuses_orphan_credentials_kept_by_a_directory_without_write(self):
        runtime = self.runtime_for()
        home = runtime._home_for('p7')
        capture = self.tmp / 'capture.json'
        for kind in ('chats', 'auth.json', 'key'):
            with self.subTest(kind=kind):
                planted = self.plant_locked_leftover(home, kind)
                try:
                    self.assert_leftover_refuses(lambda: runtime.open(self.spec()), planted, capture)
                finally:
                    self.clear_planted_leftovers(home)

    def plant_unreadable(self, home, kind):
        home = Path(home)
        if kind == 'dir':
            sealed = home / 'sealed-dir'
            sealed.mkdir()
            (sealed / 'auth.json').write_text('credential-sem-chave')
            self.lock_mode(sealed, 0o000)
            return sealed
        note = home / 'sealed-note.txt'
        note.write_text('prefixo-' + SECRET)
        self.lock_mode(note, 0o000)
        return note

    def clear_unreadable(self, home):
        self.unlock_directories()
        home = Path(home)
        note = home / 'sealed-note.txt'
        if note.is_file() or note.is_symlink():
            note.unlink()
        sealed = home / 'sealed-dir'
        if sealed.is_dir() and not sealed.is_symlink():
            for child in sealed.iterdir():
                if child.is_file() or child.is_symlink():
                    child.unlink()
            sealed.rmdir()
        capture = self.tmp / 'capture.json'
        if capture.exists():
            capture.unlink()

    def assert_unreadable_still_holds_the_credential(self, planted, kind):
        self.unlock_directories()
        if kind == 'dir':
            auth = planted / 'auth.json'
            self.assertTrue(auth.is_file())
            self.assertEqual(auth.read_text(), 'credential-sem-chave')
            return
        self.assertEqual(
            hashlib.sha256(planted.read_bytes()).hexdigest(),
            hashlib.sha256(('prefixo-' + SECRET).encode()).hexdigest())

    def test_close_refuses_a_credential_that_cannot_be_read(self):
        for kind in ('dir', 'file'):
            with self.subTest(kind=kind):
                runtime = self.runtime_for(keep_home=True)
                runtime.open(self.spec())
                home = Path(runtime._homes['p7'])
                planted = self.plant_unreadable(home, kind)
                try:
                    self.assert_leftover_refuses(runtime.close, planted, None)
                    self.assertEqual(runtime._homes, {})
                    self.assert_unreadable_still_holds_the_credential(planted, kind)
                finally:
                    self.clear_unreadable(home)

    def test_open_refuses_an_orphan_credential_that_cannot_be_read(self):
        for kind in ('dir', 'file'):
            with self.subTest(kind=kind):
                runtime = self.runtime_for()
                home = Path(runtime._home_for('p7'))
                capture = self.tmp / 'capture.json'
                planted = self.plant_unreadable(home, kind)
                try:
                    self.assert_leftover_refuses(lambda: runtime.open(self.spec()), planted, capture)
                    self.assert_unreadable_still_holds_the_credential(planted, kind)
                finally:
                    self.clear_unreadable(home)

    def test_close_clears_every_persona_when_the_first_keeps_a_credential(self):
        runtime = self.runtime_for(keep_home=True)
        runtime.open(self.spec())
        runtime.open(self.spec(mode='ask'))
        self.assertEqual(list(runtime._homes), ['p7', 'revisor'])
        first = Path(runtime._homes['p7'])
        second = Path(runtime._homes['revisor'])
        planted = self.plant_locked_leftover(first, 'auth.json')
        second_auth = second / '.config' / 'cursor' / 'auth.json'
        second_auth.write_text('credential-sem-chave')
        second_chats = second / '.cursor' / 'chats'
        second_chats.mkdir(parents=True)
        (second_chats / 'store.db').write_text('conversa')
        try:
            with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
                runtime.close()
            message = str(caught.exception)
            self.assertIn('havia', message)
            self.assertNotIn(SECRET, message)
            self.assertNotIn(str(planted), message)
            self.assertNotIn(str(first), message)
            self.assertNotIn(str(second), message)
            self.assertEqual(runtime._homes, {})
            self.assertEqual(runtime._sessions, {})
            self.assertTrue(planted.is_file())
            self.assertFalse(second_auth.exists())
            self.assertFalse(second_chats.exists())
            self.assertTrue((second / 'persona.json').is_file())
        finally:
            self.clear_planted_leftovers(first)

    def test_close_without_keep_home_wraps_a_stuck_home_that_has_no_credential(self):
        runtime = self.runtime_for()
        runtime.open(self.spec())
        home = Path(runtime._homes['p7'])
        sealed = home / 'sealed-plain'
        sealed.mkdir()
        note = sealed / 'sem-chave.txt'
        note.write_text('texto-sem-credencial')
        self.lock_directory(sealed)
        try:
            with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
                runtime.close()
            message = str(caught.exception)
            self.assertIn('não foi apagado', message)
            self.assertNotIn(SECRET, message)
            self.assertNotIn(str(home), message)
            self.assertNotIn(str(sealed), message)
            self.assertNotIn(str(note), message)
            self.assertNotIsInstance(caught.exception, OSError)
            self.assertEqual(runtime._homes, {})
            self.assertTrue(home.is_dir())
            self.assertEqual(note.read_text(), 'texto-sem-credencial')
        finally:
            self.unlock_directories()
            if note.is_file():
                note.unlink()
            if sealed.is_dir():
                sealed.rmdir()

    def test_close_deletes_the_persona_home(self):
        runtime = self.runtime_for()
        runtime.open(self.spec())
        home = runtime._homes['p7']
        planted = Path(home) / 'planted.txt'
        planted.write_text(SECRET)
        runtime.close()
        self.runtime = None
        self.assertFalse(Path(home).exists())

    def test_a_crash_leftover_is_gone_before_the_spawn(self):
        runtime = self.runtime_for()
        home = runtime._home_for('p7')
        auth = Path(home) / '.config' / 'cursor' / 'auth.json'
        auth.parent.mkdir(parents=True)
        auth.write_text(SECRET)
        runtime.open(self.spec())
        self.assertFalse(self.capture()['auth_present_at_start'])
        self.assert_secret_gone()

    def test_parent_auth_stays_and_a_workspace_leak_goes_away(self):
        parent = self.tmp / 'real-home' / '.config' / 'cursor' / 'auth.json'
        parent.parent.mkdir(parents=True)
        parent.write_bytes(b'login-' + SECRET.encode())
        before = parent.read_bytes()
        old = self.tmp / 'workspace' / 'old.txt'
        old.write_text(SECRET)
        leak = self.tmp / 'workspace' / 'leak.txt'
        runtime = self.runtime_for(BRZA_LEAK_WS=str(leak))
        runtime.open(self.spec())
        self.assertEqual(parent.read_bytes(), before)
        self.assertFalse(leak.exists())
        self.assertEqual(old.read_text(), SECRET)

    def test_a_symlink_in_the_home_path_is_refused(self):
        base = self.tmp / 'real-home' / '.local' / 'share' / 'brza'
        base.mkdir(parents=True)
        (self.tmp / 'elsewhere').mkdir()
        (base / 'cloud-runtime').symlink_to(self.tmp / 'elsewhere')
        runtime = self.runtime_for()
        with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
            runtime.open(self.spec())
        self.assertIn('symlink', str(caught.exception))
        self.assertFalse((self.tmp / 'capture.json').exists())

    def test_a_key_symlink_outside_the_parent_home_loses_the_target(self):
        runtime = self.runtime_for()
        home = runtime._home_for('p7')
        target = self.tmp / 'outside-key'
        target.write_text(SECRET)
        auth = Path(home) / '.config' / 'cursor' / 'auth.json'
        auth.parent.mkdir(parents=True)
        auth.symlink_to(target)
        runtime.open(self.spec())
        self.assertFalse(target.exists())
        self.assert_secret_gone()

    def test_a_key_symlink_into_the_parent_home_is_refused_and_the_target_stays(self):
        parent = self.tmp / 'real-home' / '.config' / 'cursor' / 'auth.json'
        parent.parent.mkdir(parents=True)
        parent.write_text('login-' + SECRET)
        before = parent.read_bytes()
        runtime = self.runtime_for()
        home = runtime._home_for('p7')
        auth = Path(home) / '.config' / 'cursor' / 'auth.json'
        auth.parent.mkdir(parents=True)
        auth.symlink_to(parent)
        with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
            runtime.open(self.spec())
        self.assertIn('HOME pai', str(caught.exception))
        self.assertEqual(parent.read_bytes(), before)
        self.assertFalse((self.tmp / 'capture.json').exists())

    def test_a_fifo_does_not_block_the_scrub(self):
        runtime = self.runtime_for()
        home = runtime._home_for('p7')
        fifo = Path(home) / 'pipe'
        os.mkfifo(fifo)

        def alarm(_signum, _frame):
            raise TimeoutError('fifo')

        previous = signal.signal(signal.SIGALRM, alarm)
        signal.alarm(2)
        try:
            cloud_runtime._scrub_tree(home, SECRET, runtime, None, False, None)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)
        self.assertTrue(fifo.exists())

    def test_cli_send_requires_session_and_prompt(self):
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                cloud_runtime.main(['send'])
        self.assertEqual(caught.exception.code, 2)

    def test_a_failed_communicate_kills_the_agent_after_the_key_file_exists(self):
        from unittest import mock
        pids = []
        real_popen = cloud_runtime.subprocess.Popen
        runtime = self.runtime_for(BRZA_FAKE_BEHAVIOR='hold', timeout_s=2)

        def popen(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            pids.append(proc.pid)

            def boom(timeout=None):
                deadline = time.time() + 2
                auth = None
                while time.time() < deadline:
                    homes = list(runtime._homes.values())
                    if homes:
                        auth = Path(homes[0]) / '.config' / 'cursor' / 'auth.json'
                        if auth.is_file() and SECRET.encode() in auth.read_bytes():
                            break
                    time.sleep(0.02)
                else:
                    raise AssertionError('auth.json com a chave não apareceu antes do kill')
                raise RuntimeError('communicate falhou')

            proc.communicate = boom
            return proc

        def kill_leftovers():
            for pid in pids:
                try:
                    os.kill(pid, 9)
                except ProcessLookupError:
                    pass

        self.addCleanup(kill_leftovers)
        with mock.patch.object(cloud_runtime.subprocess, 'Popen', popen):
            with self.assertRaises(RuntimeError):
                runtime.open(self.spec())
        self.assertTrue(pids)
        with self.assertRaises(ProcessLookupError):
            os.kill(pids[0], 0)
        self.assert_secret_gone()


    def test_brza_key_stays_out_of_argv_parent_env_and_session_output(self):
        sentinel = 'brza-sentinel-not-a-key'
        touched = ('HOME', 'USERPROFILE', 'PATH', 'BRZA_CURSOR_API_KEY', 'CURSOR_API_KEY',
                   'BRZA_FAKE_CAPTURE', 'BRZA_FAKE_BEHAVIOR', 'BRZA_FAKE_SESSION',
                   'CURSOR_CONVERSATION_ID')
        saved = {name: os.environ.get(name) for name in touched}
        try:
            os.environ['HOME'] = os.environ['USERPROFILE'] = str(self.tmp / 'real-home')
            os.environ['PATH'] = str(self.tmp / 'bin') + os.pathsep + (saved['PATH'] or '/usr/bin:/bin')
            os.environ['BRZA_CURSOR_API_KEY'] = sentinel
            os.environ.pop('CURSOR_API_KEY', None)
            os.environ['BRZA_FAKE_CAPTURE'] = str(self.tmp / 'capture.json')
            os.environ['BRZA_FAKE_BEHAVIOR'] = 'ok'
            os.environ['BRZA_FAKE_SESSION'] = 'sess-cold'
            os.environ['CURSOR_CONVERSATION_ID'] = 'bc-cold'
            runtime = cloud_runtime.CloudRuntime(log_path=str(self.log), timeout_s=2, keep_home=True)
            self.runtime = runtime
            self.assertIs(runtime.env, os.environ)
            opened = runtime.open(self.spec())
            self.assertNotIn('CURSOR_API_KEY', os.environ)
            self.assertEqual(os.environ.get('BRZA_CURSOR_API_KEY'), sentinel)
            opened_capture = self.capture()
            runtime.close()
            self.runtime = None
            self.assertNotIn('CURSOR_API_KEY', os.environ)
            sessions = runpy.run_path(str(ROOT / 'packages' / 'client' / 'bin' / 'brza-sessions'))
            stdout, stderr = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                with patch.object(sys, 'argv', ['brza-sessions', '--runtime', 'cloud', 'send', opened.session_id, 'continua']):
                    code = sessions['main']()
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        self.assertEqual(code, 0, stdout.getvalue())
        for capture in (opened_capture, self.capture()):
            argv = capture['argv']
            self.assertTrue(capture['cursor_key_set'])
            self.assertTrue(capture['brza_absent'])
            self.assertEqual(capture['key_sha256'], hashlib.sha256(sentinel.encode()).hexdigest())
            self.assertFalse(any(sentinel in part for part in argv))
            self.assertNotIn('BRZA_CURSOR_API_KEY', argv)
        rendered = stdout.getvalue() + stderr.getvalue() + self.log.read_text()
        self.assertNotIn(sentinel, rendered)
        self.assertNotIn(sentinel, json.dumps(opened.measurement, ensure_ascii=False))
        self.assertIn(opened.session_id, stdout.getvalue())

    def test_each_persona_home_is_isolated_and_close_drops_chats_and_credentials(self):
        runtime = self.runtime_for(keep_home=True)
        runtime.open(self.spec(persona='p7'))
        runtime.open(self.spec(persona='revisor', mode='ask'))
        homes = {name: Path(runtime._homes[name]) for name in ('p7', 'revisor')}
        self.assertNotEqual(homes['p7'], homes['revisor'])
        worktree = str(self.tmp / 'workspace')
        flags = self.flags()
        self.assertEqual(flags[flags.index('--mode') + 1], 'ask')
        self.assertEqual(flags[flags.index('--workspace') + 1], worktree)
        trust = flags.index('--trust')
        self.assertNotEqual(flags[trust + 1], str(homes['revisor']))
        argv = self.capture()['argv']
        for home in homes.values():
            self.assertFalse(any(str(home) in part for part in argv))
            self.assertFalse(worktree.startswith(str(home)))
        planted = {}
        for name, home in homes.items():
            chats = home / '.cursor' / 'chats' / 'bucket' / 'store.db'
            chats.parent.mkdir(parents=True)
            chats.write_text('conversa-' + name)
            auth = home / '.config' / 'cursor' / 'auth.json'
            auth.parent.mkdir(parents=True, exist_ok=True)
            auth.write_text('credential-' + name)
            cursor_auth = home / '.cursor' / 'auth.json'
            cursor_auth.write_text('credential-cursor-' + name)
            planted[name] = (chats, auth, cursor_auth)
        for name in ('.', '..', ' .. '):
            with self.subTest(name=name):
                with self.assertRaises(cloud_runtime.CloudTurnError):
                    runtime.open(self.spec(persona=name))
        runtime.close()
        self.runtime = None
        for name, (chats, auth, cursor_auth) in planted.items():
            self.assertFalse((homes[name] / '.cursor' / 'chats').exists(), name)
            self.assertFalse(chats.exists(), name)
            self.assertFalse(auth.exists(), name)
            self.assertFalse(cursor_auth.exists(), name)
            self.assertTrue((homes[name] / 'persona.json').is_file(), name)

    def plant_cli_state(self, home, relative, text):
        path = Path(home) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def test_readable_session_state_with_the_key_refuses_on_close(self):
        runtime = self.runtime_for(keep_home=True)
        runtime.open(self.spec())
        home = runtime._homes['p7']
        planted = self.plant_cli_state(
            home, Path('.config') / 'cursor' / 'session-state', 'prefixo-' + SECRET)
        try:
            self.assert_leftover_refuses(runtime.close, planted, None, remains=False)
            self.assertEqual(runtime._homes, {})
            self.assertEqual(runtime._sessions, {})
        finally:
            if planted.is_file():
                planted.unlink()

    def test_cli_open_refuses_a_readable_session_state_before_the_agent(self):
        home = Path(self.env()['HOME']) / '.local' / 'share' / 'brza' / 'cloud-runtime' / 'p7'
        planted = self.plant_cli_state(
            home, Path('.config') / 'cursor' / 'session-state', SECRET)
        err = io.StringIO()
        with patch.dict(os.environ, self.env(), clear=False):
            os.environ.pop('CURSOR_API_KEY', None)
            with redirect_stderr(err):
                code = cloud_runtime.main([
                    'open', '--persona', 'p7', '--model', MODEL,
                    '--workspace', str(self.tmp / 'workspace'), '--prompt', PROMPT,
                ])
        text = err.getvalue()
        self.assertNotEqual(code, 0)
        self.assertIn('havia', text)
        self.assertNotIn('Traceback', text)
        self.assertNotIn(SECRET, text)
        self.assertFalse((self.tmp / 'capture.json').exists())
        self.assertFalse(planted.exists())

    def test_an_unexpected_failure_still_drops_auth_json(self):
        class Halt(BaseException):
            pass

        def boom(runtime, *_args, **_kwargs):
            home = Path(runtime._home_for('p7'))
            auth = home / '.config' / 'cursor' / 'auth.json'
            auth.parent.mkdir(parents=True, exist_ok=True)
            auth.write_text(json.dumps({'apiKey': SECRET}))
            raise Halt('stop')

        err = io.StringIO()
        with patch.object(cloud_runtime.CloudRuntime, '_turn', boom):
            with patch.dict(os.environ, self.env(), clear=False):
                os.environ.pop('CURSOR_API_KEY', None)
                with redirect_stderr(err):
                    with self.assertRaises(Halt):
                        cloud_runtime.main([
                            'open', '--persona', 'p7', '--model', MODEL,
                            '--workspace', str(self.tmp / 'workspace'), '--prompt', PROMPT,
                        ])
        auth = (
            Path(self.env()['HOME']) / '.local' / 'share' / 'brza' / 'cloud-runtime'
            / 'p7' / '.config' / 'cursor' / 'auth.json')
        self.assertFalse(auth.exists())
        self.assertNotIn('Traceback', err.getvalue())
        self.assertNotIn(SECRET, err.getvalue())

    def test_readable_session_state_with_the_key_refuses_before_an_orphan_turn(self):
        runtime = self.runtime_for()
        home = runtime._home_for('p7')
        capture = self.tmp / 'capture.json'
        planted = self.plant_cli_state(
            home, Path('.config') / 'cursor' / 'session-state', SECRET)
        try:
            self.assert_leftover_refuses(
                lambda: runtime.open(self.spec()), planted, capture, remains=False)
        finally:
            if planted.is_file():
                planted.unlink()

    def test_other_cli_state_with_the_key_refuses_before_an_orphan_turn(self):
        runtime = self.runtime_for()
        home = runtime._home_for('p7')
        capture = self.tmp / 'capture.json'
        relatives = (
            Path('.cursor') / 'cli-config.json',
            Path('.config') / 'cursor' / 'prompt_history.json',
        )
        for relative in relatives:
            with self.subTest(path=str(relative)):
                planted = self.plant_cli_state(home, relative, 'token-' + SECRET)
                try:
                    self.assert_leftover_refuses(
                        lambda: runtime.open(self.spec()), planted, capture, remains=False)
                finally:
                    if planted.is_file():
                        planted.unlink()
                    if capture.exists():
                        capture.unlink()

    def test_readable_session_state_without_the_key_does_not_refuse(self):
        runtime = self.runtime_for(keep_home=True)
        runtime.open(self.spec())
        home = Path(runtime._homes['p7'])
        state = home / '.config' / 'cursor' / 'session-state'
        self.assertEqual(state.read_text(), 'kept')
        self.assertNotIn(SECRET, state.read_text())
        runtime.close()
        self.runtime = None
        self.assertFalse(state.exists())
        self.assertTrue((home / 'persona.json').is_file())

        runtime = self.runtime_for()
        home = runtime._home_for('p7')
        planted = self.plant_cli_state(
            home, Path('.config') / 'cursor' / 'session-state', 'sem-credencial')
        runtime.open(self.spec())
        self.assertTrue((self.tmp / 'capture.json').exists())
        self.assertNotIn(SECRET, planted.read_text())

    def test_a_readable_note_with_the_key_does_not_refuse_the_orphan_turn(self):
        runtime = self.runtime_for()
        home = Path(runtime._home_for('p7'))
        note = home / 'note.txt'
        note.write_text(SECRET)
        runtime.open(self.spec())
        self.assertTrue((self.tmp / 'capture.json').exists())
        self.assertFalse(note.exists())

    def test_cli_written_session_state_with_the_key_is_scrubbed_and_the_turn_stands(self):
        for keep in (True, False):
            with self.subTest(keep_home=keep):
                capture = self.tmp / 'capture.json'
                if capture.exists():
                    capture.unlink()
                runtime = self.runtime_for(keep_home=keep, BRZA_FAKE_STATE='key')
                turn = runtime.open(self.spec())
                self.assertEqual(turn.session_id, 'sess-p7')
                self.assertTrue(capture.is_file())
                home = Path(next(iter(runtime._homes.values())))
                state = home / '.config' / 'cursor' / 'session-state'
                if state.is_file():
                    self.assertNotIn(SECRET, state.read_text())
                runtime.close()
                self.runtime = None
                if keep:
                    self.assertTrue(home.is_dir())
                    if state.is_file():
                        self.assertNotIn(SECRET, state.read_text())
                else:
                    self.assertFalse(home.exists())

    def plant_config_chat(self, home, session_id, text, bucket='bucket'):
        path = Path(home) / '.config' / 'cursor' / 'chats' / bucket / session_id / 'store.db'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def test_open_keeps_only_the_active_chat_store(self):
        runtime = self.runtime_for(keep_home=True)
        home = Path(runtime._home_for('p7'))
        old = self.plant_config_chat(home, 'sess-old', 'antiga')
        current = self.plant_config_chat(home, 'sess-p7', 'atual')
        root = home.parent
        orphan_store = self.plant_config_chat(root / 'orphan', 'sess-x', 'orfa')
        live = root / 'live'
        live_keep = self.plant_config_chat(live, 'sess-live', 'viva')
        live_dead = self.plant_config_chat(live, 'sess-dead', 'morta')
        (live / 'persona.json').write_text(json.dumps({
            'session_id': 'sess-live', 'persona': 'live',
        }), encoding='utf-8')
        runtime.open(self.spec())
        self.assertFalse(old.exists())
        self.assertFalse(current.exists())
        self.assertFalse(orphan_store.exists())
        self.assertFalse((root / 'orphan' / '.config' / 'cursor' / 'chats').exists())
        self.assertTrue(live_keep.is_file())
        self.assertEqual(live_keep.read_text(), 'viva')
        self.assertFalse(live_dead.exists())
        extra = self.plant_config_chat(home, 'sess-other', 'outra')
        kept = self.plant_config_chat(home, 'sess-p7', 'mantida')
        runtime.send('sess-p7', 'de novo')
        self.assertTrue(kept.is_file())
        self.assertEqual(kept.read_text(), 'mantida')
        self.assertFalse(extra.exists())

    def test_final_close_deletes_config_chats(self):
        runtime = self.runtime_for(keep_home=True)
        runtime.open(self.spec())
        home = Path(runtime._homes['p7'])
        kept = self.plant_config_chat(home, 'sess-p7', 'mantida')
        extra = self.plant_config_chat(home, 'sess-other', 'outra')
        runtime.close()
        self.assertTrue(kept.is_file())
        self.assertFalse(extra.exists())
        self.assertTrue((home / 'persona.json').is_file())

        runtime = self.runtime_for(keep_home=True)
        runtime.open(self.spec())
        home = Path(runtime._homes['p7'])
        store = self.plant_config_chat(home, 'sess-p7', 'fim')
        runtime.close(final=True)
        self.assertFalse(store.exists())
        self.assertFalse((home / '.config' / 'cursor' / 'chats').exists())
        self.assertTrue((home / 'persona.json').is_file())

        runtime = self.runtime_for(keep_home=False)
        runtime.open(self.spec())
        home = Path(runtime._homes['p7'])
        self.plant_config_chat(home, 'sess-p7', 'fora')
        runtime.close()
        self.assertFalse(home.exists())

    def test_turn_leaves_directories_0700_and_files_0600(self):
        outside = self.tmp / 'outside-file'
        outside.write_text('alvo')
        os.chmod(outside, 0o644)
        runtime = self.runtime_for(keep_home=True)
        home = Path(runtime._home_for('p7'))
        link = home / 'link-fora'
        link.symlink_to(outside)
        runtime.open(self.spec())
        self.assertEqual(outside.stat().st_mode & 0o777, 0o644)
        for dirpath, dirnames, filenames in os.walk(home, followlinks=False):
            dirnames[:] = [
                name for name in dirnames if not os.path.islink(os.path.join(dirpath, name))]
            self.assertEqual(os.stat(dirpath).st_mode & 0o777, 0o700, dirpath)
            for name in filenames:
                path = os.path.join(dirpath, name)
                if os.path.islink(path):
                    continue
                self.assertEqual(os.stat(path).st_mode & 0o777, 0o600, path)

    def test_config_chats_that_cannot_be_removed_refuse(self):
        runtime = self.runtime_for()
        home = Path(runtime._home_for('p7'))
        capture = self.tmp / 'capture.json'
        store = self.plant_config_chat(home, 'sess-other', 'conversa')
        self.lock_mode(store.parent, 0o555)
        try:
            self.assert_leftover_refuses(lambda: runtime.open(self.spec()), store, capture)
        finally:
            self.unlock_directories()

        runtime = self.runtime_for(keep_home=True)
        runtime.open(self.spec())
        home = Path(runtime._homes['p7'])
        store = self.plant_config_chat(home, 'sess-other', 'conversa')
        self.lock_mode(store.parent, 0o555)
        try:
            self.assert_leftover_refuses(runtime.close, store, None)
        finally:
            self.unlock_directories()

    def test_chat_store_with_the_key_is_deleted_with_one_warning(self):
        runtime = self.runtime_for(keep_home=True)
        home = Path(runtime._home_for('p7'))
        store = self.plant_config_chat(home, 'sess-old', 'prefixo-' + SECRET)
        err = io.StringIO()
        with redirect_stderr(err):
            runtime.open(self.spec())
        self.assertFalse(store.exists())
        lines = [line for line in err.getvalue().splitlines() if line.strip()]
        self.assertEqual(lines, [cloud_runtime.CHAT_KEY_WARNING])
        self.assertNotIn(SECRET, err.getvalue())
        self.assertEqual(err.getvalue().count(cloud_runtime.CHAT_KEY_WARNING), 1)

    def test_close_without_keep_home_refuses_when_session_state_holds_the_key(self):
        runtime = self.runtime_for(keep_home=False)
        runtime.open(self.spec())
        home = Path(runtime._homes['p7'])
        planted = self.plant_cli_state(
            home, Path('.config') / 'cursor' / 'session-state', SECRET)
        with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
            runtime.close()
        message = str(caught.exception)
        self.assertIn('havia', message)
        self.assertNotIn(SECRET, message)
        self.assertFalse(planted.exists())
        self.assertFalse(home.exists())
        self.assertEqual(runtime._homes, {})

    def test_close_clears_homes_when_the_loop_fails(self):
        runtime = self.runtime_for(keep_home=False)
        runtime.open(self.spec())
        self.assertTrue(runtime._homes)
        self.assertTrue(runtime._sessions)
        with patch('cloud_runtime.shutil.rmtree', side_effect=RuntimeError('loop')):
            with self.assertRaises(RuntimeError):
                runtime.close()
        self.assertEqual(runtime._homes, {})
        self.assertEqual(runtime._sessions, {})

    def test_close_cleans_other_personas_when_one_home_is_a_symlink(self):
        runtime = self.runtime_for(keep_home=True)
        runtime.open(self.spec())
        runtime.open(self.spec(mode='ask'))
        revisor = Path(runtime._homes['revisor'])
        auth = revisor / '.config' / 'cursor' / 'auth.json'
        auth.parent.mkdir(parents=True, exist_ok=True)
        auth.write_text(SECRET)
        p7 = Path(runtime._homes['p7'])
        aside = p7.with_name('p7-real')
        p7.rename(aside)
        p7.symlink_to(aside, target_is_directory=True)
        with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
            runtime.close()
        message = str(caught.exception)
        self.assertIn('symlink', message)
        self.assertNotIn(SECRET, message)
        self.assertFalse(auth.exists())
        self.assertEqual(runtime._homes, {})
        self.assertEqual(runtime._sessions, {})
        self.assertTrue((aside / 'persona.json').is_file())

    def plant_transcript(self, home, session_id, text, slug='ws'):
        base = Path(home) / '.cursor' / 'projects' / slug / 'agent-transcripts' / session_id
        path = base / f'{session_id}.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        sub = base / 'subagents' / 'child.jsonl'
        sub.parent.mkdir(parents=True, exist_ok=True)
        sub.write_text(text)
        return path, sub

    def age_files(self, root, when):
        root_norm = os.path.normpath(root)
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = [
                name for name in dirnames if not os.path.islink(os.path.join(dirpath, name))]
            for name in filenames:
                if name == 'persona.json' and os.path.normpath(dirpath) == root_norm:
                    continue
                os.utime(os.path.join(dirpath, name), (when, when))

    def tree_contains(self, home, needle):
        blob = needle.encode()
        home = Path(home)
        if not home.exists():
            return False
        for dirpath, dirnames, filenames in os.walk(home, followlinks=False):
            dirnames[:] = [
                name for name in dirnames if not os.path.islink(os.path.join(dirpath, name))]
            for name in filenames:
                path = Path(dirpath) / name
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    data = path.read_bytes()
                except OSError:
                    continue
                if blob in data:
                    return True
        return False

    def assert_only_persona(self, home):
        home = Path(home)
        files = []
        directories = []
        for dirpath, dirnames, filenames in os.walk(home, followlinks=False):
            current = Path(dirpath)
            for name in list(dirnames):
                path = current / name
                if path.is_symlink():
                    files.append(str(path.relative_to(home)))
                    dirnames.remove(name)
            if current != home:
                directories.append(str(current.relative_to(home)))
            for name in filenames:
                files.append(str((current / name).relative_to(home)))
        self.assertEqual(files, ['persona.json'])
        self.assertEqual(directories, [])

    def test_transcript_nonce_is_absent_after_final_close_and_a_new_open(self):
        runtime = self.runtime_for(keep_home=True)
        runtime.open(self.spec())
        home = Path(runtime._homes['p7'])
        active, active_sub = self.plant_transcript(home, 'sess-p7', NONCE)
        other, other_sub = self.plant_transcript(home, 'sess-old', NONCE, slug='old')
        unknown = home / 'future-cli' / 'data.bin'
        unknown.parent.mkdir()
        unknown.write_text(NONCE)
        cache = home / '.cursor' / 'plugins'
        self.assertTrue(cache.is_symlink())
        runtime.close()
        self.runtime = None
        self.assertTrue(active.is_file())
        self.assertTrue(active_sub.is_file())
        self.assertEqual(active.read_text(), NONCE)
        self.assertFalse(other.exists())
        self.assertFalse(other_sub.exists())
        self.assertFalse(unknown.exists())
        self.assertTrue(cache.is_symlink())
        self.assertTrue((home / 'persona.json').is_file())

        runtime = self.runtime_for(keep_home=True)
        runtime._homes['p7'] = str(home)
        runtime.close(final=True)
        self.runtime = None
        self.assert_only_persona(home)
        self.assertFalse(self.tree_contains(home, NONCE))

        runtime = self.runtime_for(keep_home=True)
        runtime.open(self.spec())
        home = Path(runtime._homes['p7'])
        planted, planted_sub = self.plant_transcript(home, 'sess-p7', NONCE)
        runtime.open(self.spec())
        self.assertFalse(planted.exists())
        self.assertFalse(planted_sub.exists())
        self.assertFalse(self.tree_contains(home, NONCE))

    def test_an_unknown_store_outside_the_allowlist_refuses(self):
        runtime = self.runtime_for(keep_home=True)
        runtime.open(self.spec())
        home = Path(runtime._homes['p7'])
        store = home / 'future-cli' / 'data.bin'
        store.parent.mkdir()
        store.write_text('store-futuro')
        self.lock_mode(store.parent, 0o555)
        try:
            with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
                runtime.close()
            message = str(caught.exception)
            self.assertIn('fora da lista', message)
            self.assertNotIn('\n', message)
            self.assertNotIn('store-futuro', message)
            self.assertNotIn(str(store), message)
            self.assertTrue(store.is_file())
            self.assertEqual(store.read_text(), 'store-futuro')
        finally:
            self.unlock_directories()

    def test_orphan_store_without_a_lock_expires_by_mtime(self):
        ttl = 3600
        runtime = self.runtime_for(keep_home=True, orphan_ttl_s=ttl)
        home = Path(runtime._home_for('p7'))
        root = home.parent
        fresh = root / 'fresh'
        stale = root / 'stale'
        fresh_store = self.plant_config_chat(fresh, 'sess-fresh', 'nova')
        fresh_dead = self.plant_config_chat(fresh, 'sess-dead', 'morta')
        fresh_tx, _fresh_sub = self.plant_transcript(fresh, 'sess-fresh', 'nova-tx')
        stale_store = self.plant_config_chat(stale, 'sess-stale', 'velha')
        stale_tx, _stale_sub = self.plant_transcript(stale, 'sess-stale', 'velha-tx')
        for persona, session in ((fresh, 'sess-fresh'), (stale, 'sess-stale')):
            (persona / 'persona.json').write_text(json.dumps({
                'session_id': session, 'persona': persona.name,
            }), encoding='utf-8')
        self.age_files(stale, time.time() - (ttl + 5))
        runtime.open(self.spec())
        self.assertTrue(fresh_store.is_file())
        self.assertEqual(fresh_store.read_text(), 'nova')
        self.assertTrue(fresh_tx.is_file())
        self.assertFalse(fresh_dead.exists())
        self.assertFalse(stale_store.exists())
        self.assertFalse(stale_tx.exists())
        self.assertTrue((fresh / 'persona.json').is_file())
        self.assertTrue((stale / 'persona.json').is_file())
        self.assertFalse(self.tree_contains(stale, 'velha'))

    def test_orphan_store_with_a_lock_survives_a_stale_mtime(self):
        ttl = 3600
        runtime = self.runtime_for(keep_home=True, orphan_ttl_s=ttl)
        home = Path(runtime._home_for('p7'))
        locked = home.parent / 'locked'
        store = self.plant_config_chat(locked, 'sess-locked', 'presa')
        dead = self.plant_config_chat(locked, 'sess-dead', 'morta')
        transcript, _sub = self.plant_transcript(locked, 'sess-locked', 'presa-tx')
        (locked / 'persona.json').write_text(json.dumps({
            'session_id': 'sess-locked', 'persona': 'locked',
        }), encoding='utf-8')
        self.age_files(locked, time.time() - (ttl + 5))
        lock_path = cloud_runtime._lock_path(str(locked))
        os.makedirs(os.path.dirname(lock_path), mode=0o700, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            runtime.open(self.spec())
            self.assertTrue(store.is_file())
            self.assertEqual(store.read_text(), 'presa')
            self.assertTrue(transcript.is_file())
            self.assertEqual(transcript.read_text(), 'presa-tx')
            self.assertTrue(dead.is_file())
            self.assertEqual(dead.read_text(), 'morta')
            self.assertFalse(str(lock_path).startswith(str(locked) + os.sep))
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_a_failed_turn_still_leaves_modes_0700_and_0600(self):
        previous = os.umask(0o022)
        try:
            runtime = self.runtime_for(BRZA_FAKE_BEHAVIOR='badjson')
            with self.assertRaises(cloud_runtime.CloudTurnError):
                runtime.open(self.spec())
        finally:
            os.umask(previous)
        home = Path(runtime._homes['p7'])
        state = home / '.config' / 'cursor' / 'session-state'
        self.assertTrue(state.is_file())
        self.assertEqual(state.stat().st_mode & 0o777, 0o600)
        self.assertEqual(state.parent.stat().st_mode & 0o777, 0o700)

    def test_a_transcript_with_the_key_is_deleted_with_one_warning(self):
        runtime = self.runtime_for(keep_home=True)
        home = Path(runtime._home_for('p7'))
        _parent, sub = self.plant_transcript(home, 'sess-old', 'sem-chave')
        sub.write_text('prefixo-' + SECRET)
        err = io.StringIO()
        with redirect_stderr(err):
            runtime.open(self.spec())
        self.assertFalse(sub.exists())
        lines = [line for line in err.getvalue().splitlines() if line.strip()]
        self.assertEqual(lines, [cloud_runtime.TRANSCRIPT_KEY_WARNING])
        self.assertNotIn(SECRET, err.getvalue())
        self.assertEqual(err.getvalue().count(cloud_runtime.TRANSCRIPT_KEY_WARNING), 1)

    def test_close_joins_several_causes_on_one_line(self):
        runtime = self.runtime_for(keep_home=True)
        runtime.open(self.spec())
        runtime.open(self.spec(mode='ask'))
        revisor = Path(runtime._homes['revisor'])
        store = revisor / 'future-cli' / 'data.bin'
        store.parent.mkdir()
        store.write_text('store-novo')
        self.lock_mode(store.parent, 0o555)
        p7 = Path(runtime._homes['p7'])
        aside = p7.with_name('p7-real')
        try:
            p7.rename(aside)
            p7.symlink_to(aside, target_is_directory=True)
            with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
                runtime.close()
            message = str(caught.exception)
            self.assertNotIn('\n', message)
            self.assertIn('; ', message)
            self.assertIn('symlink', message)
            self.assertIn('fora da lista', message)
            self.assertNotIn(SECRET, message)
            self.assertNotIn(str(store), message)
            self.assertTrue(store.is_file())
        finally:
            self.unlock_directories()

    def test_a_second_instance_in_this_process_refuses_the_lock(self):
        first = self.runtime_for(keep_home=True)
        home = first._home_for('p7')
        first._acquire_home_lock(home)
        second = cloud_runtime.CloudRuntime(
            env=self.env(), log_path=str(self.log), timeout_s=2, keep_home=True)
        with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
            second._acquire_home_lock(home)
        message = str(caught.exception)
        self.assertEqual(message, cloud_runtime.LOCK_IN_USE)
        self.assertNotIn('\n', message)
        self.assertEqual(
            cloud_runtime._PROCESS_LOCKS[os.path.normpath(home)],
            first._owned_locks[os.path.normpath(home)])

    def test_ttl_outside_the_range_refuses_on_one_line(self):
        for value in (59, 60, 3599, 0, -1, True, 60.0, ORPHAN_TTL_MAX + 1):
            with self.subTest(value=value):
                with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
                    cloud_runtime.CloudRuntime(
                        env=self.env(), log_path=str(self.log), timeout_s=2, orphan_ttl_s=value)
                message = str(caught.exception)
                self.assertEqual(message, cloud_runtime.ORPHAN_TTL_ERROR)
                self.assertNotIn('\n', message)
        for raw in ('nope', '59', '60', '3599', '604801', '24h'):
            with self.subTest(raw=raw):
                env = self.env()
                env['BRZA_CLOUD_ORPHAN_TTL'] = raw
                with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
                    cloud_runtime.CloudRuntime(env=env, log_path=str(self.log), timeout_s=2)
                self.assertEqual(str(caught.exception), cloud_runtime.ORPHAN_TTL_ERROR)
        for raw in ('3600', '604800', '86400'):
            with self.subTest(raw=raw):
                env = self.env()
                env['BRZA_CLOUD_ORPHAN_TTL'] = raw
                runtime = cloud_runtime.CloudRuntime(env=env, log_path=str(self.log), timeout_s=2)
                self.assertEqual(runtime.orphan_ttl_s, int(raw))
        env = self.env()
        env.pop('BRZA_CLOUD_ORPHAN_TTL', None)
        runtime = cloud_runtime.CloudRuntime(env=env, log_path=str(self.log), timeout_s=2)
        self.assertEqual(runtime.orphan_ttl_s, 24 * 60 * 60)
        self.assertEqual(runtime.orphan_ttl_s, cloud_runtime.ORPHAN_TTL_S)
        saved = os.environ.get('BRZA_CLOUD_ORPHAN_TTL')
        os.environ['BRZA_CLOUD_ORPHAN_TTL'] = '10'
        try:
            err = io.StringIO()
            with redirect_stderr(err):
                code = cloud_runtime.main([
                    'open', '--persona', 'p7', '--model', MODEL,
                    '--workspace', str(self.tmp / 'workspace'), '--prompt', PROMPT,
                ])
        finally:
            if saved is None:
                os.environ.pop('BRZA_CLOUD_ORPHAN_TTL', None)
            else:
                os.environ['BRZA_CLOUD_ORPHAN_TTL'] = saved
        self.assertEqual(code, 1)
        text = err.getvalue().strip()
        self.assertNotIn('\n', text)
        self.assertIn(cloud_runtime.ORPHAN_TTL_ERROR, text)
        self.assertNotIn(SECRET, text)

    def test_a_future_mtime_counts_as_expired(self):
        runtime = self.runtime_for(keep_home=True, orphan_ttl_s=3600)
        home = Path(runtime._home_for('p7'))
        orphan = home.parent / 'future'
        store = self.plant_config_chat(orphan, 'sess-future', 'amanha')
        (orphan / 'persona.json').write_text(json.dumps({
            'session_id': 'sess-future', 'persona': 'future',
        }), encoding='utf-8')
        self.age_files(orphan, time.time() + 3600)
        runtime.open(self.spec())
        self.assertFalse(store.exists())
        self.assertTrue((orphan / 'persona.json').is_file())

    def test_close_drops_an_expired_orphan_store(self):
        runtime = self.runtime_for(keep_home=True, orphan_ttl_s=3600)
        runtime.open(self.spec())
        home = Path(runtime._homes['p7'])
        orphan = home.parent / 'late'
        store = self.plant_config_chat(orphan, 'sess-late', 'tardia')
        transcript, _sub = self.plant_transcript(orphan, 'sess-late', 'tardia-tx')
        (orphan / 'persona.json').write_text(json.dumps({
            'session_id': 'sess-late', 'persona': 'late',
        }), encoding='utf-8')
        self.age_files(orphan, time.time() - 7200)
        runtime.close()
        self.runtime = None
        self.assertFalse(store.exists())
        self.assertFalse(transcript.exists())
        self.assertTrue((orphan / 'persona.json').is_file())
        self.assertTrue((home / 'persona.json').is_file())

    def test_an_orphan_leftover_does_not_refuse_the_other_persona(self):
        runtime = self.runtime_for(keep_home=True)
        home = Path(runtime._home_for('p7'))
        orphan = home.parent / 'orfa'
        stuck = orphan / 'future-cli' / 'data.bin'
        stuck.parent.mkdir(parents=True)
        stuck.write_text('sobra-orfa')
        (orphan / 'persona.json').write_text(json.dumps({
            'session_id': 'sess-orfa', 'persona': 'orfa',
        }), encoding='utf-8')
        self.lock_mode(stuck.parent, 0o555)
        err = io.StringIO()
        try:
            with redirect_stderr(err):
                turn = runtime.open(self.spec())
        finally:
            self.unlock_directories()
        self.assertEqual(turn.session_id, 'sess-p7')
        self.assertTrue(stuck.is_file())
        self.assertEqual(stuck.read_text(), 'sobra-orfa')
        lines = [line for line in err.getvalue().splitlines() if line.strip()]
        self.assertEqual(lines, [cloud_runtime.ORPHAN_LEFTOVER_WARNING])
        self.assertNotIn(SECRET, err.getvalue())
        self.assertNotIn('sobra-orfa', err.getvalue())
        self.assertNotIn(str(stuck), err.getvalue())

    def test_an_open_during_another_turn_keeps_that_homes_files(self):
        ready = self.tmp / 'ready'
        release = self.tmp / 'release'
        env = self.env(BRZA_FAKE_BEHAVIOR='hold', BRZA_FAKE_READY=str(ready), BRZA_FAKE_RELEASE=str(release))
        env['BRZA_BIN'] = str(ROOT / 'bin')
        env['BRZA_CLIENT_BIN'] = str(ROOT / 'packages' / 'client' / 'bin')
        env['BRZA_TEST_LOG'] = str(self.log)
        env['BRZA_TEST_WORKSPACE'] = str(self.tmp / 'workspace')
        proc = subprocess.Popen(
            [sys.executable, '-c', HOLDING_TURN],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        def stop():
            release.write_text('go')
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        self.addCleanup(stop)
        deadline = time.time() + 15
        while time.time() < deadline and not ready.is_file():
            if proc.poll() is not None:
                self.fail(proc.stderr.read())
            time.sleep(0.05)
        self.assertTrue(ready.is_file())
        holder = Path(env['HOME']) / '.local' / 'share' / 'brza' / 'cloud-runtime' / 'p7'
        state = holder / '.config' / 'cursor' / 'session-state'
        repo = holder / 'repo.json'
        self.assertEqual(state.read_text(), 'held-state')
        self.assertEqual(repo.read_text(), 'held-repo')
        other = cloud_runtime.CloudRuntime(
            env=self.env(), log_path=str(self.tmp / 'other.jsonl'), timeout_s=2, keep_home=True)
        other.open(self.spec(persona='revisor', mode='ask'))
        self.assertEqual(state.read_text(), 'held-state')
        self.assertEqual(repo.read_text(), 'held-repo')
        self.assertTrue(state.is_file())
        self.assertTrue(repo.is_file())
        other.close()
        release.write_text('go')
        stdout, stderr = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 0, stderr)
        self.assertNotIn(SECRET, stdout + stderr)

    def test_three_processes_never_hold_the_lock_together(self):
        home = self.tmp / 'real-home' / '.local' / 'share' / 'brza' / 'cloud-runtime' / 'p7'
        home.mkdir(parents=True)
        counter = self.tmp / 'counter'
        witness = self.tmp / 'witness'
        counter.write_text('0')
        witness.write_text('')
        env = {
            'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
            'HOME': str(self.tmp / 'real-home'),
            'BRZA_BIN': str(ROOT / 'bin'),
            'BRZA_CLIENT_BIN': str(ROOT / 'packages' / 'client' / 'bin'),
        }
        procs = []
        for _ in range(3):
            procs.append(subprocess.Popen(
                [sys.executable, '-c', LOCK_WORKER, str(home), str(counter), str(witness)],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        outputs = []
        for proc in procs:
            stdout, stderr = proc.communicate(timeout=15)
            outputs.append((proc.returncode, stderr))
        for code, stderr in outputs:
            self.assertEqual(code, 0, stderr)
        self.assertEqual(counter.read_text(), '3')
        self.assertEqual(witness.read_text(), '')
        lock = Path(cloud_runtime._lock_path(str(home)))
        self.assertTrue(lock.is_file())
        self.assertFalse(str(lock).startswith(str(home) + os.sep))

    def test_send_refuses_when_the_chat_store_is_gone_and_clears_the_id(self):
        runtime = self.runtime_for(keep_home=True)
        opened = runtime.open(self.spec())
        home = Path(runtime._home_for('p7'))
        shutil.rmtree(home / '.config' / 'cursor' / 'chats')
        before = (self.tmp / 'capture.json').read_text(encoding='utf-8')
        with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
            runtime.send(opened.session_id, 'de novo')
        message = str(caught.exception)
        self.assertEqual(message, cloud_runtime.SESSION_EXPIRED)
        self.assertNotIn('\n', message)
        self.assertEqual((self.tmp / 'capture.json').read_text(encoding='utf-8'), before)
        self.assertNotIn('--resume', self.capture()['argv'])
        meta = json.loads((home / 'persona.json').read_text(encoding='utf-8'))
        self.assertNotIn('session_id', meta)
        self.assertEqual(meta['persona'], 'p7')
        self.assertEqual(meta['model'], MODEL)
        self.assertEqual(meta['workspace'], str(self.tmp / 'workspace'))

    def test_send_refuses_after_another_persona_drops_the_expired_store(self):
        first = self.runtime_for(keep_home=True, orphan_ttl_s=3600)
        opened = first.open(self.spec())
        home = Path(first._home_for('p7'))
        self.age_files(home, time.time() - 7200)
        self.assertTrue((home / 'persona.json').is_file())
        second = cloud_runtime.CloudRuntime(
            env=self.env(), log_path=str(self.tmp / 'other.jsonl'), timeout_s=2,
            keep_home=True, orphan_ttl_s=3600)
        second.open(self.spec(persona='outra'))
        store = home / '.config' / 'cursor' / 'chats'
        self.assertFalse(store.exists())
        meta = json.loads((home / 'persona.json').read_text(encoding='utf-8'))
        self.assertEqual(meta['session_id'], opened.session_id)
        self.assertEqual(meta['persona'], 'p7')
        before = (self.tmp / 'capture.json').read_text(encoding='utf-8')
        saved = {key: os.environ.get(key) for key in (
            'HOME', 'PATH', 'BRZA_FAKE_CAPTURE', 'BRZA_FAKE_BEHAVIOR', 'BRZA_FAKE_SESSION',
            'BRZA_CURSOR_API_KEY', 'BRZA_CLOUD_ORPHAN_TTL', 'CURSOR_API_KEY')}
        err = io.StringIO()
        try:
            os.environ.update(self.env())
            os.environ.pop('CURSOR_API_KEY', None)
            os.environ['BRZA_CLOUD_ORPHAN_TTL'] = '3600'
            with redirect_stderr(err):
                code = cloud_runtime.main(['send', '--session', opened.session_id, '--prompt', 'de novo'])
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        text = err.getvalue().strip()
        self.assertNotEqual(code, 0)
        self.assertNotIn('\n', text)
        self.assertIn(cloud_runtime.SESSION_EXPIRED, text)
        self.assertNotIn('Traceback', text)
        self.assertEqual((self.tmp / 'capture.json').read_text(encoding='utf-8'), before)
        meta = json.loads((home / 'persona.json').read_text(encoding='utf-8'))
        self.assertNotIn('session_id', meta)
        self.assertEqual(meta['persona'], 'p7')
        self.assertEqual(meta['model'], MODEL)
        second.close()

    def test_send_rechecks_the_store_after_the_lock_and_does_not_spawn(self):
        runtime = self.runtime_for(keep_home=True)
        opened = runtime.open(self.spec())
        home = Path(runtime._home_for('p7'))
        chats = home / '.config' / 'cursor' / 'chats'
        self.assertTrue(chats.is_dir())
        before = (self.tmp / 'capture.json').read_text(encoding='utf-8')
        real = runtime._acquire_home_lock

        def drop_then_lock(path):
            shutil.rmtree(chats)
            real(path)

        runtime._acquire_home_lock = drop_then_lock
        try:
            with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
                runtime.send(opened.session_id, 'de novo')
        finally:
            runtime._acquire_home_lock = real
        message = str(caught.exception)
        self.assertEqual(message, cloud_runtime.SESSION_EXPIRED)
        self.assertNotIn('\n', message)
        self.assertEqual((self.tmp / 'capture.json').read_text(encoding='utf-8'), before)
        self.assertNotIn('--resume', self.capture()['argv'])
        meta = json.loads((home / 'persona.json').read_text(encoding='utf-8'))
        self.assertNotIn('session_id', meta)
        self.assertEqual(meta['persona'], 'p7')
        self.assertEqual(meta['model'], MODEL)

    def test_send_refuses_an_unreadable_chat_root_and_keeps_the_id(self):
        runtime = self.runtime_for(keep_home=True)
        opened = runtime.open(self.spec())
        home = Path(runtime._home_for('p7'))
        chats = home / '.config' / 'cursor' / 'chats'
        self.addCleanup(lambda: os.chmod(chats, 0o700))
        os.chmod(chats, 0)
        before = (self.tmp / 'capture.json').read_text(encoding='utf-8')
        try:
            with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
                runtime.send(opened.session_id, 'de novo')
        finally:
            os.chmod(chats, 0o700)
        message = str(caught.exception)
        self.assertEqual(message, cloud_runtime.CHAT_UNREADABLE)
        self.assertNotIn('\n', message)
        self.assertNotIn(cloud_runtime.SESSION_EXPIRED, message)
        self.assertEqual((self.tmp / 'capture.json').read_text(encoding='utf-8'), before)
        self.assertNotIn('--resume', self.capture()['argv'])
        meta = json.loads((home / 'persona.json').read_text(encoding='utf-8'))
        self.assertEqual(meta['session_id'], opened.session_id)
        self.assertEqual(meta['persona'], 'p7')
        self.assertEqual(meta['model'], MODEL)

    def test_send_keeps_the_id_when_a_parent_cannot_be_searched(self):
        runtime = self.runtime_for(keep_home=True)
        opened = runtime.open(self.spec())
        home = Path(runtime._home_for('p7'))
        chats = home / '.config' / 'cursor' / 'chats'
        bucket = next(path for path in chats.iterdir() if path.is_dir())
        cases = (
            ('bucket', bucket, 0),
            ('cursor', home / '.config' / 'cursor', 0),
            ('config', home / '.config', 0),
            ('chats-read', chats, 0o400),
        )
        before = (self.tmp / 'capture.json').read_text(encoding='utf-8')
        persona = home / 'persona.json'
        for name, path, mode in cases:
            with self.subTest(case=name):
                meta = json.loads(persona.read_text(encoding='utf-8'))
                meta['session_id'] = opened.session_id
                persona.write_text(json.dumps(meta), encoding='utf-8')
                os.chmod(persona, 0o600)
                runtime._sessions[opened.session_id] = dict(meta)
                saved = path.stat().st_mode & 0o777
                os.chmod(path, mode)
                try:
                    with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
                        runtime.send(opened.session_id, 'de novo')
                finally:
                    os.chmod(path, saved)
                message = str(caught.exception)
                self.assertEqual(message, cloud_runtime.CHAT_UNREADABLE)
                self.assertNotIn('\n', message)
                self.assertNotIn(cloud_runtime.SESSION_EXPIRED, message)
                self.assertEqual((self.tmp / 'capture.json').read_text(encoding='utf-8'), before)
                meta = json.loads((home / 'persona.json').read_text(encoding='utf-8'))
                self.assertEqual(meta['session_id'], opened.session_id)
                self.assertEqual(meta['persona'], 'p7')

    def test_is_real_dir_treats_only_absence_as_missing(self):
        for code in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            with self.subTest(code=code):
                with patch('cloud_runtime.os.lstat', side_effect=OSError(code, 'ausente')):
                    self.assertFalse(cloud_runtime._is_real_dir(str(self.tmp / 'ausente')))
        for code in (errno.EACCES, errno.EIO):
            with self.subTest(code=code):
                with patch('cloud_runtime.os.lstat', side_effect=OSError(code, 'leitura')):
                    with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
                        cloud_runtime._is_real_dir(str(self.tmp / 'leitura'))
                    message = str(caught.exception)
                    self.assertEqual(message, cloud_runtime.CHAT_UNREADABLE)
                    self.assertNotIn('\n', message)

    def test_close_leaves_the_turn_files_until_the_other_process_releases(self):
        ready = self.tmp / 'ready'
        release = self.tmp / 'release'
        env = self.env(BRZA_FAKE_BEHAVIOR='hold', BRZA_FAKE_READY=str(ready), BRZA_FAKE_RELEASE=str(release))
        env['BRZA_BIN'] = str(ROOT / 'bin')
        env['BRZA_CLIENT_BIN'] = str(ROOT / 'packages' / 'client' / 'bin')
        env['BRZA_TEST_LOG'] = str(self.log)
        env['BRZA_TEST_WORKSPACE'] = str(self.tmp / 'workspace')
        holder = subprocess.Popen(
            [sys.executable, '-c', HOLDING_TURN],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        closer = None

        def stop():
            release.write_text('go')
            for proc in (closer, holder):
                if proc is not None and proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
        self.addCleanup(stop)
        deadline = time.time() + 15
        while time.time() < deadline and not ready.is_file():
            if holder.poll() is not None:
                self.fail(holder.stderr.read())
            time.sleep(0.05)
        self.assertTrue(ready.is_file())
        home = Path(env['HOME']) / '.local' / 'share' / 'brza' / 'cloud-runtime' / 'p7'
        state = home / '.config' / 'cursor' / 'session-state'
        repo = home / 'repo.json'
        closer = subprocess.Popen(
            [sys.executable, '-c', CLOSING_TURN],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding='utf-8')
        deadline = time.time() + 1.5
        while time.time() < deadline and closer.poll() is None:
            time.sleep(0.05)
        self.assertIsNone(closer.poll())
        self.assertEqual(state.read_text(encoding='utf-8'), 'held-state')
        self.assertEqual(repo.read_text(encoding='utf-8'), 'held-repo')
        release.write_text('go')
        stdout, stderr = closer.communicate(timeout=15)
        self.assertEqual(closer.returncode, 0, stderr)
        self.assertFalse(state.exists())
        self.assertFalse(repo.exists())
        self.assertTrue((home / 'persona.json').is_file())
        holder.communicate(timeout=15)

    def test_close_refuses_when_this_process_already_holds_the_lock(self):
        runtime = self.runtime_for(keep_home=True)
        home = Path(runtime._home_for('p7'))
        home.mkdir(parents=True, exist_ok=True)
        (home / 'persona.json').write_text(json.dumps({
            'session_id': 'sess-p7', 'persona': 'p7', 'model': MODEL,
            'workspace': str(self.tmp / 'workspace'),
        }), encoding='utf-8')
        state = home / '.config' / 'cursor' / 'session-state'
        state.parent.mkdir(parents=True)
        state.write_text('held-state', encoding='utf-8')
        repo = home / 'repo.json'
        repo.write_text('held-repo', encoding='utf-8')
        runtime._homes['p7'] = str(home)
        runtime._sessions['sess-p7'] = {'session_id': 'sess-p7', 'persona': 'p7'}
        runtime._acquire_home_lock(str(home))
        second = cloud_runtime.CloudRuntime(
            env=self.env(), log_path=str(self.tmp / 'other.jsonl'), timeout_s=2, keep_home=True)
        second._homes['p7'] = str(home)
        second._sessions['sess-p7'] = {'session_id': 'sess-p7', 'persona': 'p7'}
        box = {}

        def attempt():
            try:
                second.close()
            except cloud_runtime.CloudTurnError as exc:
                box['error'] = exc
        thread = threading.Thread(target=attempt)
        thread.start()
        thread.join(2)
        if thread.is_alive():
            runtime._release_home_lock(str(home))
            thread.join(3)
            self.fail('close esperou o lock deste processo')
        self.assertIn('error', box)
        self.assertIn(cloud_runtime.LOCK_IN_USE, str(box['error']))
        self.assertNotIn('\n', str(box['error']))
        self.assertEqual(state.read_text(encoding='utf-8'), 'held-state')
        self.assertEqual(repo.read_text(encoding='utf-8'), 'held-repo')
        self.assertNotIn(os.path.normpath(home), second._owned_locks)

    def test_lock_dir_refuses_a_loose_mode_a_symlink_and_a_followed_lock(self):
        runtime = self.runtime_for(keep_home=True)
        home = runtime._home_for('p7')
        os.makedirs(home, exist_ok=True)
        lock_dir = Path(cloud_runtime._lock_path(home)).parent

        def reset():
            for key, fd in list(cloud_runtime._PROCESS_LOCKS.items()):
                cloud_runtime._PROCESS_LOCKS.pop(key, None)
                cloud_runtime._release_fd(fd)
            runtime._owned_locks.clear()
            if lock_dir.is_symlink():
                lock_dir.unlink()
            elif lock_dir.exists():
                os.chmod(lock_dir, 0o700)
                shutil.rmtree(lock_dir)

        self.addCleanup(reset)
        with self.subTest(case='loose'):
            reset()
            lock_dir.mkdir(parents=True)
            os.chmod(lock_dir, 0o755)
            with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
                runtime._acquire_home_lock(home)
            self.assertEqual(str(caught.exception), cloud_runtime.LOCK_DIR_REFUSED)
            self.assertEqual(lock_dir.stat().st_mode & 0o777, 0o755)
            self.assertNotIn(os.path.normpath(home), cloud_runtime._PROCESS_LOCKS)
        with self.subTest(case='symlink-dir'):
            reset()
            target = self.tmp / 'lock-target'
            target.mkdir()
            lock_dir.symlink_to(target)
            with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
                runtime._acquire_home_lock(home)
            self.assertEqual(str(caught.exception), cloud_runtime.LOCK_DIR_REFUSED)
            self.assertEqual(list(target.iterdir()), [])
            self.assertNotIn(os.path.normpath(home), cloud_runtime._PROCESS_LOCKS)
        with self.subTest(case='symlink-dir-tight'):
            reset()
            target = self.tmp / 'lock-target-tight'
            target.mkdir()
            os.chmod(target, 0o700)
            lock_dir.symlink_to(target)
            with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
                runtime._acquire_home_lock(home)
            self.assertEqual(str(caught.exception), cloud_runtime.LOCK_DIR_REFUSED)
            self.assertEqual(target.stat().st_mode & 0o777, 0o700)
            self.assertEqual(list(target.iterdir()), [])
            self.assertNotIn(os.path.normpath(home), cloud_runtime._PROCESS_LOCKS)
        with self.subTest(case='symlink-file'):
            reset()
            lock_dir.mkdir(parents=True)
            os.chmod(lock_dir, 0o700)
            outside = self.tmp / 'outside-lock'
            outside.write_text('fora', encoding='utf-8')
            Path(cloud_runtime._lock_path(home)).symlink_to(outside)
            with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
                runtime._acquire_home_lock(home)
            self.assertEqual(str(caught.exception), cloud_runtime.LOCK_IN_USE)
            self.assertEqual(outside.read_text(encoding='utf-8'), 'fora')
            self.assertNotIn(os.path.normpath(home), cloud_runtime._PROCESS_LOCKS)
            fd = os.open(outside, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        with self.subTest(case='orphan-loose'):
            reset()
            orphan = Path(home).parent / 'orphan'
            store = self.plant_config_chat(orphan, 'sess-orphan', 'fica')
            (orphan / 'persona.json').write_text(json.dumps({
                'session_id': 'sess-orphan', 'persona': 'orphan',
            }), encoding='utf-8')
            lock_dir.mkdir(parents=True)
            os.chmod(lock_dir, 0o755)
            with self.assertRaises(cloud_runtime.CloudTurnError) as caught:
                cloud_runtime._drop_orphan_chat_stores(runtime, None, '', [False, False])
            self.assertEqual(str(caught.exception), cloud_runtime.LOCK_DIR_REFUSED)
            self.assertTrue(store.is_file())
            self.assertEqual(lock_dir.stat().st_mode & 0o777, 0o755)
        with self.subTest(case='orphan-busy'):
            reset()
            orphan = Path(home).parent / 'busy'
            store = self.plant_config_chat(orphan, 'sess-busy', 'segura')
            (orphan / 'persona.json').write_text(json.dumps({
                'session_id': 'sess-busy', 'persona': 'busy',
            }), encoding='utf-8')
            self.age_files(orphan, time.time() - 7200)
            fd = cloud_runtime._open_lock_fd(cloud_runtime._lock_path(str(orphan)))
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                cloud_runtime._drop_orphan_chat_stores(runtime, None, '', [False, False])
                self.assertTrue(store.is_file())
                self.assertEqual(store.read_text(encoding='utf-8'), 'segura')
            finally:
                cloud_runtime._release_fd(fd)


HOLDING_TURN = r'''
import os, sys
sys.path.insert(0, os.environ["BRZA_BIN"])
sys.path.insert(0, os.environ["BRZA_CLIENT_BIN"])
import cloud_runtime
runtime = cloud_runtime.CloudRuntime(
    env=os.environ.copy(), timeout_s=30, keep_home=True, log_path=os.environ["BRZA_TEST_LOG"])
try:
    runtime.open({
        "persona": "p7",
        "model": "grok-4.7-low",
        "workspace": os.environ["BRZA_TEST_WORKSPACE"],
        "mode": "agent",
        "prompt": "segura",
    })
finally:
    try:
        runtime.close()
    except cloud_runtime.CloudTurnError:
        pass
'''

LOCK_WORKER = r'''
import os, sys, time
from pathlib import Path
sys.path.insert(0, os.environ["BRZA_BIN"])
sys.path.insert(0, os.environ["BRZA_CLIENT_BIN"])
import cloud_runtime
home, counter_path, witness_path = sys.argv[1:]
counter = Path(counter_path)
witness = Path(witness_path)
runtime = cloud_runtime.CloudRuntime(env=dict(os.environ), timeout_s=2, log_path=None)
runtime._acquire_home_lock(home)
try:
    holder = witness.read_text().strip()
    if holder:
        counter.write_text("overlap")
    else:
        witness.write_text(str(os.getpid()))
        time.sleep(0.2)
        if witness.read_text().strip() != str(os.getpid()):
            counter.write_text("stolen")
        else:
            witness.write_text("")
            value = int(counter.read_text() or "0")
            counter.write_text(str(value + 1))
finally:
    runtime._release_home_lock(home)
'''


CLOSING_TURN = r'''
import os, sys
sys.path.insert(0, os.environ["BRZA_BIN"])
sys.path.insert(0, os.environ["BRZA_CLIENT_BIN"])
import cloud_runtime
sys.exit(cloud_runtime.main(["close"]))
'''


ORPHAN_TTL_MAX = 7 * 24 * 60 * 60


if __name__ == '__main__':
    unittest.main()
