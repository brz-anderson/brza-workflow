#!/bin/sh
# O Python dos hooks do settings.json: roda o script desta pasta com o primeiro Python que responde.
#
#   sh .claude/hooks/python.sh <script.py> [argumentos]
#
# A ordem: a BRZA_PYTHON, quando definida, sem sonda; senão o python3, se `python3 -c ''` sai com 0; senão o python.
# No Windows, o python3 do PATH costuma ser o atalho da Microsoft Store, que sai com 49 sem rodar nada: a sonda o pula.
# Sem Python que responda, sai com 0 calado, como o `|| true` do comando, para não barrar a sessão. O stdin do hook
# chega inteiro ao script: a sonda não o lê.

script=$1
[ -n "$script" ] || { echo "uso: python.sh <script.py> [argumentos]" >&2; exit 2; }
# O script é um arquivo desta pasta, pelo nome, sem pasta.
case $script in
  ''|*[/\\]*|..|.*|*[!A-Za-z0-9._-]*)
    echo "python.sh: o script tem que ser um nome desta pasta" >&2
    exit 2
    ;;
esac
shift

if [ -n "$BRZA_PYTHON" ]; then
  py=$BRZA_PYTHON
elif python3 -c '' </dev/null >/dev/null 2>&1; then
  py=python3
elif python -c '' </dev/null >/dev/null 2>&1; then
  py=python
else
  exit 0
fi

exec "$py" "$(dirname "$0")/$script" "$@"
