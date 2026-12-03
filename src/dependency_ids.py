"""Validation shared by remote submissions and retained dependency lists."""
import re


def valid_dependencies(values, *, limit=None):
    return (
        isinstance(values, list)
        and (limit is None or len(values) <= limit)
        and all(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}", value)
                for value in values)
        and len(values) == len(set(values))
    )
