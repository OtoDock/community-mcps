"""Editing features beyond the core schema, one module each.

Each module in MODULES may give:

- ``CLIP_KEYS``: the clip keys it owns. composition.validate accepts them.
- ``validate_clip(clip, kind, where, issues, *, exists, media_info, project)``:
  its rules, called once per clip, writing with ``edit.rules.issue``.
- ``OPS``: edit ops, the op's type to ``async fn(comp, op) -> str``.
  edit_composition runs them in order with the schema's own ops; the string
  is the op's result line, and an exception's text its error line.
- ``OP_DOCS``: a line for each op, added to edit_composition's description.
- ``validate_composition(comp, issues, *, media_info)``: its rules across
  clips (a clip's neighbours, the other tracks), called once after every
  clip's own rules.
- ``video_filters(stage, clip, *, fps)``: filters for the clip's own
  chain at a stage of it, t clip-local: ``source`` (the source's pixels as
  they show, before stabilizing and the fit) or ``graded`` (on top of the
  clip's grade, under its vignette and grain).
- ``clip_paths(clip)`` and ``rewrite_paths(clip, mapping)``: the files its
  keys name, judged and resolved like the clip's own source.
- ``prepare(comp, media_info, *, issues, tmp)``: an async pre-pass over
  the resolved composition, before stabilizing, ``tmp`` the render's
  scratch folder; ``expected_seconds(comp, media_info)`` its expected time.
- ``beside(comp, media_info)``: the files beside a source its pre-pass
  reads (``shared._read_beside``), judged in the render's fast half.

A module is added with its import and its line in MODULES. composition
imports this package, and a module here may import composition back: it
imports it as a module (``import composition as comp_mod``) and reads its
names only inside functions, never while it is imported.
"""

from edit import colorkeys, delogo, djmoves, inpaint, keyframes, masks, music, sfx, split

MODULES = (
    keyframes,
    music,
    colorkeys,
    delogo,
    inpaint,
    masks,
    sfx,
    split,
    djmoves,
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
COMP_VALIDATORS = tuple(m.validate_composition for m in MODULES if hasattr(m, "validate_composition"))
OPS = _ops("OPS")
OP_DOCS = _ops("OP_DOCS")


def clip_paths(clip: dict) -> list[str]:
    """The files the modules' keys of ``clip`` name."""
    return [p for m in MODULES if hasattr(m, "clip_paths") for p in m.clip_paths(clip)]


def rewrite_paths(clip: dict, mapping: dict) -> None:
    for m in MODULES:
        if hasattr(m, "rewrite_paths"):
            m.rewrite_paths(clip, mapping)


def beside(comp: dict, media_info: dict) -> list[str]:
    """The files beside a source the modules' pre-passes read."""
    return [p for m in MODULES if hasattr(m, "beside") for p in m.beside(comp, media_info)]


async def prepare(comp: dict, media_info: dict, *, issues: list, tmp=None) -> None:
    """Every module's pre-pass, in order."""
    for m in MODULES:
        if hasattr(m, "prepare"):
            await m.prepare(comp, media_info, issues=issues, tmp=tmp)


def expected_seconds(comp: dict, media_info: dict) -> float:
    return sum(m.expected_seconds(comp, media_info) for m in MODULES
               if hasattr(m, "expected_seconds"))


def video_filters(stage: str, clip: dict, **ctx) -> list[str]:
    """Every module's filters for ``clip`` at ``stage`` of its chain."""
    return [f for m in MODULES if hasattr(m, "video_filters")
            for f in m.video_filters(stage, clip, **ctx)]
