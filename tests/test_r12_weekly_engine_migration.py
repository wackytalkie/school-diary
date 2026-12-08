import sqlite3

from sqlalchemy import create_engine, text

from app.migrate12 import migrate


def test_round12_migration_is_idempotent_and_backfills_stage_settings(tmp_path):
    path = tmp_path / "old-r11.db"
    connection = sqlite3.connect(path)
    connection.executescript("""
        CREATE TABLE stages (
            id INTEGER PRIMARY KEY,
            start_date DATE,
            periodicity VARCHAR(8) NOT NULL
        );
        CREATE TABLE questions (
            id INTEGER PRIMARY KEY,
            stage_id INTEGER,
            type VARCHAR(16) NOT NULL,
            position INTEGER NOT NULL,
            max_days_back INTEGER
        );
        INSERT INTO stages VALUES (1, '2026-11-30', 'weekly');
        INSERT INTO stages VALUES (2, '2026-12-01', 'daily');
        INSERT INTO questions VALUES (1, 1, 'date', 1, 7);
    """)
    connection.commit()
    connection.close()

    engine = create_engine(f"sqlite:///{path}")
    assert migrate(engine) == ["stages.due_weekday", "stages.period_mode", "stages.max_days_back"]
    assert migrate(engine) == []
    with engine.connect() as connection:
        columns = {row[1] for row in connection.execute(text("PRAGMA table_info(stages)"))}
        assert {"due_weekday", "period_mode", "max_days_back"} <= columns
        rows = connection.execute(text(
            "SELECT id, due_weekday, period_mode, max_days_back FROM stages ORDER BY id"
        )).all()
    assert rows == [(1, 0, "choice", 7), (2, 4, "choice", 14)]
    engine.dispose()
