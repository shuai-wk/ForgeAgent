import os

from sqlalchemy import URL


def test_database_url() -> URL:
    """Only the disposable local test database is wired in phase zero."""
    return URL.create(
        "postgresql+asyncpg",
        username="forgeagent",
        password=os.environ["FORGEAGENT_TEST_PASSWORD"],
        host="127.0.0.1",
        port=int(os.getenv("FORGEAGENT_TEST_PORT", "55432")),
        database="forgeagent_test",
    )
