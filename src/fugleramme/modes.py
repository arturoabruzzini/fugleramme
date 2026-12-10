"""What the frame is showing.

A mode is one page in two halves: how it is drawn, and what it is a function of.
Both outputs go through the same pair, so the panel and the kiosk can never
disagree, and the render loop re-renders only when a mode's own key moves - the
species set for the collage, the run the latest bird is on rather than its last
call. The key is what makes a slow e-ink page bearable: a busy feeder must not
spend the day refreshing.

Only the collage reads the lookback window; the rest look at the whole record,
which is why the admin greys the setting out for them.
"""

from __future__ import annotations

import hashlib
import io
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from PIL import Image, ImageOps

from . import wifi
from .languages import STATION, Drawable, Namer, english_name, station_locale
from .names import drawable_keys, image_for, normalize, perches_for, resolve
from .render import fonts
from .render.collage import KEY_LIMIT, NO_LIMIT, gather_entries, render_collage, selected_species
from .render.page import NEW, Edges, day_ordinal
from .render.paper import PANEL_PAPER
from .render.plate import effective_margin, render_plate
from .render.setup import setup_page
from .source import Source, Species

if TYPE_CHECKING:
    from .settings import Settings

log = logging.getLogger(__name__)

# How far back to look for a detection we have artwork for, and for the start of
# the run the holder is on. A species with no plate cannot hold the page, so the
# latest one that can does instead.
_RECENT_SCAN = 500
NEW_HOURS = 24  # how long a bird first heard counts as new, for its mark


@dataclass(frozen=True)
class Context:
    """Everything a mode draws from, resolved from the settings by `context`."""

    mode: str
    source: Source
    images_dir: Path
    style: str
    day: int  # which variant each bird wears (`image_for`)
    namer: Namer
    resolution: tuple[int, int]
    show_names: bool
    name_key: bool  # only while names are on
    name_key_first: bool  # only while name_key is on
    lookback_hours: float
    font_key: str
    label_size: str
    species_limit: int
    ranking: str
    layout: str
    spotlight: bool
    margin: Edges  # of the short side; the settings are percents
    textured: bool = True
    # The short side of the screen the page is for, when it is drawn at another
    # size (a kiosk locked to the panel): how small a second language may get.
    glass: int | None = None

    def perches(self):
        return perches_for(self.images_dir, self.style)

    def drawable(self):
        """Species keys this style can draw. One listing, not a search per name:
        the plate modes ask it of the whole life list on every poll."""
        return drawable_keys(self.images_dir, self.style)


def context(
    source: Source,
    images_dir: Path,
    settings: Settings,
    namer: Namer,
    resolution: tuple[int, int],
    textured: bool = True,
    panel: bool = False,
    glass: int | None = None,
) -> Context:
    """`panel`: the page is the panel's or follows it, and takes its edges.
    `glass`: the short side of the screen it is for, if not `resolution`'s."""
    keyed = settings.show_names and settings.name_key
    return Context(
        mode=settings.mode,
        source=source,
        images_dir=images_dir,
        style=resolve(settings.style, images_dir),
        day=day_ordinal(),
        namer=namer,
        resolution=resolution,
        show_names=settings.show_names,
        name_key=keyed,
        name_key_first=keyed and settings.name_key_first,
        lookback_hours=settings.window_hours(),
        font_key=settings.label_font,
        label_size=settings.label_size,
        species_limit=_key_limit(settings.species_limit) if keyed else settings.species_limit,
        ranking=settings.ranking,
        layout=settings.layout,
        spotlight=settings.spotlight,
        margin=Edges(*(m / 100 for m in settings.margins(panel))),
        textured=textured,
        glass=glass,
    )


def _key_limit(limit: int) -> int:
    return KEY_LIMIT if limit == NO_LIMIT else min(limit, KEY_LIMIT)


@dataclass(frozen=True)
class Mode:
    label: str
    render: Callable[[Context], Image.Image]
    key: Callable[[Context], tuple]
    # The species this page is about, for the admin listing.
    subjects: Callable[[Context], list[str]]
    # Driven by the lookback window: the admin offers the setting.
    windowed: bool = False


def _newcomers(ctx: Context) -> frozenset[str]:
    """Species first heard in the last `NEW_HOURS`, while names are on to mark."""
    if not ctx.show_names:
        return frozenset()
    since = datetime.now(UTC) - timedelta(hours=NEW_HOURS)
    return frozenset(s.scientific_name for s in ctx.source.life_list() if s.first_seen >= since)


def _drawable(ctx: Context) -> Drawable:
    """Whether a name or date has a face here. Asked where the label is written,
    so the collage's cache key carries the fallback."""

    def drawable(code: str, text: str) -> bool:
        if fonts.settable(text, ctx.font_key):
            return True
        locale = station_locale() if code == STATION else code
        _cannot_draw(english_name(locale) or locale or code)
        return False

    return drawable


@cache
def _cannot_draw(language: str) -> None:
    """Said once per language: it falls back on every render."""
    log.warning("%s can't be drawn here; showing scientific names and numeric dates", language)


def _labeller(ctx: Context) -> Callable[[str], str]:
    """Scientific name -> label, a newcomer's first line ending in its mark."""
    new = _newcomers(ctx)
    drawable = _drawable(ctx)

    def label(name: str) -> str:
        text = ctx.namer.label(name, drawable)
        if name not in new:
            return text
        first, *rest = text.split("\n")
        return "\n".join([first + NEW, *rest])

    return label


def _plate(ctx: Context, name: str | None, note: str = "", art: Path | None = None) -> Image.Image:
    if name and art is None:
        art = image_for(name, ctx.images_dir, ctx.style, ctx.day)
    return render_plate(
        art,
        _labeller(ctx)(name) if name else "",
        note,
        ctx.resolution,
        ctx.show_names,
        ctx.textured,
        ctx.font_key,
        ctx.label_size,
        ctx.perches(),
        margin=ctx.margin,
    )


def _spotlit(ctx: Context) -> str | None:
    """The bird in the collage's middle: the species of the latest call, as
    the Latest bird page has it."""
    if not ctx.spotlight:
        return None
    holder = _holder(ctx)
    return holder[0] if holder else None


def _selected(ctx: Context, keys: set[str] | None = None) -> list[str]:
    """The species on the collage, in name order. This runs on every poll, so a
    caller that already listed the style hands `keys` over."""
    return selected_species(
        ctx.source,
        ctx.images_dir,
        ctx.style,
        ctx.lookback_hours,
        ctx.species_limit,
        ctx.ranking,
        keys,
        _spotlit(ctx),
    )


def _collage_key(ctx: Context) -> tuple:
    # The page's species, not the window's: under a limit two birds can trade
    # places across it while the set of species heard sits still.
    species = tuple(_selected(ctx))
    spotlit = _spotlit(ctx)
    return (species, spotlit if spotlit in species else None)


def _collage(ctx: Context) -> Image.Image:
    spotlit = _spotlit(ctx)
    return render_collage(
        gather_entries(
            ctx.source,
            ctx.images_dir,
            ctx.style,
            ctx.day,
            ctx.lookback_hours,
            ctx.species_limit,
            ctx.ranking,
            spotlit,
        ),
        ctx.resolution,
        ctx.show_names,
        ctx.textured,
        ctx.font_key,
        ctx.label_size,
        _labeller(ctx),
        ctx.perches(),
        ctx.layout,
        ctx.margin,
        ctx.name_key,
        spotlit,
        ctx.glass,
        ctx.name_key_first,
    )


def holding(ctx: Context) -> tuple[str, datetime, int] | None:
    """The species holding the page, when it took it - the oldest detection of
    its unbroken run - and how many detections that run is. A species with no
    artwork cannot hold the page, so it does not break someone else's run either."""
    keys = ctx.drawable()
    name: str | None = None
    since: datetime | None = None
    calls = 0
    for detection in ctx.source.recent(_RECENT_SCAN):  # newest first
        if normalize(detection.scientific_name) not in keys:
            continue
        if name is None:
            name = detection.scientific_name
        elif detection.scientific_name != name:
            break
        since = detection.detected_at
        calls += 1
    return (name, since, calls) if name and since else None


def _holder(ctx: Context) -> tuple[str, datetime] | None:
    held = holding(ctx)
    return held[:2] if held else None


def _latest_key(ctx: Context) -> tuple:
    # When the run began, not when the bird last called: the caption shows a
    # clock time, so a key that moved on every call would re-push the panel all
    # day, and one that ignored the time would let the two outputs disagree.
    return _holder(ctx) or ()


def _latest_page(ctx: Context) -> Image.Image:
    holder = _holder(ctx)
    if holder is None:
        return _plate(ctx, None)
    name, since = holder
    return _plate(ctx, name, ctx.namer.moment(since, _drawable(ctx)))


def _arrival(ctx: Context) -> Species | None:
    """The most recent first-ever species, which may be weeks old - that it has
    been a while is itself worth reading."""
    keys = ctx.drawable()
    return next(
        (s for s in reversed(ctx.source.life_list()) if normalize(s.scientific_name) in keys), None
    )


def arrival_place(ctx: Context) -> int | None:
    """Where the newest arrival stands in the station's life list, counted from 1."""
    species = _arrival(ctx)
    if species is None:
        return None
    return [s.scientific_name for s in ctx.source.life_list()].index(species.scientific_name) + 1


def _arrival_key(ctx: Context) -> tuple:
    species = _arrival(ctx)
    if species is None:
        return ()
    return (species.scientific_name, species.first_seen.astimezone().date())


def _arrival_page(ctx: Context) -> Image.Image:
    species = _arrival(ctx)
    if species is None:
        return _plate(ctx, None)
    # The year stands in for "first heard": only names get translated, and this
    # one can be months old.
    return _plate(ctx, species.scientific_name, ctx.namer.date(species.first_seen, _drawable(ctx)))


def _one(species) -> list[str]:
    return [species.scientific_name] if species else []


def artless(ctx: Context, keys: set[str] | None = None) -> list[str]:
    """Species the window counted that this style cannot draw, in name order.
    The admin marks these as counted but not drawn; the loop logs them."""
    keys = ctx.drawable() if keys is None else keys
    counted = ctx.source.species_since(ctx.lookback_hours)
    return sorted(name for name, _ in counted if normalize(name) not in keys)


def _collage_subjects(ctx: Context) -> list[str]:
    """What is on the page, plus the window's artless species. Ones the limit
    left out are not listed: that is a shorter page, not a missing plate."""
    keys = ctx.drawable()
    return sorted(_selected(ctx, keys) + artless(ctx, keys))


# Insertion order is the order button A walks.
MODES: dict[str, Mode] = {
    "collage": Mode("Collage (default)", _collage, _collage_key, _collage_subjects, windowed=True),
    "latest": Mode(
        "Latest bird",
        _latest_page,
        _latest_key,
        lambda ctx: [h[0]] if (h := _holder(ctx)) else [],
    ),
    "arrival": Mode("Newest arrival", _arrival_page, _arrival_key, lambda ctx: _one(_arrival(ctx))),
}

DEFAULT_MODE = "collage"


def mode_of(key: str) -> Mode:
    return MODES.get(key, MODES[DEFAULT_MODE])


def state_key(ctx: Context) -> tuple:
    """Everything the page is a function of: the render cache key, and what the
    kiosk polls to know the picture changed."""
    mode = mode_of(ctx.mode)
    return (
        ctx.mode,
        ctx.style,
        ctx.resolution,
        ctx.glass,
        ctx.show_names,
        ctx.font_key,
        ctx.label_size,
        ctx.layout if mode.windowed else None,
        (ctx.name_key, ctx.name_key_first) if mode.windowed else None,
        # The plate clamps to its own margin, so a nudge under it must not repaint.
        ctx.margin if mode.windowed else effective_margin(ctx.margin),
        ctx.namer.key,
        # Each bird's plate is picked again overnight, so the page redraws then.
        ctx.day,
        _marked(ctx),
        mode.key(ctx),
    )


def _marked(ctx: Context) -> tuple[str, ...]:
    """The page's newcomers: a mark dropping off after a day repaints it. The
    collage's subjects include its artless species, which are never drawn."""
    new = _newcomers(ctx)
    if not new:
        return ()
    keys = ctx.drawable()
    return tuple(sorted(n for n in subjects(ctx) if n in new and normalize(n) in keys))


def token(key: tuple) -> str:
    """Short digest of a state key. blake2b, not hash(): hash() is salted per
    process and would fire a spurious swap on every restart."""
    return hashlib.blake2b(repr(key).encode(), digest_size=8).hexdigest()


def render(ctx: Context) -> Image.Image:
    return mode_of(ctx.mode).render(ctx)


def subjects(ctx: Context) -> list[str]:
    """The species the current page is about."""
    return mode_of(ctx.mode).subjects(ctx)


def setup_screen(
    state: wifi.State, settings: Settings, size: tuple[int, int], panel: bool
) -> Image.Image:
    """The Wi-Fi setup screen in place of the page: 1-bit with the panel's margins for the
    panel. For a browser, black ink with the page's margin on nothing, so the kiosk's paper
    shows through."""
    top, right, bottom, left = settings.margins(panel)
    page = setup_page(
        size,
        (top / 100, right / 100, bottom / 100, left / 100),
        state.name,
        state.password,
        f"http://{wifi.ADDRESS}",
        state.error,
        str(fonts.FONTS_DIR / fonts.FONTS["cormorant"][1]),  # the plates' engraved display italic
        "1" if panel else "L",
    )
    if panel:
        return page
    return Image.merge("LA", (Image.new("L", size, 0), ImageOps.invert(page)))


Format = Literal["png", "webp"]


def encode(page: Image.Image, fmt: Format) -> bytes:
    buffer = io.BytesIO()
    if fmt == "png":
        # Level 4 of 9: the paper's grain barely compresses, so the levels above it
        # cost a third of the encode for a file a tenth smaller at most.
        page.save(buffer, format="PNG", compress_level=4)
        return buffer.getvalue()
    if page.mode not in ("RGB", "RGBA"):
        page = page.convert("RGBA" if "A" in page.mode else "RGB")
    # Lossy at 85 is a tenth of the PNG with no visible change to plate or paper.
    page.save(buffer, format="WEBP", quality=85, method=4)
    return buffer.getvalue()


# One per paper: the textured kiosk page and the flat one must not evict each other.
_cache: dict[bool, tuple[tuple, Image.Image, dict[Format, bytes]]] = {}
_cache_lock = threading.Lock()


def white_paper(page: Image.Image) -> Image.Image:
    """The flat page with its cream paper lifted to white, a channel at a time. For a
    client that dithers to its own palette, whose white is pure: cream would dither
    to dots. Every halo is blended to that same cream, so it goes white too."""
    lut = [min(255, round(v * 255 / paper)) for paper in PANEL_PAPER for v in range(256)]
    return page.convert("RGB").point(lut)


def page_bytes(ctx: Context, fmt: Format) -> bytes:
    """The current page, encoded, for the HTTP endpoints. One render serves every
    format. The lock is held across the render so concurrent kiosk requests wait
    for one render instead of each doing their own. An untextured page comes on
    white paper: see white_paper."""
    with _cache_lock:
        key = state_key(ctx)
        cached = _cache.get(ctx.textured)
        if cached is None or cached[0] != key:
            page = render(ctx) if ctx.textured else white_paper(render(ctx))
            cached = _cache[ctx.textured] = (key, page, {})
        encoded = cached[2]
        if fmt not in encoded:
            encoded[fmt] = encode(cached[1], fmt)
        return encoded[fmt]


def png_bytes(ctx: Context) -> bytes:
    return page_bytes(ctx, "png")


ROUND_SIZE = 1600  # a full-width phone widget stays sharp; a watch scales it down
# Hours the round page reaches back, whatever the frame's own lookback is.
ROUND_HOURS = 12
_round_cache: tuple[tuple, Image.Image, dict[Format, bytes]] | None = None
_round_lock = threading.Lock()


def round_bytes(ctx: Context, fmt: Format) -> bytes:
    """The birds of the context's window packed into a circle on a clear sheet,
    encoded, for round screens that draw their own background. Always a
    collage, whatever the frame's mode, with no names and no margin. The
    frame's spotlight carries over: the latest bird in the middle."""
    global _round_cache
    with _round_lock:
        spotlit = _spotlit(ctx)
        entries = gather_entries(
            ctx.source,
            ctx.images_dir,
            ctx.style,
            ctx.day,
            ctx.lookback_hours,
            ctx.species_limit,
            ctx.ranking,
            spotlit,
        )
        key = (tuple((name, str(path)) for name, path in entries), ctx.layout, spotlit)
        if _round_cache is None or _round_cache[0] != key:
            page = render_collage(
                entries,
                (ROUND_SIZE, ROUND_SIZE),
                layout=ctx.layout,
                margin=Edges.even(0),
                spotlight=spotlit,
                round_=True,
            )
            _round_cache = (key, page, {})
        encoded = _round_cache[2]
        if fmt not in encoded:
            encoded[fmt] = encode(_round_cache[1], fmt)
        return encoded[fmt]


def round_png_bytes(ctx: Context) -> bytes:
    return round_bytes(ctx, "png")
