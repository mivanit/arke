"""Owner-configured rules for creating managed child conversations."""

from __future__ import annotations

from dataclasses import dataclass

from .harnesses import Launch


@dataclass(frozen=True)
class Delegation:
    mode: str = "disabled"
    profiles: tuple[str, ...] = ()
    max_children: int = 4


def validate_delegation(
    policies: dict[str, Delegation],
    profiles: dict[str, Launch],
    shared_profile: str | None = None,
) -> None:
    for name, policy in policies.items():
        if name not in profiles or not isinstance(policy, Delegation):
            raise ValueError("delegation must configure an existing source profile")
        if policy.mode not in ("disabled", "approval", "automatic"):
            raise ValueError(f"{name}: invalid delegation mode")
        if type(policy.max_children) is not int or not 1 <= policy.max_children <= 100:
            raise ValueError(f"{name}: max_children must be an integer from 1 to 100")
        if not isinstance(policy.profiles, tuple) or any(
            not isinstance(target, str) for target in policy.profiles
        ):
            raise ValueError(f"{name}: delegation profiles must be profile names")
        if len(set(policy.profiles)) != len(policy.profiles):
            raise ValueError(f"{name}: duplicate delegation target")
        if policy.mode != "disabled" and not policy.profiles:
            raise ValueError(f"{name}: enabled delegation needs target profiles")
        for target in policy.profiles:
            if target not in profiles:
                raise ValueError(f"{name}: unknown delegation target {target}")
            if target == shared_profile:
                raise ValueError("the shared profile cannot be a delegation target")
            if profiles[target].runner != "container":
                raise ValueError(f"{target}: delegation targets must use containers")
