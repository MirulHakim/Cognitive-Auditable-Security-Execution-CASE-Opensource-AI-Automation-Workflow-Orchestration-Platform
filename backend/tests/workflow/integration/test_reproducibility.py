"""Test reproducibility — how the PostgreSQL integration suite is set up.

The suite never points at a development database. The fixtures in
``conftest.py`` create, own and drop one dedicated database
(``case_test_workflow``); the admin URL is only used to create/drop it, and
every application pool connects to the test database as ``case_app``.

These checks need no PostgreSQL: they guard the setup from the conftest source.
"""

from __future__ import annotations

from pathlib import Path

CONFTEST = Path(__file__).with_name("conftest.py")


def test_the_suite_creates_and_drops_only_its_own_test_database() -> None:
    source = CONFTEST.read_text(encoding="utf-8")

    assert 'TEST_DB = "case_test_workflow"' in source
    # The admin connection runs DDL, but the only database it ever drops is
    # the test database itself.
    assert source.count("DROP DATABASE") == 1
    assert "DROP DATABASE IF EXISTS {TEST_DB}" in source
    # A development database name must never appear in this setup.
    assert "case_dev" not in source
    assert "template_module" not in source


def test_the_application_always_connects_to_the_test_database() -> None:
    source = CONFTEST.read_text(encoding="utf-8")

    # Both the owner and the app URL are rebuilt with dbname=TEST_DB; neither
    # inherits the database named in the admin URL.
    assert source.count("dbname=TEST_DB") == 2
    assert 'os.environ.get("CASE_TEST_ADMIN_URL")' in source
