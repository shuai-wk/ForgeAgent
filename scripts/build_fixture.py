"""Build a pytest-only Linux image from the frozen fixture group, never from repo code."""

import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    spec = json.loads((ROOT / "fixtures/inventory/manifest.json").read_text(encoding="utf-8"))
    recipe = ROOT / "deploy/fixture.Dockerfile"
    if recipe.read_text().splitlines()[0] != "FROM " + spec["base_image"]:
        raise RuntimeError("base image mismatch")
    tools = ROOT / ".tools"
    tools.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=tools) as tmp:
        folder = Path(tmp)
        requirements = folder / "requirements.txt"
        subprocess.run(
            [
                "uv",
                "export",
                "--frozen",
                "--only-group",
                "fixture",
                "--no-header",
                "--no-annotate",
                "--quiet",
                "--output-file",
                str(requirements),
            ],
            cwd=ROOT,
            check=True,
        )
        subprocess.run(
            [
                "uv",
                "pip",
                "install",
                "--require-hashes",
                "--only-binary",
                ":all:",
                "--python-platform",
                "x86_64-unknown-linux-gnu",
                "--target",
                str(folder / "packages"),
                "-r",
                str(requirements),
            ],
            cwd=ROOT,
            check=True,
        )
        image_id = folder / "image.id"
        subprocess.run(
            [
                "docker",
                "build",
                "--network=none",
                "--platform=linux/amd64",
                "-f",
                str(recipe),
                "--iidfile",
                str(image_id),
                str(folder),
            ],
            cwd=ROOT,
            check=True,
        )
        image_id.replace(tools / "fixture.id")


if __name__ == "__main__":
    main()
