FROM python:3.12-slim-bookworm AS development_build

USER root

ARG VCS_REF="missing"
ARG BUILD_DATE="missing"

LABEL org.label-schema.vcs-ref=${VCS_REF} \
      org.label-schema.build-date=${BUILD_DATE} \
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

ARG SOURCE_REPO=BCDevOps
ARG GOCROND_VERSION=0.6.2
RUN curl https://github.com/$SOURCE_REPO/go-crond/releases/download/$GOCROND_VERSION/go-crond-64-linux -s -L -o /usr/local/bin/go-crond \
    && chmod ug+x /usr/local/bin/go-crond

WORKDIR /payment-jobs

COPY ./poetry.lock ./pyproject.toml /payment-jobs/

# some deps are git or sdist only, so they have to build from source.
# everything is pinned in poetry.lock
RUN --mount=type=cache,target="$POETRY_CACHE_DIR" \
    poetry install --only main --no-root --no-interaction --no-ansi # NOSONAR

# install the app itself too (some apps read their version from the package metadata)
COPY . /payment-jobs
RUN poetry install --only main --no-interaction --no-ansi # NOSONAR

# --- runtime: no compilers, no poetry, just the venv and the app ---
FROM python:3.12-slim-bookworm AS production_build

ARG VCS_REF="missing"
ARG BUILD_DATE="missing"

LABEL org.label-schema.vcs-ref=${VCS_REF} \
      org.label-schema.build-date=${BUILD_DATE} \
      vendor="BCROS"

ENV PYTHONFAULTHANDLER=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONHASHSEED=random \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080 \
    HOME=/payment-jobs \
    PATH="/payment-jobs/.venv/bin:$PATH"

RUN apt-get update && apt-get upgrade -y \
    && apt-get clean -y && rm -rf /var/lib/apt/lists/*

WORKDIR /payment-jobs

RUN groupadd -g 1001 -r pay \
    && useradd -d '/payment-jobs' -g pay -l -r -u 1001 pay \
    && chown pay:pay /payment-jobs

COPY --from=development_build --chown=pay:pay /payment-jobs /payment-jobs
COPY --from=development_build /usr/local/bin/go-crond /usr/local/bin/go-crond
RUN chmod ug+x /payment-jobs/*.sh

USER pay

ENTRYPOINT ["bash", "docker-entrypoint.sh"]


