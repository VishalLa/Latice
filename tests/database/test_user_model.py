from __future__ import annotations

from sqlalchemy import inspect, text

from database import BusinessProfileModel, DatabaseManager, User, UserType


def test_individual_gstin_and_multiple_business_profiles_are_persisted(tmp_path) -> None:
    db = DatabaseManager(f"sqlite:///{tmp_path / 'user.db'}")
    db.init_db()

    def _create_users(session):
        individual = User(
            id="individual",
            password_hash="x",
            first_name="Individual",
            phone_no="123",
            user_type=UserType.INDIVIDUAL,
            gstin="27ABCDE1234F1Z5",
        )
        multiple = User(
            id="multiple",
            password_hash="x",
            first_name="Multiple",
            phone_no="456",
            user_type=UserType.MULTIPLE,
        )
        multiple.business_profiles.extend([
            BusinessProfileModel(
                legal_name="Example Business",
                gstin="27ABCDE1234F1Z5",
            ),
            BusinessProfileModel(
                legal_name="Second Business",
                gstin="29ABCDE1234F1Z5",
            ),
        ])
        session.add_all((individual, multiple))

    db.run(_create_users)

    def _read_users(session):
        individual = session.get(User, "individual")
        multiple = session.get(User, "multiple")
        return (
            individual.gstin,
            multiple.gstin,
            sorted(profile.legal_name for profile in multiple.business_profiles),
        )

    assert db.run(_read_users) == (
        "27ABCDE1234F1Z5",
        None,
        ["Example Business", "Second Business"],
    )
    db.dispose()


def test_init_db_adds_user_columns_to_existing_user_table(tmp_path) -> None:
    db = DatabaseManager(f"sqlite:///{tmp_path / 'legacy-user.db'}")
    with db.engine.begin() as connection:
        connection.execute(text('CREATE TABLE "user" (id VARCHAR(36) PRIMARY KEY)'))
        connection.execute(text('INSERT INTO "user" (id) VALUES (\'legacy-user\')'))

    db.init_db()

    columns = {column["name"] for column in inspect(db.engine).get_columns("user")}
    assert {"gstin", "user_type"} <= columns
    with db.engine.connect() as connection:
        user_type = connection.execute(
            text('SELECT user_type FROM "user" WHERE id = :id'),
            {"id": "legacy-user"},
        ).scalar_one()
    assert user_type == UserType.INDIVIDUAL.value
    db.dispose()


def test_init_db_adds_business_selection_to_existing_bill_table(tmp_path) -> None:
    db = DatabaseManager(f"sqlite:///{tmp_path / 'legacy-bill.db'}")
    with db.engine.begin() as connection:
        connection.execute(
            text(
                'CREATE TABLE "bill" '
                '(id VARCHAR(36) PRIMARY KEY, user_id VARCHAR(36) NOT NULL)'
            )
        )

    db.init_db()

    columns = {column["name"] for column in inspect(db.engine).get_columns("bill")}
    assert {"business_profile_id", "business_gstin"} <= columns
    db.dispose()
