"""Unit tests for SQLite-to-Aurora PostgreSQL schema and SQL adapter."""

from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import MagicMock, patch

from db.adapter import (
    AuroraDataApiConnectionWrapper,
    _split_sql_statements,
    is_postgres_dsn,
    open_database,
    translate_sqlite_to_postgres,
)

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "db" / "postgres_schema.sql"


class DbAdapterTests(unittest.TestCase):
    def test_dsn_detection(self):
        self.assertTrue(is_postgres_dsn("postgresql://u:p@host:5432/setuhaul"))
        self.assertTrue(is_postgres_dsn("postgres://u:p@host:5432/setuhaul"))
        self.assertFalse(is_postgres_dsn(":memory:"))
        self.assertFalse(is_postgres_dsn("setuhaul_freight_operations.db"))

    def test_sql_translations(self):
        kind, sql = translate_sqlite_to_postgres("BEGIN IMMEDIATE")
        self.assertIsNone(kind)
        self.assertEqual(sql, "BEGIN")

        kind, sql = translate_sqlite_to_postgres("PRAGMA foreign_keys = ON")
        self.assertEqual(kind, "noop")

        kind, sql = translate_sqlite_to_postgres("PRAGMA foreign_key_check")
        self.assertEqual(kind, "empty")

        kind, sql = translate_sqlite_to_postgres("PRAGMA table_info(appointments)")
        self.assertIsNone(kind)
        self.assertIn("information_schema.columns", sql)
        self.assertIn("appointments", sql)

        kind, sql = translate_sqlite_to_postgres(
            "SELECT * FROM shipments WHERE shipment_id=? AND notes='what?'"
        )
        self.assertEqual(sql, "SELECT * FROM shipments WHERE shipment_id=%s AND notes='what?'")

        _, sql = translate_sqlite_to_postgres(
            "INSERT OR IGNORE INTO processed_messages VALUES (?,?,?)"
        )
        self.assertIn("ON CONFLICT DO NOTHING", sql)

        _, sql = translate_sqlite_to_postgres(
            "INSERT OR REPLACE INTO service_escalations VALUES (?,?,?,?)"
        )
        self.assertIn("ON CONFLICT (case_id) DO UPDATE SET", sql)

        _, sql = translate_sqlite_to_postgres(
            "INSERT OR REPLACE INTO service_holds(group_key, shipment_id, eta_min, created_min, not_before, finish_by, eta_id) VALUES (?,?,?,?,?,?,?)"
        )
        self.assertIn("ON CONFLICT (group_key) DO UPDATE SET", sql)

    def test_postgres_schema_contains_core_objects(self):
        ddl = SCHEMA_PATH.read_text(encoding="utf-8")
        for token in (
            "CREATE OR REPLACE FUNCTION to_minutes",
            "CREATE TABLE IF NOT EXISTS facilities",
            "CREATE TABLE IF NOT EXISTS appointments",
            "CREATE TABLE IF NOT EXISTS slot_holds",
            "CREATE TABLE IF NOT EXISTS service_sessions",
            "ux_live_hold_per_slot",
            "CREATE OR REPLACE VIEW v_latest_eta",
            "CREATE OR REPLACE VIEW v_slot_availability",
        ):
            self.assertIn(token, ddl)

    def test_sqlite_open_database_still_works(self):
        conn = open_database(":memory:")
        self.assertEqual(conn.execute("SELECT 1 AS ok").fetchone()["ok"], 1)
        conn.close()

    def test_dollar_quoted_schema_split_and_data_api_wrapper(self):
        ddl = SCHEMA_PATH.read_text(encoding="utf-8")
        stmts = _split_sql_statements(ddl)
        self.assertIn("CREATE OR REPLACE FUNCTION to_minutes", stmts[0])
        self.assertIn("LANGUAGE plpgsql", stmts[0])

        mock_rds = MagicMock()
        mock_rds.begin_transaction.return_value = {"transactionId": "tx-1"}
        mock_rds.execute_statement.return_value = {
            "columnMetadata": [{"name": "facility_id"}],
            "records": [[{"stringValue": "FAC-JAI-01"}]],
            "numberOfRecordsUpdated": 0,
        }
        mock_boto3 = MagicMock()
        mock_boto3.client.return_value = mock_rds
        with patch.dict(sys.modules, {"boto3": mock_boto3}):
            conn = AuroraDataApiConnectionWrapper("arn:cluster", "arn:secret", "setuhaul", "ap-southeast-2")
            conn.execute("BEGIN IMMEDIATE")
            self.assertTrue(conn.in_transaction)
            row = conn.execute("SELECT facility_id FROM facilities WHERE facility_id=?", ("FAC-JAI-01",)).fetchone()
            self.assertEqual(row["facility_id"], "FAC-JAI-01")
            self.assertEqual(row[0], "FAC-JAI-01")
            conn.commit()
            self.assertFalse(conn.in_transaction)

            mock_rds.execute_statement.side_effect = RuntimeError("duplicate key value violates unique constraint")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO slot_holds VALUES (?)", ("x",))


if __name__ == "__main__":
    unittest.main()
