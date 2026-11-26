"""Seed for the backend test database (``make test-db``): the system 对照
account live already had when migration 019 ran. Run it between ``alembic
upgrade 018`` and ``upgrade head`` so 019 itself turns it into group #1."""

import os
import sys

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.modules.simledger.service import SYSTEM_ACCOUNT_NAME

_TARGET = ("127.0.0.1", 5434, "cloudaitrading_test")


def main() -> int:
    url = make_url(os.environ["DATABASE_URL_SYNC"])
    if (url.host, url.port, url.database) != _TARGET or url.query:
        print(f"seed: refusing {url.render_as_string(hide_password=True)}", file=sys.stderr)
        return 1
    engine = create_engine(url.set(drivername="postgresql+psycopg"))
    try:
        with engine.begin() as conn:
            added = conn.execute(text(
                "INSERT INTO sim_accounts (id, user_id, name, is_system) "
                "SELECT gen_random_uuid(), u.id, :name, true FROM users u "
                "WHERE u.role = 'super_admin' ORDER BY u.created_at LIMIT 1"),
                {"name": SYSTEM_ACCOUNT_NAME}).rowcount
    finally:
        engine.dispose()
    if added != 1:
        print("seed: no super_admin user — migration 001 not applied?", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
