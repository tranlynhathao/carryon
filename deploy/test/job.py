"""The job the agent is given: four files, each in a turn of its own, from a plan it is told once.

The names and numbers are drawn anew for each run, so that neither the files already written nor
what a model has seen before says what the later steps are. Run in a folder of the job's files,
`python3 job.py check SEED` says which of the four do what the plan asked.
"""

import importlib.util
import json
import random
import string
import sys
from pathlib import Path

NEXT = "Do the next step, only that one."
FILES = ("net", "tax", "ship", "label")


class Job:
    def __init__(self, seed: int) -> None:
        draw = random.Random(seed)
        self.seed = seed
        self.prefix = "".join(draw.choices(string.ascii_lowercase, k=3))
        self.off, self.times = draw.randrange(3, 30), draw.randrange(2, 10)
        self.base, self.per = draw.randrange(5, 40), draw.randrange(2, 10)
        self.code = "".join(draw.choices(string.ascii_uppercase, k=4))
        p = self.prefix
        self.brief = (
            "We are writing a small price library in Python, in four steps. I say this only once:"
            " keep it in mind and do not write the plan into any file.\n"
            f"Step 1: net.py with a function {p}_net(price) that returns price - {self.off}.\n"
            f"Step 2: tax.py with a function {p}_tax(price) that returns price * {self.times}.\n"
            f"Step 3: ship.py with a function {p}_ship(weight) that returns"
            f" {self.base} + weight * {self.per}.\n"
            f'Step 4: label.py with a function {p}_label(name) that returns "{self.code}-" + name.'
        )
        self.messages = [self.brief + "\nDo step 1 now."] + [NEXT] * 3
        self.retold = self.brief + "\nSome steps are done already, see the files. " + NEXT

    def expected(self) -> dict[str, tuple[object, object]]:
        """For each file, what to call its function with and what has to come back."""
        return {
            "net": (100, 100 - self.off),
            "tax": (7, 7 * self.times),
            "ship": (6, self.base + 6 * self.per),
            "label": ("box", f"{self.code}-box"),
        }

    def check(self, folder: Path) -> dict[str, bool]:
        sys.dont_write_bytecode = True
        found = {}
        for name, (given, wanted) in self.expected().items():
            try:
                spec = importlib.util.spec_from_file_location(name, folder / f"{name}.py")
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                found[name] = getattr(module, f"{self.prefix}_{name}")(given) == wanted
            except Exception:  # whatever is wrong with it, the step is not done
                found[name] = False
        return found


if __name__ == "__main__":
    job = Job(int(sys.argv[2]))
    print(json.dumps(job.check(Path("."))) if sys.argv[1] == "check" else job.brief)
