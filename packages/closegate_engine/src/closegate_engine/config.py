"""Configuration loaded from env + seed/matching_spec.json.

The matching spec is parsed at startup into a typed pydantic model. Every consumer
(policy gate, matchers, system prompt loader) reads thresholds and rules from this
object — there are no magic numbers in the codebase.

The "extracted" fields on MatchingSpec (always_human_accounts, fuzzy tolerances,
multi sum tolerance, aged-exception business days) are derived from the spec's
human-readable descriptions and constraint_hard_rules using small parsers with
explicit assertions. Drift fails loudly at startup.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

#: Reference seed data shipped inside the wheel. Used when no ``./seed``
#: directory exists and ``CLOSEGATE_SEED_DIR`` is not set, so an installed
#: ``closegate-engine`` (``uvx``, ``pip``, Docker) works from any directory.
#: Kept byte-identical to the repo's ``seed/`` by tests/test_mcp_server_quality.py.
DEMO_SEED_DIR = Path(__file__).parent / "demo_seed"

# A dollar figure with optional thousands separators and decimals. The lookahead
# rejects malformed grouping ("$1,00") instead of silently reading a prefix of it.
_AMOUNT = r"((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?![,.]?\d)"


def _to_decimal(amount: str) -> Decimal:
    return Decimal(amount.replace(",", ""))


# --- Spec models ---------------------------------------------------------------


class MatchingStrategy(BaseModel):
    name: Literal["exact_match", "fuzzy_match", "multi_to_one"]
    description: str
    auto_confirm: bool
    auto_confirm_limit_usd: Decimal | None = None
    notes: str | None = None


class MatchingSpec(BaseModel):
    """Parsed representation of seed/matching_spec.json with derived fields.

    Original spec fields are preserved verbatim. Derived fields are extracted
    from the spec's human-readable text via tight parsers; if the spec drifts
    from the expected shape, parsing fails loudly so the system never silently
    enforces stale rules.
    """

    version: str
    description: str
    override_policy: str
    strategies: list[MatchingStrategy]
    constraint_hard_rules: list[str]
    materiality_threshold_usd: Decimal

    # Derived from text. Source is matching_spec.json#/constraint_hard_rules and
    # /strategies/*/description.
    always_human_accounts: list[str] = Field(default_factory=list)
    fuzzy_amount_tolerance_usd: Decimal = Decimal(0)
    fuzzy_amount_tolerance_pct: Decimal = Decimal(0)
    multi_sum_tolerance_usd: Decimal = Decimal(0)
    aged_exception_business_days: int = 0


def _extract_always_human_accounts(constraint_hard_rules: list[str]) -> list[str]:
    """Extract account codes that always require human review.

    Matches the rule shapes:
      "... account (1030) always require human review ..."
      "... accounts (1030) and (2040) always require human review ..."

    A review rule that names a four-digit code outside these shapes raises,
    so that no sensitive account is silently dropped.
    """
    accounts: list[str] = []
    pattern = re.compile(
        r"accounts?\s*(\(\d+\)(?:\s*(?:,\s*and|,|and)\s*\(\d+\))*)"
        r"\s*always\s*requires?\s*human\s*review",
        re.IGNORECASE,
    )
    for rule in constraint_hard_rules:
        if not re.search(r"always\s*requires?\s*human\s*review", rule, re.IGNORECASE):
            continue
        found = [code for m in pattern.finditer(rule) for code in re.findall(r"\d+", m.group(1))]
        if set(re.findall(r"\((\d{4})\)", rule)) - set(found):
            raise ValueError(
                f"matching_spec.json drift: cannot parse every account in rule: {rule!r}"
            )
        accounts.extend(found)
    return accounts


def _extract_aged_exception_days(constraint_hard_rules: list[str]) -> int:
    """Extract the business-day threshold for exception aging.

    Matches the verbatim rule shape:
      "All exceptions older than 5 business days must be flagged for escalation
       to the finance controller."
    """
    pattern = re.compile(r"older\s*than\s*(\d+)\s*business\s*days", re.IGNORECASE)
    for rule in constraint_hard_rules:
        match = pattern.search(rule)
        if match:
            return int(match.group(1))
    raise ValueError(
        "matching_spec.json drift: no 'older than N business days' rule found in "
        "constraint_hard_rules. Update the rule text or update the parser."
    )


def _extract_fuzzy_tolerances(strategies: list[MatchingStrategy]) -> tuple[Decimal, Decimal]:
    """Extract ($ tolerance, % tolerance) for fuzzy_match.

    Matches the verbatim description shape:
      "Same account_code, same currency, same reference, amount within
       tolerance. Tolerance: $5.00 or 0.1%, whichever is greater."

    Returns (dollar_tol, pct_as_fraction) — both Decimal.
    """
    fuzzy = next((s for s in strategies if s.name == "fuzzy_match"), None)
    if fuzzy is None:
        raise ValueError("matching_spec.json drift: fuzzy_match strategy missing")
    dollar = re.search(rf"\$\s*{_AMOUNT}", fuzzy.description)
    pct = re.search(r"(\d+(?:\.\d+)?)\s*%", fuzzy.description)
    if not dollar or not pct:
        raise ValueError(
            f"matching_spec.json drift: cannot parse fuzzy tolerances from "
            f"description: {fuzzy.description!r}"
        )
    return _to_decimal(dollar.group(1)), Decimal(pct.group(1)) / Decimal(100)


def _extract_multi_sum_tolerance(strategies: list[MatchingStrategy]) -> Decimal:
    """Extract sum tolerance for multi_to_one.

    Matches the verbatim description shape:
      "...with matching account and reference prefix. Tolerance on sum: $1.00."
    """
    multi = next((s for s in strategies if s.name == "multi_to_one"), None)
    if multi is None:
        raise ValueError("matching_spec.json drift: multi_to_one strategy missing")
    match = re.search(rf"Tolerance on sum:\s*\$\s*{_AMOUNT}", multi.description)
    if not match:
        raise ValueError(
            f"matching_spec.json drift: cannot parse multi_to_one sum tolerance from "
            f"description: {multi.description!r}"
        )
    return _to_decimal(match.group(1))


def load_matching_spec(path: Path) -> MatchingSpec:
    """Load and parse seed/matching_spec.json into a typed MatchingSpec.

    Derived fields are extracted from the spec's human-readable text. If parsing
    fails for any derived field, this raises — the system refuses to start with
    a spec it cannot interpret.

    JSON numbers in the spec are parsed via Decimal (parse_float=Decimal) so
    materiality_threshold_usd lands as Decimal — never float.
    """
    raw = json.loads(path.read_text(), parse_float=Decimal)
    spec = MatchingSpec.model_validate(raw)
    spec.always_human_accounts = _extract_always_human_accounts(spec.constraint_hard_rules)
    if not spec.always_human_accounts:
        raise ValueError(
            "matching_spec.json drift: no 'account (NNNN) always require human review' "
            "rule found. The policy gate depends on this rule."
        )
    spec.aged_exception_business_days = _extract_aged_exception_days(spec.constraint_hard_rules)
    spec.fuzzy_amount_tolerance_usd, spec.fuzzy_amount_tolerance_pct = _extract_fuzzy_tolerances(
        spec.strategies
    )
    spec.multi_sum_tolerance_usd = _extract_multi_sum_tolerance(spec.strategies)
    return spec


# --- Runtime settings (env-driven) --------------------------------------------


class EngineSettings(BaseSettings):
    """Runtime settings loaded from .env / environment.

    Defaults are dev-friendly (relative paths, fixed FX rate). Production
    deployments override via env.
    """

    model_config = SettingsConfigDict(
        env_prefix="CLOSEGATE_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    db_path: Path = Path("./data/recon.db")
    seed_dir: Path = Path("./seed")
    demo_human_actor: str = "human:demo-user"
    # FX rate is Decimal — constructed from string at load via Pydantic.
    # Retained for back-compat with M0–M6 code paths that still pass
    # a single EUR/USD rate around; the M7 FxRateAdapter pattern
    # (closegate_policy.fx) is the new canonical surface.
    fixed_fx_eur_usd: Decimal = Decimal("1.10")
    # M7 — extensible FX + IC adapters. Read at engine boot to populate
    # the closegate_policy.fx + closegate_engine.engine.matchers.intercompany
    # registries. Default values preserve M0–M6 behaviour.
    fx_adapter_name: str = "fixed"
    ic_matcher_name: str = "none"

    # MCP HTTP transport DNS-rebinding protection. FastMCP auto-allows only
    # localhost Host headers, so a server-to-server caller reaching the engine
    # by service name (e.g. `engine:8001` over a compose/k8s network) is
    # rejected with HTTP 421 unless its host is listed here. Comma-separated;
    # a `:*` suffix matches any port (e.g. `engine:*`). localhost variants are
    # always allowed. Set via CLOSEGATE_MCP_ALLOWED_HOSTS.
    mcp_allowed_hosts: str = ""

    # Optional shared secret for the MCP HTTP transport. When set, every
    # request except /healthz must carry `Authorization: Bearer <token>`.
    # The bundled agent reads the same variable and sends it. Unset keeps
    # the historical behaviour (bind to loopback or put a proxy in front).
    mcp_auth_token: SecretStr | None = None

    # When the MCP server starts and CLOSEGATE_DB_PATH does not exist yet,
    # create the schema and load the seed directory so the first tool call
    # works. Never touches an existing database.
    mcp_auto_seed: bool = True

    @model_validator(mode="after")
    def _fallback_to_packaged_seed(self) -> EngineSettings:
        # MCP client configs often pass "~/.closegate/recon.db".
        self.db_path = self.db_path.expanduser()
        if (
            "seed_dir" not in self.model_fields_set
            and not (self.seed_dir / "matching_spec.json").is_file()
        ):
            self.seed_dir = DEMO_SEED_DIR
        return self

    @property
    def mcp_allowed_host_list(self) -> list[str]:
        """Allowed Host header patterns for the MCP HTTP transport.

        Always includes localhost variants; appends any hosts configured via
        ``CLOSEGATE_MCP_ALLOWED_HOSTS`` (de-duplicated, order preserved).
        """
        base = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
        extra = [h.strip() for h in self.mcp_allowed_hosts.split(",") if h.strip()]
        seen: set[str] = set()
        out: list[str] = []
        for host in base + extra:
            if host not in seen:
                seen.add(host)
                out.append(host)
        return out

    @property
    def matching_spec_path(self) -> Path:
        return self.seed_dir / "matching_spec.json"

    @property
    def gl_entries_path(self) -> Path:
        return self.seed_dir / "gl_entries.json"

    @property
    def sl_entries_path(self) -> Path:
        return self.seed_dir / "sl_entries.json"

    @property
    def test_cases_path(self) -> Path:
        return self.seed_dir / "test_cases.json"

    @property
    def entities_path(self) -> Path:
        """Per-entity (timezone, cutoff, calendar) config; optional.

        Powers the multi-tz close-overlap detection (M2.4). Single-entity
        deployments (the seed/ default) won't have this file — the
        overlap analyzer cleanly returns ``has_overlap=False``.
        """
        return self.seed_dir / "entities.json"


def load_settings() -> EngineSettings:
    return EngineSettings()
