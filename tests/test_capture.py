import sqlite3

import pytest

from planpin import PlanpinError, capture
from planpin.plan import render


def test_every_distinct_statement_is_captured_once(corpus_db: sqlite3.Connection) -> None:
    db = capture(corpus_db)
    db.execute("INSERT INTO users (id, city) VALUES (?, ?)", (1, "x"))
    db.cursor().executemany("INSERT INTO orders (user_id) VALUES (?)", [(1,), (1,)])
    cursor = db.cursor()
    for user in (1, 2, 3):
        cursor.execute("SELECT id FROM orders WHERE user_id = ?", (user,))
    db.execute("select id from orders  where user_id = ? ", (4,)).fetchall()
    db.execute("PRAGMA user_version")
    db.execute("CREATE TABLE other (id INTEGER)")
    assert [item.sql.split()[0] for item in db.planpin_plans] == [
        "INSERT",
        "INSERT",
        "SELECT",
        "select",
    ]
    assert render(db.planpin_plans[2].explained.plan) == [
        "search orders via idx_orders_user (user_id=?) [index only]"
    ]
    # The statements really ran, once each.
    assert db.execute("SELECT count(*) FROM orders").fetchone() == (2,)


def test_it_behaves_like_the_connection(corpus_db: sqlite3.Connection) -> None:
    db = capture(corpus_db)
    db.row_factory = sqlite3.Row
    assert corpus_db.row_factory is sqlite3.Row
    with db as same:
        assert same is db
        same.execute("INSERT INTO users (city) VALUES ('a')")
    assert not db.in_transaction
    cursor = db.cursor()
    assert cursor.execute("SELECT city FROM users") is cursor
    assert [row["city"] for row in cursor] == ["a"]
    cursor.execute("SELECT city FROM users WHERE city = :c", {"c": "a"})
    assert next(cursor)["city"] == "a"
    with pytest.raises(sqlite3.OperationalError):
        db.execute("SELECT nope")


def test_unknown_connection() -> None:
    with pytest.raises(PlanpinError, match="cannot tell which database"):
        capture(object())


def test_sqlalchemy_engine(corpus_db: sqlite3.Connection) -> None:
    import sqlalchemy as sa
    from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column
    from sqlalchemy.pool import StaticPool

    class Base(DeclarativeBase):
        pass

    class Order(Base):
        __tablename__ = "orders"
        id: Mapped[int] = mapped_column(primary_key=True)
        user_id: Mapped[int]
        total: Mapped[float]

    db = capture(corpus_db)
    engine = sa.create_engine("sqlite://", creator=lambda: db, poolclass=StaticPool)
    with Session(engine) as session:
        session.add(Order(user_id=1, total=2.0))
        session.commit()
        found = session.scalars(sa.select(Order).where(Order.user_id == 1)).all()
        assert [order.total for order in found] == [2.0]
    engine.dispose()
    assert [render(item.explained.plan) for item in db.planpin_plans][-1] == [
        "search orders via idx_orders_user (user_id=?)"
    ]
