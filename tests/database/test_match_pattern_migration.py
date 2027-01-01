from __future__ import annotations

from sqlalchemy import inspect, text
from sqlalchemy.orm import sessionmaker

from database import BusinessProfileModel, DatabaseManager, User
from matcher.memory_matcher.memory_matcher import MatchMemory
from matcher.memory_matcher.memory_backend import SQLAlchemyBackend


def test_match_patterns_are_user_scoped_and_profile_rows_collapse(tmp_path) -> None:
    db = DatabaseManager(f"sqlite:///{tmp_path / 'legacy-patterns.db'}")
    with db.engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE match_pattern ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "pattern_key VARCHAR(512) NOT NULL UNIQUE, "
                "ledger_signature VARCHAR(255) NOT NULL, "
                "bank_signature VARCHAR(255) NOT NULL, "
                "match_phase VARCHAR(16) NOT NULL, "
                "adjustment_type VARCHAR(128), "
                "times_seen INTEGER NOT NULL DEFAULT 1, "
                "created_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
                "updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO match_pattern "
                "(pattern_key, ledger_signature, bank_signature, match_phase) "
                "VALUES ('legacy-key', 'legacy ledger', 'legacy bank', 'fuzzy')"
            )
        )

    db.init_db()
    db.init_db()
    db.run(
        lambda session: session.add_all(
            [
                User(
                    id="pattern-user-a",
                    password_hash="x",
                    first_name="User A",
                    phone_no="123",
                ),
                User(
                    id="pattern-user-b",
                    password_hash="x",
                    first_name="User B",
                    phone_no="456",
                ),
                BusinessProfileModel(
                    id="pattern-profile-a",
                    user_id="pattern-user-a",
                    legal_name="Profile A",
                ),
                BusinessProfileModel(
                    id="pattern-profile-b",
                    user_id="pattern-user-a",
                    legal_name="Profile B",
                ),
            ]
        )
    )

    session_factory = sessionmaker(bind=db.engine, expire_on_commit=False)
    user_a = SQLAlchemyBackend(session_factory, user_id="pattern-user-a")
    user_b = SQLAlchemyBackend(session_factory, user_id="pattern-user-b")
    profile_a = SQLAlchemyBackend(
        session_factory,
        user_id="pattern-user-a",
        business_profile_id="pattern-profile-a",
    )
    profile_b = SQLAlchemyBackend(
        session_factory,
        user_id="pattern-user-a",
        business_profile_id="pattern-profile-b",
    )
    assert user_a.load() == {}
    assert user_b.load() == {}

    first_snapshot = user_a.load()
    second_snapshot = user_a.load()
    first_snapshot["shared-key"] = {
        "ledger_signature": "ledger A",
        "bank_signature": "bank A",
        "match_phase": "fuzzy",
        "adjustment_type": None,
        "times_seen": 1,
        "confirmed_count": 1,
        "rejected_count": 2,
        "last_matched_at": "2026-05-06T00:00:00",
        "upi_ids": ["vendor@okaxis"],
    }
    second_snapshot["other-key"] = {
        "ledger_signature": "ledger other",
        "bank_signature": "bank other",
        "match_phase": "ai",
        "adjustment_type": None,
        "times_seen": 1,
    }
    user_a.save(first_snapshot)
    user_a.save(second_snapshot)
    user_b.save(
        {
            "shared-key": {
                "ledger_signature": "ledger B",
                "bank_signature": "bank B",
                "match_phase": "ai",
                "adjustment_type": None,
                "times_seen": 1,
            }
        }
    )

    assert set(user_a.load()) == {"shared-key", "other-key"}
    assert user_a.load()["shared-key"]["ledger_signature"] == "ledger A"
    assert user_a.load()["shared-key"]["confirmed_count"] == 1
    assert user_a.load()["shared-key"]["rejected_count"] == 2
    assert user_a.load()["shared-key"]["upi_ids"] == ["vendor@okaxis"]
    assert user_b.load()["shared-key"]["ledger_signature"] == "ledger B"

    profile_a.save(
        {
            "shared-key": {
                "ledger_signature": "profile A ledger",
                "bank_signature": "profile A bank",
                "match_phase": "fuzzy",
                "adjustment_type": None,
                "times_seen": 1,
            }
        }
    )
    profile_b.save(
        {
            "shared-key": {
                "ledger_signature": "profile B ledger",
                "bank_signature": "profile B bank",
                "match_phase": "ai",
                "adjustment_type": None,
                "times_seen": 1,
            }
        }
    )
    assert profile_a.load()["shared-key"]["ledger_signature"] == "profile A ledger"
    assert profile_b.load()["shared-key"]["ledger_signature"] == "profile B ledger"
    assert user_a.load()["shared-key"]["ledger_signature"] == "ledger A"

    updated = user_a.load()
    updated["shared-key"]["times_seen"] = 4
    user_a.save(updated)
    assert user_a.load()["shared-key"]["times_seen"] == 4

    # Book patterns use the user's books, so historical profile variants are
    # consolidated when the schema is initialized again.
    db.init_db()
    assert profile_a.load() == {}
    assert profile_b.load() == {}
    assert user_a.load()["shared-key"]["ledger_signature"] == "ledger A"
    assert user_a.load()["shared-key"]["times_seen"] == 4

    indexes = inspect(db.engine).get_indexes("match_pattern")
    assert {
        "uq_match_pattern_user_business_profile_key",
        "uq_match_pattern_user_unscoped_key",
    } <= {index["name"] for index in indexes}
    with db.engine.connect() as connection:
        legacy_owner = connection.execute(
            text(
                "SELECT user_id, business_profile_id FROM match_pattern "
                "WHERE pattern_key = 'legacy-key'"
            )
        ).one()
    assert legacy_owner == (None, None)
    db.dispose()


def test_firm_scope_migration_preserves_existing_user_patterns(tmp_path) -> None:
    db = DatabaseManager(f"sqlite:///{tmp_path / 'user-patterns.db'}")
    db.init_db()
    db.run(
        lambda session: session.add(
            User(
                id="existing-pattern-user",
                password_hash="x",
                first_name="Existing User",
                phone_no="123",
            )
        )
    )

    with db.engine.begin() as connection:
        connection.execute(text("DROP TABLE match_pattern"))
        connection.execute(
            text(
                "CREATE TABLE match_pattern ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "user_id VARCHAR(36), "
                "pattern_key VARCHAR(512) NOT NULL, "
                "ledger_signature VARCHAR(255) NOT NULL, "
                "bank_signature VARCHAR(255) NOT NULL, "
                "match_phase VARCHAR(16) NOT NULL, "
                "adjustment_type VARCHAR(128), "
                "times_seen INTEGER NOT NULL DEFAULT 1, "
                "created_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
                "updated_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
                "CONSTRAINT uq_match_pattern_user_key UNIQUE (user_id, pattern_key))"
            )
        )
        connection.execute(
            text(
                "INSERT INTO match_pattern "
                "(user_id, pattern_key, ledger_signature, bank_signature, match_phase) "
                "VALUES ('existing-pattern-user', 'retained-key', "
                "'retained ledger', 'retained bank', 'fuzzy')"
            )
        )

    db.init_db()
    session_factory = sessionmaker(bind=db.engine, expire_on_commit=False)
    user_memory = SQLAlchemyBackend(
        session_factory, user_id="existing-pattern-user"
    )
    assert user_memory.load()["retained-key"]["ledger_signature"] == "retained ledger"
    db.dispose()


def test_firm_scoped_patterns_are_discarded_during_profile_migration(tmp_path) -> None:
    db = DatabaseManager(f"sqlite:///{tmp_path / 'firm-patterns.db'}")
    db.init_db()
    db.run(
        lambda session: session.add(
            User(
                id="firm-pattern-user",
                password_hash="x",
                first_name="Firm Pattern User",
                phone_no="123",
            )
        )
    )

    with db.engine.begin() as connection:
        connection.execute(text("DROP TABLE match_pattern"))
        connection.execute(
            text(
                "CREATE TABLE match_pattern ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "user_id VARCHAR(36), "
                "firm_id VARCHAR(36), "
                "pattern_key VARCHAR(512) NOT NULL, "
                "ledger_signature VARCHAR(255) NOT NULL, "
                "bank_signature VARCHAR(255) NOT NULL, "
                "match_phase VARCHAR(16) NOT NULL, "
                "adjustment_type VARCHAR(128), "
                "times_seen INTEGER NOT NULL DEFAULT 1, "
                "created_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
                "updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
            )
        )
        connection.execute(
            text(
                "CREATE UNIQUE INDEX uq_match_pattern_user_firm_key "
                "ON match_pattern (user_id, firm_id, pattern_key) "
                "WHERE firm_id IS NOT NULL"
            )
        )
        connection.execute(
            text(
                "CREATE UNIQUE INDEX uq_match_pattern_user_unscoped_key "
                "ON match_pattern (user_id, pattern_key) "
                "WHERE firm_id IS NULL"
            )
        )
        connection.execute(
            text(
                "INSERT INTO match_pattern "
                "(user_id, firm_id, pattern_key, ledger_signature, bank_signature, match_phase) "
                "VALUES ('firm-pattern-user', NULL, 'shared-key', "
                "'default ledger', 'default bank', 'fuzzy'), "
                "('firm-pattern-user', 'old-firm', 'shared-key', "
                "'old firm ledger', 'old firm bank', 'fuzzy')"
            )
        )

    db.init_db()
    session_factory = sessionmaker(bind=db.engine, expire_on_commit=False)
    user_memory = SQLAlchemyBackend(session_factory, user_id="firm-pattern-user")
    assert user_memory.load()["shared-key"]["ledger_signature"] == "default ledger"

    with db.engine.connect() as connection:
        columns = {column["name"] for column in inspect(db.engine).get_columns("match_pattern")}
        patterns = connection.execute(
            text("SELECT pattern_key FROM match_pattern")
        ).scalars().all()
    assert "firm_id" not in columns
    assert "business_profile_id" in columns
    assert patterns == ["shared-key"]
    db.dispose()


def test_match_memory_rejection_deletes_persisted_pattern(tmp_path) -> None:
    db = DatabaseManager(f"sqlite:///{tmp_path / 'rejected-pattern.db'}")
    db.init_db()
    db.run(
        lambda session: session.add(
            User(
                id="rejected-pattern-user",
                password_hash="x",
                first_name="Pattern User",
                phone_no="123",
            )
        )
    )
    session_factory = sessionmaker(bind=db.engine, expire_on_commit=False)
    backend = SQLAlchemyBackend(
        session_factory, user_id="rejected-pattern-user"
    )

    memory = MatchMemory(backend=backend)
    memory.record_match("Vendor Foods", "UPI vendor foods", "fuzzy")
    memory.save()
    assert backend.load()

    assert memory.reject_match("Vendor Foods", "UPI vendor foods")
    memory.save()
    assert backend.load() == {}
    db.dispose()
