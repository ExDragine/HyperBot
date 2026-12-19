"""Build-independent smoke tests for wheel and source installations."""

import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

root = Path(__file__).resolve().parents[1]


def check_consumer():
    import hyperbot
    from hyperbot.adapters.openai import OpenAIModel
    from hyperbot.atlas import Atlas
    from hyperbot.group import GroupAgent

    if hyperbot.Atlas is not Atlas or hyperbot.GroupAgent is not GroupAgent:
        raise RuntimeError("inconsistent agent exports")

    if Path(hyperbot.__file__).resolve().is_relative_to(root / "src"):
        raise RuntimeError("source tree imported instead of distribution")
    print("Harness", version("pydantic-ai-harness"), flush=True)
    print("Installed", version("hyperbot"), hyperbot.__file__, flush=True)
    OpenAIModel(model="demo", base_url="https://example.invalid", api_key=None).callback("verifier")
    for example in sorted((root / "examples").glob("[!_]*.py")):
        # -E ignores PYTHONUTF8. Redirected Windows CI logs must preserve multilingual output.
        subprocess.run([sys.executable, "-E", "-s", "-X", "utf8", str(example)], check=True)


if __name__ == "__main__":
    if "--consumer" in sys.argv:
        check_consumer()
    else:
        for extension in ("*.whl", "*.tar.gz"):
            (artifact,) = (root / "dist").glob(extension)
            subprocess.run(
                [
                    "uv",
                    "run",
                    "--no-project",
                    "--isolated",
                    "--python",
                    sys.executable,
                    "--with",
                    str(artifact),
                    "python",
                    "-I",
                    "-X",
                    "utf8",
                    __file__,
                    "--consumer",
                ],
                check=True,
            )
