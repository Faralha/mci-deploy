import re

_MEMORY_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([kmg]?)b?$", re.IGNORECASE)
_FACTOR = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}


def parse_memory(value):
    """'512m' -> bytes. Raises ValueError on anything else."""
    m = _MEMORY_RE.match(str(value).strip())
    if not m:
        raise ValueError(f"memory '{value}' is not like 256m or 1g")
    return int(float(m.group(1)) * _FACTOR[m.group(2).lower()])


def format_memory(n):
    for unit, factor in (("g", 1024**3), ("m", 1024**2), ("k", 1024)):
        if n >= factor and n % factor == 0:
            return f"{n // factor}{unit}"
    return str(n)


def parse_duration(value):
    """'30m' / '2h' / '45s' / '120' -> seconds."""
    m = re.match(r"^(\d+)([smh]?)$", str(value).strip())
    if not m:
        raise ValueError(f"duration '{value}' is not like 30s, 10m or 2h")
    return int(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[m.group(2)]
