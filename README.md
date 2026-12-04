# brza-workflow

O núcleo de uma norma de trabalho com agentes, para um **workspace de notas ao lado de um repositório de código**. O
workspace guarda os planos, o registro do que foi feito, as decisões e a norma dos agentes; o código fica no
repositório dele.

O `brza init` monta um workspace desses num diretório vazio. O `brza sync` traz depois cada mudança da norma, sem tocar
a parte que é só do workspace.

## O que vem no núcleo

| Pasta | O que é | Vai ao workspace? |
| :-- | :-- | :-- |
| `core/` | A norma: `AGENTS.md`, `CLAUDE.md`, `plans/README.md`, `work/README.md`, as skills e os papéis em `.claude/`, os hooks de medição e da trava do `/compact`, os scripts da medição | Sim, pelo `brza sync`, renderizado com o manifesto |
| `templates/` | O que o `brza init` escreve uma vez: o manifesto, o `settings.json`, o `README.md`, a `.claude/rules/workspace.md`, as pastas de notas, o índice vazio | Sim, só no init; depois é local |
| `packages/client/` | O pacote opcional do cliente — o `claude-brza` do chat, o `brza-sessions`, o `brza-run`, o `brza-doctor`, o `brza-print`, o `brza-devices` e o bloco do shell | Só com `packages = ["client"]` no manifesto |
| `packages/mcp/` | O servidor MCP residente — o `brza-mcp` (`serve`, `start`, `stop`, `status`, `url`, `token`, `config`), em Python stdlib, sob o launchd, com a política no `<BRZA_WORKSPACE>/brza.toml` e as sobreposições do `brza mcp config`; `brza mcp <verbo>` chega a ele pelo despacho `brza-<sub>` | Não: roda deste checkout, ligado pelo `brza install --mcp` |
| `bin/` | O CLI: `brza init`, `brza sync`, `brza note`, `brza register`, `brza where`, `brza install`, `brza agents` | Não: roda deste checkout |
| `tests/` | Os testes do CLI, dos hooks, do MCP e do checador de notas | Não |

A norma em `core/` é molde. Onde o texto depende do workspace, ele traz `{{tabela.chave}}`, como `{{workspace.name}}`
ou `{{author.email}}`, e o valor vem do `.brza/workspace.toml` do workspace.

## Requisitos

- **git**, com um remote para o workspace, se ele for sincronizar.
- **Python 3.10 ou mais** para o CLI e os testes dele. Os hooks e o `brza_root` rodam também no 3.9 do macOS, porque o
  `.claude/hooks/python.sh` os chama com a `BRZA_PYTHON` ou, sem ela, com o `python3` ou o `python` que responder.
- **No Windows**, o Git Bash, e a `BRZA_PYTHON` com o caminho do Python quando o `python3` do PATH é o atalho da
  Microsoft Store: os scripts que a norma manda rodar vão por `"${BRZA_PYTHON:-python3}"`. O `brza install --all` escreve em `~/.local/bin` um sh no lugar de cada link e liga o `brza`, o
  despacho do `brza <sub>`, que no macOS é o CLI do app.
- **Claude Code**. O `CLAUDE.md` do núcleo abre com `@AGENTS.md`, para a norma carregar sem configuração de usuário.

## Instalar, uma vez por máquina

```bash
git clone https://github.com/brz-anderson/brza-workflow ~/Projects/brza-workflow
```

```bash
~/Projects/brza-workflow/bin/brza-install --all
```

O `--all` liga os `brza-*` de `bin/` em `~/.local/bin`, inclusive o próprio `brza-install`. Daí em diante, `brza
install` basta:

- `--client`: o pacote do cliente;
- `--mcp`: o pacote do servidor MCP (`brza-mcp`). A porta, em ordem: `--port`, `BRZA_MCP_PORT`, o `[mcp] port` do
  `brza.toml` do workspace e `4242`; `brza mcp url` imprime a URL do `/mcp`. O `claude-brza` e a função `claude` exportam
  o `BRZA_MCP_TOKEN` quando o `~/.brza/runtime/mcp.token` existe;
- `--local <workspace>`: os scripts próprios de um workspace, em `scripts/brza/`;
- `--relink`: troca um link que aponta para outro lugar; sem ele, o install recusa tudo antes de mexer em qualquer
  link;
- `--dry-run`: mostra o que faria.

## Montar um workspace

```bash
brza init ~/Projects/meu-workspace --name meu-workspace --code ~/Projects/meu-app --title "Meu App"
```

- **O que escreve:** o manifesto, a norma renderizada, o `settings.json` com os hooks e a identidade git, as pastas de
  notas e o índice vazio.
- **A conferência:** o checador de notas tem de passar, e nada do que foi escrito pode citar outro workspace.
- **Os nomes proibidos da máquina:** os nomes de outro workspace que não ficam no código vão a
  `~/.config/brza/foreign.txt` (ou `$XDG_CONFIG_HOME/brza/foreign.txt`), ao lado do registro e fora do git: um nome
  por linha, e o que vem depois de `#` é comentário. A conferência recusa esses nomes junto com os do código. Sem o
  arquivo, ela segue só com os do código; o arquivo que existe e não se lê é recusado antes de escrever.
- **O fim:** um commit local, sem push, e o registro do par workspace → código em `~/.config/brza/workspaces.toml`.
- **O que recusa:** diretório que não esteja vazio, e código já ligado a outro workspace.
- **A identidade:** vem do `git config --global user.*`, ou de `--author-name`, `--author-email` e `--author-login`.
  O login sai do noreply do GitHub, quando o e-mail é um.
- **O cliente:** o pacote só entra com `--package client`.

## Acompanhar a norma

```bash
brza sync
```

- **De onde lê:** do commit da `core.ref` do manifesto (por padrão, `master`). O `.brza/core.lock` grava o sha256 de
  cada arquivo e o commit de onde veio.
- **O arquivo editado à mão:** é recusado com o diff, e o sync sai com 1. O `--force <caminho>` o sobrescreve.
- **O que saiu do núcleo:** é apagado, só se ninguém o editou.
- **O `settings.json`:** muda só na chave `hooks`.
- **O que nunca toca:** o manifesto, o índice, o `README.md` e a `.claude/rules/workspace.md`.
- **O commit:** vai à branch da norma do workspace, com `brza-workflow@<sha7>` na mensagem. Depois, o `brza note sync`
  leva a norma a cada worktree de workstream. O `--core-only` para antes disso, e o `--dry-run` não escreve nada.

## Mais de um workspace na máquina

O `brza where` diz o workspace do diretório atual e o papel dele:
- **`notes`:** dentro do workspace, pelo `.brza/workspace.toml`.
- **`code`:** dentro do repositório de código, pelo registro.

O `brza register <raiz> [--code <caminho>]` liga o código numa segunda máquina, onde ele mora noutro caminho.

O pacote do cliente traz o bloco do shell em `packages/client/shell/brza.zsh`. Carregue-o no `~/.zshrc`:

```zsh
source "$HOME/Projects/brza-workflow/packages/client/shell/brza.zsh"
```

Com ele, a função `claude` sobe com o `--settings` do workspace certo. Fora de workspace, ela chama a sua
`brza_claude_fallback`, se você a definir, e senão o `claude` de sempre.

## Sessões no BrzA Studio

O pacote do cliente abre chats pelo nome com `brza sessions`. O `--agent <id>` escolhe o agente; sem ele, o padrão
continua sendo `claude`. O alias `agy` é enviado ao app como `antigravity`.
Rode de dentro do workspace ou informe sua raiz em `BRZA_WORKSPACE`, para localizar o mapa de sessões, inclusive
quando o `--checkout` aponta para outro repositório.

```bash
brza sessions correcao-cli --agent codex --checkout "$HOME/Projects/brza-workflow"
```

A abertura usa `worker-start` e requer a identidade da própria sessão coordenadora (`ORCA_AGENT_SESSION_ID` ou
`ORCA_TERMINAL_HANDLE`). O app segue a preferência Chat dos agentes; o recibo é conferido antes de registrar o
nome. `--model` e `--effort` escolhem o modelo e o esforço, com `--effort` exigindo `--model`. Se uma abertura
ficar sem resultado comprovado, o arquivo `.sessions/pending-*.json` conserva o recibo para recuperação, e o
mesmo nome não é relançado automaticamente.

O `--title` define o título da aba; sem ele, usa o nome. Com `--rename`, Claude recebe `/rename` na fila depois
do briefing inicial; Codex usa o título da aba como nome; Grok e Antigravity mantêm o nome no mapa. O `--wait`
de abertura espera o id do provedor e, com `--rename`, a confirmação do nome nos runtimes que suportam.
Somente Claude usa as checagens de `claude-brza` e hooks. No `claude`, com o checkout no papel `code`, a abertura liga
antes a memória do workstream do plano da branch: o `autoMemoryDirectory` e o `.claude/agent-memory`. Trocar de plano
refaz o link. Sem workstream resolvível, o ponteiro que ainda aponta para um workstream sai e a memória volta a ser a
padrão; o aviso em stderr diz isso só quando não sobrou ponteiro. O `claude-brza` e a função `claude` fazem o mesmo.

As personas enviam `status` com `dispatchId` e `round_id` ao concluir cada rodada. Só enviam `worker_done`
quando a coordenação pede o encerramento: isso arma o fechamento automático em cerca de dois minutos,
com o botão **Manter aberto** acima do input. O mapa `.sessions/sessions.jsonl` conserva nome, agente,
modelo, esforço, Run, Dispatch, remetentes, recibos e latência, fora do git.

```bash
brza sessions send persona --text "Faça a próxima rodada" --json
```

O `send` mantém a forma posicional `send <nome> <texto>` e aceita vários nomes ou `--prefix`, `--text` ou `--file`.
Devolve o recibo real com `status` e `operation`; repetir com `--operation` exige um alvo e o mesmo texto.
A saída é 0 em `accepted`/`queued`, 1 em recusa e 75 em `pending`/`unknown`; `sent` só é verdadeiro nos dois primeiros.

```bash
brza sessions wait persona --timeout 120 --json
```

O `wait` observa a mailbox do Run da própria coordenação, sem consumir nem confirmar mensagens, recupera eventos já
entregues ao chat e exige o remetente, o Dispatch e a rodada do último envio. Devolve `done`, `pending`, `timed_out`
e os `events` observados, preservando perguntas e escalations para a coordenação. `--any` volta no primeiro término;
`--marker ARQUIVO:REGEX` confirma o marcador. Chats antigos sem Dispatch usam estado, `updatedAt` posterior ao envio
e saída da fila. `blocked`, `failed` e `ended_without_marker` aparecem explicitamente; timeout sai 75.

`read <nome> --last` traz a última resposta ou pergunta pendente, sem cursor. `list --prefix` acrescenta `agent`,
`model`, `effort`, `updated_at`, `last_latency_s`, `last_turn_at`, `dispatch` e `auto_release_at` ao contrato anterior.
`model <nome> <modelo> --effort <esforço>` aplica modelo antes de esforço e registra cada mudança aceita.
`usage` soma o Claude pelo hook da sessão e lê os últimos totais do Codex no rollout, somente em tokens.
O Grok lê o `usage.json` quando o arquivo existe; sem ele, sai `unmeasured`, como o Antigravity. A medição pode ser
consultada após o fechamento automático da aba.

`close` e `close --prefix` pedem `worker_done` a workers ativos e devolvem `closing`, sem declarar fechamento.
Em workers encerrados, usam `worker-release`; `--force` solicita parada guardada e só libera após `stopped` e
settlement confirmados. `stop_unknown`, `release_unknown` e `retained` não significam fechamento e não causam nova
tentativa cega. `close --keep-open` usa `worker-keep-open`. Chats legados sem Dispatch mantêm o fechamento direto
com a guarda de `--force`; `--keep-open` requer Dispatch. O leitor de uso não altera `measure.py`.

## O índice das notas

A branch da norma do workspace guarda, além da norma, o `.brza/index.jsonl`: uma linha por plano (`PLN-NNN`), revisão
(`REV-NNN`), issue (`issue:<slug>` ou `MIG-NNN`) ou decisão (`decision:<slug>`) criada ou alterada, em qualquer
workstream.

- **Quem escreve:** só o `brza note`. `brza note plan-open`, `brza note review-open` e `brza note migration-open`
  reservam o próximo número sequencial (`PLN-NNN`, `REV-NNN`, `MIG-NNN`) no índice sem `commit`; o primeiro
  `brza note commit` da nota registra a transição de reserva para nota materializada (com `commit`), e os commits
  seguintes acrescentam linha `changed` quando caminho, H1, `description`, `status`, `phase`, `opened`, `priority`,
  `blocks`, `deadline`, `owner`, `type`, `depends_on`, `estimate_h` ou `remaining_h` mudam, sem checkout.
- **O campo `session`:** identifica a sessão da operação que produziu a linha do índice (inclusive em
  `brza note index --rebuild`, que registra a sessão que executa a reconstrução, sem certificar autoria histórica).
- **A listagem (`brza note ls`):** lista issues (incluindo `MIG-NNN`) e decisões materializadas de todos os workstreams
  pelo estado vigente do índice local (`--status open|all`, `--sort opened|priority|deadline`) e aceita `--refresh` para
  atualizar via `fetch` antes de listar (se dados desatualizados aparecerem com frequência, o `fetch` passa a ser o
  padrão — R12.3).
- **A concorrência:** o `.gitattributes` liga o `merge=union`, para dois acréscimos simultâneos não conflitarem.
- **O reparo:** o `brza note index --rebuild` reconstrói o índice pelas branches.

## Testes

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests/cli
```

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests/hooks
```

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests/mcp
```

```bash
PYTHONDONTWRITEBYTECODE=1 python3 tests/notes-checker/run.py
```

O `tests/hooks` também roda no `/usr/bin/python3`. O teste de ouro, `tests/hooks/test_golden_render.py`, confere que o
núcleo renderizado com os valores do primeiro workspace, o `brza-workspace`, reproduz a norma dele, salvo a lista
fechada de `tests/hooks/golden_differences.py`.

## De onde veio

O núcleo saiu do `brz-anderson/brza-workspace` em 2026-10-31, pelo PLN-006 de lá. O `brza-workspace` é o primeiro
workspace que o segue pelo `brza sync`.
