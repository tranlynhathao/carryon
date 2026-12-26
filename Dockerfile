FROM ghcr.io/astral-sh/uv:0.9-python3.13-trixie-slim AS build
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock README.md LICENSE ./
# The lock names the optional extension; the service does not build or use it.
COPY native/pyproject.toml native/
RUN uv sync --locked --no-dev --extra server --extra crypto --no-install-project
COPY src src
RUN uv sync --locked --no-dev --extra server --extra crypto --no-editable

FROM python:3.13-slim-trixie
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH
USER 65532
EXPOSE 8080
ENTRYPOINT ["carryon"]
CMD ["serve", "--host", "0.0.0.0"]
