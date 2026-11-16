"""Custom (user-added) models for the review-4 dashboard.

Built-in providers come from examples/models.json. From the dashboard a
user can add a custom provider (base_url + model + api kind); the
non-secret config is persisted to ``<runs-root-parent>/custom_models.json``
(default ``~/.cache/review4/custom_models.json``) while the API key
lives only in the serve process memory (provider_id -> key), never on
disk, never in logs, never in API responses, never in the prompt
bundle, and never in the merged models config (that file only carries
an env-var reference like ``$REVIEW4_CUSTOM_KEY_<provider_id>``).

Built-in providers can be edited too, through "overrides": a partial
record (only the fields the user changed) stored in the same
``custom_models.json`` under ``"overrides"`` — ``examples/models.json``
and every other repo file are never written. The effective provider is
builtin + override; "恢复默认" deletes the override record (and the
memory key). The same memory-key rules apply: a key typed in the
dashboard lives only in ``_keys`` and reaches a review child only
through its environment.

One override field is the provider-level "thinking" switch: when set,
every model of the provider that declares
``samplingParams.enable_thinking`` in the built-in config gets that
value (e.g. dashscope's qwen models, whose built-in default is off).
The switch is exposed in the dashboard model editor; the merged
config a review child reads already carries the effective
samplingParams, so no adapter change is needed.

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


def _normalise_model_list(value) -> list[str]:
    """A model list from the API: a list, or a comma-separated string."""
    if isinstance(value, str):
        items = [m.strip() for m in value.split(",")]
    elif isinstance(value, (list, tuple)):
        items = [str(m).strip() for m in value]
    else:
        raise ValueError("模型名必须是字符串或用逗号分隔的多个模型名")
    items = [m for m in items if m]
    if not items:
        raise ValueError("模型名不能为空")
    return items


def _thinking_models(provider: dict) -> list[str]:
    """Model ids that support the thinking switch: their built-in
    entry declares ``samplingParams.enable_thinking`` (a bool)."""
    out: list[str] = []
    models = provider.get("models") if isinstance(provider, dict) else None
    if isinstance(models, list):
        for m in models:
            if not isinstance(m, dict) or not m.get("id"):
                continue
            sp = m.get("samplingParams")
            if isinstance(sp, dict) \
                    and isinstance(sp.get("enable_thinking"), bool):
                out.append(m["id"])
    return out


def _thinking_default(provider: dict) -> bool | None:
    """The provider's built-in thinking default: the first applicable
    model's ``samplingParams.enable_thinking``; None when no model
    declares the switch."""
    models = provider.get("models") if isinstance(provider, dict) else None
    if isinstance(models, list):
        for m in models:
            if not isinstance(m, dict):
                continue
            sp = m.get("samplingParams")
            if isinstance(sp, dict) \
                    and isinstance(sp.get("enable_thinking"), bool):
                return sp["enable_thinking"]
    return None


def _effective_thinking(provider: dict, override: dict) -> bool | None:
    """The thinking value in force: the override wins, otherwise the
    built-in default; None when no model declares the switch."""
    if isinstance(override, dict) \
            and isinstance(override.get("thinking"), bool):
        return override["thinking"]
    return _thinking_default(provider)


def _defaults_of(provider: dict) -> dict:
    """The five editable fields of a provider dict, in store shape."""
    api_key = provider.get("apiKey") if isinstance(provider, dict) else None
    models = provider.get("models") if isinstance(provider, dict) else None
    return {
        "base_url": provider.get("baseUrl") if isinstance(provider, dict) else None,
        "api": provider.get("api") if isinstance(provider, dict) else None,
        "models": [m.get("id") for m in models
                   if isinstance(m, dict) and m.get("id")]
                  if isinstance(models, list) else [],
        "key_env_var": api_key[1:] if isinstance(api_key, str)
                        and api_key.startswith("$") else None,
        "thinking": _thinking_default(provider),
    }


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
        self._overrides: dict[str, dict] = {}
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
            providers = {}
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
        # Built-in overrides: partial records, only known fields kept.
        overrides = data.get("overrides") if isinstance(data, dict) else None
        if isinstance(overrides, dict):
            for pid, rec in overrides.items():
                if not isinstance(rec, dict):
                    continue
                clean: dict = {}
                if isinstance(rec.get("base_url"), str):
                    clean["base_url"] = rec["base_url"]
                if isinstance(rec.get("api"), str):
                    clean["api"] = rec["api"]
                if isinstance(rec.get("models"), list) and rec["models"]:
                    clean["models"] = [str(m) for m in rec["models"]]
                if isinstance(rec.get("key_env_var"), str):
                    clean["key_env_var"] = rec["key_env_var"]
                if isinstance(rec.get("thinking"), bool):
                    clean["thinking"] = rec["thinking"]
                if clean:
                    self._overrides[pid] = clean

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        runtime.write_json(self.path, {"providers": self._providers,
                                       "overrides": self._overrides})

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

    # -- built-in overrides ----------------------------------------------

    def list_overrides(self) -> list[dict]:
        """Persisted override records, sorted by provider id."""
        return [{"provider_id": pid, **dict(r)}
                for pid, r in sorted(self._overrides.items())]

    def get_override(self, provider_id: str) -> dict | None:
        rec = self._overrides.get(provider_id)
        return dict(rec) if rec else None

    def has_override(self, provider_id: str) -> bool:
        return bool(self._overrides.get(provider_id))

    def effective_provider(self, provider_id: str,
                           base_config: dict) -> dict | None:
        """A built-in provider merged with its override (deep copy).

        Model entries keep their extra fields (maxTokens,
        contextWindow, samplingParams, ...) when the model id is
        still listed; a newly added model id gets a plain entry.
        Returns None when the provider is not a built-in.
        """
        builtin = builtin_providers(base_config).get(provider_id)
        if builtin is None:
            return None
        eff = json.loads(json.dumps(builtin, ensure_ascii=False))
        ov = self._overrides.get(provider_id) or {}
        if "base_url" in ov:
            eff["baseUrl"] = ov["base_url"]
        if "api" in ov:
            eff["api"] = ov["api"]
        if "models" in ov:
            old = eff.get("models") or []
            by_id = {m.get("id"): m for m in old if isinstance(m, dict)}
            eff["models"] = [dict(by_id[mid]) if mid in by_id else {"id": mid}
                             for mid in ov["models"]]
        if "key_env_var" in ov:
            eff["apiKey"] = f"${ov['key_env_var']}"
        if "thinking" in ov:
            # The switch applies only to models whose built-in entry
            # declares samplingParams.enable_thinking; other models
            # (e.g. a newly added id) are left untouched.
            builtin_by_id = {m.get("id"): m for m in
                             (builtin.get("models") or [])
                             if isinstance(m, dict)}
            for entry in eff.get("models") or []:
                if not isinstance(entry, dict):
                    continue
                base_entry = builtin_by_id.get(entry.get("id"))
                if base_entry is None:
                    continue
                sp = base_entry.get("samplingParams")
                if isinstance(sp, dict) \
                        and isinstance(sp.get("enable_thinking"), bool):
                    merged_sp = dict(entry.get("samplingParams") or {})
                    merged_sp["enable_thinking"] = ov["thinking"]
                    entry["samplingParams"] = merged_sp
        return eff

    def overridden_fields(self, provider_id: str,
                          base_config: dict) -> list[str]:
        """Editable fields whose effective value differs from the
        built-in default (used for the '已覆盖' markers).

        "thinking" is compared against the override record directly:
        _defaults_of(eff) would report None when the applicable
        models were removed from the list, which is not an override.
        """
        builtin = builtin_providers(base_config).get(provider_id)
        if builtin is None:
            return []
        eff = self.effective_provider(provider_id, base_config)
        d0, d1 = _defaults_of(builtin), _defaults_of(eff)
        fields = [f for f in ("base_url", "api", "models", "key_env_var")
                  if d0.get(f) != d1.get(f)]
        ov = self._overrides.get(provider_id) or {}
        if isinstance(ov.get("thinking"), bool) \
                and ov["thinking"] != _thinking_default(builtin):
            fields.append("thinking")
        return fields

    def _prune_override(self, provider_id: str, base_config: dict) -> None:
        """Drop override fields equal to the built-in default, and drop
        the record entirely when nothing is overridden (so '恢复默认'
        has a clear meaning: the record exists iff something differs).
        """
        record = self._overrides.get(provider_id)
        if not record:
            return
        builtin = builtin_providers(base_config).get(provider_id)
        if builtin is not None:
            defaults = _defaults_of(builtin)
            for field in ("base_url", "api", "models", "key_env_var",
                          "thinking"):
                if field in record and record[field] == defaults.get(field):
                    del record[field]
        real = [f for f in ("base_url", "api", "models", "key_env_var",
                            "thinking")
                if f in record]
        if real:
            record["updated_at"] = runtime.now()
        else:
            self._overrides.pop(provider_id, None)

    def set_override(self, provider_id: str, base_config: dict, *,
                     base_url=None, api=None, models=None,
                     key_env_var=None, key=None, thinking=None) -> dict:
        """Edit a built-in provider. Only fields that differ from the
        built-in default are kept in the override record.

        Each field: None = leave unchanged, "" = clear this override
        field (back to the built-in default). ``key`` (non-empty) is
        stored in memory only. ``thinking`` (bool) flips the
        provider-level thinking switch for every model that declares
        ``samplingParams.enable_thinking``; setting it back to the
        built-in default drops the override field. Providers whose
        models do not declare the switch reject it. Returns the
        public provider info.
        """
        builtin = builtin_providers(base_config).get(provider_id)
        if builtin is None:
            raise ValueError(f"只能编辑内置 provider：{provider_id!r}")
        record = dict(self._overrides.get(provider_id) or {})
        if base_url is not None:
            if base_url == "":
                record.pop("base_url", None)
            else:
                record["base_url"] = validate_base_url(base_url)
        if api is not None:
            if api == "":
                record.pop("api", None)
            else:
                record["api"] = validate_api_kind(api)
        if models is not None:
            if models == "" or models == []:
                record.pop("models", None)
            else:
                record["models"] = _normalise_model_list(models)
        if key_env_var is not None:
            if key_env_var == "":
                record.pop("key_env_var", None)
            else:
                record["key_env_var"] = validate_env_var_name(key_env_var)
        if thinking is not None:
            if not isinstance(thinking, bool):
                raise ValueError("思考模式必须是 true/false")
            if not _thinking_models(builtin):
                raise ValueError(
                    f"该 provider 的模型不支持思考模式开关：{provider_id!r}")
            record["thinking"] = thinking
        secret = key.strip() if isinstance(key, str) else ""
        if secret:
            self._keys[provider_id] = secret
        self._overrides[provider_id] = record
        self._prune_override(provider_id, base_config)
        self._save()
        return self.public_provider_info(provider_id, base_config)

    def update_custom(self, provider_id: str, *, base_url=None, api=None,
                      models=None, key_env_var=None, key=None) -> dict:
        """Edit a custom provider's own record (no override involved).

        None = leave unchanged; key (non-empty) is stored in memory
        only. Returns the public provider info.
        """
        rec = self._providers.get(provider_id)
        if rec is None:
            raise ValueError(f"未知的自定义模型：{provider_id!r}")
        if base_url is not None:
            rec["base_url"] = validate_base_url(base_url)
        if api is not None:
            rec["api"] = validate_api_kind(api)
        if models is not None:
            rec["models"] = _normalise_model_list(models)
        if key_env_var is not None:
            rec["key_env_var"] = validate_env_var_name(key_env_var) or None
        secret = key.strip() if isinstance(key, str) else ""
        if secret:
            self._keys[provider_id] = secret
        self._save()
        return self.public_info(provider_id)

    def clear_override(self, provider_id: str) -> None:
        """'恢复默认': drop the override record and the memory key."""
        if provider_id not in self._overrides:
            raise ValueError(f"该 provider 没有覆盖记录，无需恢复：{provider_id!r}")
        del self._overrides[provider_id]
        self._keys.pop(provider_id, None)
        self._save()

    def set_key(self, provider_id: str, key: str, base_config=None) -> None:
        """Store (or replace) a memory-only key for any known provider
        (custom or built-in). Unknown ids are rejected."""
        if provider_id not in self._providers and \
                provider_id not in builtin_providers(base_config):
            raise ValueError(f"未知的 provider：{provider_id!r}")
        secret = key.strip() if isinstance(key, str) else ""
        if not secret:
            raise ValueError("key 不能为空")
        self._keys[provider_id] = secret

    def set_key_env_var(self, provider_id: str, name: str,
                        base_config=None) -> dict:
        """Point a provider at an env var (persisted, no secret).

        Custom providers: the record's key_env_var. Built-ins: an
        override field. Returns the updated record / public info.
        """
        env_name = validate_env_var_name(name)
        if not env_name:
            raise ValueError("环境变量名不能为空")
        if provider_id in self._providers:
            self._providers[provider_id]["key_env_var"] = env_name
            self._save()
            return dict(self._providers[provider_id])
        if provider_id in builtin_providers(base_config):
            record = dict(self._overrides.get(provider_id) or {})
            record["key_env_var"] = env_name
            self._overrides[provider_id] = record
            self._prune_override(provider_id, base_config)
            self._save()
            return self.public_provider_info(provider_id, base_config)
        raise ValueError(f"未知的 provider：{provider_id!r}")

    # -- key resolution -----------------------------------------------------

    def _effective_env_var(self, provider_id: str,
                           base_config=None) -> str | None:
        """The env var name a provider's key comes from (override wins
        over the built-in apiKey $VAR; custom records as before)."""
        ov = self._overrides.get(provider_id) or {}
        if ov.get("key_env_var"):
            return ov["key_env_var"]
        builtin = builtin_providers(base_config).get(provider_id)
        if builtin:
            api_key = builtin.get("apiKey")
            if isinstance(api_key, str) and api_key.startswith("$"):
                return api_key[1:]
        rec = self._providers.get(provider_id)
        if rec:
            return rec.get("key_env_var")
        return None

    def key_source(self, provider_id: str,
                   base_config=None) -> tuple[str, str | None]:
        """("memory"|"env"|"none", env var name or None).

        Priority: memory key > env var (override or built-in default).
        "env" is reported even when the var is currently unset — the
        caller (resolve_key / public info) decides whether that counts
        as usable.
        """
        if provider_id in self._keys:
            return "memory", key_env_var(provider_id)
        if provider_id in self._providers:
            rec = self._providers[provider_id]
            if rec.get("key_env_var"):
                return "env", rec["key_env_var"]
            return "none", None
        var = self._effective_env_var(provider_id, base_config)
        if var:
            return "env", var
        return "none", None

    def resolve_key(self, provider_id: str,
                    base_config=None) -> tuple[str, dict | None, str]:
        """Resolve how a run gets this provider's key (custom or built-in).

        Returns (env_var_name, env_extra, source). ``env_extra`` is
        ``{var: key}`` for a memory key (pass it to the child env) and
        None for an env-var source (the child inherits the serve env).
        Raises ValueError with a Chinese message when no usable key
        is available — the caller turns it into a 400.
        """
        if provider_id not in self._providers and \
                provider_id not in builtin_providers(base_config):
            raise ValueError(f"未知的 provider：{provider_id!r}")
        source, var_name = self.key_source(provider_id, base_config)
        if source == "memory":
            return var_name, {var_name: self._keys[provider_id]}, "memory"
        if source == "env":
            if not os.environ.get(var_name):
                raise ValueError(
                    f"环境变量 {var_name} 未设置：请在模型管理里输入 key，"
                    f"或在启动 serve 的 shell 里 export {var_name}，"
                    f"或提供环境变量名")
            return var_name, None, "env"
        if provider_id in self._providers:
            raise ValueError(
                "该自定义模型未设置 key：请在创建评审时输入 key，或提供环境变量名")
        raise ValueError(
            "该内置模型未设置 key：请在模型管理里输入 key，或提供环境变量名")

    # -- merged config ------------------------------------------------------

    def merged_config(self, base_config: dict, provider_id: str) -> dict:
        """Base config + this one provider (custom, or an overridden
        built-in).

        The provider's apiKey is only an env-var reference
        (``$<VAR>``); the merged dict never contains a key value.
        Raises ValueError when the provider is unknown, or when a
        built-in has no override (no merged config is needed then).
        """
        record = self._providers.get(provider_id)
        if record is not None:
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
        if provider_id not in builtin_providers(base_config):
            raise ValueError(f"未知的 provider：{provider_id!r}")
        source, _var = self.key_source(provider_id, base_config)
        if not self.has_override(provider_id) and source != "memory":
            # No override and no memory key: the base config already
            # points apiKey at the right env var, no merge needed.
            # With a memory key the merge IS needed even without an
            # override: it redirects apiKey to the memory-key var
            # ($REVIEW4_CUSTOM_KEY_<id>), otherwise the child would
            # read the built-in $VAR (unset) and fail at adapter init.
            raise ValueError(
                f"该内置 provider 没有覆盖且没有内存 key，无需合并配置：{provider_id!r}")
        source, var_name = self.key_source(provider_id, base_config)
        if source == "none" or not var_name:
            raise ValueError(
                "该内置模型未设置 key：请在模型管理里输入 key，或提供环境变量名")
        merged = json.loads(json.dumps(base_config, ensure_ascii=False))
        eff = self.effective_provider(provider_id, base_config)
        eff["apiKey"] = f"${var_name}"
        merged.setdefault("providers", {})[provider_id] = eff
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
            # The configured env var name (what the edit form shows);
            # key_source says where the key actually comes from.
            "key_env_var": rec.get("key_env_var"),
            "overridden": False,
            "overridden_fields": [],
            "defaults": None,
            # Custom providers never declare samplingParams, so the
            # thinking switch does not apply (same shape as built-ins
            # so the dashboard can read the field unconditionally).
            "thinking": None,
            "thinking_models": [],
        }

    def public_provider_info(self, provider_id: str,
                             base_config: dict) -> dict | None:
        """API-safe record for a built-in provider: effective values
        (builtin + override), which fields are overridden, the
        built-in defaults, and the key status. Never contains a key.

        key_source is "memory" when a memory key is set, "env" only
        when the env var is actually set right now, else "none" — so
        the create form can show the key fields whenever the model
        currently has no usable key.
        """
        eff = self.effective_provider(provider_id, base_config)
        if eff is None:
            return None
        source, var = self.key_source(provider_id, base_config)
        if source == "memory":
            configured, reported = True, "memory"
        elif source == "env" and var and os.environ.get(var):
            configured, reported = True, "env"
        else:
            configured, reported = False, "none"
        fields = self.overridden_fields(provider_id, base_config)
        builtin = builtin_providers(base_config)[provider_id]
        return {
            "provider": provider_id,
            "base_url": eff.get("baseUrl"),
            "api": eff.get("api"),
            "models": [m.get("id") for m in (eff.get("models") or [])
                       if isinstance(m, dict) and m.get("id")],
            "custom": False,
            "key_configured": configured,
            "key_source": reported,
            # The configured env var name (override or built-in
            # default); key_source says where the key actually comes
            # from. The memory key's synthetic $VAR never shows here.
            "key_env_var": self._effective_env_var(provider_id, base_config),
            "overridden": bool(fields),
            "overridden_fields": fields,
            "defaults": _defaults_of(builtin),
            # Effective thinking value (None = this provider's models
            # do not declare the switch) and the models it applies to.
            "thinking": _effective_thinking(
                builtin, self._overrides.get(provider_id) or {}),
            "thinking_models": _thinking_models(builtin),
        }


def prepare_spawn(store: "CustomModelStore", provider: str, model: str,
                  key=None, key_env_var=None, base_config=None):
    """Validate a provider/model for a child process and resolve its key.

    Shared by POST /api/runs and benchmark runs, so both launch paths
    behave identically. Returns (merged_config_or_None, env_extra_or_None):
    a merged models config is needed for custom providers and for
    built-ins with an override or a memory key (the caller writes it
    into the child's work dir and passes --models-config); env_extra
    is {VAR: key} for a memory key and None when the key comes from
    an env var the child inherits. Raises ValueError with a Chinese
    message when the model is unknown for the provider or no usable
    key exists. Unknown providers pass through as (None, None) — the
    child fails later with a clear error, exactly as before.
    """
    try:
        base = base_config if base_config is not None \
            else load_base_config()
    except RuntimeError:
        base = {}
    inline_key = key if isinstance(key, str) else None
    inline_env = key_env_var if isinstance(key_env_var, str) else None
    custom = store.get(provider)
    if custom is not None:
        if model not in custom["models"]:
            raise ValueError(
                f"自定义 provider {provider} 下没有模型 {model}，"
                "请在模型管理里删除后重新添加")
        if inline_key and inline_key.strip():
            store.set_key(provider, inline_key)
        elif inline_env and inline_env.strip():
            store.set_key_env_var(provider, inline_env)
        _env_var, env_extra, _source = store.resolve_key(provider)
        return store.merged_config(base, provider), env_extra
    if provider in builtin_providers(base):
        models = [m.get("id") for m in
                  (store.effective_provider(provider, base) or {}).get("models") or []
                  if isinstance(m, dict)]
        if model not in models:
            raise ValueError(
                f"内置 provider {provider} 下没有模型 {model}，"
                "请检查模型名或在模型管理里编辑")
        if inline_key and inline_key.strip():
            store.set_key(provider, inline_key, base)
        elif inline_env and inline_env.strip():
            store.set_key_env_var(provider, inline_env, base)
        _env_var, env_extra, _source = store.resolve_key(provider, base)
        needs_merge = store.has_override(provider) or \
            store.key_source(provider, base)[0] == "memory"
        if needs_merge:
            return store.merged_config(base, provider), env_extra
        return None, env_extra
    return None, None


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
        "thinking": _thinking_default(provider),
        "thinking_models": _thinking_models(provider),
    }
