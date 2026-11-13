"""Custom (user-added) models for the review-4 dashboard.

Built-in providers come from examples/models.json. From the dashboard a
user can add a custom provider (base_url + model + api kind); the
non-secret config is persisted to ``<runs-root-parent>/custom_models.json``
(default ``~/.cache/review4/custom_models.json``) while the API key
lives only in the serve process memory (provider_id -> key), never on
disk, never in logs, never in API responses, never in the prompt
bundle, and never in the merged models config (that file only carries
an env-var reference like ``$REVIEW4_CUSTOM_KEY_<provider_id>``).

At review launch the server builds a merged models.json (base config
+ the one custom provider) into the run's own registry directory and
starts the runner with ``--models-config`` pointing at it. The key
reaches the child only through its environment (memory-key case) or
through an env var the user named (env-var case, read from the serve
process environment at launch).
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

# runtime.py lives at the repo root (reused infrastructure).
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import runtime  # noqa: E402

#: Default base models config (the built-in providers).
DEFAULT_MODELS_CONFIG = _REPO_ROOT / "examples" / "models.json"

CUSTOM_PROVIDER_PREFIX = "custom-"
KEY_ENV_PREFIX = "REVIEW4_CUSTOM_KEY_"
_CUSTOM_FILE = "custom_models.json"

_API_KINDS = ("openai-completions", "openai-responses")
_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def custom_models_path(runs_root) -> Path:
    """Persistence path for custom providers: next to the runs root.

    runs_root is ``~/.cache/review4/runs`` by default, so this is
    ``~/.cache/review4/custom_models.json``. A ``--runs-dir`` override
    moves it to that root's parent.
    """
    root = Path(runs_root).expanduser().resolve()
    return root.parent / _CUSTOM_FILE


def key_env_var(provider_id: str) -> str:
    """Env var name carrying a custom provider's key in the child env."""
    slug = re.sub(r"[^A-Za-z0-9]", "_", provider_id).upper()
    return KEY_ENV_PREFIX + slug


def derive_provider_id(model_id: str, existing: set[str]) -> str:
    """``custom-<slug-of-model>``; ``-2``/``-3``… on collision."""
    slug = _SLUG_RE.sub("-", (model_id or "").lower()).strip("-") or "model"
    slug = slug[:40].rstrip("-") or "model"
    candidate = CUSTOM_PROVIDER_PREFIX + slug
    if candidate not in existing:
        return candidate
    n = 2
    while f"{candidate}-{n}" in existing:
        n += 1
    return f"{candidate}-{n}"


def validate_base_url(value) -> str:
    text = value.strip() if isinstance(value, str) else ""
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"base_url 不是合法的 http(s) 地址：{text[:80]!r}")
    return text.rstrip("/")


def validate_model_id(value) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not text:
        raise ValueError("模型名不能为空")
    return text


def validate_api_kind(value) -> str:
    kind = value.strip() if isinstance(value, str) else ""
    if kind not in _API_KINDS:
        raise ValueError(
            f"接口类型必须是 {' / '.join(_API_KINDS)}， got {value!r}")
    return kind


def validate_env_var_name(value) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not text:
        return ""
    if not _ENV_VAR_RE.match(text):
        raise ValueError(f"环境变量名不合法：{text!r}")
    return text


def load_base_config(path=None) -> dict:
    """The base models.json (built-in providers). Raises RuntimeError
    with a Chinese message when it is missing or malformed."""
    config_path = Path(path) if path else DEFAULT_MODELS_CONFIG
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RuntimeError(f"模型配置文件不存在：{config_path}（{exc}）")
    except ValueError as exc:
        raise RuntimeError(f"模型配置文件损坏：{config_path}（{exc}）")
    if not isinstance(data, dict):
        raise RuntimeError(f"模型配置文件格式不对：{config_path}")
    return data


def builtin_providers(base_config: dict | None = None) -> dict:
    """{provider_id: provider dict} from the base config ({} on error)."""
    try:
        config = base_config if base_config is not None else load_base_config()
    except RuntimeError:
        return {}
    providers = config.get("providers") if isinstance(config, dict) else None
    return providers if isinstance(providers, dict) else {}


class CustomModelStore:
    """File-backed custom providers + memory-only keys.

    ``_providers`` holds the persisted records (no secrets);
    ``_keys`` holds provider_id -> key in this process only. A new
    store instance (serve restart) starts with empty ``_keys``: the
    user re-enters the key, or the provider must name an env var.
    """

    def __init__(self, runs_root=None):
        self.path = custom_models_path(runs_root)
        self._providers: dict[str, dict] = {}
        self._keys: dict[str, str] = {}
        self._load()

    # -- persistence ------------------------------------------------------

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            print(f"warning: 自定义模型配置文件损坏，已忽略：{self.path}（{exc}）",
                  file=sys.stderr, flush=True)
            return
        providers = data.get("providers") if isinstance(data, dict) else None
        if not isinstance(providers, dict):
            return
        for pid, rec in providers.items():
            if isinstance(rec, dict) and isinstance(rec.get("base_url"), str) \
                    and isinstance(rec.get("models"), list) and rec["models"]:
                self._providers[pid] = {
                    "provider_id": pid,
                    "base_url": rec["base_url"],
                    "api": rec.get("api") or "openai-completions",
                    "models": [str(m) for m in rec["models"]],
                    "key_env_var": rec.get("key_env_var") or None,
                    "created_at": rec.get("created_at"),
                }

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        runtime.write_json(self.path, {"providers": self._providers})

    # -- records ----------------------------------------------------------

    def list_records(self) -> list[dict]:
        """Persisted custom provider records, sorted by provider id."""
        return [dict(r) for _, r in sorted(self._providers.items())]

    def get(self, provider_id: str) -> dict | None:
        rec = self._providers.get(provider_id)
        return dict(rec) if rec else None

    def add(self, *, base_url, model_id, api="openai-completions",
            key=None, key_env_var=None) -> dict:
        """Register a custom provider. Returns its record (no key).

        At least one key source is required: a direct ``key`` (kept in
        memory only) or a ``key_env_var`` name (read from the serve
        process environment at launch). Raises ValueError with a
        Chinese message on any bad input.
        """
        url = validate_base_url(base_url)
        model = validate_model_id(model_id)
        kind = validate_api_kind(api or "openai-completions")
        env_name = validate_env_var_name(key_env_var or "")
        secret = key.strip() if isinstance(key, str) else ""
        if not secret and not env_name:
            raise ValueError("请提供 key 或环境变量名（两者至少填一个）")
        provider_id = derive_provider_id(model, set(self._providers))
        record = {
            "provider_id": provider_id,
            "base_url": url,
            "api": kind,
            "models": [model],
            "key_env_var": env_name or None,
            "created_at": runtime.now(),
        }
        self._providers[provider_id] = record
        if secret:
            self._keys[provider_id] = secret
        self._save()
        return dict(record)

    def delete(self, provider_id: str) -> None:
        """Remove a custom provider and its memory key (if any)."""
        if provider_id not in self._providers:
            raise ValueError(f"未知的自定义模型：{provider_id!r}")
        del self._providers[provider_id]
        self._keys.pop(provider_id, None)
        self._save()

    def set_key(self, provider_id: str, key: str) -> None:
        """Store (or replace) a memory-only key for a custom provider."""
        if provider_id not in self._providers:
            raise ValueError(f"未知的自定义模型：{provider_id!r}")
        secret = key.strip() if isinstance(key, str) else ""
        if not secret:
            raise ValueError("key 不能为空")
        self._keys[provider_id] = secret

    def set_key_env_var(self, provider_id: str, name: str) -> dict:
        """Point a custom provider at an env var (persisted, no secret)."""
        if provider_id not in self._providers:
            raise ValueError(f"未知的自定义模型：{provider_id!r}")
        env_name = validate_env_var_name(name)
        if not env_name:
            raise ValueError("环境变量名不能为空")
        self._providers[provider_id]["key_env_var"] = env_name
        self._save()
        return dict(self._providers[provider_id])

    # -- key resolution -----------------------------------------------------

    def key_source(self, provider_id: str) -> tuple[str, str | None]:
        """("memory"|"env"|"none", env var name or None)."""
        if provider_id in self._keys:
            return "memory", key_env_var(provider_id)
        rec = self._providers.get(provider_id)
        if rec and rec.get("key_env_var"):
            return "env", rec["key_env_var"]
        return "none", None

    def resolve_key(self, provider_id: str) -> tuple[str, dict | None, str]:
        """Resolve how a run gets this provider's key.

        Returns (env_var_name, env_extra, source). ``env_extra`` is
        ``{var: key}`` for a memory key (pass it to the child env) and
        None for an env-var source (the child inherits the serve env).
        Raises ValueError with a Chinese message when no usable key
        is available — the caller turns it into a 400.
        """
        if provider_id not in self._providers:
            raise ValueError(f"未知的自定义模型：{provider_id!r}")
        source, var_name = self.key_source(provider_id)
        if source == "memory":
            return var_name, {var_name: self._keys[provider_id]}, "memory"
        if source == "env":
            if not os.environ.get(var_name):
                raise ValueError(
                    f"环境变量 {var_name} 未设置：请在启动 serve 的 shell 里 "
                    f"export {var_name}，或重新输入 key")
            return var_name, None, "env"
        raise ValueError(
            "该自定义模型未设置 key：请在创建评审时输入 key，或提供环境变量名")

    # -- merged config ------------------------------------------------------

    def merged_config(self, base_config: dict, provider_id: str) -> dict:
        """Base config + this one custom provider.

        The provider's apiKey is only an env-var reference
        (``$<VAR>``); the merged dict never contains a key value.
        Raises ValueError when the provider is unknown.
        """
        record = self._providers.get(provider_id)
        if record is None:
            raise ValueError(f"未知的自定义模型：{provider_id!r}")
        source, var_name = self.key_source(provider_id)
        if source == "none" or not var_name:
            raise ValueError(
                "该自定义模型未设置 key：请在创建评审时输入 key，或提供环境变量名")
        # key_source "env" is still mergeable even when the var is
        # unset right now: the file only carries the reference;
        # resolve_key() decides launch-time usability.
        merged = json.loads(json.dumps(base_config, ensure_ascii=False))
        providers = merged.setdefault("providers", {})
        providers[provider_id] = {
            "baseUrl": record["base_url"],
            "api": record["api"],
            "apiKey": f"${var_name}",
            "models": [{"id": m} for m in record["models"]],
        }
        return merged

    # -- public (API-safe) info --------------------------------------------

    def public_info(self, provider_id: str) -> dict | None:
        """API-safe record: never contains a key value."""
        rec = self._providers.get(provider_id)
        if rec is None:
            return None
        source, var_name = self.key_source(provider_id)
        return {
            "provider": provider_id,
            "base_url": rec["base_url"],
            "api": rec["api"],
            "models": list(rec["models"]),
            "custom": True,
            "key_configured": source != "none",
            "key_source": source,
            "key_env_var": var_name,
        }


def public_builtin_info(provider_id: str, provider: dict) -> dict:
    """API-safe record for a built-in provider (never contains a key)."""
    api_key = provider.get("apiKey") if isinstance(provider, dict) else None
    configured = False
    if isinstance(api_key, str) and api_key.startswith("$"):
        configured = bool(os.environ.get(api_key[1:]))
    elif isinstance(api_key, str) and api_key:
        configured = True
    models = provider.get("models") if isinstance(provider, dict) else None
    return {
        "provider": provider_id,
        "base_url": provider.get("baseUrl") if isinstance(provider, dict) else None,
        "api": provider.get("api") if isinstance(provider, dict) else None,
        "models": [m.get("id") for m in models if isinstance(m, dict) and m.get("id")]
                  if isinstance(models, list) else [],
        "custom": False,
        "key_configured": configured,
        "key_source": "env" if configured else "none",
        "key_env_var": api_key[1:] if isinstance(api_key, str) and api_key.startswith("$") else None,
    }
