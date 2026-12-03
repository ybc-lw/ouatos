"""The step scripts, in build order, and the lookup used by build.py."""
from __future__ import annotations

from core.model import BuildError, Script, Step
from scripts import finalize, python_pkgs, slim, system, verify

# Order matters: this is the order of the build.
SCRIPTS: list[Script] = [system.SCRIPT, python_pkgs.SCRIPT, verify.SCRIPT, slim.SCRIPT, finalize.SCRIPT]
STEPS: list[Step] = [step for script in SCRIPTS for step in script.steps]

_names = [script.name for script in SCRIPTS] + [step.name for step in STEPS]
assert len(_names) == len(set(_names)), "script and step names must be unique"


def resolve(names: list[str]) -> list[Step]:
    """Turn script and step names into steps, in build order."""
    by_script = {script.name: script for script in SCRIPTS}
    known_steps = {step.name for step in STEPS}
    wanted: set[str] = set()
    for name in names:
        if name in by_script:
            wanted.update(step.name for step in by_script[name].steps)
        elif name in known_steps:
            wanted.add(name)
        else:
            raise BuildError(f"unknown script or step {name!r}; run build.py --list to see the names")
    return [step for step in STEPS if step.name in wanted]
