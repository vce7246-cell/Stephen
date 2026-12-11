"""Initialize historical fixtures with the SQL that actually shipped up to a revision."""
from unittest.mock import patch

from runtime.database import connection


def migrations_through(revision: str):
    files = [path for path in connection._files() if path.name[:4] <= revision]
    return patch.object(connection, "_files", return_value=files)
