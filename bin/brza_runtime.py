"""O CLI e o runtime do BrzA Studio, para os scripts de `scripts/brza/`: o envio ao chat, o git, o worktree do
brza-studio, o workstream de um plano, a memória do workstream e o `--agents` do claude.

O app ainda usa os nomes do Orca por dentro: o arquivo de runtime é `orca-runtime.json` e o terminal e o chat recebem
`ORCA_CLI_COMMAND` e `ORCA_USER_DATA_PATH`. Dentro do app, esses valores vêm do ambiente; fora dele, valem os caminhos
do BrzA Studio instalado em /Applications.
"""

import errno
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

# O brza_root é dos hooks do núcleo e do CLI: o `core/` do checkout do brza-workflow, onde este arquivo mora em `bin/`.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'core' / '.claude' / 'hooks'))
import brza_root  # noqa: E402

APP_BIN = Path('/Applications/BrzA Studio.app/Contents/Resources/bin')
DEFAULT_CLI = APP_BIN / 'brza'
DEFAULT_USER_DATA = Path.home() / 'Library' / 'Application Support' / 'brza-studio'
LOCAL_BIN = Path.home() / '.local' / 'bin'


def discover(cwd: Path | None = None) -> tuple[Path | None, Path, dict]:
    """(a raiz do workspace, o checkout do código, o manifesto) do cwd, pelo `brza_root.find`: o manifesto no common dir,
    ou o registro da máquina para o código, e a BRZA_WORKSPACE como override. O código vem da BRZA_STUDIO, do registro
    ou do `[code].path` do manifesto.

    Sem workspace achado, a raiz é None e o manifesto {}: o comando que precisa dela recusa, pelo `require_workspace()`.
    Não há workspace de nome fixo (o legado do X10 saiu)."""
    found = brza_root.find(cwd or Path.cwd())
    root = found.root if found else None
    manifest = found.manifest if found else {}
    code = (os.environ.get('BRZA_STUDIO') or (brza_root.code_path(root, manifest) if root else None)
            or Path.home() / 'Projects' / 'brza-studio')
    return (Path(root) if root else None), Path(code), manifest


def foreign_cwd(cwd: Path | None = None) -> str | None:
    """A mensagem de recusa quando o cwd é de outro repositório git que não é o workspace da BRZA_WORKSPACE nem o código
    dele (`brza_root.foreign_cwd`), ou None. Os comandos que escrevem a conferem antes."""
    return brza_root.foreign_cwd(brza_root.find(cwd or Path.cwd()))


# A raiz do workspace e o código dele, como os scripts leem; o cwd de quando o processo sobe decide, e os testes trocam.
# A WORKSPACE é None fora de um workspace: leia pelo `require_workspace()` onde o comando precisa dela.
WORKSPACE, STUDIO, _MANIFEST = discover()


class BrzaError(RuntimeError):
    """O erro conserva o recibo de uma mutação de resultado incerto."""

    def __init__(self, message, body=None):
        super().__init__(message)
        self.body = body or {}
        self.code = (self.body.get('error') or {}).get('code')


def cli_command() -> str:
    return os.environ.get('ORCA_CLI_COMMAND') or str(DEFAULT_CLI)


def user_data() -> Path:
    return Path(os.environ.get('ORCA_USER_DATA_PATH') or DEFAULT_USER_DATA)


def runtime_file() -> Path:
    return user_data() / 'orca-runtime.json'


def brza(*args):
    """Roda o CLI com `--json` e devolve o `result`; erro vira BrzaError."""
    try:
        r = subprocess.run([cli_command(), *args, '--json'], capture_output=True, text=True,
                           encoding='utf-8')
    except UnicodeError as error:
        raise BrzaError(f'brza {" ".join(args)} falhou: {error}') from None
    try:
        out = json.loads(r.stdout)
    except json.JSONDecodeError:
        raise BrzaError(f'brza {" ".join(args)} falhou: {r.stderr.strip() or r.stdout.strip()}') from None
    if not out.get('ok', False):
        raise BrzaError(f'brza {" ".join(args)} falhou: {json.dumps(out.get("error", out), ensure_ascii=False)}', body=out)
    return out['result']


def lock_exclusive(file) -> None:
    """Espera a trava exclusiva do arquivo aberto, que dura até ele fechar. No POSIX, o `flock`; no Windows, onde não há
    `fcntl`, o `msvcrt.locking` no primeiro byte, repetido enquanto outro processo a segura (cada tentativa do
    `LK_LOCK` espera uns 10 s antes de desistir)."""
    try:
        import fcntl
    except ImportError:
        import msvcrt
        file.seek(0)
        while True:
            try:
                msvcrt.locking(file.fileno(), msvcrt.LK_LOCK, 1)
                return
            except OSError:
                continue
    fcntl.flock(file, fcntl.LOCK_EX)


def read_line(read) -> bytes:
    """Lê com `read` até a primeira quebra de linha ou o fim."""
    buffer = b''
    while b'\n' not in buffer:
        chunk = read(65536)
        if not chunk:
            break
        buffer += chunk
    return buffer


def exchange_unix(endpoint: str, payload: bytes, timeout: float) -> bytes:
    """Uma ida e volta pelo socket unix do runtime."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(timeout)
        s.connect(endpoint)
        s.sendall(payload)
        return read_line(s.recv)


# O endpoint que o BrzA Studio grava: `\\.\pipe\orca-<pid>-<sufixo>`, um segmento só. Outro caminho é arquivo, e o
# pedido (com o authToken) não pode ir para ele.
PIPE_ENDPOINT = re.compile(r'\A\\\\[.?]\\pipe\\[^\\/\r\n]+\Z')


def write_all(pipe, payload: bytes) -> None:
    """Escreve o pedido inteiro. Um `write` de pipe pode devolver só uma parte."""
    view = memoryview(payload)
    while view:
        written = pipe.write(view)
        if not isinstance(written, int) or written <= 0:
            raise OSError('o named-pipe não aceitou a escrita')
        view = view[written:]


def exchange_pipe(endpoint: str, payload: bytes, timeout: float) -> bytes:
    """Uma ida e volta pelo named-pipe do runtime, no Windows. O arquivo do pipe não tem timeout: a troca roda numa
    thread, e a espera acima de `timeout` fecha o pipe e vira TimeoutError."""
    if PIPE_ENDPOINT.fullmatch(endpoint) is None:
        raise OSError(errno.EINVAL, 'o named-pipe precisa ser \\\\.\\pipe\\<nome>')
    done: dict = {}

    def talk():
        pipe = None
        try:
            pipe = open(endpoint, 'r+b', buffering=0)
            done['pipe'] = pipe
            write_all(pipe, payload)
            done['buffer'] = read_line(pipe.read)
        except OSError as e:
            done['error'] = e
        finally:
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    worker = threading.Thread(target=talk, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        pipe = done.get('pipe')
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                pass
        worker.join(0.2)
        raise TimeoutError(f'sem resposta em {timeout:g} s')
    if 'error' in done:
        raise done['error']
    return done['buffer']


# O transporte do runtime, na ordem de preferência, e a troca de cada um
TRANSPORTS = ('unix', 'named-pipe')
EXCHANGES = {'unix': exchange_unix, 'named-pipe': exchange_pipe}


def rpc(method, params=None, timeout: float = 10.0):
    """Chama um método do runtime pelo socket local, como o CLI faz; o CLI não expõe as configurações.

    O `agentSession.send` leva o chat do agente que chama (o ORCA_AGENT_SESSION_ID): é o que o faz chegar ao chat de
    destino como tarefa do coordenador, e não como a mensagem da pessoa."""
    try:
        meta = json.loads(runtime_file().read_text(encoding='utf-8'))
        kinds = {t['kind']: t['endpoint'] for t in meta['transports']}
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise BrzaError(f'não li o runtime em {runtime_file()} ({e})') from None
    # O macOS dá o socket `unix`; o Windows, o `named-pipe` (\\.\pipe\…), com o mesmo enquadramento: uma linha JSON
    # por pedido e uma por resposta
    kind = next((k for k in TRANSPORTS if k in kinds), None)
    if kind is None:
        raise BrzaError(f'não li o runtime em {runtime_file()} (nenhum transporte {" nem ".join(TRANSPORTS)}: '
                        f'{", ".join(sorted(kinds)) or "nenhum"})')
    request = {'id': str(uuid.uuid4()), 'authToken': meta['authToken'], 'method': method, 'params': params}
    if method == 'agentSession.send' and (chat := os.environ.get('ORCA_AGENT_SESSION_ID', '').strip()):
        # o CLI do app diz isso no launch; sem o chat de origem, o app mostra a mensagem como a da pessoa
        request['orchestrationCompatibilityEvidence'] = {'agentSessionId': chat}
    try:
        buffer = EXCHANGES[kind](kinds[kind], (json.dumps(request) + '\n').encode('utf-8'), timeout)
    except (OSError, TimeoutError) as e:
        raise BrzaError(f'{method}: o runtime não respondeu ({e})') from None
    try:
        out = json.loads(buffer.split(b'\n')[0])
    except ValueError:
        raise BrzaError(f'{method}: resposta ilegível do runtime') from None
    if not out.get('ok', False):
        raise BrzaError(f'{method}: {json.dumps(out.get("error", out), ensure_ascii=False)}')
    return out['result']


def canonicalize(value) -> str:
    """O canonicalize do brza-studio (src/shared/structured-agent-session-mutation.ts), que a impressão digital cobre."""
    if isinstance(value, list):
        return '[' + ','.join(canonicalize(v) for v in value) + ']'
    if isinstance(value, dict):
        return '{' + ','.join(f'{json.dumps(k, ensure_ascii=False)}:{canonicalize(v)}'
                              for k, v in sorted(value.items())) + '}'
    return json.dumps(value, ensure_ascii=False)


def mutation(method: str, session_id: str, fields: dict, fence: int, operation: str) -> dict:
    """Envelope e impressão digital do host; o fence não faz parte da impressão digital."""
    payload = canonicalize({'method': method, 'sessionId': session_id, 'fields': fields})
    return {'envelope': {'sessionId': session_id, 'clientOperationId': operation,
                         'expectedRuntimeFence': fence,
                         'payloadFingerprint': hashlib.sha256(payload.encode()).hexdigest()}, **fields}


def send_mutation(session_id: str, text: str, fence: int, now_ms: int, entropy: str) -> dict:
    body = {'kind': 'message', 'role': 'user', 'blocks': [{'type': 'text', 'text': text}]}
    return mutation('agentSession.send', session_id, {'body': body, 'delivery': 'queue-if-active'},
                    fence, f'{now_ms}-{entropy}')


def new_operation() -> str:
    return f'{int(time.time() * 1000)}-{uuid.uuid4().hex}'


def send_to_chat(session_id: str, text: str, operation: str | None = None):
    """Devolve o recibo real; repetir a operação preserva a impressão digital mesmo com fence novo."""
    page = rpc('agentSession.history', {'sessionId': session_id, 'direction': 'tail', 'limit': 1})['page']
    body = {'kind': 'message', 'role': 'user', 'blocks': [{'type': 'text', 'text': text}]}
    return rpc('agentSession.send', mutation('agentSession.send', session_id,
               {'body': body, 'delivery': 'queue-if-active'}, page['fence'], operation or new_operation()))


def git(*args, cwd: Path | None = None) -> str:
    """Roda o git no `cwd`, ou no checkout do brza-studio, e devolve o stdout; erro vira BrzaError com o stderr."""
    r = subprocess.run(['git', '-C', str(cwd or STUDIO), *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise BrzaError(f'git {" ".join(args)} falhou: {r.stderr.strip() or r.stdout.strip()}')
    return r.stdout


def worktree_add(path: Path, base: str = 'origin/master', branch: str | None = None, fetch: bool = True) -> Path:
    """`git fetch origin` (se fetch), e `git worktree add` em `path` de `base`; sem `branch`, sai detached."""
    if fetch:
        git('fetch', 'origin')
    git('worktree', 'add', *(('-b', branch) if branch else ('--detach',)), str(path), base)
    return path


def install_offline(path: Path):
    """`pnpm install --offline --frozen-lockfile` em `path`; falha vira BrzaError que diz o comando online."""
    r = subprocess.run(['pnpm', 'install', '--offline', '--frozen-lockfile'], cwd=path, capture_output=True, text=True)
    if r.returncode != 0:
        tail = '\n'.join((r.stderr.strip() or r.stdout.strip()).splitlines()[-5:])
        raise BrzaError(f'o install offline falhou em {path}; rode lá `pnpm install --frozen-lockfile`\n{tail}')


def worktree_remove(path: Path):
    """`git worktree remove` sem --force; usado no worktree temporário, que nasce limpo."""
    git('worktree', 'remove', str(path))


# O workstream e a memória dele

WORKSTREAM_PREFIX = 'workstream/'
STUDIO_BRANCH = brza_root.plan_branch(_MANIFEST)  # o `[code].plan_branch` do manifesto, ou o padrão


class Refused(Exception):
    """O pedido não se cumpre, e a mensagem diz por quê; o brza-note a imprime como `recusado:` e sai com 1."""


class NoWorkspace(Refused, BrzaError):
    """O comando precisa de um workspace, e o cwd não está em nenhum (nem a BRZA_WORKSPACE aponta um)."""


def require_workspace() -> Path:
    """A raiz do workspace do cwd, ou NoWorkspace — que é Refused e BrzaError — com a mensagem que diz o que fazer. Lê o
    global na hora da chamada, para o teste trocá-lo."""
    if WORKSPACE is None:
        raise NoWorkspace(f'nenhum workspace achado a partir de {Path.cwd()} (sem .brza/workspace.toml no repositório, '
                          'sem entrada no registro da máquina e sem BRZA_WORKSPACE que aponte um); rode dentro de um '
                          'workspace, ou crie um com `brza init`')
    return WORKSPACE


def workstream_root(name: str, workspace: Path | None = None) -> Path:
    """O worktree do workstream `name` em <workspace>/.worktrees; sem ele, recusa e diz o comando que o cria.
    Sem `workspace`, vale o do cwd."""
    root = (workspace or require_workspace()) / '.worktrees' / name
    if not (root / '.git').exists():
        raise Refused(f'o workstream {name} não tem worktree em {root}; crie com `brza note workstream {name}`')
    return root


def workstreams_with_plan(number: str, refs: str, workspace: Path | None = None) -> list[str]:
    """Os nomes dos workstreams, entre as branches de `refs` (refs/heads/workstream ou refs/remotes/<remote>/workstream),
    que têm plans/PLN-<number>-* — um git ls-tree por ref. Sem `workspace`, vale o do cwd."""
    root = workspace or require_workspace()
    prefix = f'plans/PLN-{number}-'
    base = f'{refs}/'
    found = []
    for ref in git('for-each-ref', '--format=%(refname)', base, cwd=root).split():
        names = git('ls-tree', '--name-only', '-z', ref, 'plans/', cwd=root).split('\0')
        if any(n.startswith(prefix) for n in names):
            found.append(ref.removeprefix(base))
    return sorted(found)


def workstream_of_plan(number: str, workspace: Path | None = None) -> str:
    """O workstream que tem o plano PLN-<number>: as branches locais primeiro e, sem achar nenhuma, as do remote do
    manifesto (`origin` sem ele). Nenhum ou mais de um recusa e pede o --workstream. Sem `workspace`, vale o do cwd."""
    root = workspace or require_workspace()
    remote = brza_root.workspace_remote(brza_root.read_manifest(root) or {})
    for refs in ('refs/heads/workstream', f'refs/remotes/{remote}/workstream'):
        found = workstreams_with_plan(number, refs, root)
        if len(found) == 1:
            return found[0]
        if found:
            raise Refused(f'o PLN-{number} está em mais de um workstream ({", ".join(found)}); '
                          f'passe --workstream <nome>')
    raise Refused(f'o PLN-{number} não está em nenhum workstream; passe --workstream <nome>')


def _nofollow():
    """A marca de não seguir link, quando o sistema tem. No Windows o open não a traz: o lstat recusa o link antes."""
    return getattr(os, 'O_NOFOLLOW', 0)


def _is_link(path: Path) -> bool:
    try:
        return os.path.islink(path)
    except OSError:
        return False


def _under(root: Path, path: Path) -> bool:
    """Se `path` fica em `root` sem resolver link. Caminhos de volumes diferentes não cabem um no outro."""
    try:
        root_s, path_s = os.path.abspath(root), os.path.abspath(path)
        return os.path.commonpath([root_s, path_s]) == root_s
    except ValueError:
        return False


def _mkdir_private(path: Path) -> None:
    """Cria o diretório com modo 0700. Link no lugar é recusa: não se cria através dele."""
    if _is_link(path):
        raise BrzaError(f'{path} é um link; não crio diretório através dele')
    if not path.exists():
        os.mkdir(path, 0o700)
    if _is_link(path) or not path.is_dir():
        raise BrzaError(f'{path} não é um diretório')
    os.chmod(path, 0o700)


def _read_nofollow(path: Path) -> str:
    """O texto de `path`. Link é recusa, e o open não segue link quando o sistema permite."""
    if _is_link(path):
        raise BrzaError(f'{path} é um link; não leio através dele')
    try:
        fd = os.open(path, os.O_RDONLY | _nofollow())
    except OSError as e:
        raise BrzaError(f'{path} não pôde ser lido ({e})') from None
    with os.fdopen(fd, 'r', encoding='utf-8') as handle:
        return handle.read()


def _write_nofollow(path: Path, text: str) -> None:
    """Grava `text` em `path` com modo 0600, sem seguir link."""
    if _is_link(path):
        raise BrzaError(f'{path} é um link; não escrevo através dele')
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _nofollow()
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as e:
        raise BrzaError(f'{path} não pôde ser escrito ({e})') from None
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(text)
    except Exception:
        raise


def _resolved_in_own_dir(leaf: Path, path: Path) -> bool:
    """O caminho resolvido de `path` fica no diretório `leaf` deste workstream. O `memory/` de outro workstream, ainda
    que dentro de `.worktrees`, não serve."""
    if _is_link(leaf):
        return False
    resolved = Path(os.path.realpath(path))
    base = Path(os.path.realpath(leaf)) if leaf.exists() else Path(os.path.abspath(leaf))
    return _under(base, resolved)


def _private_subdir(root: Path, *parts: str) -> Path:
    """`root/parts` como diretório real, modo 0700. Um link só vale se o destino resolvido fica nesse próprio
    diretório; o `memory/` de outro workstream é recusa. Não cria diretório através de link."""
    current = Path(os.path.realpath(root))
    if not current.is_dir():
        raise BrzaError(f'{root} não é um diretório')
    leaf = current.joinpath(*parts)
    for part in parts:
        if part in ('', '.', '..'):
            raise BrzaError(f'caminho fora de {current}')
        nxt = current / part
        if _is_link(nxt):
            if not _resolved_in_own_dir(leaf, nxt):
                raise BrzaError(f'{nxt} resolve fora do memory do próprio workstream')
            current = Path(os.path.realpath(nxt))
            if not current.is_dir():
                raise BrzaError(f'{nxt} não é um diretório')
            continue
        if not nxt.exists():
            os.mkdir(nxt, 0o700)
        if not nxt.is_dir():
            raise BrzaError(f'{nxt} não é um diretório')
        os.chmod(nxt, 0o700)
        if not _under(current, nxt):
            raise BrzaError(f'{nxt} fica fora de {current}')
        current = nxt
    return current


def set_auto_memory(root: Path, memory: Path) -> bool:
    """Grava `autoMemoryDirectory` = `memory` (absoluto) em <root>/.claude/settings.local.json, com merge: as outras
    chaves ficam. Devolve se o arquivo mudou. Link no lugar do arquivo ou do diretório é recusa, sem escrever através
    dele. JSON ilegível ou que não é objeto vira BrzaError, sem sobrescrever. O arquivo fica com modo 0600."""
    directory = root / '.claude'
    if _is_link(directory):
        raise BrzaError(f'{directory} é um link; não escrevo através dele')
    if not directory.exists():
        _mkdir_private(directory)
    elif not directory.is_dir():
        raise BrzaError(f'{directory} não é um diretório')
    path = directory / 'settings.local.json'
    settings = {}
    if path.exists() or _is_link(path):
        try:
            settings = json.loads(_read_nofollow(path) or '{}')
        except ValueError as e:
            raise BrzaError(f'{path} não é JSON legível ({e}); conserte à mão') from None
        if not isinstance(settings, dict):
            raise BrzaError(f'{path} não é um objeto JSON; conserte à mão')
    if settings.get('autoMemoryDirectory') == str(memory):
        return False
    settings['autoMemoryDirectory'] = str(memory)
    _write_nofollow(path, json.dumps(settings, indent=2, ensure_ascii=False) + '\n')
    return True


def setup_memory(tree: Path) -> bool:
    """A memória da sessão do worktree de workstream `tree`: cria <tree>/memory/, vazio, modo 0700 e sem commit, e
    aponta o `autoMemoryDirectory` do settings.local.json para ele. Devolve se algo mudou; idempotente. Link no lugar
    de `memory/` é recusa."""
    tree = Path(os.path.realpath(tree))
    existed = (tree / 'memory').is_dir() and not _is_link(tree / 'memory')
    memory = _private_subdir(tree, 'memory')
    return set_auto_memory(tree, memory) or not existed


class MemoryLink:
    """O apontamento da memória de um checkout de código para o workstream, sem imprimir.

    `memory` é o `memory/` do workstream quando o `autoMemoryDirectory` ficou nele. `memory_line` e `agent_line` são o
    texto desse apontamento. `refused` é a ligação recusada porque o destino resolvido saiu do `memory/` deste
    workstream: o ponteiro que já havia no checkout fica."""

    def __init__(self, memory, memory_warning, memory_line, agent_warning, agent_line, refused=False):
        self.memory = memory
        self.memory_warning = memory_warning
        self.memory_line = memory_line
        self.agent_warning = agent_warning
        self.agent_line = agent_line
        self.refused = refused


def _same_directory(link: Path, target: Path) -> bool:
    """Se o link já cai no alvo. No Windows o mesmo diretório pode diferir na caixa e na barra; o `realpath` com a
    caixa normalizada cobre o Git Bash e o Python do Windows. No POSIX, equivale ao caminho resolvido."""
    try:
        if link.resolve() == target.resolve():
            return True
    except OSError:
        pass
    try:
        return os.path.normcase(os.path.realpath(link)) == os.path.normcase(os.path.realpath(target))
    except OSError:
        return False


def symlink_directory(link: Path, target: Path) -> None:
    """Cria o link de diretório `link` → `target`. No Windows a marca de diretório é obrigatória: sem ela o link nasce
    como arquivo e a memória dos agentes não entra na pasta. No POSIX a marca é ignorada."""
    link.symlink_to(target, target_is_directory=True)


def _link_target(link: Path) -> Path:
    raw = os.readlink(link)
    return Path(raw) if os.path.isabs(raw) else link.parent / raw


def _points_at_worktrees(link: Path, workspace: Path) -> bool:
    """Se o link cai em `<workspace>/.worktrees`. Diretório real não é ponteiro."""
    if not _is_link(link):
        return False
    return _under(workspace / '.worktrees', _link_target(link))


def _points_at_these_worktrees(link: Path, workstream: Path) -> bool:
    """Se o link cai no `.worktrees` deste workstream. Link de fora dele não é ponteiro nosso."""
    root = Path(os.path.realpath(workstream))
    trees = root.parent
    if trees.name != '.worktrees' or not _is_link(link):
        return False
    return _under(trees, _link_target(link))


def link_workstream_memory(checkout: Path, workstream: Path, *, session: bool = True,
                           agents: bool = True) -> MemoryLink:
    """Liga a memória do `checkout` ao workstream: cria `<workstream>/memory` (0700) e aponta o `autoMemoryDirectory`
    para ele, e `.claude/agent-memory` é um link para o do workstream. Idempotente. Os dois destinos são conferidos
    antes de gravar qualquer ponteiro do checkout: recusa de um deixa o `autoMemoryDirectory` e o link onde estavam.
    Link que já cai em `.worktrees` e aponta para outro workstream é refeito; o conteúdo fica no destino antigo.
    Link de fora de `.worktrees` não é trocado, e o aviso diz isso. Diretório real no lugar do link não é substituído.
    Destino resolvido fora do `memory/` deste workstream recusa a ligação. Não imprime."""
    checkout = Path(checkout)
    memory, memory_warning = None, None
    if session:
        try:
            memory = _private_subdir(workstream, 'memory')
        except BrzaError as e:
            memory_warning = f'aviso:    sem a memória do workstream em {checkout}: {e}'
            if 'fora do memory' in str(e):
                return MemoryLink(None, memory_warning, None, memory_warning, None, refused=True)
    link = checkout / '.claude' / 'agent-memory'
    target, agent_warning = None, None
    if agents:
        try:
            target = _private_subdir(workstream, '.claude', 'agent-memory')
        except (BrzaError, OSError) as e:
            agent_warning = f'aviso:    sem o link da memória dos agentes em {link}: {e}'
            if 'fora do memory' in str(e):
                return MemoryLink(None, memory_warning, None, agent_warning, None, refused=True)
    memory_path, memory_line = None, None
    if memory is not None:
        try:
            set_auto_memory(checkout, memory)
        except BrzaError as e:
            memory_warning = f'aviso:    sem a memória do workstream em {checkout}: {e}'
            if 'fora do memory' in str(e):
                return MemoryLink(None, memory_warning, None, agent_warning or memory_warning, None, refused=True)
        else:
            memory_path = memory
            settings = checkout / '.claude' / 'settings.local.json'
            memory_line = f'memória:  {memory}  (autoMemoryDirectory em {settings})'
    agent_line = None
    if target is not None:
        try:
            parent = link.parent
            if _is_link(parent):
                raise BrzaError(f'{parent} é um link; não crio o link da memória através dele')
            if not parent.exists():
                _mkdir_private(parent)
            if _is_link(link):
                if _same_directory(link, target):
                    pass
                elif _points_at_these_worktrees(link, workstream):
                    os.unlink(link)
                    symlink_directory(link, target)
                    agent_line = f'agentes:  {link} -> {target}'
                else:
                    agent_warning = (f'aviso:    {link} é um link de fora de .worktrees para '
                                     f'{os.path.realpath(link)}; não o troquei')
            elif link.exists():
                agent_warning = (f'aviso:    {link} já existe e não é um link; não o substituí, e a memória dos agentes '
                                 f'fica aí, fora do workstream ({target})')
            else:
                symlink_directory(link, target)
                agent_line = f'agentes:  {link} -> {target}'
        except (BrzaError, OSError) as e:
            agent_warning = f'aviso:    sem o link da memória dos agentes em {link}: {e}'
            if 'fora do memory' in str(e):
                return MemoryLink(None, memory_warning, None, agent_warning, None, refused=True)
    return MemoryLink(memory_path, memory_warning, memory_line, agent_warning, agent_line)


def project_memory_warning(checkout: Path, branch: str | None = None, reason: str | None = None, *,
                           default_in_use: bool, resolved: bool = False) -> str:
    """O aviso do lançamento. Sem workstream, diz que ele não foi resolvido. Com workstream resolvido e destino
    recusado, diz que o destino foi recusado. O caminho é o nome do checkout mais `.claude`, não o absoluto. Só diz
    que a memória padrão está em uso quando não restou ponteiro."""
    where = f'{Path(checkout).name}/.claude'
    if resolved:
        text = 'aviso: workstream resolvido, mas o destino da memória foi recusado'
    else:
        text = 'aviso: sem workstream resolvível'
    if branch:
        text += f' (branch {branch})'
    if reason:
        text += f': {reason}'
    if default_in_use:
        return text + f'; memória padrão em uso ({where})'
    return text + f'; a memória de workstream permanece ({where})'


def checkout_root(path: Path) -> Path:
    """A raiz do checkout git de `path`. Fora de um repositório, devolve `path`."""
    try:
        return Path(git('rev-parse', '--show-toplevel', cwd=path).strip())
    except BrzaError:
        return Path(path)


def _clear_workstream_auto_memory(checkout: Path, workspace: Path) -> bool:
    """Tira `autoMemoryDirectory` quando ele aponta para `<workspace>/.worktrees`. Devolve se a chave não aponta mais
    para um workstream. Arquivo que é link não é editado: o ponteiro velho permanece."""
    path = checkout / '.claude' / 'settings.local.json'
    if not path.exists() and not _is_link(path):
        return True
    if _is_link(path) or _is_link(checkout / '.claude'):
        return False
    try:
        settings = json.loads(_read_nofollow(path) or '{}')
    except (BrzaError, ValueError):
        return False
    if not isinstance(settings, dict):
        return False
    current = settings.get('autoMemoryDirectory')
    if not isinstance(current, str) or not _under(workspace / '.worktrees', Path(current)):
        return True
    settings.pop('autoMemoryDirectory', None)
    try:
        _write_nofollow(path, json.dumps(settings, indent=2, ensure_ascii=False) + '\n')
    except BrzaError:
        return False
    return True


def _memory_pointer_remains(checkout: Path, workspace: Path) -> bool:
    """Se o checkout ainda tem ponteiro: um link em `.claude/agent-memory`, ou `autoMemoryDirectory` dentro de
    `.worktrees`. Diretório real no lugar do link é a memória do projeto, e não conta."""
    link = checkout / '.claude' / 'agent-memory'
    if _is_link(link):
        return True
    path = checkout / '.claude' / 'settings.local.json'
    if _is_link(path) or _is_link(checkout / '.claude'):
        return True
    if not path.is_file():
        return False
    try:
        settings = json.loads(_read_nofollow(path) or '{}')
    except (BrzaError, ValueError):
        return True
    if not isinstance(settings, dict):
        return True
    current = settings.get('autoMemoryDirectory')
    return isinstance(current, str) and _under(workspace / '.worktrees', Path(current))


def release_workstream_memory(checkout: Path, workspace: Path) -> bool:
    """Tira do checkout o ponteiro que ainda aponta para um workstream: apaga o link `.claude/agent-memory` e a chave
    `autoMemoryDirectory`. O diretório do workstream fica. Diretório real no lugar do link fica. Devolve se a memória
    padrão ficou em uso, isto é, se não restou link nem chave apontando para um workstream."""
    link = checkout / '.claude' / 'agent-memory'
    if _points_at_worktrees(link, workspace):
        try:
            os.unlink(link)
        except OSError:
            return False
    if _is_link(link):
        return False
    return _clear_workstream_auto_memory(checkout, workspace)


def ensure_code_memory(checkout: Path, environ: dict | None = None) -> None:
    """No papel `code`, liga a memória do checkout ao workstream do plano da branch. Link que já cai em `.worktrees`
    e aponta para outro workstream é refeito. Link de fora de `.worktrees` fica, com aviso. Ligação recusada não solta
    o ponteiro anterior. Sem workstream, tira só o ponteiro que ainda aponta para um workstream; diretório real fica.
    O aviso diz que a memória padrão está em uso só quando não restou ponteiro. Fora do papel `code`, não faz nada.
    Não levanta, para o lançamento seguir. `environ` é o da chamada, para o papel sair do mesmo lugar que o resto."""
    checkout = Path(checkout)
    try:
        _ensure_code_memory(checkout, environ)
    except Exception as e:
        print(project_memory_warning(checkout, None, str(e), default_in_use=False), file=sys.stderr)


def _plan_of_branch(manifest: dict, branch: str):
    """O número do plano na branch do código, pelo `[code].plan_branch` do manifesto, ou None."""
    if not branch:
        return None
    found = brza_root.plan_branch(manifest).match(branch)
    return found.group(1) if found else None


def _fallback_memory(checkout: Path, workspace: Path, branch: str, reason: str) -> None:
    default = release_workstream_memory(checkout, workspace)
    print(project_memory_warning(checkout, branch or None, reason, default_in_use=default), file=sys.stderr)


def _ensure_code_memory(checkout: Path, environ: dict | None) -> None:
    found = brza_root.find(checkout, environ, branch=True)
    if found is None or found.role != 'code':
        return
    branch = found.branch or ''
    number = _plan_of_branch(found.manifest, branch)
    if number is None:
        reason = 'a branch não traz pln-NNN' if branch else 'a branch não foi lida'
        _fallback_memory(checkout, found.root, branch, reason)
        return
    try:
        tree = workstream_root(workstream_of_plan(number, found.root), found.root)
    except (Refused, BrzaError) as e:
        _fallback_memory(checkout, found.root, branch, str(e))
        return
    linked = link_workstream_memory(checkout, tree)
    if linked.refused:
        print(project_memory_warning(checkout, branch or None,
                                     'o caminho resolvido fica fora do memory deste workstream',
                                     default_in_use=not _memory_pointer_remains(checkout, found.root),
                                     resolved=True),
              file=sys.stderr)
        return
    for warning in (linked.memory_warning, linked.agent_warning):
        if warning:
            print(warning, file=sys.stderr)


# O --agents do claude

# A ordem das chaves de cada agente no JSON; as outras vêm depois, em ordem alfabética.
AGENT_KEYS = ('description', 'prompt', 'model', 'tools', 'memory', 'effort')
# No frontmatter do Claude, estas chaves aceitam a lista separada por vírgula; no --agents, são array.
AGENT_LIST_KEYS = ('tools', 'disallowedTools', 'skills')


def _scalar(text: str):
    """Um valor YAML simples: o entre aspas, o inteiro, o booleano; o resto, o texto."""
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in '"\'':
        return text[1:-1]
    if text in ('true', 'false'):
        return text == 'true'
    if re.fullmatch(r'-?\d+', text):
        return int(text)
    return text


def parse_frontmatter(text: str) -> tuple[dict, str] | None:
    """O frontmatter YAML simples e o corpo de um .md, ou None sem `---` na primeira linha. Entende `chave: valor`,
    lista inline `[a, b]`, lista em `- item` nas linhas de baixo e o texto em bloco `|` ou `>`."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != '---':
        return None
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == '---')
    except StopIteration:
        return None
    meta: dict = {}
    i = 1
    while i < end:
        m = re.fullmatch(r'([A-Za-z_][\w-]*):\s*(.*)', lines[i].rstrip())
        i += 1
        if not m:
            continue
        key, value = m.group(1), m.group(2).strip()
        rest = []
        while i < end and (not lines[i].strip() or lines[i][0] in ' \t' or lines[i].startswith('- ')):
            rest.append(lines[i])
            i += 1
        items = [r.strip()[2:].strip() for r in rest if r.strip().startswith('- ')]
        if value in ('|', '>', '|-', '>-'):
            parts = [r.strip() for r in rest]
            meta[key] = ('\n' if value[0] == '|' else ' ').join(parts).strip()
        elif value.startswith('[') and value.endswith(']'):
            meta[key] = [_scalar(v) for v in value[1:-1].split(',') if v.strip()]
        elif not value and items:
            meta[key] = [_scalar(v) for v in items]
        elif key in AGENT_LIST_KEYS and ',' in value:
            meta[key] = [v.strip() for v in value.split(',') if v.strip()]
        else:
            meta[key] = _scalar(value)
    for key in AGENT_LIST_KEYS:
        if isinstance(meta.get(key), str):
            meta[key] = [meta[key]]
    return meta, '\n'.join(lines[end + 1:]).strip()


def agents_json(workspace: Path | None = None) -> str | None:
    """O JSON do `claude --agents` com os subagentes de <workspace>/.claude/agents/*.md, na ordem dos nomes:
    {nome: {description, prompt, model, tools?, memory?, effort?, …}}. O nome é o `name` do frontmatter ou o do arquivo;
    o prompt é o corpo. Arquivo sem frontmatter fica de fora. Sem o diretório, ou sem agente, devolve None."""
    folder = Path(workspace or require_workspace()) / '.claude' / 'agents'
    if not folder.is_dir():
        return None
    agents = {}
    for path in sorted(folder.glob('*.md')):
        parsed = parse_frontmatter(path.read_text())
        if parsed is None:
            continue
        meta, body = parsed
        name = str(meta.pop('name', path.stem))
        agent = {'prompt': body, **meta}
        ordered = [k for k in AGENT_KEYS if k in agent] + sorted(k for k in agent if k not in AGENT_KEYS)
        agents[name] = {k: agent[k] for k in ordered}
    if not agents:
        return None
    return json.dumps(dict(sorted(agents.items())), ensure_ascii=False, separators=(',', ':'))
