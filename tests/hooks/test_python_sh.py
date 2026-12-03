"""O `python.sh` dos hooks: a BRZA_PYTHON sem sonda; o python3 quando responde; o python quando o python3 é o atalho
da Microsoft Store (sai com 49); sem Python, sai com 0 calado. O stdin do hook chega ao script.

Roda o sh de verdade, com um PATH só com os intérpretes falsos do teste e as ferramentas do sh.

    python3 -m unittest discover -s tests/hooks
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
HOOKS = os.path.normpath(os.path.join(HERE, "..", "..", "core", ".claude", "hooks"))
SH = shutil.which("sh")

# O script que os hooks rodariam: diz por qual intérprete veio, os argumentos e o stdin
PROBE = 'import os, sys\nprint(os.environ.get("VIA"), sys.argv[1:], sys.stdin.read())\n'


@unittest.skipUnless(SH, "sem sh no PATH")
class PythonShTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = temp.name
        self.hooks = os.path.join(self.base, "hooks")
        self.bin = os.path.join(self.base, "bin")
        os.makedirs(self.hooks)
        os.makedirs(self.bin)
        with open(os.path.join(HOOKS, "python.sh"), encoding="utf-8") as f:
            script = f.read()
        with open(os.path.join(self.hooks, "python.sh"), "w", encoding="utf-8", newline="\n") as f:
            f.write(script)
        with open(os.path.join(self.hooks, "probe.py"), "w", encoding="utf-8", newline="\n") as f:
            f.write(PROBE)
        # As ferramentas do sh (o dirname) e nenhum outro Python: o do sistema ficaria fora do teste
        tools = {os.path.dirname(SH), os.path.dirname(shutil.which("dirname") or SH)}
        self.path = os.pathsep.join([self.bin, *sorted(tools)])

    def interpreter(self, name, probe_exit=0):
        """Um intérprete falso em bin/: a sonda (`-c ''`) sai com `probe_exit`; o resto roda o Python do teste com VIA."""
        path = os.path.join(self.bin, name)
        real = sys.executable.replace("\\", "/")
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(f'#!/bin/sh\n[ "$1" = "-c" ] && exit {probe_exit}\nVIA={name} exec "{real}" "$@"\n')
        os.chmod(path, 0o755)
        return path

    def run_sh(self, *args, env=None, stdin=""):
        environment = {k: v for k, v in os.environ.items() if k != "BRZA_PYTHON"}
        environment.update({"PATH": self.path, **(env or {})})
        return subprocess.run([SH, os.path.join(self.hooks, "python.sh"), *args], input=stdin, text=True,
                              capture_output=True, env=environment, timeout=60)

    def test_python3_that_answers_runs_the_script_with_the_args_and_the_stdin(self):
        self.interpreter("python3")
        self.interpreter("python")
        out = self.run_sh("probe.py", "turn", stdin='{"hook": 1}')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "python3 ['turn'] {\"hook\": 1}")

    def test_python3_of_the_store_falls_to_python(self):
        self.interpreter("python3", probe_exit=49)
        self.interpreter("python")
        out = self.run_sh("probe.py", "subagent")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "python ['subagent']")

    def test_brza_python_wins_without_a_probe(self):
        self.interpreter("python3", probe_exit=49)
        chosen = self.interpreter("escolhido", probe_exit=1)  # a sonda falharia: prova que não houve sonda
        out = self.run_sh("probe.py", "pre", env={"BRZA_PYTHON": chosen.replace("\\", "/")})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "escolhido ['pre']")

    def test_without_any_python_it_exits_zero_and_quiet(self):
        self.interpreter("python3", probe_exit=49)
        out = self.run_sh("probe.py", "turn")
        self.assertEqual((out.returncode, out.stdout, out.stderr), (0, "", ""))

    def test_a_script_outside_this_folder_is_refused(self):
        outside = os.path.join(self.base, 'escaped.py')
        with open(outside, 'w', encoding='utf-8') as handle:
            handle.write('print("ESCAPED")\n')
        out = self.run_sh('../escaped.py')
        self.assertEqual(out.returncode, 2)
        self.assertIn('nome desta pasta', out.stderr)
        self.assertNotIn('ESCAPED', out.stdout)

    def test_without_the_script_it_says_the_usage(self):
        out = self.run_sh()
        self.assertEqual(out.returncode, 2)
        self.assertIn("uso: python.sh", out.stderr)


class HookCommandTest(unittest.TestCase):
    def test_every_hook_runs_through_python_sh(self):
        import json
        with open(os.path.join(HOOKS, "..", "settings.hooks.json"), encoding="utf-8") as f:
            hooks = json.load(f)["hooks"]
        commands = [h["command"] for groups in hooks.values() for g in groups for h in g["hooks"]]
        self.assertEqual(len(commands), 10)
        for command in commands:
            with self.subTest(command=command):
                self.assertTrue(command.startswith('sh "${BRZA_WORKSPACE:-$CLAUDE_PROJECT_DIR}/.claude/hooks/python.sh" '))
                self.assertTrue(command.endswith(" || true"))
                self.assertNotIn("python3", command)


if __name__ == "__main__":
    unittest.main()
