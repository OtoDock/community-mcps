"""Editing features beyond the core schema, one module each.

Each module in MODULES may give:

- ``CLIP_KEYS``: the clip keys it owns. composition.validate accepts them.
- ``validate_clip(clip, kind, where, issues, *, exists, media_info, project)``:
  its rules, called once per clip, writing with ``edit.rules.issue``.
- ``OPS``: edit ops, the op's type to ``async fn(comp, op) -> str``.
  edit_composition runs them in order with the schema's own ops; the string
  is the op's result line, and an exception's text its error line.
- ``OP_DOCS``: a line for each op, added to edit_composition's description.

A module is added with its import and its line in MODULES. composition
imports this package, and a module here may import composition back: it
imports it as a module (``import composition as comp_mod``) and reads its
names only inside functions, never while it is imported.
"""

from edit import keyframes

MODULES = (
    keyframes,
)


def _ops(attr: str) -> dict:
    table: dict = {}
    for module in MODULES:
        for name, value in getattr(module, attr, {}).items():
            if name in table:
                raise ValueError(f"edit op {name!r} is named by two modules")
            table[name] = value
    return table


CLIP_KEYS = frozenset().union(*(getattr(m, "CLIP_KEYS", frozenset()) for m in MODULES))
CLIP_VALIDATORS = tuple(m.validate_clip for m in MODULES if hasattr(m, "validate_clip"))
OPS = _ops("OPS")
OP_DOCS = _ops("OP_DOCS")
