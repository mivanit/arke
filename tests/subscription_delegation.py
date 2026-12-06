"""Opt-in four-turn Codex subscription delegation acceptance; never run by CI."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path

from arke.delegation import Delegation
from arke.execution import ExecutionContext
from arke.harnesses import Event, Launch
from arke.harnesses.base import Turn, subscription_environment
from arke.runner import Runner, validate_isolation
from arke.webconfig import WebConfig
from tests.subscription_web import serving

ROOT = Path(__file__).resolve().parents[1]


async def command(*args: str) -> None:
    process = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.DEVNULL
    )
    try:
        assert await asyncio.wait_for(process.wait(), 30) == 0, (
            "preflight command failed"
        )
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def check(
    root: Path, parent_home: Path, child_home: Path, image: str, model: str | None
) -> None:
    subscription_environment("codex")
    # No turn can start before all container/login prerequisites pass.
    await command("docker", "info", "--format", "{{.ServerVersion}}")
    await command("docker", "image", "inspect", image)
    profiles = {}
    for name, home in (("parent", parent_home), ("child", child_home)):
        work = root / name
        work.mkdir()
        profiles[name] = Launch(
            "codex",
            work,
            runner="container",
            native_home=home,
            image=image,
            model=model,
        )
        validate_isolation(profiles[name], (root / "state",))
    assert not parent_home.is_relative_to(child_home) and not child_home.is_relative_to(
        parent_home
    ), "use separate native homes"
    for profile in profiles.values():
        native = Runner(profile)
        try:
            await native.open(None)
        finally:
            await native.close()
    bus = root / "bus.toml"
    bus.write_text(
        f"[server]\nstate_dir={json.dumps(str(root / 'bus'))}\ntranscript_roots=[]\n"
    )
    config = WebConfig(
        state=root / "state",
        profiles=profiles,
        owner_key=secrets.token_urlsafe(32),
        chat_key=secrets.token_urlsafe(32),
        shared_profile="parent",
        dashboard=True,
        bus_config=bus,
        delegation={"parent": Delegation("approval", ("child",), 1)},
    )
    markers = {name: secrets.token_hex(16) for name in profiles}
    turns = 0
    workers: list[Runner] = []

    class CountedRunner(Runner):
        def __init__(self, launch: Launch, context: ExecutionContext) -> None:
            super().__init__(launch, context)
            workers.append(self)

        async def run(self, text: str | Turn) -> AsyncIterator[Event]:
            nonlocal turns
            turns += 1
            assert turns <= 4, "unexpected extra native turn; acceptance stopped"
            async for event in super().run(text):
                yield event

    async def browser(url: str, phase: str, ids: dict[str, str]) -> dict[str, str]:
        env = os.environ | {
            "ARKE_TEST_OWNER_KEY": config.owner_key,
            "ARKE_TEST_CHAT_KEY": config.chat_key,
            "ARKE_TEST_MARKERS": json.dumps(markers),
            "ARKE_TEST_IDS": json.dumps(ids),
        }
        process = await asyncio.create_subprocess_exec(
            "node",
            str(ROOT / "tests/subscription_delegation.cjs"),
            url,
            phase,
            env=env,
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), 600)
            assert process.returncode == 0, f"delegation browser failed: {phase}"
            return json.loads(output.decode().splitlines()[-1])
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    async with serving(config, CountedRunner) as (url, _):
        ids = await browser(url, "initial", {})
        assert turns == 2
    async with serving(config, CountedRunner) as (url, runners):
        assert not runners
        assert await browser(url, "recovery", ids) == ids
        assert turns == 4
    for runner in workers:
        assert runner.process is not None and runner.process.returncode is not None
        assert runner.container
        process = await asyncio.create_subprocess_exec(
            "docker",
            "ps",
            "-aq",
            "--filter",
            "name=^/" + runner.container + "$",
            stdout=asyncio.subprocess.PIPE,
        )
        output, _ = await asyncio.wait_for(process.communicate(), 15)
        assert process.returncode == 0 and not output.strip(), (
            "worker container remains"
        )
    print(
        "Passed four-turn Codex subscription delegation, browser owner unlock, explicit mail and both native histories."
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--use-subscription", action="store_true", required=True)
    parser.add_argument("--parent-home", type=Path, required=True)
    parser.add_argument("--child-home", type=Path, required=True)
    parser.add_argument("--image", default="arke-agent:local")
    parser.add_argument("--model")
    args = parser.parse_args()
    homes = [p.expanduser().resolve() for p in (args.parent_home, args.child_home)]
    for home in homes:
        if not home.is_relative_to(ROOT) or not (home / ".codex/auth.json").is_file():
            parser.error(
                "each native home must be inside this repo with an existing Codex login; see the container login recipe"
            )
    base = ROOT / ".temp/subscription-delegation"
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(dir=base) as temp:
        asyncio.run(check(Path(temp), *homes, args.image, args.model))


if __name__ == "__main__":
    main()
