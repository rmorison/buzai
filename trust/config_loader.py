"""Load TOML config with a gitignored local override layered on top.

Shipped defaults live in trust/config/<name>.toml. A self-hoster's
personal overrides live in trust/config/<name>.local.toml (gitignored)
and are deep-merged over the defaults: a table merges key by key, a scalar replaces.

A list is merged by what it means, never blindly replaced (LIST_MERGE). Replacing was
a trap: one local `[[rule]]` silently dropped every shipped connector rule, and a local
always-gate `classes` list could drop `delete` or `Agent`.

- connector-legs `rule`: local rules are added, each marked LOCAL_MARK. The classifier
  combines the best shipped match with the best local match (trust/classify.py), so a
  local rule can classify a new server, or add legs to a shipped tool, but never take
  a leg away from one.
- always-gate `classes`, `recipient_gated_classes`, `recipient_fields`: unioned, so a
  local file can add a gate and never remove one.
- deny `deny`: local denies are added; a shipped deny can't be removed.
- Any other list (known-recipients `recipients`) is the owner's to replace.
"""

from __future__ import annotations

import copy
import tomllib
from pathlib import Path

DEFAULT_CONFIG_DIR = Path(__file__).parent / "config"

# Cache parsed config keyed on (name, dir) with an mtime signature, so the
# per-tool-call hot path stats two files instead of re-parsing them every call.
_CACHE: dict = {}

LOCAL_MARK = "_local"

# config name -> {list key: how to merge it}
LIST_MERGE = {
    "connector-legs": {"rule": "add_marked"},
    "deny": {"deny": "add_marked"},
    "always-gate": {
        "classes": "union",
        "recipient_gated_classes": "union",
        "recipient_fields": "union",
    },
}


def _mtime(path: Path):
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def _read_toml(path: Path) -> dict:
    if not path.exists():
        return {}
    with path.open("rb") as fh:
        return tomllib.load(fh)


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for key, val in over.items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], val)
        else:
            out[key] = val
    return out


def _merge_lists(name: str, base: dict, local: dict) -> dict:
    """Merge `local` over `base` for `name`, applying LIST_MERGE before the deep merge."""
    local = dict(local)
    out = dict(base)
    for key, how in LIST_MERGE.get(name, {}).items():
        if key not in local:
            continue
        theirs = local.pop(key)
        ours = base.get(key, []) or []
        if not isinstance(theirs, list):
            continue  # a malformed local value never displaces the shipped list
        if how == "add_marked":
            out[key] = list(ours) + [
                {**r, LOCAL_MARK: True} if isinstance(r, dict) else r for r in theirs
            ]
        else:  # union, shipped order first
            out[key] = list(dict.fromkeys([*ours, *theirs]))
    return _deep_merge(out, local)


def load_config(name: str, config_dir=None, *, include_local: bool = True) -> dict:
    """Load <name>.toml, merging <name>.local.toml over it when present.

    Result is cached on an (base, local) mtime signature and a fresh deep copy is
    returned each call, so callers may mutate freely without poisoning the cache.
    `include_local=False` reads the shipped file alone.
    """
    d = Path(config_dir) if config_dir else DEFAULT_CONFIG_DIR
    base_p = d / f"{name}.toml"
    local_p = d / f"{name}.local.toml"
    if not include_local:
        return copy.deepcopy(_read_toml(base_p))
    sig = (_mtime(base_p), _mtime(local_p))
    key = (name, str(d))
    cached = _CACHE.get(key)
    if cached is None or cached[0] != sig:
        merged = _merge_lists(name, _read_toml(base_p), _read_toml(local_p))
        _CACHE[key] = (sig, merged)
        cached = _CACHE[key]
    return copy.deepcopy(cached[1])
