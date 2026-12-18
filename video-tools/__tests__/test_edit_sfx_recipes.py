"""The built-in edit sounds, made by recipe: the same samples every time,
every sound inside its limits (length, loudness, true peak, no DC, silent
ends), an anchor where its hit is, and a folder the runtime reads."""

import json

import numpy as np
import pytest

from edit import sfx, sfx_recipes as recipes


@pytest.fixture(scope="module")
def sounds():
    return recipes.make()


def _by_kind(sounds, kind):
    return [s for s in sounds if s.kind == kind]


# The sounds picked by ear.
PICKED = ["whoosh-a", "riser-a", "riser-d", "swish-b", "hit-a", "hit-b", "hit-d", "click-a", "pop-a", "pop-b", "shutter-a"]


def test_the_set_is_the_picked_sounds(sounds):
    assert [s.name for s in sounds] == PICKED
    assert {s.kind for s in sounds} == set(recipes.KINDS) == set(sfx.KINDS)
    assert all(s.name.startswith(s.kind + "-") for s in sounds)
    assert set(sfx.DEFAULT_KIND.values()) <= set(recipes.KINDS)


def test_a_special_sound_is_never_its_kinds_only_one(sounds):
    for kind in recipes.KINDS:
        assert [s for s in _by_kind(sounds, kind) if s.name not in recipes.BY_NAME], kind


def test_the_recipes_give_the_same_samples_twice(sounds):
    again = recipes.make()
    assert [s.name for s in again] == [s.name for s in sounds]
    for first, second in zip(sounds, again):
        assert np.array_equal(first.samples, second.samples), first.name
        assert first.anchor == second.anchor


def test_no_recipe_draws_from_a_distribution():
    """Only the generator's raw doubles are used: a normal or a choice could
    change between two versions of numpy."""
    source = open(recipes.__file__, encoding="utf-8").read()
    for call in (".standard_normal(", ".normal(", ".uniform(", ".choice(", ".integers(", "np.random.seed", "np.random.rand"):
        assert call not in source, call


@pytest.mark.parametrize(("kind", "shortest", "longest"), [
    ("whoosh", 0.4, 1.2), ("riser", 1.0, 3.0), ("swish", 0.15, 0.35), ("hit", 0.3, 2.0), ("click", 0.02, 0.12),
    ("pop", 0.08, 0.2), ("shutter", 0.12, 0.35)])
def test_each_kinds_lengths(sounds, kind, shortest, longest):
    lengths = [s.duration for s in _by_kind(sounds, kind)]
    assert shortest <= min(lengths) and max(lengths) <= longest
    assert len({round(length, 2) for length in lengths}) == len(lengths), "no two variants are one length"


def test_every_sound_is_stereo_with_no_dc_and_silent_ends(sounds):
    for s in sounds:
        assert s.samples.ndim == 2 and s.samples.shape[1] == 2 and s.samples.dtype == np.float64, s.name
        assert np.abs(s.samples.mean(axis=0)).max() < 2e-4, f"{s.name}: DC"
        assert np.abs(s.samples[0]).max() < 1e-4 and np.abs(s.samples[-1]).max() < 1e-4, f"{s.name}: a click at an end"
        assert np.abs(s.samples[:24]).max() < 0.2 * np.abs(s.samples).max(), f"{s.name}: it starts in a step"
        assert np.isfinite(s.samples).all()


def test_every_sound_is_under_its_kinds_ceiling(sounds):
    for s in sounds:
        peak = recipes.true_peak_db(s.samples)
        assert peak <= recipes.CEILING_DBTP[s.kind] + 0.01 <= -0.99, f"{s.name}: {peak:.2f} dBTP"
        assert np.abs(recipes.pcm16(s.samples)).max() < 32767, f"{s.name}: clipped in 16 bit"


def test_the_set_sits_at_one_loudness_or_at_a_kinds_ceiling(sounds):
    for s in sounds:
        loudness = recipes.loudest_tenth(s.samples)
        peak = recipes.true_peak_db(s.samples)
        at_loudness = abs(loudness - recipes.LOUDNESS) < 0.1
        at_ceiling = abs(peak - recipes.CEILING_DBTP[s.kind]) < 0.12 and loudness < recipes.LOUDNESS
        assert at_loudness or at_ceiling, f"{s.name}: {loudness:.1f} LUFS, {peak:.1f} dBTP"
    for kind in ("whoosh", "riser", "swish", "hit"):
        assert all(abs(recipes.loudest_tenth(s.samples) - recipes.LOUDNESS) < 0.1 for s in _by_kind(sounds, kind)), kind


def _loudest_at(s) -> float:
    window = int(0.005 * recipes.SR)
    count = len(s.samples) // window
    energy = (s.samples[:count * window] ** 2).sum(axis=1).reshape(count, window).mean(axis=1)
    return (int(np.argmax(energy)) + 0.5) * window / recipes.SR


def test_each_anchor_is_where_the_hit_is(sounds):
    for s in sounds:
        assert 0 <= s.anchor <= s.duration, s.name
        if s.kind == "riser":
            assert s.duration - 0.01 <= s.anchor < s.duration, f"{s.name}: a riser lands with its end"
            assert _loudest_at(s) > 0.9 * s.duration, f"{s.name}: it is loudest at its end"
        elif s.kind in ("whoosh", "swish"):
            assert abs(_loudest_at(s) - s.anchor) < 0.05, f"{s.name}: its peak is not its anchor"
        else:
            assert s.anchor < 0.01, f"{s.name}: the hit is at its start"


def test_a_riser_grows_and_a_hit_dies_away(sounds):
    for s in _by_kind(sounds, "riser"):
        thirds = [float((part ** 2).mean()) for part in np.array_split(s.samples, 3)]
        assert thirds[0] < thirds[1] < thirds[2], s.name
    for s in _by_kind(sounds, "hit"):
        halves = [float((part ** 2).mean()) for part in np.array_split(s.samples, 2)]
        assert halves[1] < 0.5 * halves[0], s.name


def test_a_whoosh_passes_from_one_side_to_the_other(sounds):
    for s in _by_kind(sounds, "whoosh"):
        first, last = np.array_split(s.samples, 2)
        lean = [float((part[:, 1] ** 2).sum() - (part[:, 0] ** 2).sum()) for part in (first, last)]
        assert lean[0] * lean[1] < 0, f"{s.name}: it stays on one side"


def _centre(s) -> float:
    """Where the sound's energy sits: the centre of its power spectrum, Hz."""
    power = np.abs(np.fft.rfft(s.samples.mean(axis=1))) ** 2
    freqs = np.fft.rfftfreq(len(s.samples), 1 / recipes.SR)
    return float((power * freqs).sum() / power.sum())


def test_the_variants_of_a_kind_differ_in_length_or_colour(sounds):
    """No two variants of a kind are alike: each pair differs by a sixth in
    length or by a tenth in where its energy sits."""
    for kind in recipes.KINDS:
        mine = _by_kind(sounds, kind)
        for i, first in enumerate(mine):
            for second in mine[i + 1:]:
                longer = max(first.duration, second.duration) / min(first.duration, second.duration)
                brighter = max(_centre(first), _centre(second)) / min(_centre(first), _centre(second))
                assert longer > 1.16 or brighter > 1.1, f"{first.name} and {second.name} are alike"


def test_each_kind_sits_where_it_should(sounds):
    """A swish is higher than every whoosh, a hit's energy is low and a
    click's is not, and a shutter is mostly click, not thump."""
    assert min(_centre(s) for s in _by_kind(sounds, "swish")) > max(_centre(s) for s in _by_kind(sounds, "whoosh"))
    assert max(_centre(s) for s in _by_kind(sounds, "hit")) < 700 < min(_centre(s) for s in _by_kind(sounds, "click"))
    assert all(900 < _centre(s) < 12000 for s in _by_kind(sounds, "shutter"))
    assert all(250 < _centre(s) < 1500 for s in _by_kind(sounds, "pop"))


def test_a_shutter_is_two_clicks(sounds):
    for s in _by_kind(sounds, "shutter"):
        window = int(0.004 * recipes.SR)
        count = len(s.samples) // window
        energy = (s.samples[:count * window] ** 2).sum(axis=1).reshape(count, window).mean(axis=1)
        peaks = [i for i in range(1, count - 1) if energy[i] > energy[i - 1] and energy[i] >= energy[i + 1]
                 and energy[i] > 0.15 * energy.max()]
        assert len(peaks) >= 2 and (peaks[-1] - peaks[0]) * 0.004 > 0.02, f"{s.name}: {peaks}"


def test_the_build_writes_the_folder_the_runtime_reads(tmp_path, monkeypatch):
    import soundfile as sf
    built = recipes.build(str(tmp_path / "sounds"))
    index = json.loads((tmp_path / "sounds" / "index.json").read_text())
    assert [e["name"] for e in index["sounds"]] == [s.name for s in built]
    assert index["loudest_tenth_lufs"] == recipes.LOUDNESS and index["ceiling_dbtp"] == recipes.CEILING_DBTP
    total = 0
    for entry, sound in zip(index["sounds"], built):
        data, rate = sf.read(str(tmp_path / "sounds" / entry["file"]), dtype="int16")
        assert rate == 48000 and data.shape == sound.samples.shape
        assert np.array_equal(data, recipes.pcm16(sound.samples))
        assert entry["kind"] == sound.kind and entry["anchor"] == sound.anchor
        assert entry["duration"] == pytest.approx(sound.duration, abs=1e-4)
        total += (tmp_path / "sounds" / entry["file"]).stat().st_size
    assert total < 5_000_000, "the whole set stays under 5 MB"
    monkeypatch.setattr(sfx, "SOUNDS_DIR", str(tmp_path / "sounds"))
    read = sfx.library()
    assert [(s["name"], s["kind"], s["anchor"]) for s in read] == [(s.name, s.kind, s.anchor) for s in built]
    for event, kind in sfx.DEFAULT_KIND.items():
        assert sfx.pick(read, kind), event
    assert [s["name"] for s in sfx.pick(read, "hit")] == ["hit-a"], "the boom and the ringing hit are named"
    assert [s["name"] for s in sfx.pick(read, ["hit-b", "hit-d"])] == ["hit-b", "hit-d"]


def test_a_second_build_writes_the_same_bytes(tmp_path):
    recipes.build(str(tmp_path / "one"))
    recipes.build(str(tmp_path / "two"))
    for path in sorted((tmp_path / "one").iterdir()):
        assert path.read_bytes() == (tmp_path / "two" / path.name).read_bytes(), path.name


# The variants are picked by ear: these are the bytes that were heard. A
# numpy or scipy bump, or another architecture's build, that changes one
# fails here. Change them on purpose only, after a new listen.
BUILT = {
    "click-a.wav": "fe5667f87bdde31db5adaff288402d5b2388736a10792b12624e8248f795df4b",
    "hit-a.wav": "a387a46f8a37addc54ef3b56f9e4390824853131864d4968de3cbdc3c310676d",
    "hit-b.wav": "3d0a52d667fbdaac7a15f6cda2c1b4e77f6937c4e3e8fdcd85a92d0ea4b86d02",
    "hit-d.wav": "fc0c07b3eff5c7d394a12f2efb601db12e3ee1603f08a6b55e58965bfc5c528b",
    "index.json": "8a9f76b870890170c68f354c74a52031771250265715428196d7101be935d29d",
    "pop-a.wav": "3372a3067e29554569b3e47a1e03f7bce03ad6f52ecce6abcc912e4347405798",
    "pop-b.wav": "7972ef4918fa7548bffbcbf9d5787907baa323bf65d125040155a467882acf39",
    "riser-a.wav": "edea6a06b9f1886a6c36e61bc0c5844924a0d6e39258dd8cf4c8f8b9010ae239",
    "riser-d.wav": "3d949f8c8de52c31f0f369964285a6a17a8ce0593288c1913cfa37f6bc8e8222",
    "shutter-a.wav": "4f1685eec9102f5fb16642038cf0fc6da4c1076714db472d410536485e5c9395",
    "swish-b.wav": "54edb41adc97c8f42540390ff708c193f6ba9b913c8d07b04d5f763ea1336477",
    "whoosh-a.wav": "a06030fdd9857c373c392d1d4b725187c78655ef4abe306f792d8b42e616b667",
}


def test_the_built_files_are_the_bytes_that_were_heard(tmp_path):
    import hashlib
    recipes.build(str(tmp_path / "sounds"))
    built = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (tmp_path / "sounds").iterdir()}
    changed = sorted(name for name in set(built) | set(BUILT) if built.get(name) != BUILT.get(name))
    assert changed == [], f"these files differ from the ones picked by ear: {changed}"
