# The motion kit: the libraries a page finds in the image (kit/package.json).
# They install from the lock with no install script run, and kit/build.mjs
# keeps the files the kit names, each recorded with its source, license and
# sha256 beside one notices file. git fetches the two sources that are not on
# npm by their commits: the font resolver's data, and the fonts of
# kit/fonts.json from google/fonts. The stage's files are the same for every
# platform, so it runs on the builder's own.
# hadolint ignore=DL3029
FROM --platform=$BUILDPLATFORM node:26-trixie-slim AS kit
# The stage takes git and its certificates as the base image's Debian release
# has them, as the final stage takes its own packages: a pinned Debian
# revision fails the build once the mirror moves on. Nothing of them ships.
# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && apt-get clean && rm -rf /var/lib/apt/lists/*
WORKDIR /kit
COPY kit/package.json kit/package-lock.json kit/build.mjs kit/fonts.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund && node build.mjs --out lib

# The asset archive: the CC0 HDRIs and props a 3D scene may load, and
# cut_out's matting model, each file recorded with its source, license and
# sha256 in kit/assets.lock.json. None of it is in git. ADD fetches the
# archive by the lock's sha256, so a URL given at the build (a local server's,
# --build-arg VT_ASSETS_URL=...) must serve the same bytes. The files are the
# same for every platform, so the stage runs on the builder's own.
# hadolint ignore=DL3029
FROM --platform=$BUILDPLATFORM debian:trixie-slim AS assets
ARG VT_ASSETS_URL=https://github.com/OtoDock/community-mcps/releases/download/video-tools-assets-2026.12.1/video-tools-assets-2026.12.1.tar.gz
# BuildKit reads a URL that answers 404 as "digest mismatch": the message can
# mean that no archive is at the URL, not that the file changed.
# hadolint takes a URL held in a build argument for a local file (DL3020).
# hadolint ignore=DL3020
ADD --checksum=sha256:c6589bdf4070b974e6fcf937810b21c006af6e5fd71f248553328ee70527e66a ${VT_ASSETS_URL} /assets.tar.gz
RUN mkdir /out && tar -xzf /assets.tar.gz -C /out \
    && mv /out/LICENSES /out/index.json /out/assets/

FROM python:3.13-slim-trixie

# ffmpeg (trixie ships 7.x with libass, xfade, lut3d, loudnorm — everything the
# compiler emits). Fonts: the library is the kit's (kit/fonts.json, below);
# these packages are the plain faces of kit/fonts.json's "system" list, Noto
# for most of the world's scripts, and colour emoji for short-form captions.
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    fontconfig \
    fonts-roboto-unhinted fonts-liberation fonts-dejavu-core \
    fonts-noto-core fonts-noto-color-emoji \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# The network close (close_exit.sh): iptables writes the rules, and setpriv
# (util-linux) drops every capability before the server's user starts.
RUN apt-get update && apt-get install -y --no-install-recommends iptables util-linux \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

RUN useradd -m -s /bin/bash mcp

WORKDIR /app
COPY requirements.txt .
# Chromium headless shell for render_motion_clip — installed system-wide
# (root, before USER mcp) so the runtime user can read it. --with-deps pulls
# the browser's shared-library dependencies via apt, and fonts: FreeFont goes,
# since the image's other fonts cover every code point it does (measured).
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium-headless-shell \
    && apt-get purge -y fonts-freefont-ttf \
    && chmod -R a+rX /opt/ms-playwright \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

COPY *.py .
COPY edit/*.py edit/
COPY ingest/*.py ingest/
COPY motion_engine/*.py motion_engine/*.js motion_engine/
# The kit: the tool's own two scripts, its templates, and the libraries from the build
# stage. Their licenses and notices are one file beside the tool's code.
COPY kit/vt-runtime.js kit/vt-motion.js kit/
COPY kit/templates/ kit/templates/
# The 3D scene's page half, read into each scene's page (motion_engine/scene_render.py).
COPY kit/vt-scene.js kit/vt-look.js kit/
COPY --from=kit /kit/lib/ kit/lib/
COPY --from=kit /kit/lib/THIRD_PARTY_NOTICES.txt THIRD_PARTY_NOTICES.txt
# The font list (fonts.py), and its files where fontconfig finds them for
# captions: the kit's own copies, each family's license beside it. The
# package copies of a library family are left out, so a family is one file.
COPY kit/fonts.json kit/
RUN printf '%s\n' '<?xml version="1.0"?>' '<!DOCTYPE fontconfig SYSTEM "fonts.dtd">' '<fontconfig>' \
        '<dir>/app/kit/lib/fonts</dir>' \
        '<selectfont><rejectfont><glob>/usr/share/fonts/truetype/noto/NotoSerifDisplay-*</glob></rejectfont></selectfont>' \
        '</fontconfig>' > /etc/fonts/conf.d/50-video-tools.conf \
    && fc-cache -f
# The manifest: a motion clip reads the call's ceiling from it (tool_timeout_sec).
COPY manifest.json .
# Vendored detection models (YuNet for smart_reframe — MIT, see models/README.md).
COPY models/ models/
# The asset archive's files: the scene assets with their licenses and
# index.json in assets/, cut_out's model beside its license in models/.
COPY --from=assets /out/assets/ assets/
COPY --from=assets /out/models/ models/

# The built-in look library ships as generated .cube LUTs — emitted from the
# recipes in color.py at build time (we own the recipes; nothing third-party
# is redistributed).
RUN python -c "import color; color.emit_builtin_looks('/app/looks')" \
    && chmod -R a+r /app/looks

# The built-in edit sounds are made by recipe at build time, as the looks are
# (edit/sfx_recipes.py): no audio file is kept in the repository.
RUN python -c "from edit import sfx_recipes; sfx_recipes.build('/app/sounds')" \
    && chmod -R a+r /app/sounds

# The state volume's mount point, owned by the runtime user: a new named
# volume takes the folder's owner from the image.
RUN mkdir -p /state && chown mcp:mcp /state

# The image's own yt-dlp must run here, with Playwright's Node as its
# JavaScript runtime: a build whose copy fails its self-test, or whose
# Playwright moved its Node, stops now and not at a person's first import.
RUN python -m ingest.ytdlp

COPY --chmod=755 entrypoint.sh close_exit.sh /app/

# The container starts as root for one job, the network close; the
# entrypoint then drops every capability and runs the server as `mcp`.
EXPOSE 8933
ENTRYPOINT ["/app/entrypoint.sh"]
