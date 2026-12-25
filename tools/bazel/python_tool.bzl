"""python_tool_test: run a linter or type checker from uv.lock as a test.

    python_tool_test(
        name = "flake8_test",
        module = "flake8",
        srcs = [":python_files"],
        config = [".flake8"],
        pass_srcs = True,
        deps = ["@pypi//flake8"],
    )

runs `python -m flake8 <every file in srcs>` in the repository root. It sees only
`srcs`, `config` and `deps`, so list every configuration file it reads. Those are
links to the checkout: give the tool its check or diff mode and turn off its
cache, so that it writes nothing.
"""

load("@aspect_rules_py//py/unstable:defs.bzl", "py_venv_test")

def python_tool_test(
        name,
        module,
        srcs,
        deps,
        args = [],
        pass_srcs = False,
        config = [],
        **kwargs):
    """A test that passes when the tool exits 0.

    Args:
        name: name of the test.
        module: the tool's module, or its program if it has none.
        srcs: files to check.
        deps: the tool, its plugins, and packages it has to import or follow.
        args: arguments for the tool.
        pass_srcs: append the paths of `srcs` to the arguments.
        config: configuration files the tool reads from the repository root.
        **kwargs: passed to py_venv_test.
    """
    py_venv_test(
        name = name,
        srcs = [Label("//tools/bazel:run_module.py")],
        main = Label("//tools/bazel:run_module.py"),
        args = [module] + args + (["$(rootpaths %s)" % s for s in srcs] if pass_srcs else []),
        data = srcs + config,
        venv = "dev",
        deps = deps,
        **kwargs
    )
