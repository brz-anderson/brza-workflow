"""CloudRuntime: `list` e `read` da run, e o turno `open`/`send` pelo CLI `agent`.

`open` e `send` entram no conjunto só quando há chave
(`CURSOR_API_KEY` ou `BRZA_CURSOR_API_KEY`) e o binário `agent`. Sem um dos dois, a
chamada falha por `require_capability` e nomeia o runtime e a capacidade.

`open(spec)` faz o primeiro `agent -p`, sem `--resume` e sem `create-chat`. O id é o
`session_id` do JSON. `send(session_id, prompt)` acrescenta `--resume` e relê modelo,
modo, persona e workspace do `persona.json` no home da persona.

A chave vai só no filho, como `CURSOR_API_KEY`. O scrub cobre o home da persona e os
arquivos do workspace criados ou modificados no turno. O HOME pai não é tocado.
Entre turnos, `keep_home` deixa só o `persona.json`, os symlinks de cache e o
diretório da sessão ativa, em `.config/cursor/chats` e em
`.cursor/projects/*/agent-transcripts`. `close(final=True)` deixa só o `persona.json`.
`keep_home` falso apaga o home. Arquivo que ficar fora dessa lista recusa o turno. No
`open` e no `close`, a mesma lista vale para a persona órfã, e só com `LOCK_EX` sem
espera. Se o lock não vier, esse home fica intocado. Sem lock, o store sai pelo mtime.
O TTL fica entre 1 h e 7 d (`BRZA_CLOUD_ORPHAN_TTL`, em segundos); valor inválido ou
fora da faixa recusa numa linha. mtime no futuro conta como expirado. Sobra na órfã
vira uma linha e o turno da outra persona segue. O `send` só usa o id ativo se o
diretório `.config/cursor/chats/*/<id>` existe. A conferência se repete com o lock
já seguro, antes de subir o agent. Sem o diretório, o id sai do `persona.json`.
Sem leitura, o id fica e o turno é recusado. O lock mora fora do home, num diretório `0700` que não é
symlink, e não é apagado. Arquivo de estado da CLI é lido pelo conteúdo antes da
limpeza: a chave, ou
leitura que falha, recusa o turno, e o arquivo sai quando a remoção dá. Chat,
`auth.json` ou a chave que continuar no home também recusa. Depois do turno, diretório
fica `0700` e arquivo `0600`.
"""

import argparse
import errno
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    import fcntl
except ImportError:  # sem flock, a órfã não é limpa
    fcntl = None

from agent_runtime import ABSENT, MissingCapability, SessionRecord, absent_metric, require_capability
from brza_runtime import BrzaError

RUNTIME_NAME = 'cloud'
FORBIDDEN_FLAGS = ('--force', '--yolo', '--api-key')
TOKEN_FIELDS = (
    ('inputTokens', 'input'),
    ('outputTokens', 'output'),
    ('cacheReadTokens', 'cache_read'),
    ('cacheWriteTokens', 'cache_write'),
    ('reasoningTokens', 'reasoning'),
)
META_NAME = 'persona.json'
HOME_PARTS = ('.local', 'share', 'brza', 'cloud-runtime')
CACHE_NAME = 'cloud-runtime-cache'
READ_BLOCK = 65536
CLI_STATE_NAMES = frozenset({
    'session-state',
    'cli-config.json',
    'agent-cli-state.json',
    'ide_state.json',
})
LEFTOVER_CREDENTIAL = (
    'cloud: havia chat, auth.json ou arquivo com a chave no home da persona. '
    'O que deu para apagar saiu, e o turno foi recusado.')
CHAT_KEY_WARNING = 'cloud: o store do chat continha a chave e foi apagado.'
TRANSCRIPT_KEY_WARNING = 'cloud: o transcript continha a chave e foi apagado.'
OUTSIDE_ALLOWLIST = (
    'cloud: ficou arquivo fora da lista do home da persona. O turno foi recusado.')
ORPHAN_TTL_S = 24 * 60 * 60
ORPHAN_TTL_MIN_S = 60 * 60
ORPHAN_TTL_MAX_S = 7 * 24 * 60 * 60
ORPHAN_TTL_ERROR = (
    'cloud: BRZA_CLOUD_ORPHAN_TTL precisa ser um inteiro entre 1 hora e 7 dias.')
ORPHAN_LEFTOVER_WARNING = (
    'cloud: a persona órfã ficou com sobra no home. A limpeza seguiu.')
SESSION_EXPIRED = 'cloud: a sessão expirou ou foi fechada; abra uma nova.'
CHAT_UNREADABLE = 'cloud: não deu para ler o diretório do chat da sessão.'
LOCK_IN_USE = 'cloud: o home da persona já está em uso neste processo.'
LOCK_UNAVAILABLE = 'cloud: este sistema não trava o home da persona.'
LOCK_DIR_REFUSED = 'cloud: o diretório de locks da persona não está fechado.'
LOCK_NAME = '.persona.lock'
LOCK_DIR = 'cloud-runtime-locks'
_PROCESS_LOCKS = {}
CACHE_DIRS = (
    '.npm',
    '.bun',
    '.cache',
    os.path.join('.cursor', 'plugins'),
    os.path.join('.cursor', 'skills-cursor'),
    os.path.join('.local', 'share', 'cursor-agent'),
)


class CloudTurnError(BrzaError):
    """O CLI `agent` falhou, estourou o tempo ou devolveu erro. `returncode` sai 1."""

    def __init__(self, message):
        super().__init__(message)
        self.returncode = 1


class Turn:
    """O que `open` e `send` devolvem. `session_id` é o id do `--resume`."""

    def __init__(self, session_id, result, duration_ms, usage, measurement):
        self.session_id = session_id
        self.result = result
        self.duration_ms = duration_ms
        self.usage = usage
        self.measurement = measurement


class CloudRuntime:
    name = RUNTIME_NAME

    def __init__(self, env=None, log_path=None, timeout_s=180, keep_home=False, orphan_ttl_s=None):
        self.env = os.environ if env is None else env
        self.log_path = _default_log(self.env) if log_path is None else log_path
        self.timeout_s = timeout_s
        self.keep_home = keep_home
        self.orphan_ttl_s = _configured_ttl(self.env, orphan_ttl_s)
        self._homes = {}
        self._sessions = {}
        self._owned_locks = {}
        self.last_measurement = None

    def capabilities(self):
        declared = {'list', 'read'}
        if self._key() and self._binary():
            declared.update(('open', 'send'))
        return frozenset(declared)

    def list(self):
        require_capability(self, 'list')
        cid = (self.env.get('CURSOR_CONVERSATION_ID') or '').strip()
        if not cid:
            raise BrzaError('cloud: CURSOR_CONVERSATION_ID ausente; nada foi listado')
        return [SessionRecord(id=cid, source='cloud', agent='cursor', title=None, status='running',
                              started_at=None, metrics={'cost_usd': absent_metric(), 'tokens': absent_metric()})]

    def read(self, session_id=None):
        """O transcript ainda não está na máquina. O campo sai `ausente`, e nada é lido do Studio."""
        require_capability(self, 'read')
        cid = (self.env.get('CURSOR_CONVERSATION_ID') or '').strip()
        return {'id': session_id or cid or None, 'source': 'cloud', 'transcript': ABSENT}

    def usage(self, session_id):
        require_capability(self, 'usage')
        raise BrzaError('cloud: usage sem implementação')

    def open(self, spec):
        """Primeiro turno. `spec` traz persona, model, workspace, mode e prompt. Devolve `Turn`."""
        self._require_turn('open')
        if not isinstance(spec, dict):
            raise CloudTurnError('cloud: open recebe um spec com persona, model, workspace, mode e prompt.')
        missing = [name for name in ('persona', 'model', 'workspace', 'prompt') if not spec.get(name)]
        if missing:
            raise CloudTurnError('cloud: open sem ' + ', '.join(missing) + '.')
        return self._turn(capability='open', persona=spec['persona'], model=spec['model'],
                          workspace=spec['workspace'], mode=spec.get('mode') or 'agent',
                          session=None, prompt=spec['prompt'])

    def send(self, session_id, prompt):
        """Turno seguinte. O `session_id` do JSON do `open` vai em `--resume`.

        O diretório em `.config/cursor/chats` é conferido de novo com o lock já
        seguro, antes de subir o agent. Sem o diretório, o id sai do
        `persona.json`. Sem leitura, o id fica e o turno é recusado.
        """
        self._require_turn('send')
        if not isinstance(session_id, str) or not session_id:
            raise CloudTurnError('cloud: send precisa do session_id devolvido pelo open.')
        meta = self._meta_for(session_id)
        label = _safe_name(meta.get('persona'))
        home = self._homes.get(label) or self._home_for(meta['persona'])
        self._require_live_chat(home, session_id)
        return self._turn(capability='send', persona=meta['persona'], model=meta['model'],
                          workspace=meta['workspace'], mode=meta.get('mode') or 'agent',
                          session=session_id, prompt=prompt)

    def override_meta(self, session_id, model=None, mode=None):
        """Flags explícitas do CLI vencem o metadado e ficam gravadas para o próximo send."""
        meta = self._meta_for(session_id)
        if model:
            meta['model'] = model
        if mode:
            meta['mode'] = mode
        self._store_meta(meta)
        return meta

    def close(self, final=False):
        """Apaga o home da persona. Com `keep_home`, o que resta é a lista do turno.

        `final` deixa só o `persona.json`. A chave num arquivo de estado da CLI recusa
        o turno mesmo depois que o arquivo sai. Um home que não dá para resolver não
        impede a limpeza dos outros; as causas saem numa linha só, separadas por `; `.
        A órfã expirada sai aqui também. Sobra nela não recusa este home.
        """
        key = self._key()
        labels = list(self._homes)
        leftover = False
        stuck = False
        outside = False
        problems = []
        warned = [False, False]
        keep_caches = bool(self.keep_home and not final)
        try:
            _drop_orphan_chat_stores(self, None, key, warned)
            homes = []
            for label in labels:
                try:
                    homes.append(self._persona_path(_safe_name(label)))
                except CloudTurnError as exc:
                    problems.append(_redact(str(exc), key))
            for home in homes:
                if not os.path.isdir(home) or os.path.islink(home):
                    continue
                try:
                    self._acquire_home_lock(home)
                    keep = None if final or not self.keep_home else self._kept_session(home)
                    if _cli_state_holds_key(home, key):
                        leftover = True
                    if _chat_tree_holds_key(home, key):
                        _warn_chat_key(warned)
                    if _transcript_holds_key(home, key):
                        _warn_transcript(warned)
                    if key:
                        self._scrub_persona(home, key, refuse_protected=False)
                    _drop_persona_credentials(home, keep_session=keep, key=key, warned=warned)
                    _retain_home(home, keep, keep_caches=keep_caches, ignore_lock=False,
                                 key=key, warned=warned)
                    if not self.keep_home:
                        try:
                            shutil.rmtree(home)
                        except OSError:
                            if _credential_refused(home, key, keep_session=None):
                                leftover = True
                            else:
                                stuck = True
                            if _outside_allowlist(home, None, keep_caches=False, ignore_lock=False):
                                outside = True
                    else:
                        if _credential_refused(home, key, keep_session=keep):
                            leftover = True
                        if _outside_allowlist(home, None if final else keep,
                                              keep_caches=keep_caches, ignore_lock=False):
                            outside = True
                    self._release_home_lock(home)
                except CloudTurnError as exc:
                    problems.append(_redact(str(exc), key))
        finally:
            self._release_all_locks()
            self._homes.clear()
            self._sessions.clear()
        messages = []
        if leftover:
            messages.append(LEFTOVER_CREDENTIAL)
        if outside:
            messages.append(OUTSIDE_ALLOWLIST)
        if stuck:
            messages.append(
                'cloud: o home da persona não foi apagado. O turno foi recusado.')
        messages.extend(problems)
        if messages:
            raise CloudTurnError('; '.join(messages)) from None

    def _kept_session(self, home):
        home_real = os.path.realpath(home)
        for session_id, meta in self._sessions.items():
            persona = _safe_name(str(meta.get('persona') or ''))
            remembered = self._homes.get(persona)
            if remembered and os.path.realpath(remembered) == home_real and isinstance(session_id, str):
                return session_id
        return _persona_session(home)

    def _require_turn(self, capability):
        try:
            require_capability(self, capability)
        except MissingCapability:
            raise MissingCapability(self.name, capability, self._turn_hint()) from None

    def _turn_hint(self):
        missing = []
        if not self._key():
            missing.append('defina BRZA_CURSOR_API_KEY ou CURSOR_API_KEY no ambiente do processo')
        if not self._binary():
            missing.append(
                'instale o binário agent com `curl https://cursor.com/install -fsS | bash` '
                'e deixe `agent` no PATH')
        return ' '.join(missing) + '.' if missing else ''

    def _key(self):
        for name in ('CURSOR_API_KEY', 'BRZA_CURSOR_API_KEY'):
            value = self.env.get(name)
            if isinstance(value, str) and value.strip():
                return value
        return None

    def _binary(self):
        return shutil.which('agent', path=self.env.get('PATH'))

    def _parent_home(self):
        return self.env.get('HOME') or os.path.expanduser('~')

    def _persona_path(self, label):
        """O home só existe em `cloud-runtime/<rótulo>`. A checagem vem antes de criar ou apagar."""
        current = self._parent_home()
        for part in (*HOME_PARTS, label):
            current = os.path.join(current, part)
            if os.path.islink(current):
                raise CloudTurnError(
                    f'cloud: {current} é um symlink. O home da persona não segue link a partir de .local.')
        resolved = os.path.realpath(current)
        if resolved != current or os.path.basename(resolved) != label:
            raise CloudTurnError(f'cloud: o home da persona tem de ser cloud-runtime/{label}.')
        return current

    def _home_for(self, persona):
        label = _safe_name(persona)
        home = self._persona_path(label)
        cached = self._homes.get(label)
        if cached and os.path.realpath(cached) != home:
            raise CloudTurnError(f'cloud: o home da persona tem de ser cloud-runtime/{label}.')
        if os.path.isdir(home) and not os.path.islink(home):
            self._homes[label] = home
            return home
        current = self._parent_home()
        for part in HOME_PARTS:
            current = os.path.join(current, part)
            if not os.path.isdir(current):
                os.mkdir(current, 0o700)
        os.mkdir(home, 0o700)
        os.chmod(home, 0o700)
        self._homes[label] = home
        return home

    def _shared_cache(self):
        path = os.path.join(self._parent_home(), '.local', 'share', 'brza', CACHE_NAME)
        if os.path.islink(path):
            raise CloudTurnError(f'cloud: {path} é um symlink. O cache compartilhado não segue link.')
        os.makedirs(path, mode=0o700, exist_ok=True)
        os.chmod(path, 0o700)
        return path

    def _share_caches(self, home):
        """A instalação e o cache do CLI ficam fora do home. A medição mostrou 1,2G contra um auth.json."""
        shared = self._shared_cache()
        install = os.path.join(self._parent_home(), '.local', 'share', 'cursor-agent')
        dest = os.path.join(home, '.local', 'share', 'cursor-agent')
        if os.path.isdir(install) and not os.path.islink(install) and not os.path.lexists(dest):
            os.makedirs(os.path.dirname(dest), mode=0o700, exist_ok=True)
            os.symlink(install, dest)
        os.makedirs(os.path.join(shared, 'xdg'), mode=0o700, exist_ok=True)

    def _relocate_caches(self, home):
        shared = self._shared_cache()
        for relative in CACHE_DIRS:
            source = os.path.join(home, relative)
            if not os.path.isdir(source) or os.path.islink(source):
                continue
            dest = os.path.join(shared, relative.replace(os.sep, '-'))
            if os.path.exists(dest):
                shutil.rmtree(source, ignore_errors=True)
            else:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.move(source, dest)
            if not os.path.lexists(source):
                os.makedirs(os.path.dirname(source), exist_ok=True)
                os.symlink(dest, source)

    def _child_env(self, key, home):
        env = dict(self.env)
        env.pop('BRZA_CURSOR_API_KEY', None)
        env['HOME'] = home
        env['XDG_CONFIG_HOME'] = os.path.join(home, '.config')
        env['XDG_CACHE_HOME'] = os.path.join(self._shared_cache(), 'xdg')
        env['XDG_DATA_HOME'] = os.path.join(home, '.local', 'share')
        env['npm_config_cache'] = os.path.join(self._shared_cache(), 'npm')
        env['BUN_INSTALL_CACHE_DIR'] = os.path.join(self._shared_cache(), 'bun')
        env['CURSOR_API_KEY'] = key
        return env

    def _argv(self, binary, model, workspace, mode, session, prompt):
        argv = [binary, '-p', '--output-format', 'json']
        if model:
            argv.extend(('--model', model))
        if workspace:
            argv.extend(('--workspace', os.path.abspath(workspace)))
        argv.append('--trust')
        if mode not in (None, '', 'agent'):
            argv.extend(('--mode', mode))
        if session:
            argv.extend(('--resume', session))
        found = [flag for flag in FORBIDDEN_FLAGS if flag in argv]
        if found:
            raise CloudTurnError('cloud: o argv do agent não leva ' + ', '.join(found) + '.')
        argv.append('--')
        argv.append(prompt)
        return argv

    def _turn(self, capability, persona, model, workspace, mode, session, prompt):
        if not isinstance(prompt, str) or not prompt:
            raise CloudTurnError('cloud: o turno precisa de um prompt.')
        key = self._key()
        binary = self._binary()
        home = self._home_for(persona)
        self._share_caches(home)
        owned_before = os.path.normpath(home) in self._owned_locks
        self._acquire_home_lock(home)
        try:
            return self._finish_turn(
                capability, persona, model, workspace, mode, session, prompt, key, binary, home)
        finally:
            if not owned_before:
                self._release_home_lock(home)

    def _finish_turn(self, capability, persona, model, workspace, mode, session, prompt, key, binary, home):
        warned = [False, False]
        state_holds_key = _cli_state_holds_key(home, key)
        if session is None:
            _drop_orphan_chat_stores(self, home, key, warned)
        if _chat_tree_holds_key(home, key):
            _warn_chat_key(warned)
        if _transcript_holds_key(home, key):
            _warn_transcript(warned)
        self._scrub_persona(home, key, refuse_protected=True)
        _drop_persona_credentials(home, keep_session=session, key=key, warned=warned)
        _retain_home(home, session, keep_caches=True, ignore_lock=True, key=key, warned=warned)
        if state_holds_key:
            raise CloudTurnError(LEFTOVER_CREDENTIAL) from None
        _refuse_home(home, key, session, keep_caches=True, ignore_lock=True)
        before = _snapshot(workspace)
        cache_before = _snapshot(self._shared_cache())
        if session is not None:
            self._require_live_chat(home, session)
        argv = self._argv(binary, model, workspace, mode, session, prompt)
        env = self._child_env(key, home)
        started = time.monotonic()
        timed_out = False
        proc = None
        stdout, stderr, returncode = '', '', 1
        try:
            proc = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=env, text=True, encoding='utf-8', errors='replace', start_new_session=True)
            try:
                stdout, stderr = proc.communicate(timeout=self.timeout_s)
                returncode = proc.returncode
            except subprocess.TimeoutExpired:
                timed_out = True
                _reap(proc)
                stdout, stderr = proc.communicate()
                returncode = proc.returncode if proc.returncode is not None else 1
            except BaseException:
                _reap(proc)
                raise
            stdout = stdout or ''
            stderr = stderr or ''
        finally:
            _reap(proc)
            _close_pipes(proc)
            if _chat_tree_holds_key(home, key):
                _warn_chat_key(warned)
            self._scrub_persona(home, key, refuse_protected=False)
            self._scrub_workspace(workspace, key, before)
            self._scrub_owned(self._shared_cache(), key, cache_before)
            self._relocate_caches(home)
            _tighten(home)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        payload = _parse_payload(stdout)
        usage = payload.get('usage') if isinstance(payload, dict) else None
        session_id = payload.get('session_id') if isinstance(payload, dict) else None
        if not isinstance(session_id, str) or not session_id:
            session_id = None
        if isinstance(payload, dict) and 'duration_ms' in payload:
            duration = _number(payload.get('duration_ms'))
        else:
            duration = elapsed_ms
        is_error = _is_error(payload)
        measurement = self._record(
            capability=capability, persona=persona, model=model, session_id=session_id,
            duration_ms=duration, usage=usage, is_error=is_error or timed_out or returncode != 0, key=key)
        if timed_out:
            raise CloudTurnError(f'cloud: o agent excedeu o timeout de {self.timeout_s}s no {capability}.')
        if payload is None:
            detail = _redact((stderr or stdout or '').strip(), key)[:500]
            raise CloudTurnError(f'cloud: o agent não devolveu JSON. {detail}'.rstrip())
        if is_error or returncode != 0:
            detail = _redact(str(payload.get('result') or stderr or ''), key)[:500]
            why = 'is_error' if is_error else f'código {returncode}'
            raise CloudTurnError(f'cloud: o agent falhou no {capability} ({why}). {detail}'.rstrip())
        if session_id is None:
            raise CloudTurnError('cloud: o agent não devolveu session_id.')
        result = _redact(str(payload.get('result') or ''), key)
        meta = {
            'persona': persona, 'model': model, 'workspace': os.path.abspath(workspace),
            'mode': mode or 'agent', 'session_id': session_id,
        }
        self._store_meta(meta, home)
        _tighten(home)
        return Turn(session_id, result, duration, tokens_of(usage), measurement)

    def _record(self, capability, persona, model, session_id, duration_ms, usage, is_error, key):
        line = {
            'event': 'execution',
            'runtime': RUNTIME_NAME,
            'agent': 'cursor',
            'source': 'cli',
            'timestamp': datetime.now().astimezone().isoformat(timespec='seconds'),
            'capability': capability,
            'persona': _redact(str(persona), key),
            'model': model,
            'session_id': session_id,
            'duration_ms': duration_ms,
            'tokens': tokens_of(usage),
            'estimated_cost_usd': ABSENT,
            'is_error': is_error,
        }
        self.last_measurement = line
        if self.log_path:
            path = Path(self.log_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('a', encoding='utf-8') as handle:
                handle.write(json.dumps(line, ensure_ascii=False) + '\n')
        return line

    def _acquire_home_lock(self, home):
        """Segura o flock. Outra instância deste processo não segue sem ele.

        Voltar aqui deixaria esta chamada limpar o home que a outra ainda usa.
        Esperar no mesmo processo não solta: quem tem o lock só libera no close.
        """
        if fcntl is None:
            raise CloudTurnError(LOCK_UNAVAILABLE) from None
        key = os.path.normpath(home)
        if key in self._owned_locks:
            return
        if key in _PROCESS_LOCKS:
            raise CloudTurnError(LOCK_IN_USE) from None
        fd = _open_lock_fd(_lock_path(home))
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:
            os.close(fd)
            raise CloudTurnError(LOCK_IN_USE) from None
        _PROCESS_LOCKS[key] = fd
        self._owned_locks[key] = fd

    def _release_home_lock(self, home):
        if not home:
            return
        key = os.path.normpath(home)
        fd = self._owned_locks.pop(key, None)
        if fd is None:
            return
        if _PROCESS_LOCKS.get(key) is fd:
            _PROCESS_LOCKS.pop(key, None)
        _release_fd(fd)

    def _release_all_locks(self):
        for home in list(self._owned_locks):
            self._release_home_lock(home)

    def _meta_for(self, session_id):
        remembered = self._sessions.get(session_id)
        if remembered:
            return dict(remembered)
        for home in self._known_homes():
            path = os.path.join(home, META_NAME)
            if not os.path.isfile(path) or os.path.islink(path):
                continue
            try:
                meta = json.loads(Path(path).read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            if isinstance(meta, dict) and meta.get('session_id') == session_id:
                label = _safe_name(meta.get('persona'))
                self._homes[label] = home
                self._sessions[session_id] = meta
                return dict(meta)
        raise CloudTurnError(
            'cloud: send sem o metadado deste session_id. O close apaga o home da persona; '
            'use keep_home para um send de outro processo.')

    def _known_homes(self):
        homes = list(self._homes.values())
        root = os.path.join(self._parent_home(), *HOME_PARTS)
        if os.path.isdir(root) and not os.path.islink(root):
            for name in os.listdir(root):
                path = os.path.join(root, name)
                if os.path.isdir(path) and not os.path.islink(path) and path not in homes:
                    homes.append(path)
        return homes

    def _store_meta(self, meta, home=None):
        clean = {key: value for key, value in meta.items() if key != 'key'}
        self._sessions[clean['session_id']] = dict(clean)
        home = home or self._homes.get(_safe_name(clean.get('persona')))
        if not home:
            return
        path = os.path.join(home, META_NAME)
        Path(path).write_text(json.dumps(clean, ensure_ascii=False), encoding='utf-8')
        os.chmod(path, 0o600)

    def _require_live_chat(self, home, session_id):
        """Ausente, o id sai. Ilegível, o id fica e o turno para."""
        if _chat_store_exists(home, session_id):
            return
        self._forget_session(home, session_id)
        raise CloudTurnError(SESSION_EXPIRED) from None

    def _forget_session(self, home, session_id):
        """Tira o id ativo. Os outros campos do `persona.json` ficam."""
        self._sessions.pop(session_id, None)
        path = os.path.join(home, META_NAME)
        if os.path.islink(path) or not os.path.isfile(path):
            return
        try:
            meta = json.loads(Path(path).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return
        if not isinstance(meta, dict) or meta.get('session_id') != session_id:
            return
        meta.pop('session_id', None)
        Path(path).write_text(json.dumps(meta, ensure_ascii=False), encoding='utf-8')
        os.chmod(path, 0o600)

    def _protected(self, path, workspace):
        parent = _real(self._parent_home())
        target = _real(path)
        allowed = [_real(home) for home in self._homes.values()]
        allowed.append(_real(self._shared_cache()))
        if workspace:
            allowed.append(_real(workspace))
        if any(target == root or target.startswith(root + os.sep) for root in allowed if root):
            return False
        return bool(parent) and (target == parent or target.startswith(parent + os.sep))

    def _scrub_persona(self, home, key, refuse_protected):
        if not key or not home:
            return
        _scrub_tree(home, key, self, workspace=None, refuse_protected=refuse_protected,
                    touched=None)

    def _scrub_workspace(self, workspace, key, before):
        if not key or not workspace:
            return
        _scrub_tree(workspace, key, self, workspace=workspace, refuse_protected=False,
                    touched=lambda path: _touched(path, before))

    def _scrub_owned(self, root, key, before):
        if not key or not root:
            return
        _scrub_tree(root, key, self, workspace=root, refuse_protected=False,
                    touched=lambda path: _touched(path, before))


def open_argv(model=None, workspace=None, chat_id=None, mode=None):
    """O argv que o dry-run imprime. Sem `--force` e sem `create-chat`.

    Sem `chat_id`, é o primeiro turno: o processo imprime um JSON e o id é o `session_id`.
    Com `chat_id`, o turno seguinte acrescenta `--resume`. `--mode` só quando não é `agent`,
    como no argv que o turno executa.
    """
    argv = ['agent', '-p', '--output-format', 'json', '--model', model or '<id>',
            '--workspace', str(workspace) if workspace else '<dir>', '--trust']
    if mode not in (None, '', 'agent'):
        argv += ['--mode', mode]
    if chat_id:
        argv += ['--resume', chat_id]
    return argv


def _safe_name(name):
    cleaned = re.sub(r'[^A-Za-z0-9_.-]+', '-', str(name if name is not None else '')).strip('-')[:40]
    pieces = [piece for piece in cleaned.split('-') if piece]
    if cleaned in ('', '.', '..') or any(piece in ('.', '..') for piece in pieces):
        raise CloudTurnError('cloud: o nome da persona não pode ser vazio, . ou ..')
    return cleaned


def _default_log(env):
    root = env.get('BRZA_WORKSPACE')
    if not root:
        return None
    return os.path.join(root, '.measurements', 'measurements.jsonl')


def _redact(text, key):
    if not text or not key:
        return text or ''
    return str(text).replace(key, '[redacted]')


def _number(value):
    """Inteiro medido, inclusive 0. Float integral vira int. O resto sai ausente."""
    if isinstance(value, bool):
        return ABSENT
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        return ABSENT
    return ABSENT


def tokens_of(usage):
    usage = usage if isinstance(usage, dict) else {}
    return {name: _number(usage.get(raw)) if raw in usage else ABSENT for raw, name in TOKEN_FIELDS}


def _is_error(payload):
    if not isinstance(payload, dict) or 'is_error' not in payload:
        return False
    flag = payload.get('is_error')
    if isinstance(flag, bool):
        return flag
    return True


def _real(path):
    try:
        return os.path.realpath(path)
    except OSError:
        return os.path.abspath(path)


def _regular(path):
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _snapshot(root):
    found = {}
    if not root or not os.path.isdir(root) or os.path.islink(root):
        return found
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if not os.path.islink(os.path.join(dirpath, name))]
        for name in filenames:
            path = os.path.join(dirpath, name)
            try:
                st = os.lstat(path)
            except OSError:
                continue
            found[path] = (st.st_mtime_ns, st.st_size, st.st_mode)
    return found


def _touched(path, before):
    try:
        st = os.lstat(path)
    except OSError:
        return False
    previous = before.get(path)
    if previous is None:
        return True
    return (st.st_mtime_ns, st.st_size) != previous[:2]


def _scrub_tree(root, key, runtime, workspace, refuse_protected, touched):
    if not root or not os.path.isdir(root) or os.path.islink(root):
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if not os.path.islink(os.path.join(dirpath, name))]
        for name in filenames:
            path = os.path.join(dirpath, name)
            if touched is not None and not touched(path):
                continue
            _scrub_path(path, key, runtime, workspace, refuse_protected)


def _scrub_path(path, key, runtime, workspace, refuse_protected):
    try:
        st = os.lstat(path)
    except OSError:
        return
    if stat.S_ISLNK(st.st_mode):
        _scrub_link(path, key, runtime, workspace, refuse_protected)
        return
    if not stat.S_ISREG(st.st_mode):
        return
    if _contains_key(path, key):
        _remove(path)


def _scrub_link(path, key, runtime, workspace, refuse_protected):
    try:
        target = os.path.realpath(path)
    except OSError:
        _remove(path)
        return
    if not _contains_key(target, key):
        return
    if runtime._protected(target, workspace):
        if refuse_protected:
            raise CloudTurnError(
                'cloud: o arquivo da chave é um link para o HOME pai. O turno foi recusado e o alvo ficou intacto.')
        return
    if _regular(target):
        _remove(target)
    _remove(path)


def _contains_key(path, key, unreadable=False):
    if not _regular(path) or not key:
        return False
    needle = key.encode('utf-8')
    try:
        with open(path, 'rb') as handle:
            overlap = b''
            while True:
                chunk = handle.read(READ_BLOCK)
                if not chunk:
                    return False
                window = overlap + chunk
                if needle in window:
                    return True
                overlap = window[1 - len(needle):] if len(needle) > 1 else b''
    except OSError:
        return unreadable


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _config_chats(home):
    return os.path.join(home, '.config', 'cursor', 'chats')


def _is_real_dir(path):
    """Diretório real, sem seguir link.

    ENOENT, ENOTDIR e ELOOP contam como ausência. Outro erro de leitura recusa.
    """
    try:
        info = os.lstat(path)
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            return False
        raise CloudTurnError(CHAT_UNREADABLE) from None
    return stat.S_ISDIR(info.st_mode)


def _chat_store_exists(home, session_id):
    """O store ativo é `.config/cursor/chats/<bucket>/<session_id>`, sem seguir link.

    Diretório ausente devolve falso. Falha de leitura sobe `CloudTurnError`.
    """
    if not isinstance(session_id, str) or session_id in ('', '.', '..'):
        return False
    if os.sep in session_id or (os.altsep and os.altsep in session_id):
        return False
    root = _config_chats(home)
    if not _is_real_dir(root):
        return False
    try:
        names = os.listdir(root)
    except FileNotFoundError:
        return False
    except OSError:
        raise CloudTurnError(CHAT_UNREADABLE) from None
    for name in names:
        bucket = os.path.join(root, name)
        if _is_real_dir(bucket) and _is_real_dir(os.path.join(bucket, session_id)):
            return True
    return False


def _warn_chat_key(warned):
    if warned[0]:
        return
    warned[0] = True
    print(CHAT_KEY_WARNING, file=sys.stderr)


def _remove_tree(path):
    if not os.path.lexists(path):
        return
    if os.path.islink(path) or not os.path.isdir(path):
        _remove(path)
        return
    shutil.rmtree(path, ignore_errors=True)


def _bytes_hold_key(path, key):
    if not key or not path or not os.path.lexists(path) or os.path.islink(path):
        return False
    if os.path.isdir(path):
        try:
            names = os.listdir(path)
        except OSError:
            return False
        return any(_bytes_hold_key(os.path.join(path, name), key) for name in names)
    return _contains_key(path, key)


def _chat_tree_holds_key(home, key):
    return _bytes_hold_key(_config_chats(home), key) or _bytes_hold_key(
        os.path.join(home, '.cursor', 'chats'), key)


def _dir_keeps_session(path, keep_session):
    if os.path.basename(path) == keep_session:
        return True
    if os.path.islink(path) or not os.path.isdir(path):
        return False
    try:
        names = os.listdir(path)
    except OSError:
        return False
    for name in names:
        child = os.path.join(path, name)
        if os.path.isdir(child) and not os.path.islink(child) and _dir_keeps_session(child, keep_session):
            return True
    return False


def _prune_chats(directory, keep_session, key, warned):
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        path = os.path.join(directory, name)
        if os.path.isdir(path) and not os.path.islink(path) and (
                name == keep_session or _dir_keeps_session(path, keep_session)):
            if name == keep_session:
                if _bytes_hold_key(path, key):
                    _warn_chat_key(warned)
                    _remove_tree(path)
            else:
                _prune_chats(path, keep_session, key, warned)
            continue
        if _bytes_hold_key(path, key):
            _warn_chat_key(warned)
        _remove_tree(path)


def _remove_empty_dirs(root):
    if os.path.islink(root) or not os.path.isdir(root):
        return
    for dirpath, _dirnames, _filenames in os.walk(root, topdown=False):
        if dirpath == root:
            continue
        try:
            if not os.listdir(dirpath):
                os.rmdir(dirpath)
        except OSError:
            pass
    try:
        if os.path.isdir(root) and not os.listdir(root):
            os.rmdir(root)
    except OSError:
        pass


def _drop_config_chats(home, keep_session, key, warned):
    root = _config_chats(home)
    if not os.path.lexists(root):
        return
    if keep_session is None or os.path.islink(root) or not os.path.isdir(root):
        if _bytes_hold_key(root, key):
            _warn_chat_key(warned)
        _remove_tree(root)
        return
    _prune_chats(root, keep_session, key, warned)
    _remove_empty_dirs(root)


def _persona_session(home):
    path = os.path.join(home, META_NAME)
    if os.path.islink(path) or not os.path.isfile(path):
        return None
    try:
        meta = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    session_id = meta.get('session_id') if isinstance(meta, dict) else None
    if isinstance(session_id, str) and session_id:
        return session_id
    return None


def _drop_orphan_chat_stores(runtime, current_home, key, warned):
    root = os.path.join(runtime._parent_home(), *HOME_PARTS)
    if os.path.islink(root) or not os.path.isdir(root):
        return
    owned = set()
    for path in runtime._homes.values():
        try:
            owned.add(os.path.realpath(path))
        except OSError:
            continue
    if current_home:
        try:
            owned.add(os.path.realpath(current_home))
        except OSError:
            pass
    try:
        names = os.listdir(root)
    except OSError:
        return
    for name in names:
        home = os.path.join(root, name)
        if os.path.islink(home) or not os.path.isdir(home):
            continue
        try:
            if os.path.realpath(home) in owned:
                continue
        except OSError:
            continue
        fd = _try_orphan_lock(home)
        if fd is None:
            continue
        try:
            session_id = _orphan_session(runtime, home)
            _retain_home(home, session_id, keep_caches=True, ignore_lock=False, key=key, warned=warned)
            _warn_orphan_leftover(home, key, session_id)
        finally:
            _release_fd(fd)


def _drop_auth_and_cursor_chats(home):
    chats = os.path.join(home, '.cursor', 'chats')
    if os.path.islink(chats) or _regular(chats):
        _remove(chats)
    elif os.path.isdir(chats):
        shutil.rmtree(chats, ignore_errors=True)
    for dirpath, dirnames, filenames in os.walk(home):
        dirnames[:] = [name for name in dirnames if not os.path.islink(os.path.join(dirpath, name))]
        for name in filenames:
            if name != 'auth.json':
                continue
            path = os.path.join(dirpath, name)
            if os.path.islink(path) or _regular(path):
                _remove(path)


def _drop_persona_credentials(home, keep_session=None, key='', warned=None):
    """Tira chat que não é o da sessão ativa, e qualquer auth.json. Link não é seguido."""
    if warned is None:
        warned = [False, False]
    _drop_auth_and_cursor_chats(home)
    _drop_config_chats(home, keep_session, key, warned)


def _refuse_remaining_credentials(home, key, keep_session=None):
    """Recusa o turno se chat, auth.json ou a chave continuarem no home."""
    if _credentials_remain(home, key, keep_session=keep_session):
        raise CloudTurnError(LEFTOVER_CREDENTIAL) from None


def _credential_refused(home, key, keep_session=None):
    try:
        _refuse_remaining_credentials(home, key, keep_session=keep_session)
    except CloudTurnError:
        return True
    return False


def _config_chats_remain(home, key, keep_session):
    root = _config_chats(home)
    if not os.path.lexists(root):
        return False
    if keep_session is None or os.path.islink(root) or not os.path.isdir(root):
        return True
    try:
        names = os.listdir(root)
    except OSError:
        return True
    for name in names:
        path = os.path.join(root, name)
        if _config_entry_remains(path, key, keep_session, inside=False):
            return True
    return False


def _config_entry_remains(path, key, keep_session, inside):
    name = os.path.basename(path)
    if os.path.islink(path):
        return _path_holds_key(path, key) or not inside
    if os.path.isdir(path):
        here = inside or name == keep_session
        if not here and not _dir_keeps_session(path, keep_session):
            return True
        try:
            names = os.listdir(path)
        except OSError:
            return True
        for child in names:
            if _config_entry_remains(os.path.join(path, child), key, keep_session, inside=here):
                return True
        return False
    if not inside or _path_holds_key(path, key):
        return True
    return False


def _credentials_remain(home, key, keep_session=None):
    if not home or os.path.islink(home) or not os.path.isdir(home):
        return False
    if os.path.lexists(os.path.join(home, '.cursor', 'chats')):
        return True
    if _config_chats_remain(home, key, keep_session):
        return True
    blocked = False

    def onerror(_err):
        nonlocal blocked
        blocked = True

    for dirpath, dirnames, filenames in os.walk(home, onerror=onerror):
        dirnames[:] = [name for name in dirnames if not os.path.islink(os.path.join(dirpath, name))]
        for name in filenames:
            path = os.path.join(dirpath, name)
            if name == 'auth.json' or _path_holds_key(path, key):
                return True
    return blocked


def _configured_ttl(env, explicit):
    if explicit is None:
        raw = env.get('BRZA_CLOUD_ORPHAN_TTL') if env else None
        if raw is None or str(raw).strip() == '':
            return ORPHAN_TTL_S
        try:
            explicit = int(str(raw).strip())
        except ValueError:
            raise CloudTurnError(ORPHAN_TTL_ERROR) from None
    if isinstance(explicit, bool) or not isinstance(explicit, int):
        raise CloudTurnError(ORPHAN_TTL_ERROR) from None
    if explicit < ORPHAN_TTL_MIN_S or explicit > ORPHAN_TTL_MAX_S:
        raise CloudTurnError(ORPHAN_TTL_ERROR) from None
    return explicit


def _warn_transcript(warned):
    if warned[1]:
        return
    warned[1] = True
    print(TRANSCRIPT_KEY_WARNING, file=sys.stderr)


def _rel_parts(home, path):
    try:
        rel = os.path.relpath(path, home)
    except ValueError:
        return None
    if rel == os.curdir:
        return []
    if rel.startswith('..') or os.path.isabs(rel):
        return None
    return rel.split(os.sep)


def _session_dir_index(parts, session_id):
    if not session_id or not parts:
        return None
    if (len(parts) >= 4 and parts[0] == '.config' and parts[1] == 'cursor'
            and parts[2] == 'chats' and session_id in parts[3:]):
        return 3 + parts[3:].index(session_id)
    if parts[0] != '.cursor' or 'agent-transcripts' not in parts:
        return None
    marker = parts.index('agent-transcripts')
    if 'projects' not in parts[:marker]:
        return None
    if marker + 1 < len(parts) and parts[marker + 1] == session_id:
        return marker + 1
    return None


def _file_in_active_session(parts, session_id):
    index = _session_dir_index(parts, session_id)
    return index is not None and index < len(parts) - 1


def _is_transcript(parts):
    return bool(parts) and parts[0] == '.cursor' and 'agent-transcripts' in parts


def _transcript_holds_key(home, key):
    if not key or not home:
        return False
    root = os.path.join(home, '.cursor', 'projects')
    if os.path.islink(root) or not os.path.isdir(root):
        return False
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [name for name in dirnames if not os.path.islink(os.path.join(dirpath, name))]
        if 'agent-transcripts' not in dirpath.split(os.sep):
            continue
        for name in filenames:
            if _contains_key(os.path.join(dirpath, name), key):
                return True
    return False


def _is_cache_symlink(home, path, keep_caches):
    if not keep_caches or not os.path.islink(path):
        return False
    parts = _rel_parts(home, path)
    if not parts:
        return False
    return os.path.join(*parts) in CACHE_DIRS


def _can_read(path):
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    os.close(fd)
    return True


def _leaf_allowed(home, path, session_id, keep_caches, ignore_lock):
    if os.path.islink(path):
        return _is_cache_symlink(home, path, keep_caches)
    parts = _rel_parts(home, path)
    if not parts:
        return False
    if parts == [META_NAME] and _regular(path):
        return True
    if ignore_lock and parts == [LOCK_NAME] and _regular(path):
        return True
    return _file_in_active_session(parts, session_id) and _regular(path)


def _transcript_has_key(path, parts, key):
    return bool(key) and not os.path.islink(path) and _is_transcript(parts) and _contains_key(path, key)


def _drop_unless_allowed(home, path, session_id, keep_caches, ignore_lock, key, warned):
    parts = _rel_parts(home, path) or []
    keyed = _transcript_has_key(path, parts, key)
    if _leaf_allowed(home, path, session_id, keep_caches, ignore_lock) and not keyed:
        return
    if keyed:
        _warn_transcript(warned)
    if not os.path.islink(path) and _regular(path) and not _can_read(path):
        return
    _remove_tree(path)


def _tree_keeps_anything(home, directory, session_id, keep_caches, ignore_lock):
    try:
        names = os.listdir(directory)
    except OSError:
        return True
    for name in names:
        path = os.path.join(directory, name)
        if os.path.islink(path) or not os.path.isdir(path):
            if _leaf_allowed(home, path, session_id, keep_caches, ignore_lock):
                return True
            if not os.path.islink(path) and _regular(path) and not _can_read(path):
                return True
            continue
        if _tree_keeps_anything(home, path, session_id, keep_caches, ignore_lock):
            return True
    return False


def _retain_home(home, session_id, keep_caches, ignore_lock, key, warned):
    """Deixa só o persona.json, os symlinks de cache e a sessão ativa. O resto sai."""
    if not home or os.path.islink(home) or not os.path.isdir(home):
        return
    home_norm = os.path.normpath(home)
    for dirpath, dirnames, filenames in os.walk(home, topdown=False, followlinks=False):
        paths = [os.path.join(dirpath, name) for name in filenames]
        for name in dirnames:
            path = os.path.join(dirpath, name)
            if os.path.islink(path):
                paths.append(path)
        for path in paths:
            _drop_unless_allowed(home, path, session_id, keep_caches, ignore_lock, key, warned)
        if os.path.normpath(dirpath) == home_norm or os.path.islink(dirpath):
            continue
        if _tree_keeps_anything(home, dirpath, session_id, keep_caches, ignore_lock):
            continue
        _remove_tree(dirpath)


def _mark_prefixes(prefixes, home, path):
    home_norm = os.path.normpath(home)
    current = os.path.normpath(os.path.dirname(path))
    while current == home_norm or current.startswith(home_norm + os.sep):
        prefixes.add(current)
        if current == home_norm:
            break
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent


def _outside_allowlist(home, session_id, keep_caches, ignore_lock):
    """Fecha: arquivo, link ou diretório fora da lista recusa, inclusive store de versão nova."""
    if not home or os.path.islink(home) or not os.path.isdir(home):
        return False
    blocked = False
    prefixes = set()
    directories = []

    def onerror(_err):
        nonlocal blocked
        blocked = True

    for dirpath, dirnames, filenames in os.walk(home, onerror=onerror, followlinks=False):
        directories.append(dirpath)
        links = []
        kept = []
        for name in dirnames:
            path = os.path.join(dirpath, name)
            if os.path.islink(path):
                links.append(path)
            else:
                kept.append(name)
        dirnames[:] = kept
        for path in links + [os.path.join(dirpath, name) for name in filenames]:
            if not _leaf_allowed(home, path, session_id, keep_caches, ignore_lock):
                return True
            _mark_prefixes(prefixes, home, path)
    if blocked:
        return True
    home_norm = os.path.normpath(home)
    for directory in directories:
        norm = os.path.normpath(directory)
        if norm == home_norm:
            continue
        parts = _rel_parts(home, directory) or []
        if _session_dir_index(parts, session_id) is not None:
            continue
        if norm not in prefixes:
            return True
    return False


def _refuse_home(home, key, session_id, keep_caches, ignore_lock):
    messages = []
    if _credentials_remain(home, key, keep_session=session_id):
        messages.append(LEFTOVER_CREDENTIAL)
    if _outside_allowlist(home, session_id, keep_caches, ignore_lock):
        messages.append(OUTSIDE_ALLOWLIST)
    if messages:
        raise CloudTurnError('; '.join(messages)) from None


def _lock_path(home):
    """O flock fica fora do home. A limpeza do home não alcança este arquivo."""
    home = os.path.normpath(home)
    parent = os.path.dirname(os.path.dirname(home))
    return os.path.join(parent, LOCK_DIR, os.path.basename(home))


def _refuse_loose_lock_dir(directory):
    if os.path.islink(directory) or not os.path.isdir(directory):
        raise CloudTurnError(LOCK_DIR_REFUSED) from None
    try:
        mode = os.lstat(directory).st_mode
    except OSError:
        raise CloudTurnError(LOCK_DIR_REFUSED) from None
    if not stat.S_ISDIR(mode) or (mode & 0o077):
        raise CloudTurnError(LOCK_DIR_REFUSED) from None


def _require_lock_dir(directory):
    """Cria `cloud-runtime-locks` em 0700. Symlink ou modo frouxo recusa."""
    if os.path.lexists(directory):
        _refuse_loose_lock_dir(directory)
        return
    try:
        os.mkdir(directory, 0o700)
    except FileExistsError:
        _refuse_loose_lock_dir(directory)
        return
    except OSError:
        raise CloudTurnError(LOCK_DIR_REFUSED) from None
    try:
        os.chmod(directory, 0o700)
    except OSError:
        raise CloudTurnError(LOCK_DIR_REFUSED) from None
    _refuse_loose_lock_dir(directory)


def _open_lock_fd(path):
    """Abre o arquivo de lock sem seguir symlink, a partir do diretório já conferido."""
    directory = os.path.dirname(path)
    _require_lock_dir(directory)
    dir_flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    file_flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    try:
        dirfd = os.open(directory, dir_flags)
    except OSError:
        raise CloudTurnError(LOCK_DIR_REFUSED) from None
    try:
        info = os.fstat(dirfd)
        if not stat.S_ISDIR(info.st_mode) or (info.st_mode & 0o077):
            raise CloudTurnError(LOCK_DIR_REFUSED) from None
        return os.open(os.path.basename(path), file_flags, 0o600, dir_fd=dirfd)
    except CloudTurnError:
        raise
    except OSError:
        raise CloudTurnError(LOCK_IN_USE) from None
    finally:
        os.close(dirfd)


def _try_orphan_lock(home):
    """`LOCK_EX|LOCK_NB`. None deixa o home intocado, inclusive o `_retain_home`."""
    if fcntl is None:
        return None
    try:
        fd = _open_lock_fd(_lock_path(home))
    except CloudTurnError as exc:
        if exc.args and exc.args[0] == LOCK_DIR_REFUSED:
            raise
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _release_fd(fd):
    if fd is None:
        return
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
    os.close(fd)


def _warn_orphan_leftover(home, key, session_id):
    dirty = _credentials_remain(home, key, keep_session=session_id) or _outside_allowlist(
        home, session_id, keep_caches=True, ignore_lock=False)
    if dirty:
        print(ORPHAN_LEFTOVER_WARNING, file=sys.stderr)


def _store_mtime(home, session_id):
    newest = None
    for dirpath, dirnames, filenames in os.walk(home, followlinks=False):
        dirnames[:] = [name for name in dirnames if not os.path.islink(os.path.join(dirpath, name))]
        for name in filenames:
            path = os.path.join(dirpath, name)
            if os.path.islink(path):
                continue
            parts = _rel_parts(home, path)
            if not parts or not _file_in_active_session(parts, session_id):
                continue
            try:
                mtime = os.lstat(path).st_mtime
            except OSError:
                continue
            if newest is None or mtime > newest:
                newest = mtime
    return newest


def _store_is_fresh(home, session_id, ttl_s):
    mtime = _store_mtime(home, session_id)
    if mtime is None:
        return False
    now = time.time()
    if mtime > now:
        return False
    return (now - mtime) < ttl_s


def _orphan_session(runtime, home):
    """A sessão que fica. Quem chama já tem o `LOCK_EX` deste home."""
    session_id = _persona_session(home)
    if not session_id:
        return None
    if _store_is_fresh(home, session_id, runtime.orphan_ttl_s):
        return session_id
    return None


def _tighten(home):
    if not home or os.path.islink(home) or not os.path.isdir(home):
        return
    try:
        os.chmod(home, 0o700)
    except OSError:
        pass
    for dirpath, dirnames, filenames in os.walk(home, followlinks=False):
        kept = []
        for name in dirnames:
            path = os.path.join(dirpath, name)
            if os.path.islink(path):
                continue
            kept.append(name)
            try:
                os.chmod(path, 0o700)
            except OSError:
                pass
        dirnames[:] = kept
        for name in filenames:
            path = os.path.join(dirpath, name)
            if os.path.islink(path) or not _regular(path):
                continue
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass


def _path_holds_key(path, key):
    try:
        info = os.lstat(path)
    except OSError:
        return True
    if stat.S_ISLNK(info.st_mode):
        try:
            target = os.path.realpath(path)
        except OSError:
            return True
        return _contains_key(target, key, unreadable=True)
    if not stat.S_ISREG(info.st_mode):
        return False
    return _contains_key(path, key, unreadable=True)


def _is_cli_state(path, home):
    """`session-state` e o resto do estado da CLI no home. `auth.json` sai pelo nome."""
    name = os.path.basename(path)
    if name == 'auth.json':
        return False
    if name in CLI_STATE_NAMES:
        return True
    parent = os.path.dirname(path)
    return os.path.basename(parent) == 'cursor' and os.path.basename(os.path.dirname(parent)) == '.config'


def _is_cli_state_dir(path, home):
    try:
        relative = os.path.relpath(path, home)
    except ValueError:
        return False
    parts = [part for part in relative.split(os.sep) if part not in ('', os.curdir)]
    if not parts:
        return False
    if parts[0] == '.cursor':
        return True
    return len(parts) >= 2 and parts[0] == '.config' and parts[1] == 'cursor'


def _cli_state_holds_key(home, key):
    """A chave no conteúdo do estado da CLI, ou leitura que falha, conta como presença."""
    if not home or os.path.islink(home) or not os.path.isdir(home):
        return False
    blocked = False

    def onerror(err):
        nonlocal blocked
        filename = getattr(err, 'filename', None)
        if filename and _is_cli_state_dir(filename, home):
            blocked = True

    for dirpath, dirnames, filenames in os.walk(home, onerror=onerror):
        dirnames[:] = [name for name in dirnames if not os.path.islink(os.path.join(dirpath, name))]
        for name in filenames:
            path = os.path.join(dirpath, name)
            if _is_cli_state(path, home) and _path_holds_key(path, key):
                return True
    return blocked


def _parse_payload(stdout):
    text = (stdout or '').strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                parsed = row
    if isinstance(parsed, dict):
        return parsed
    return None


def _reap(proc):
    """Mata o grupo do filho direto. Um neto que chamou setsid escapa: limitação conhecida."""
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass


def _close_pipes(proc):
    if proc is None:
        return
    for stream in (proc.stdout, proc.stderr):
        if stream is None:
            continue
        try:
            stream.close()
        except OSError:
            pass


def _print_turn(turn):
    measurement = turn.measurement
    print(json.dumps({
        'rc': 0,
        'session_id': turn.session_id,
        'result': turn.result,
        'duration_ms': turn.duration_ms,
        'tokens': measurement['tokens'],
        'estimated_cost_usd': measurement['estimated_cost_usd'],
    }, ensure_ascii=False))


def _close_from_disk(final):
    """Fecha as personas que já estão no disco. Sem --final, fica a lista do turno."""
    runtime = CloudRuntime(keep_home=True)
    for home in runtime._known_homes():
        label = os.path.basename(home)
        runtime._homes[label] = home
        session_id = _persona_session(home)
        if session_id:
            runtime._sessions[session_id] = {'session_id': session_id, 'persona': label}
    try:
        runtime.close(final=final)
    except CloudTurnError as exc:
        code = getattr(exc, 'returncode', 1)
        print(f'rc={code} {exc}', file=sys.stderr)
        return code
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog='cloud_runtime')
    sub = parser.add_subparsers(dest='command', required=True)
    shared = dict(type=float, default=180)
    open_cmd = sub.add_parser('open')
    open_cmd.add_argument('--persona', required=True)
    open_cmd.add_argument('--model', required=True)
    open_cmd.add_argument('--workspace', required=True)
    open_cmd.add_argument('--mode', default='agent')
    open_cmd.add_argument('--prompt', required=True)
    open_cmd.add_argument('--timeout', **shared)
    open_cmd.add_argument('--log')
    open_cmd.add_argument('--keep-home', action='store_true',
                          help='aceito; o open da CLI conserva o home da persona')
    send_cmd = sub.add_parser('send')
    send_cmd.add_argument('--session', required=True)
    send_cmd.add_argument('--prompt', required=True)
    send_cmd.add_argument('--model')
    send_cmd.add_argument('--mode')
    send_cmd.add_argument('--timeout', **shared)
    send_cmd.add_argument('--log')
    send_cmd.add_argument('--keep-home', action='store_true',
                          help='aceito; o send da CLI conserva o home da persona')
    close_cmd = sub.add_parser('close')
    close_cmd.add_argument('--final', action='store_true',
                           help='deixa só o persona.json')
    args = parser.parse_args(argv)
    try:
        if args.command == 'close':
            return _close_from_disk(final=args.final)
        runtime = CloudRuntime(timeout_s=args.timeout, log_path=args.log, keep_home=True)
    except CloudTurnError as exc:
        print(f'rc=1 {exc}', file=sys.stderr)
        return 1
    turn = None
    error = None
    try:
        try:
            if args.command == 'open':
                turn = runtime.open({
                    'persona': args.persona, 'model': args.model, 'workspace': args.workspace,
                    'mode': args.mode, 'prompt': args.prompt,
                })
            else:
                if args.model or args.mode:
                    runtime.override_meta(args.session, model=args.model, mode=args.mode)
                turn = runtime.send(args.session, args.prompt)
        except (CloudTurnError, BrzaError) as exc:
            error = exc
    finally:
        try:
            runtime.close()
        except CloudTurnError as exc:
            error = exc
    if error is not None:
        code = getattr(error, 'returncode', 1)
        print(f'rc={code} {error}', file=sys.stderr)
        return code
    _print_turn(turn)
    return 0


if __name__ == '__main__':
    sys.exit(main())
