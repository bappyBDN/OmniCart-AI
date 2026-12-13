"""Deployment configuration tests; no network or real database connections."""
import pytest
from sqlalchemy.engine import make_url

from backend.config import ROOT, database_url_from_env
from backend.database import normalize_url
from backend import serve


def test_local_development_keeps_existing_sqlite_default():
    assert database_url_from_env({}) == f"sqlite:///{(ROOT / 'ecommerce_saas.db').as_posix()}"
    assert database_url_from_env({"DATABASE_URL": " "}) == database_url_from_env({})


@pytest.mark.parametrize("flag", ["RENDER", "DATABASE_REQUIRE_POSTGRES"])
@pytest.mark.parametrize("value", [None, "", "   "])
def test_hosted_deployment_never_silently_falls_back_to_sqlite(flag, value):
    env = {flag: "true"}
    if value is not None:
        env["DATABASE_URL"] = value
    with pytest.raises(RuntimeError, match="DATABASE_URL is required"):
        database_url_from_env(env)


@pytest.mark.parametrize("scheme", ["postgres", "postgresql", "postgresql+psycopg"])
def test_render_connection_url_selects_psycopg_and_preserves_tls(scheme):
    value = f"{scheme}://user:encoded%40password@internal-host/render_db?sslmode=require"
    url = normalize_url(database_url_from_env({"RENDER": "true", "DATABASE_URL": value}))
    assert url.drivername == "postgresql+psycopg"
    assert url.password == "encoded@password"
    assert url.database == "render_db"
    assert url.query["sslmode"] == "require"


@pytest.mark.parametrize("value", ["sqlite:////app/ecommerce_saas.db", "mysql://user:password@db/shop"])
def test_render_rejects_non_postgres_even_if_explicit_flag_is_false(value):
    with pytest.raises(RuntimeError, match="PostgreSQL is required"):
        database_url_from_env({"RENDER": "true", "DATABASE_REQUIRE_POSTGRES": "false", "DATABASE_URL": value})


def test_compose_password_components_are_url_encoded_safely():
    password = "special@:/?#% +quotes'\""
    url = make_url(database_url_from_env({
        "DATABASE_REQUIRE_POSTGRES": "true", "DATABASE_URL": "",
        "POSTGRES_HOST": "db", "POSTGRES_PASSWORD": password,
    }))
    assert url.drivername == "postgresql+psycopg"
    assert url.host == "db"
    assert url.port == 5432
    assert url.database == "omnichat"
    assert url.username == "omnicart"
    assert url.password == password


def test_explicit_database_url_takes_precedence_over_compose_components():
    value = "postgresql://user:password@existing-db/existing_shop"
    assert database_url_from_env({
        "DATABASE_REQUIRE_POSTGRES": "true", "DATABASE_URL": value,
        "POSTGRES_HOST": "db", "POSTGRES_PASSWORD": "other-password",
    }) == value


def test_database_config_errors_do_not_echo_credentials():
    with pytest.raises(RuntimeError) as error:
        database_url_from_env({"RENDER": "true", "DATABASE_URL": "postgresql://user:sensitive-password@host:bad/db"})
    assert "DATABASE_URL is invalid" in str(error.value)
    assert "sensitive-password" not in str(error.value)
    assert error.value.__suppress_context__


def test_compose_components_require_password():
    with pytest.raises(RuntimeError, match="POSTGRES_PASSWORD is required"):
        database_url_from_env({"POSTGRES_HOST": "db"})


def test_compose_components_reject_invalid_port():
    with pytest.raises(RuntimeError, match="POSTGRES_PORT"):
        database_url_from_env({"POSTGRES_HOST": "db", "POSTGRES_PASSWORD": "password", "POSTGRES_PORT": "bad"})


@pytest.mark.parametrize("port, expected", [(None, 8000), ("10000", 10000), ("8080", 8080)])
def test_container_start_honors_platform_port(monkeypatch, port, expected):
    monkeypatch.delenv("PORT", raising=False)
    if port is not None:
        monkeypatch.setenv("PORT", port)
    calls = []
    monkeypatch.setattr(serve.uvicorn, "run", lambda *args, **kwargs: calls.append((args, kwargs)))
    serve.main()
    assert calls == [(("backend.main:app",), {"host": "0.0.0.0", "port": expected, "workers": 1})]


@pytest.mark.parametrize("port", ["", "bad", "0", "65536", "-1"])
def test_container_start_rejects_invalid_port(monkeypatch, port):
    monkeypatch.setenv("PORT", port)
    with pytest.raises(SystemExit, match="PORT must be"):
        serve.main()


def _dockerignore_included(path, rules):
    """Docker semantics: last matching rule wins; a rule also covers children."""
    import re as _re

    def regex(pattern):
        out, i = "", 0
        while i < len(pattern):
            if pattern.startswith("**", i):
                out, i = out + ".*", i + 2
                if pattern.startswith("/", i):
                    out, i = out + "/?", i + 1
            elif pattern[i] == "*":
                out, i = out + "[^/]*", i + 1
            elif pattern[i] == "?":
                out, i = out + "[^/]", i + 1
            else:
                out, i = out + _re.escape(pattern[i]), i + 1
        return _re.compile(out + r"\Z")

    parts = path.split("/")
    candidates = ["/".join(parts[:n]) for n in range(1, len(parts) + 1)]
    included = True
    for negate, pattern in rules:
        if any(regex(pattern).match(candidate) for candidate in candidates):
            included = negate
    return included


def test_every_dockerfile_copy_source_is_sent_to_the_builder():
    """A COPY of a path excluded by .dockerignore fails the deploy ("not found")."""
    import glob
    import json as _json
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    rules = []
    for line in (root / ".dockerignore").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            negate = line.startswith("!")
            rules.append((negate, line.lstrip("!").strip("/")))
    sources = []
    for line in (root / "Dockerfile").read_text(encoding="utf-8").splitlines():
        if not line.startswith("COPY ") or "--from=" in line:
            continue
        args = line[5:].strip()
        args = _json.loads(args) if args.startswith("[") else args.split()
        sources += args[:-1]
    assert sources
    missing = []
    for source in sources:
        source = source.rstrip("/")
        if source in ("package.json", "package-lock.json") or not (glob.glob(str(root / source)) or (root / "frontend" / source).exists()):
            source = "frontend/" + source  # first stage runs in /build/frontend
        matches = [Path(p) for p in glob.glob(str(root / source))]
        files = [p for m in matches for p in ([m] if m.is_file() else m.rglob("*")) if p.is_file()]
        files = [f.relative_to(root).as_posix() for f in files if "__pycache__" not in f.parts and "node_modules" not in f.parts]
        if not any(_dockerignore_included(f, rules) for f in files):
            missing.append(source)
    assert not missing, f".dockerignore excludes Dockerfile COPY sources: {missing}"
    # Secrets must never reach the builder.
    for secret in (".env", "env", "backend/.env"):
        assert not _dockerignore_included(secret, rules)
