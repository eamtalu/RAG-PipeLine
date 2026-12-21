"""The customer's provider rules: which model providers and regions may see a tenant's data.

`AGENT_PROVIDER_POLICY` is a JSON object of tenant -> rules, with `"*"` as the default, for
example `{"*": {"providers": ["bedrock"], "regions": ["eu-west-2"]}}`. An empty setting allows
everything, as before the rules existed. This module only turns the setting into data and picks
one tenant's rules; the router is what refuses a model (`ModelRouter.pick(rules=...)`), so the
rules hold for every kind of call that asks the router for a model.
"""

from __future__ import annotations

import json
from typing import Mapping

from app.agent.contracts import ProviderRules
from app.agent.router.providers import ADAPTERS

SETTING = "AGENT_PROVIDER_POLICY"
DEFAULT_TENANT = "*"
RULE_KEYS = frozenset({"providers", "regions"})
KNOWN_PROVIDERS = frozenset(adapter.name for adapter in ADAPTERS)


def parse_provider_policy(raw: str) -> dict[str, ProviderRules]:
    """The rules per tenant of the setting's JSON, refused with the setting's name when malformed.

    >>> parse_provider_policy('{"*": {"providers": ["bedrock"]}}')
    {'*': ProviderRules(providers=frozenset({'bedrock'}), regions=None)}
    >>> parse_provider_policy("")
    {}
    """
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{SETTING} is not valid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise ValueError(f"{SETTING} must be a JSON object of tenant to rules")
    return {str(tenant): _rules_of(tenant, rules) for tenant, rules in data.items()}


def _rules_of(tenant: str, raw: object) -> ProviderRules:
    """One tenant's rules; a key left out means "any".

    >>> _rules_of("*", {"regions": ["eu-west-2"]})
    ProviderRules(providers=None, regions=frozenset({'eu-west-2'}))
    """
    if not isinstance(raw, dict) or not raw or not set(raw) <= RULE_KEYS:
        raise ValueError(
            f"{SETTING}: {tenant!r} must be an object with providers and/or regions")
    providers = _names(tenant, "providers", raw.get("providers"))
    unknown = sorted((providers or frozenset()) - KNOWN_PROVIDERS)
    if unknown:
        raise ValueError(
            f"{SETTING}: {tenant!r} has unknown provider {unknown[0]!r}; "
            f"providers are {sorted(KNOWN_PROVIDERS)}")
    return ProviderRules(providers=providers, regions=_names(tenant, "regions", raw.get("regions")))


def _names(tenant: str, key: str, value: object) -> frozenset[str] | None:
    """A list of non-blank names as a set, or None when the key was left out.

    >>> _names("*", "regions", ["eu-west-2"]), _names("*", "regions", None)
    (frozenset({'eu-west-2'}), None)
    """
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ValueError(f"{SETTING}: {tenant!r} {key} must be a list of names")
    return frozenset(v.strip() for v in value)


def rules_for(policy: Mapping[str, ProviderRules], tenant: str) -> ProviderRules:
    """The tenant's own rules, else the default's, else rules that allow everything.

    >>> rules_for({"*": ProviderRules(providers=frozenset({"bedrock"}))}, "acme").providers
    frozenset({'bedrock'})
    >>> rules_for({}, "acme")
    ProviderRules(providers=None, regions=None)
    """
    return policy.get(tenant) or policy.get(DEFAULT_TENANT) or ProviderRules()
