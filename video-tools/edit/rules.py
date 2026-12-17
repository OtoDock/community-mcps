"""What every validator of a composition writes with: an issue line, and a
number checked against its bounds. Kept free of imports, so the schema and
each edit module can share it without importing one another."""


def issue(issues: list, level: str, where: str, message: str) -> None:
    issues.append({"level": level, "where": where, "message": message})


def in_range(value, lo, hi) -> bool:
    try:
        return lo <= float(value) <= hi
    except (TypeError, ValueError):
        return False
