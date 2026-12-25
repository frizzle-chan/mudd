"""Run an installed tool: run_module.py <name> [args...]

As `python -m <name>`, or, for a tool that is only a program, as `<name>` from the
virtualenv.
"""

import importlib.util
import os
import runpy
import sys

sys.argv = sys.argv[1:]
name = sys.argv[0]
if importlib.util.find_spec(name):
    runpy.run_module(name, run_name="__main__", alter_sys=True)
else:
    os.execv(os.path.join(sys.prefix, "bin", name), sys.argv)
