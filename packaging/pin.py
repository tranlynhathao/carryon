"""Point the release's `native` extra at the wheels of the release itself, by URL and hash.

"carryon-native" is on no index: asked for by name, it could come from anyone who registers it.

    python packaging/pin.py https://.../releases/download/v0.1.0 dist/
"""

import hashlib
import sys
from pathlib import Path

MACHINES = {
    "manylinux_2_28_x86_64": "sys_platform == 'linux' and platform_machine == 'x86_64'",
    "manylinux_2_28_aarch64": "sys_platform == 'linux' and platform_machine == 'aarch64'",
    "macosx_11_0_arm64": "sys_platform == 'darwin' and platform_machine == 'arm64'",
}


def main() -> None:
    base, folder = sys.argv[1], Path(sys.argv[2])
    pinned = []
    for platform, marker in MACHINES.items():
        [wheel] = folder.glob(f"carryon_native-*-{platform}*.whl")
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        pinned.append(f'    "carryon-native @ {base}/{wheel.name}#sha256={digest} ; {marker}",\n')
    project = Path("pyproject.toml")
    text = project.read_text()
    for old, new in (
        ('native = ["carryon-native"]\n', f"native = [\n{''.join(pinned)}]\n"),
        ('[tool.uv.sources]\ncarryon-native = { path = "native" }\n', ""),
        (
            "[tool.hatch.build.targets.wheel]\n",
            "[tool.hatch.metadata]\nallow-direct-references = true\n\n"
            "[tool.hatch.build.targets.wheel]\n",
        ),
    ):
        if text.count(old) != 1:
            sys.exit(f"pyproject.toml no longer holds {old!r}")
        text = text.replace(old, new)
    project.write_text(text)


if __name__ == "__main__":
    main()
