"""Settings, in precedence order: explicit argument > env var > config file > default.

The config file is `config.toml` next to this repo. Point CU_CONFIG at another
path to override, which is useful when the MCP server is launched from
elsewhere.
"""

import os
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "config.toml"
USER_CONFIG_PATH = Path.home() / ".config" / "computer-use" / "config.toml"

DEFAULTS = {
    "typing": {
        "wpm": 100.0,
        "jitter": 0.0,
        "test_wpm": 500.0,
    },
    "capture": {
        "overview_long_edge": 1536,
        "max_long_edge": 1568,
    },
    "driver": {
        "idle_release_seconds": 3.0,
        "acquire_timeout_seconds": 25.0,
    },
    "guards": {
        "abort_quiet_seconds": 3.0,
        "hard_latch_after": 3,
        "carry_on_after_touch": False,
        "actions_per_minute": 240,
        "max_actions_without_capture": 25,
        "audit_capture_frames": True,
        "audit_max_frames": 500,
        "audit_max_age_days": 7,
    },
}

# env var -> (section, key, type)
ENV_OVERRIDES = {
    "CU_WPM": ("typing", "wpm", float),
    "CU_JITTER": ("typing", "jitter", float),
    "CU_IDLE_RELEASE": ("driver", "idle_release_seconds", float),
    "CU_CARRY_ON": ("guards", "carry_on_after_touch", lambda v: v.lower() in ("1", "true", "yes", "on")),
    "CU_ABORT_QUIET": ("guards", "abort_quiet_seconds", float),
    "CU_ACQUIRE_TIMEOUT": ("driver", "acquire_timeout_seconds", float),
}

_cache = None
_cache_path = None


def config_path():
    explicit = os.environ.get("CU_CONFIG")
    if explicit:
        return Path(explicit)
    if DEFAULT_CONFIG_PATH.exists():
        return DEFAULT_CONFIG_PATH
    if USER_CONFIG_PATH.exists():
        return USER_CONFIG_PATH
    return DEFAULT_CONFIG_PATH


def load(refresh=False):
    global _cache, _cache_path
    path = config_path()
    if _cache is not None and not refresh and _cache_path == path:
        return _cache

    merged = {section: dict(values) for section, values in DEFAULTS.items()}
    if path.exists():
        try:
            with open(path, "rb") as fh:
                on_disk = tomllib.load(fh)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise RuntimeError(f"could not read {path}: {exc}") from exc
        for section, values in on_disk.items():
            if isinstance(values, dict):
                merged.setdefault(section, {}).update(values)

    for env, (section, key, cast) in ENV_OVERRIDES.items():
        raw = os.environ.get(env)
        if raw:
            try:
                merged.setdefault(section, {})[key] = cast(raw)
            except ValueError as exc:
                raise RuntimeError(f"{env}={raw!r} is not valid") from exc

    _cache = merged
    _cache_path = path
    return merged


def get(section, key, default=None):
    return load().get(section, {}).get(key, default)


def source_of(section, key):
    """Where a value came from -- for showing the user what is in effect."""
    for env, (sec, k, _) in ENV_OVERRIDES.items():
        if (sec, k) == (section, key) and os.environ.get(env):
            return f"${env}"
    path = config_path()
    if path.exists():
        try:
            with open(path, "rb") as fh:
                if key in tomllib.load(fh).get(section, {}):
                    return str(path)
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return "built-in default"
