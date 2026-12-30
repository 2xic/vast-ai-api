from pathlib import Path

import yaml

KEYS = (
    "gpu",
    "gpus",
    "gpu_ram",
    "price",
    "disk",
    "image",
    "up",
    "down",
    "countries",
    "min_reliability",
    "direct_port",
    "any_host",
    "max_age",
    "skip_machines",
    "paths",
)


def _read(path):
    return yaml.safe_load(path.read_text()) or {}


def _spec(block):
    merged = block | block.get("machine", {})
    return {k: merged[k] for k in KEYS if k in merged}


def load(config_path):
    path = Path(config_path)
    defaults = path.parent / "launch.yaml"
    cfg = _read(path)
    base = _spec(_read(defaults)) if defaults.exists() and defaults != path else {}
    entries = cfg.get("machines") or [{"name": None}]
    names = [m["name"] for m in entries]
    if len(set(names)) != len(names):
        raise ValueError(f"{path}: duplicate machine names in {names}")
    return [
        base
        | _spec(cfg)
        | _spec(m)
        | {"name": m["name"], "label": "-".join(filter(None, (path.stem, m["name"])))}
        for m in entries
    ]


def pick(config_path, name=None):
    found = {m["name"]: m for m in load(config_path)}
    if name not in found:
        names = [n for n in found if n]
        hint = f"pass --machine, one of {names}" if names else "it has no machines:"
        raise ValueError(f"{config_path}: no machine {name!r}; {hint}")
    return found[name]
