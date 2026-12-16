import os
import pytest
from sqlalchemy import select, func
@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="Disposable TEST_DATABASE_URL not set")
def test_postgres_connection():
    from database.postgres import session_scope  # imported here: the module raises if DATABASE_URL is missing

    with session_scope() as session:
        assert session.scalar(select(func.current_database()))
