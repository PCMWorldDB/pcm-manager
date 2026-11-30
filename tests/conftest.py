"""Integration tests require an explicitly selected disposable PostgreSQL server."""
import os

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url


@pytest.fixture(scope="session")
def app(tmp_path_factory):
    database_url = os.environ.get("WORLDDB_TEST_DATABASE_URL")
    if not database_url:
        pytest.fail("Set WORLDDB_TEST_DATABASE_URL to a disposable PostgreSQL database")
    url = make_url(database_url)
    if url.get_backend_name() != "postgresql" or url.database != "worlddb_test":
        pytest.fail("Tests require PostgreSQL with database name worlddb_test")

    # Set configuration before importing the app; never load a developer's .env.
    os.environ["DATABASE_URL"] = database_url
    os.environ["PROVISIONER_DATABASE_URL"] = url.set(database="postgres").render_as_string(hide_password=False)
    os.environ["SECRET_KEY"] = "ci-only-session-key"
    for name in ("ADMIN_USERNAME", "ADMIN_PASSWORD", "DISCORD_BOT_TOKEN"):
        os.environ.pop(name, None)

    from webapp import create_app
    from webapp.config import Config, config

    class TestConfig(Config):
        TESTING = True
        SQLALCHEMY_DATABASE_URI = database_url
        SQLALCHEMY_BINDS = {"main": database_url}
        PROVISIONER_DATABASE_URL = os.environ["PROVISIONER_DATABASE_URL"]
        WTF_CSRF_ENABLED = False
        BCRYPT_LOG_ROUNDS = 4

    config["ci"] = TestConfig
    original_cwd = os.getcwd()
    os.chdir(tmp_path_factory.mktemp("worlddb"))
    try:
        application = create_app("ci")
        yield application
        from webapp.extensions import db
        with application.app_context():
            db.session.remove()
            for engine in db.engines.values():
                engine.dispose()
    finally:
        os.chdir(original_cwd)
        config.pop("ci", None)


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def create_legacy_activity_tables():
    """Represent legacy namespace tables still read by the current app."""
    def create(conn):
        conn.execute(text("""
            CREATE TABLE activity_monitor_riders (
                id integer PRIMARY KEY, identity_generation integer, source_worlddb_rider_id bigint,
                present_in_cdb boolean, pcs_rider_path varchar(500)
            );
            CREATE TABLE activity_monitor_source_checks (
                id integer PRIMARY KEY, rider_id integer, identity_generation integer, source text,
                source_status text, request_path text, source_record_key text, checked_at timestamp
            );
            CREATE TABLE activity_monitor_results (
                id serial PRIMARY KEY, rider_id integer, identity_generation integer, result_date date,
                race_name text, identity_verified boolean, participation_status text, result_position text,
                source text, source_check_id integer
            );
        """))
    return create
