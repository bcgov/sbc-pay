FROM python:3.12-slim-bookworm AS development_build

USER root

ARG VCS_REF="missing"
ARG BUILD_DATE="missing"

LABEL org.label-schema.vcs-ref=${VCS_REF} \
      org.label-schema.build-date=${BUILD_DATE} \
      maintainer="BCROS <BCRegistries@gov.bc.ca>" \
      vendor="BCROS"

ENV PYTHONFAULTHANDLER=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONHASHSEED=random \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=100 \
    PIP_ROOT_USER_ACTION=ignore \
    POETRY_VERSION=2.3.4 \
    POETRY_NO_INTERACTION=1 \
    POETRY_INSTALLER_MAX_WORKERS=1 \
    POETRY_VIRTUALENVS_IN_PROJECT=true \
    POETRY_CACHE_DIR='/var/cache/pypoetry'

SHELL ["/bin/bash", "-eo", "pipefail", "-c"]

# build tools only live in this stage. git is needed for the git-sourced deps
RUN apt-get update && apt-get upgrade -y \
    && apt-get install --no-install-recommends -y \
       build-essential \
       curl \
       git \
       libpq-dev \
    && python -m venv /opt/poetry \
    && /opt/poetry/bin/pip install "poetry==${POETRY_VERSION}" \
    && ln -s /opt/poetry/bin/poetry /usr/local/bin/poetry \
    && apt-get clean -y && rm -rf /var/lib/apt/lists/*

COPY ./certs /tmp/certs
RUN apt-get update && apt-get install --no-install-recommends -y openssl \
    && apt-get clean -y && rm -rf /var/lib/apt/lists/* \
    && for cert in /tmp/certs/*.cer; do \
      echo "Checking certificate: $cert"; \
      echo -n "Certificate expiration date: "; \
      openssl x509 -in "$cert" -noout -enddate | cut -d= -f2; \
      if ! openssl x509 -in "$cert" -noout -checkend 0 > /dev/null; then \
        echo "Certificate expired: $cert"; \
        exit 1; \
      fi; \
    done

WORKDIR /code

COPY ./poetry.lock ./pyproject.toml /code/

# some deps are git or sdist only, so they have to build from source.
# everything is pinned in poetry.lock
RUN --mount=type=cache,target="$POETRY_CACHE_DIR" \
    poetry install --only main --no-root --no-interaction --no-ansi # NOSONAR

# install the app itself too (some apps read their version from the package metadata)
COPY . /code
RUN poetry install --only main --no-interaction --no-ansi # NOSONAR

# --- runtime: no compilers, no poetry, just the venv and the app ---
FROM python:3.12-slim-bookworm AS production_build

ARG VCS_REF="missing"
ARG BUILD_DATE="missing"

LABEL org.label-schema.vcs-ref=${VCS_REF} \
      org.label-schema.build-date=${BUILD_DATE} \
      maintainer="BCROS <BCRegistries@gov.bc.ca>" \
      vendor="BCROS"

ENV PYTHONFAULTHANDLER=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONHASHSEED=random \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080 \
    OTEL_SDK_DISABLED=true \
    OTEL_SERVICE_NAME=pay-api \
    REQUESTS_CA_BUNDLE='/etc/ssl/certs/ca-certificates.crt' \
    PATH="/code/.venv/bin:$PATH"

RUN apt-get update && apt-get upgrade -y \
    && apt-get clean -y && rm -rf /var/lib/apt/lists/*

# extra CA certs (checked for expiry in the build stage)
COPY ./certs/root.cer /usr/local/share/ca-certificates/root.crt
COPY ./certs/inter.cer /usr/local/share/ca-certificates/inter.crt
COPY ./certs/root_2025.cer /usr/local/share/ca-certificates/root_2025.crt
COPY ./certs/inter_2025.cer /usr/local/share/ca-certificates/inter_2025.crt
RUN update-ca-certificates

WORKDIR /code

RUN groupadd -g 1000 -r web \
    && useradd -d '/code' -g web -l -r -u 1000 web \
    && chown web:web /code

COPY --from=development_build --chown=web:web /code /code

USER web

CMD exec gunicorn --bind 0.0.0.0:${PORT} --config /code/gunicorn_config.py wsgi:app

