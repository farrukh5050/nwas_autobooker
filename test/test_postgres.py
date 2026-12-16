import os
import pytest
from sqlalchemy import select, func
from dotenv import load_dotenv

load_dotenv()


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL not set")
def test_postgres_connection():
    from database.postgres import session_scope  # imported here: the module raises if DATABASE_URL is missing

    with session_scope() as session:
        assert session.scalar(select(func.current_database()))