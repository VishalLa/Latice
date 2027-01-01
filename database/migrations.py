from __future__ import annotations

import json
import logging
import uuid
from datetime import date, datetime

from dateutil import parser as dateparser
from sqlalchemy import DateTime, JSON, MetaData, Table, inspect, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from .base import Base
from .tables import user

logger = logging.getLogger(__name__)


class DatabaseMigrations:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def before_create_all(self) -> None:
        inspector = inspect(self.engine)
        if inspector.has_table("sessions"):
            columns = {
                column["name"] for column in inspector.get_columns("sessions")
            }
            if "id" not in columns:
                self._migrate_legacy_sessions_table()
        self._migrate_ledger_format_run_uniqueness()

    def after_create_all(self) -> None:
        self._migrate_match_pattern_scope()
        self._migrate_match_memory_metadata()
        self._collapse_profile_scoped_match_patterns()
        self._migrate_match_review_status()
        self._migrate_user_gstin()
        self._migrate_user_type()
        self._migrate_bill_business_selection()
        self._migrate_gstr1_original_invoice_number()
        self._backfill_bill_dates()
        self._migrate_run_scoped_reconciliation_auxiliary_rows()

    def _collapse_profile_scoped_match_patterns(self) -> None:
        """Move learned patterns to the user book scope and merge duplicates."""
        if not inspect(self.engine).has_table("match_pattern"):
            return

        from .tables.bank_rec_model import MatchPatternModel

        with Session(self.engine) as session:
            rows = session.query(MatchPatternModel).filter(
                MatchPatternModel.user_id.is_not(None)
            ).all()
            grouped = {}
            for row in rows:
                grouped.setdefault((row.user_id, row.pattern_key), []).append(row)

            changed = False
            for pattern_rows in grouped.values():
                profile_rows = [
                    row for row in pattern_rows if row.business_profile_id is not None
                ]
                if not profile_rows:
                    continue

                user_row = next(
                    (row for row in pattern_rows if row.business_profile_id is None),
                    profile_rows[0],
                )
                user_row.business_profile_id = None
                user_row.times_seen = max(row.times_seen for row in pattern_rows)
                for row in pattern_rows:
                    if row is not user_row:
                        session.delete(row)
                changed = True

            if changed:
                session.commit()

    def _migrate_match_memory_metadata(self) -> None:
        inspector = inspect(self.engine)
        if not inspector.has_table("match_pattern"):
            return
        columns = {column["name"] for column in inspector.get_columns("match_pattern")}
        quote = self.engine.dialect.identifier_preparer.quote
        additions = {
            "confirmed_count": "INTEGER NOT NULL DEFAULT 0",
            "rejected_count": "INTEGER NOT NULL DEFAULT 0",
            "last_matched_at": DateTime().compile(dialect=self.engine.dialect),
            "upi_ids": JSON().compile(dialect=self.engine.dialect),
            "transaction_ids": JSON().compile(dialect=self.engine.dialect),
        }
        with self.engine.begin() as connection:
            for name, type_sql in additions.items():
                if name not in columns:
                    connection.execute(text(
                        f"ALTER TABLE {quote('match_pattern')} "
                        f"ADD COLUMN {quote(name)} {type_sql}"
                    ))
            connection.execute(text(
                f"UPDATE {quote('match_pattern')} "
                f"SET {quote('last_matched_at')} = {quote('updated_at')} "
                f"WHERE {quote('last_matched_at')} IS NULL"
            ))
            connection.execute(text(
                f"UPDATE {quote('match_pattern')} SET {quote('upi_ids')} = '[]' "
                f"WHERE {quote('upi_ids')} IS NULL"
            ))
            connection.execute(text(
                f"UPDATE {quote('match_pattern')} SET {quote('transaction_ids')} = '[]' "
                f"WHERE {quote('transaction_ids')} IS NULL"
            ))

    def _migrate_match_review_status(self) -> None:
        inspector = inspect(self.engine)
        if not inspector.has_table("match_result"):
            return
        columns = {column["name"] for column in inspector.get_columns("match_result")}
        if "review_status" in columns:
            return
        quote = self.engine.dialect.identifier_preparer.quote
        with self.engine.begin() as connection:
            connection.execute(text(
                f"ALTER TABLE {quote('match_result')} "
                f"ADD COLUMN {quote('review_status')} VARCHAR(24)"
            ))
            connection.execute(text(
                f"UPDATE {quote('match_result')} "
                f"SET {quote('review_status')} = CASE "
                f"WHEN {quote('match_type')} = 'ai' THEN 'unconfirmed' "
                f"ELSE 'automatic' END"
            ))

    def _migrate_match_pattern_scope(self) -> None:
        """Scope saved patterns by user and optional business profile."""
        inspector = inspect(self.engine)
        if not inspector.has_table("match_pattern"):
            return

        columns = {
            column["name"] for column in inspector.get_columns("match_pattern")
        }
        unique_constraints = inspector.get_unique_constraints("match_pattern")
        scope_column_sets = {
            frozenset({"pattern_key"}),
            frozenset({"user_id", "pattern_key"}),
            frozenset({"user_id", "firm_id", "pattern_key"}),
            frozenset({"user_id", "business_profile_id", "pattern_key"}),
        }
        old_constraints = [
            constraint
            for constraint in unique_constraints
            if frozenset(constraint.get("column_names") or ()) in scope_column_sets
        ]
        indexes = inspector.get_indexes("match_pattern")
        expected_index_names = {
            "uq_match_pattern_user_business_profile_key",
            "uq_match_pattern_user_unscoped_key",
        }
        legacy_indexes = [
            index
            for index in indexes
            if index.get("unique")
            and frozenset(index.get("column_names") or ()) in scope_column_sets
            and index.get("name") not in expected_index_names
        ]
        has_expected_indexes = expected_index_names <= {
            index.get("name")
            for index in indexes
            if index.get("unique")
        }
        if (
            {"user_id", "business_profile_id"} <= columns
            and "firm_id" not in columns
            and has_expected_indexes
            and not old_constraints
            and not legacy_indexes
        ):
            return

        if self.engine.dialect.name == "sqlite":
            self._migrate_sqlite_match_pattern_scope(columns)
            return
        if self.engine.dialect.name != "postgresql":
            raise RuntimeError(
                "The match_pattern scope migration supports PostgreSQL "
                "and SQLite."
            )

        unnamed_constraints = [
            constraint for constraint in old_constraints if not constraint.get("name")
        ]
        if unnamed_constraints:
            raise RuntimeError(
                "Cannot migrate an unnamed match_pattern uniqueness constraint "
                "automatically."
            )

        quote = self.engine.dialect.identifier_preparer.quote
        with self.engine.begin() as connection:
            if "user_id" not in columns:
                connection.execute(
                    text(
                        f"ALTER TABLE {quote('match_pattern')} "
                        f"ADD COLUMN {quote('user_id')} VARCHAR(36) "
                        f"REFERENCES {quote('user')} ({quote('id')})"
                    )
                )
            if "business_profile_id" not in columns:
                connection.execute(
                    text(
                        f"ALTER TABLE {quote('match_pattern')} "
                        f"ADD COLUMN {quote('business_profile_id')} VARCHAR(36) "
                        f"REFERENCES {quote('business_profile')} ({quote('id')})"
                    )
                )
            for constraint in old_constraints:
                connection.execute(
                    text(
                        f"ALTER TABLE {quote('match_pattern')} "
                        f"DROP CONSTRAINT {quote(constraint['name'])}"
                    )
                )
            if "firm_id" in columns:
                connection.execute(
                    text(
                        f"DELETE FROM {quote('match_pattern')} "
                        f"WHERE {quote('firm_id')} IS NOT NULL"
                    )
                )
                connection.execute(
                    text(
                        f"ALTER TABLE {quote('match_pattern')} "
                        f"DROP COLUMN {quote('firm_id')}"
                    )
                )
            for index in legacy_indexes:
                if index.get("duplicates_constraint"):
                    continue
                connection.execute(
                    text(
                        f"DROP INDEX IF EXISTS {quote(index['name'])}"
                    )
                )
            connection.execute(
                text(
                    f"CREATE UNIQUE INDEX IF NOT EXISTS "
                    f"{quote('uq_match_pattern_user_business_profile_key')} "
                    f"ON {quote('match_pattern')} "
                    f"({quote('user_id')}, {quote('business_profile_id')}, "
                    f"{quote('pattern_key')}) "
                    f"WHERE {quote('business_profile_id')} IS NOT NULL"
                )
            )
            connection.execute(
                text(
                    f"CREATE UNIQUE INDEX IF NOT EXISTS "
                    f"{quote('uq_match_pattern_user_unscoped_key')} "
                    f"ON {quote('match_pattern')} "
                    f"({quote('user_id')}, {quote('pattern_key')}) "
                    f"WHERE {quote('business_profile_id')} IS NULL"
                )
            )

    def _migrate_sqlite_match_pattern_scope(
        self,
        old_columns: set[str],
    ) -> None:
        """Rebuild SQLite's pattern table for business-profile pattern scope."""
        quote = self.engine.dialect.identifier_preparer.quote
        model_table = Base.metadata.tables["match_pattern"]
        extra_columns = old_columns - set(model_table.columns.keys())
        extra_columns.discard("firm_id")
        if extra_columns:
            raise RuntimeError(
                "Cannot migrate match_pattern because it has unsupported columns: "
                + ", ".join(sorted(extra_columns))
            )
        if not {"id", "pattern_key"}.issubset(old_columns):
            raise RuntimeError(
                "Cannot migrate match_pattern because its legacy key columns are missing."
            )

        with self.engine.connect() as index_connection:
            index_rows = index_connection.execute(
                text(
                    "SELECT name, sql FROM sqlite_master "
                    "WHERE type = 'index' AND tbl_name = 'match_pattern' "
                    "AND sql IS NOT NULL"
                )
            ).all()
        scope_column_sets = {
            frozenset({"pattern_key"}),
            frozenset({"user_id", "pattern_key"}),
            frozenset({"user_id", "firm_id", "pattern_key"}),
            frozenset({"user_id", "business_profile_id", "pattern_key"}),
        }
        indexes = inspect(self.engine).get_indexes("match_pattern")
        index_columns = {
            index["name"]: set(index.get("column_names") or ())
            for index in indexes
        }
        obsolete_indexes = {
            index["name"]
            for index in indexes
            if index.get("unique")
            and (
                frozenset(index.get("column_names") or ()) in scope_column_sets
                or "firm_id" in (index.get("column_names") or ())
            )
        }
        index_sql = [
            sql
            for name, sql in index_rows
            if name not in obsolete_indexes
            and "firm_id" not in index_columns.get(name, set())
        ]

        temporary_name = f"match_pattern_migration_{uuid.uuid4().hex[:12]}"
        migration_metadata = MetaData()
        for table in Base.metadata.sorted_tables:
            table.to_metadata(
                migration_metadata,
                name=temporary_name if table.name == "match_pattern" else None,
            )
        migration_table = migration_metadata.tables[temporary_name]
        connection = self.engine.connect()
        try:
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
            connection.commit()
            with connection.begin():
                for name, _ in index_rows:
                    connection.execute(
                        text(f"DROP INDEX {quote(name)}")
                    )
                migration_table.create(connection)
                copied_columns = list(model_table.columns.keys())
                names = ", ".join(quote(name) for name in copied_columns)
                expressions = []
                for name in copied_columns:
                    if name in old_columns:
                        expressions.append(quote(name))
                    elif name in {"confirmed_count", "rejected_count"}:
                        expressions.append("0")
                    elif name == "upi_ids":
                        expressions.append("'[]'")
                    elif name == "transaction_ids":
                        expressions.append("'[]'")
                    elif name == "last_matched_at" and "updated_at" in old_columns:
                        expressions.append(quote("updated_at"))
                    elif name == "times_seen":
                        expressions.append("1")
                    else:
                        expressions.append("NULL")
                legacy_firm_filter = (
                    f" WHERE {quote('firm_id')} IS NULL"
                    if "firm_id" in old_columns
                    else ""
                )
                connection.execute(
                    text(
                        f"INSERT INTO {quote(temporary_name)} ({names}) "
                        f"SELECT {', '.join(expressions)} FROM {quote('match_pattern')}"
                        f"{legacy_firm_filter}"
                    )
                )
                connection.execute(text(f"DROP TABLE {quote('match_pattern')}"))
                connection.execute(
                    text(
                        f"ALTER TABLE {quote(temporary_name)} "
                        f"RENAME TO {quote('match_pattern')}"
                    )
                )
                for sql in index_sql:
                    connection.execute(text(sql))
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            connection.commit()
        except Exception:
            connection.rollback()
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            connection.commit()
            raise
        finally:
            connection.close()

    def _migrate_user_gstin(self) -> None:
        """Add the optional GSTIN field to existing user tables."""
        inspector = inspect(self.engine)
        if not inspector.has_table("user"):
            return

        columns = {column["name"] for column in inspector.get_columns("user")}
        if "gstin" in columns:
            return

        quote = self.engine.dialect.identifier_preparer.quote
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    f"ALTER TABLE {quote('user')} "
                    f"ADD COLUMN {quote('gstin')} VARCHAR(15)"
                )
            )

    def _migrate_user_type(self) -> None:
        """Add the user's business-count setting to legacy user tables."""
        table = Base.metadata.tables.get("user")
        if table is None:
            return

        inspector = inspect(self.engine)
        if not inspector.has_table("user"):
            return
        columns = {column["name"] for column in inspector.get_columns("user")}
        if "user_type" in columns:
            return

        user_type = table.c.user_type.type
        if self.engine.dialect.name == "postgresql":
            user_type.create(self.engine, checkfirst=True)
        type_sql = user_type.compile(dialect=self.engine.dialect)
        quote = self.engine.dialect.identifier_preparer.quote
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    f"ALTER TABLE {quote('user')} "
                    f"ADD COLUMN {quote('user_type')} {type_sql} "
                    f"NOT NULL DEFAULT '{user.UserType.INDIVIDUAL.value}'"
                )
            )

    def _migrate_bill_business_selection(self) -> None:
        """Add the selected business identity to existing bill tables."""
        inspector = inspect(self.engine)
        if not inspector.has_table("bill"):
            return

        columns = {column["name"] for column in inspector.get_columns("bill")}
        quote = self.engine.dialect.identifier_preparer.quote
        with self.engine.begin() as connection:
            if "business_profile_id" not in columns:
                connection.execute(
                    text(
                        f"ALTER TABLE {quote('bill')} "
                        f"ADD COLUMN {quote('business_profile_id')} VARCHAR(36) "
                        f"REFERENCES {quote('business_profile')} ({quote('id')}) "
                        "ON DELETE SET NULL"
                    )
                )
            if "business_gstin" not in columns:
                connection.execute(
                    text(
                        f"ALTER TABLE {quote('bill')} "
                        f"ADD COLUMN {quote('business_gstin')} VARCHAR(15)"
                    )
                )

    def _migrate_gstr1_original_invoice_number(self) -> None:
        """Add the structured note reference to existing GSTR-1 tables."""
        inspector = inspect(self.engine)
        if not inspector.has_table("gstr1_record"):
            return

        columns = {
            column["name"] for column in inspector.get_columns("gstr1_record")
        }
        if "original_invoice_number" in columns:
            return

        quote = self.engine.dialect.identifier_preparer.quote
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    f"ALTER TABLE {quote('gstr1_record')} "
                    f"ADD COLUMN {quote('original_invoice_number')} VARCHAR(128)"
                )
            )

    def _backfill_bill_dates(self) -> None:
        """Fill null bill dates from invoice dates already present in OCR payloads."""
        table = Base.metadata.tables.get("bill")
        if table is None:
            return

        inspector = inspect(self.engine)
        if not inspector.has_table("bill"):
            return
        columns = {column["name"] for column in inspector.get_columns("bill")}
        if not {"id", "bill_date", "raw_extracted_data"}.issubset(columns):
            return

        with self.engine.begin() as connection:
            rows = connection.execute(
                select(table.c.id, table.c.raw_extracted_data).where(
                    table.c.bill_date.is_(None)
                )
            ).mappings().all()
            for row in rows:
                raw = row["raw_extracted_data"]
                if isinstance(raw, str):
                    try:
                        raw = json.loads(raw)
                    except json.JSONDecodeError:
                        logger.warning(
                            "Skipping bill-date backfill for bill %s: invalid raw JSON.",
                            row["id"],
                        )
                        continue
                if not isinstance(raw, dict):
                    continue

                document = raw.get("document")
                document = document if isinstance(document, dict) else {}
                invoice_date = raw.get("invoice_date") or document.get("invoice_date")
                if isinstance(invoice_date, datetime):
                    parsed_date = invoice_date.date()
                elif isinstance(invoice_date, date):
                    parsed_date = invoice_date
                elif invoice_date:
                    try:
                        parsed_date = dateparser.parse(
                            str(invoice_date), dayfirst=True
                        ).date()
                    except (OverflowError, TypeError, ValueError):
                        logger.warning(
                            "Skipping bill-date backfill for bill %s: invalid invoice date.",
                            row["id"],
                        )
                        continue
                else:
                    continue

                connection.execute(
                    table.update()
                    .where(
                        table.c.id == row["id"],
                        table.c.bill_date.is_(None),
                    )
                    .values(bill_date=parsed_date)
                )

    def _migrate_run_scoped_reconciliation_auxiliary_rows(self) -> None:
        """Associate ignored and audit rows with their reconciliation run."""
        inspector = inspect(self.engine)
        quote = self.engine.dialect.identifier_preparer.quote
        tables = ("ignored_metadata_record", "audit_investigation_item")

        with self.engine.begin() as connection:
            for table_name in tables:
                if not inspector.has_table(table_name):
                    continue
                columns = {
                    column["name"]
                    for column in inspect(connection).get_columns(table_name)
                }
                if "run_id" in columns:
                    continue
                connection.execute(
                    text(
                        f"ALTER TABLE {quote(table_name)} "
                        f"ADD COLUMN {quote('run_id')} VARCHAR(36) "
                        f"REFERENCES {quote('reconciliation_run')} ({quote('id')})"
                    )
                )

    def _migrate_ledger_format_run_uniqueness(self) -> None:
        """Scope ledger ID uniqueness to a reconciliation run."""
        inspector = inspect(self.engine)
        if not inspector.has_table("ledger_format"):
            return

        unique_constraints = inspector.get_unique_constraints("ledger_format")
        old_constraints = [
            constraint
            for constraint in unique_constraints
            if constraint.get("column_names") == ["ledger_id"]
        ]
        has_run_scoped_constraint = any(
            set(constraint.get("column_names") or ()) == {"run_id", "ledger_id"}
            for constraint in unique_constraints
        )
        if not old_constraints and has_run_scoped_constraint:
            return
        if self.engine.dialect.name == "sqlite":
            self._migrate_sqlite_ledger_format_uniqueness(
                has_old_constraint=bool(old_constraints),
            )
            return
        if self.engine.dialect.name != "postgresql":
            raise RuntimeError(
                "The ledger_format uniqueness migration supports PostgreSQL "
                "and SQLite."
            )

        unnamed_constraints = [
            constraint for constraint in old_constraints if not constraint.get("name")
        ]
        if unnamed_constraints:
            raise RuntimeError(
                "Cannot migrate an unnamed global ledger_format.ledger_id "
                "constraint automatically."
            )

        quote = self.engine.dialect.identifier_preparer.quote
        with self.engine.begin() as connection:
            for constraint in old_constraints:
                connection.execute(
                    text(
                        f"ALTER TABLE {quote('ledger_format')} "
                        f"DROP CONSTRAINT {quote(constraint['name'])}"
                    )
                )

            if not has_run_scoped_constraint:
                connection.execute(
                    text(
                        f"ALTER TABLE {quote('ledger_format')} "
                        f"ADD CONSTRAINT {quote('uq_ledger_format_run_ledger_id')} "
                        f"UNIQUE ({quote('run_id')}, {quote('ledger_id')})"
                    )
                )

    def _migrate_sqlite_ledger_format_uniqueness(
        self,
        has_old_constraint: bool,
    ) -> None:
        """Update SQLite's ledger table, whose constraints cannot be altered in place."""
        quote = self.engine.dialect.identifier_preparer.quote
        if not has_old_constraint:
            with self.engine.begin() as connection:
                connection.execute(
                    text(
                        f"CREATE UNIQUE INDEX IF NOT EXISTS "
                        f"{quote('uq_ledger_format_run_ledger_id')} "
                        f"ON {quote('ledger_format')} "
                        f"({quote('run_id')}, {quote('ledger_id')})"
                    )
                )
            return

        inspector = inspect(self.engine)
        old_columns = {
            column["name"] for column in inspector.get_columns("ledger_format")
        }
        model_table = Base.metadata.tables["ledger_format"]
        if old_columns != set(model_table.columns.keys()):
            raise RuntimeError(
                "Cannot migrate SQLite ledger_format because its columns differ "
                "from the current model."
            )

        with self.engine.connect() as index_connection:
            old_index_sql = index_connection.execute(
                text(
                    "SELECT sql FROM sqlite_master "
                    "WHERE type = 'index' AND tbl_name = 'ledger_format' "
                    "AND sql IS NOT NULL"
                )
            ).scalars().all()

        temporary_name = f"ledger_format_migration_{uuid.uuid4().hex[:12]}"
        migration_metadata = MetaData()
        for table in Base.metadata.sorted_tables:
            table.to_metadata(
                migration_metadata,
                name=temporary_name if table.name == "ledger_format" else None,
            )
        migration_table = migration_metadata.tables[temporary_name]
        connection = self.engine.connect()
        try:
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
            connection.commit()
            with connection.begin():
                migration_table.create(connection)
                columns = ", ".join(quote(name) for name in model_table.columns.keys())
                connection.execute(
                    text(
                        f"INSERT INTO {quote(temporary_name)} ({columns}) "
                        f"SELECT {columns} FROM {quote('ledger_format')}"
                    )
                )
                connection.execute(text(f"DROP TABLE {quote('ledger_format')}"))
                connection.execute(
                    text(
                        f"ALTER TABLE {quote(temporary_name)} "
                        f"RENAME TO {quote('ledger_format')}"
                    )
                )
                for sql in old_index_sql:
                    connection.execute(text(sql))
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            connection.commit()
        except Exception:
            connection.rollback()
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            connection.commit()
            raise
        finally:
            connection.close()


    def _migrate_legacy_sessions_table(self) -> None:
        """
        Internal migration script to handle backwards compatibility for outdated 'sessions' tables.
        Renames the legacy table, provisions the new schema, and selectively copies matching 
        data over, generating UUIDs for missing primary keys.
        """
        engine = self.engine
        legacy_name = f"sessions_legacy_{uuid.uuid4().hex[:12]}"
        quote = engine.dialect.identifier_preparer.quote

        with engine.begin() as connection:
            connection.execute(text(f"ALTER TABLE {quote('sessions')} RENAME TO {quote(legacy_name)}"))

        Base.metadata.create_all(engine)

        legacy = Table(legacy_name, MetaData(), autoload_with=engine)
        new_table = Base.metadata.tables.get("sessions")
        if new_table is None:
            return

        new_columns = set(new_table.columns.keys())

        try:
            with engine.begin() as connection:
                rows = connection.execute(select(legacy)).mappings()
                for row in rows:
                    data = {k: v for k, v in dict(row).items() if k in new_columns}
                    data.setdefault("id", str(uuid.uuid4()))
                    connection.execute(new_table.insert().values(**data))
        except Exception:
            pass
