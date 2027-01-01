"""Who may use Ask's extra tools: one check, allowed(feature, user), that every feature asks.

A feature is used when two things hold:
- the policy lets the person turn it on. The policy (the shared setting tool_policy, changed by an admin) has a
  default for everyone (anyone, admins or nobody) and may set a rule per organization (anyone or nobody). A person in
  an organization with a rule gets that rule (nobody wins over anyone when two of their organizations disagree);
  everyone else gets the default.
- the person turned it on for themselves (their own setting, e.g. ask_run_code).

Nothing else decides this, so rules per organization or per person can be added here without touching the features.
"""
from __future__ import annotations

# feature -> (the person's own setting, what Settings calls it)
FEATURES = {
    "run_code": ("ask_run_code", "Run code"),
    "web_search": ("ask_web_search", "Web search"),
    "mcp": ("ask_mcp", "MCP connections"),
    "memory": ("ask_memory", "Memory"),
}
DEFAULT_RULES = ("anyone", "admins", "nobody")
ORG_RULES = ("anyone", "nobody")
DEFAULT = "anyone"  # for now anyone may turn each feature on


def check_policy(value) -> dict:
    """A tool_policy as stored, or ValueError."""
    if not isinstance(value, dict) or not set(value) <= set(FEATURES):
        raise ValueError(f"tool_policy maps {', '.join(FEATURES)} to their rules")
    out = {}
    for feature, rule in value.items():
        if not isinstance(rule, dict) or not set(rule) <= {"default", "orgs"}:
            raise ValueError(f"tool_policy.{feature} is {{default, orgs}}")
        default = rule.get("default", DEFAULT)
        if default not in DEFAULT_RULES:
            raise ValueError(f"tool_policy.{feature}.default must be one of {', '.join(DEFAULT_RULES)}")
        orgs = rule.get("orgs") or {}
        if not isinstance(orgs, dict) or not all(str(k).isdigit() and v in ORG_RULES for k, v in orgs.items()):
            raise ValueError(f"tool_policy.{feature}.orgs maps organization ids to {' or '.join(ORG_RULES)}")
        out[feature] = {"default": default, "orgs": {str(k): v for k, v in orgs.items()}}
    return out


def rule_for(feature: str, policy: dict, orgs: list[int], admin: bool) -> tuple[bool, str]:
    """(whether the person may turn the feature on, why not)."""
    if feature not in FEATURES:
        return False, "unknown feature"
    p = (policy or {}).get(feature) or {}
    by_org = {str(o): p.get("orgs", {}).get(str(o)) for o in orgs}
    ruled = [r for r in by_org.values() if r]
    if ruled:
        return ("nobody" not in ruled), "" if "nobody" not in ruled else "your organization has turned this off"
    default = p.get("default", DEFAULT)
    if default == "anyone":
        return True, ""
    if default == "admins":
        return admin, "" if admin else "only admins may turn this on"
    return False, "an admin has turned this off for everyone"


class Policy:
    """The check, on the hub's database (users, organizations) and a person's settings."""

    def __init__(self, db):
        self.db = db

    def _facts(self, user: int) -> tuple[list[int], bool]:
        orgs = [o["id"] for o in self.db.repo("orgs").orgs_of(user)]
        return orgs, bool((self.db.user(user) or {}).get("admin"))

    def permitted(self, feature: str, user: int, settings: dict | None = None) -> tuple[bool, str]:
        settings = settings if settings is not None else self.db.settings(user)
        orgs, admin = self._facts(user)
        return rule_for(feature, settings.get("tool_policy") or {}, orgs, admin)

    def allowed(self, feature: str, user: int, settings: dict | None = None) -> bool:
        """The policy lets the person use it, and they turned it on."""
        settings = settings if settings is not None else self.db.settings(user)
        ok, _ = self.permitted(feature, user, settings)
        return ok and bool(settings.get(FEATURES[feature][0]))

    def view(self, user: int) -> dict:
        """For Settings: each feature, whether the person may turn it on (and why not), and whether it is on."""
        s = self.db.settings(user)
        out = {}
        for feature, (key, label) in FEATURES.items():
            ok, why = self.permitted(feature, user, s)
            out[feature] = {"label": label, "setting": key, "permitted": ok, "why": why, "on": bool(s.get(key)),
                            "active": ok and bool(s.get(key))}
        return out
