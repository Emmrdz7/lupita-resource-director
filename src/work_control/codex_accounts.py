"""Separate ChatGPT account pools; credentials never enter packets or receipts."""
from __future__ import annotations

import base64
import copy
import json
import os
import re
from pathlib import Path
from typing import Any

from .config import ConfigError, load_json
from .runtime_paths import read_config_path


AUTH_OVERRIDES = {
    "OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_ACCESS_TOKEN", "OPENAI_AUTH_TOKEN",
    "CODEX_AUTH_TOKEN", "CODEX_ACCESS_TOKEN", "CHATGPT_ACCESS_TOKEN",
    "OPENAI_BASE_URL", "OPENAI_ORG_ID", "OPENAI_PROJECT_ID",
    "CODEX_CHATGPT_AUTH_TOKEN", "CODEX_AUTH_MODE", "CODEX_EXTERNAL_AUTH",
}
LOGICAL_ACCOUNTS = {"personal", "enterprise", "enterprise_standard"}


def normalized_email(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 254:
        return None
    # Reject controls rather than turning another identity into the expected one.
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._%+\-]{0,63}@[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?)+", value):
        return None
    return value.casefold()


def accounts_configured() -> bool:
    return read_config_path("codex-accounts.json").exists()


def load_accounts() -> list[dict[str, Any]]:
    if not accounts_configured():
        return []
    config = load_json(read_config_path("codex-accounts.json"))
    raw = config.get("accounts")
    if config.get("version") != 1 or not isinstance(raw, dict):
        raise ConfigError("Invalid Codex account-pool configuration")
    accounts = []
    homes: dict[str, list[dict[str, Any]]] = {}
    identities: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for account_id, value in raw.items():
        if account_id not in LOGICAL_ACCOUNTS or not isinstance(value, dict):
            raise ConfigError("Unknown Codex account-pool entry")
        account = dict(value, id=account_id)
        expected_pool = "openai_" + account_id
        if account.get("pool") != expected_pool:
            raise ConfigError("Codex account pool does not match its logical account")
        home = Path(str(account.get("home") or "")).expanduser()
        if not home.is_absolute() or home.is_symlink() or home.resolve() != home.absolute():
            raise ConfigError("Codex account home must be an absolute directory without links")
        account["home"] = str(home.resolve())
        expected = account.get("expected_account_id")
        expected_email = normalized_email(account.get("expected_email"))
        if not isinstance(expected, str) or not expected or expected_email is None:
            account["enabled"] = False
            account["binding_error"] = "Account login and verified workspace/email binding required"
        account["expected_email"] = expected_email
        if account.get("enabled") is True:
            homes.setdefault(os.path.normcase(account["home"]), []).append(account)
            identities.setdefault((expected, expected_email), []).append(account)
        accounts.append(account)
    for group in (*homes.values(), *identities.values()):
        if len(group) > 1:
            for account in group:
                account["enabled"] = False
                account["binding_error"] = "Duplicate Codex account home or workspace/member identity"
    return accounts


def get_account(logical_id: str) -> dict[str, Any]:
    account = next((entry for entry in load_accounts() if entry["id"] == logical_id), None)
    if account is None or account.get("enabled") is not True:
        raise ConfigError("Selected Codex account pool is not enabled or independently bound")
    return account


def _claims(token: Any) -> dict[str, Any]:
    if not isinstance(token, str):
        return {}
    try:
        body = token.split(".")[1]
        parsed = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, IndexError, UnicodeError):
        return {}


def read_identity(account: dict[str, Any]) -> dict[str, Any]:
    """Read only identity claims; never return a bearer token or API secret."""
    try:
        auth = load_json(Path(account["home"]) / "auth.json")
    except ConfigError as exc:
        raise ConfigError("Selected Codex home has no readable ChatGPT login") from exc
    tokens = auth.get("tokens")
    if auth.get("auth_mode") not in {None, "chatgpt"} or not isinstance(tokens, dict):
        raise ConfigError("Selected Codex home requires a ChatGPT subscription login")
    claims = _claims(tokens.get("id_token"))
    access_claims = _claims(tokens.get("access_token"))
    auth_claims = claims.get("https://api.openai.com/auth") or access_claims.get("https://api.openai.com/auth") or {}
    actual_id = tokens.get("account_id") or auth_claims.get("chatgpt_account_id")
    claim_id = auth_claims.get("chatgpt_account_id")
    if not actual_id or actual_id != account.get("expected_account_id") or (claim_id and claim_id != actual_id):
        raise ConfigError("Selected Codex login does not match the bound workspace")
    user_id = auth_claims.get("chatgpt_user_id") or claims.get("sub")
    expected_user = account.get("expected_user_id") or account.get("chatgpt_user_id")
    if expected_user and user_id != expected_user:
        raise ConfigError("Selected Codex login does not match the bound user")
    email = normalized_email(claims.get("email") or access_claims.get("email"))
    expected_email = account.get("expected_email")
    if expected_email and (not isinstance(email, str) or email.casefold() != str(expected_email).casefold()):
        raise ConfigError("Selected Codex login does not match the bound email")
    return {"account_id": actual_id, "user_id": user_id, "email": email}


def account_environment(account: dict[str, Any], base: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    if any(value and (key in {"OPENAI_IDENTITY_TOKEN_FILE", "OPENAI_FEDERATION_RULE_ID"}
                      or key.startswith("OPENAI_WORKLOAD_IDENTITY_")) for key, value in env.items()):
        raise ConfigError("Managed workload identity conflicts with explicit ChatGPT account selection")
    for key in list(env):
        if key in AUTH_OVERRIDES or key.startswith("CODEX_EXTERNAL_AUTH_"):
            env.pop(key)
    env["CODEX_HOME"] = account["home"]
    return env


def validate_snapshot(account: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
    identity = read_identity(account)
    result = snapshot.get("account")
    service_account = result.get("account") if isinstance(result, dict) else None
    if not isinstance(service_account, dict) or service_account.get("type") != "chatgpt":
        raise ConfigError("Codex service did not verify a ChatGPT subscription account")
    service_email = service_account.get("email")
    if not isinstance(identity.get("email"), str) or not isinstance(service_email, str) or identity["email"].casefold() != service_email.casefold():
        raise ConfigError("Codex service account differs from the selected login")
    for key in ("accountId", "account_id", "chatgptAccountId"):
        if service_account.get(key) is not None and service_account[key] != identity["account_id"]:
            raise ConfigError("Codex service workspace differs from the selected login")
    limits = snapshot.get("rate_limits")
    if not isinstance(limits, dict) or limits.get("accountId") != identity["account_id"]:
        raise ConfigError("Codex service rate-limit account differs from the selected workspace")
    return {"account_id": identity["account_id"], "plan_type": service_account.get("planType"),
            "account_pool_id": account["id"], "account_verified": True,
            "account_email": identity["email"]}


def expand_routing(routing: dict[str, Any]) -> dict[str, Any]:
    """Duplicate model profiles by real account without altering quality metadata."""
    routing = expand_observed_agy(routing)
    if not accounts_configured():
        return routing
    accounts = load_accounts()
    expanded = copy.deepcopy(routing)
    profiles = expanded.get("profiles", {})
    # Extend the configured executors only with provider-observed model/effort pairs.
    try:
        from .config import load_usage
        observed_usage = load_usage()
    except (ConfigError,OSError,ValueError): observed_usage = {}
    seeds = [(name,row) for name,row in list(profiles.items()) if row.get('agent') == 'codex']
    if seeds:
        for account in accounts:
            observed = observed_usage.get('pools',{}).get(account['pool'],{})
            if not account.get('enabled') or observed.get('account_verified') is not True: continue
            for model, efforts in observed.get('available_model_efforts',{}).items():
                if model not in observed.get('available_models',[]) or not isinstance(efforts,list): continue
                family = next((part for part in ('astra','terra','luna','sol') if part in model),None)
                seed_name, seed = next(((n,r) for n,r in seeds if family and family in str(r.get('model'))),seeds[0])
                for effort in efforts:
                    if effort not in {'none','low','medium','high','xhigh','max','ultra'}: continue
                    if any(r.get('model') == model and r.get('effort') == effort for r in profiles.values()): continue
                    name = 'observed-codex-'+re.sub(r'[^a-z0-9-]','-',model.lower())+'-'+effort
                    profiles[name] = dict(seed,model=model,effort=effort,enabled=True,catalog_basis='provider_model_list')
                    for mode, candidates in expanded.get('modes',{}).items():
                        prototype = next((v for v in candidates if v.get('profile') == seed_name),None)
                        if prototype is not None: candidates.append(dict(prototype,profile=name))
    original = {key: value for key, value in profiles.items() if value.get("agent") == "codex"}
    for name in original:
        profiles.pop(name)
    for name, profile in original.items():
        for account in accounts:
            scoped_name = name + "--" + account["id"]
            scoped = dict(profile, pool=account["pool"], account_pool_id=account["id"],
                          account_binding_id=account.get("expected_account_id"),
                          account_binding_email=account.get("expected_email"),
                          provider_family="openai", enabled=profile.get("enabled", True) is True and account.get("enabled") is True)
            profiles[scoped_name] = scoped
    for mode, candidates in expanded.get("modes", {}).items():
        result = []
        for candidate in candidates:
            name = candidate.get("profile")
            if name not in original:
                result.append(candidate)
            else:
                result.extend(dict(candidate, profile=name + "--" + account["id"]) for account in accounts)
        expanded["modes"][mode] = result
    return expanded


def expand_observed_agy(routing):
    """Only real fixed-effort AGY IDs from authenticated catalog metadata."""
    try:
        from .config import load_usage
        usage=load_usage()
    except (ConfigError,OSError,ValueError):return routing
    result=copy.deepcopy(routing);profiles=result.get('profiles',{})
    for pool in ('antigravity_gemini','antigravity_claude_gpt'):
        observed=usage.get('pools',{}).get(pool,{})
        seeds=[(name,row) for name,row in list(profiles.items()) if row.get('agent')=='agy' and row.get('pool')==pool]
        if not seeds or not observed.get('models_observed_at'):continue
        for model in observed.get('available_models',[]):
            if not isinstance(model,str):continue
            match=re.search(r'-(low|medium|high|xhigh|max)$',model)
            if not match:continue
            effort=match[1]
            if any(row.get('model')==model and row.get('effort')==effort for row in profiles.values()):continue
            seed_name,seed=next(((n,r) for n,r in seeds if str(r.get('model','')).split('-')[0]==model.split('-')[0]),seeds[0])
            name='observed-agy-'+re.sub(r'[^a-z0-9-]','-',model.lower())
            profiles[name]=dict(seed,model=model,effort=effort,enabled=True,catalog_basis='provider_model_list')
            for candidates in result.get('modes',{}).values():
                prototype=next((v for v in candidates if v.get('profile')==seed_name),None)
                if prototype is not None:candidates.append(dict(prototype,profile=name))
    return result
