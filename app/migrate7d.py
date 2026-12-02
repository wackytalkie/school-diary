"""Idempotent Round-7 Dynamics schema and cleanup triggers."""
from __future__ import annotations

from sqlalchemy import text

from .db import Base


def migrate(engine) -> None:
    """Create the Dynamics tables and membership cleanup triggers.

    ``create_all`` normally created the tables just before this function.  The
    explicit check-first create makes this migration safe when called by tools
    against a partially upgraded database as well.
    """
    Base.metadata.create_all(engine, tables=[
        Base.metadata.tables["project_chart_access"],
        Base.metadata.tables["saved_chart_views"],
    ], checkfirst=True)
    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TRIGGER IF NOT EXISTS r7d_member_delete_views
            AFTER DELETE ON project_members
            BEGIN
              DELETE FROM saved_chart_views
               WHERE project_id = OLD.project_id
                 AND owner_email = OLD.email
                 AND shared = 0;
            END
        """))
        conn.execute(text("""
            CREATE TRIGGER IF NOT EXISTS r7d_member_access_views
            AFTER UPDATE OF role, is_admin, read_access ON project_members
            WHEN NEW.is_admin = 0
             AND NOT (
               (NEW.role = 'reader' OR NEW.read_access = 1)
                 AND COALESCE((SELECT readers FROM project_chart_access
                                WHERE project_id = NEW.project_id), 1) = 1
               OR NEW.role = 'teacher'
                 AND COALESCE((SELECT teachers FROM project_chart_access
                                WHERE project_id = NEW.project_id), 0) = 1
               OR NEW.role = 'parent'
                 AND COALESCE((SELECT parents FROM project_chart_access
                                WHERE project_id = NEW.project_id), 0) = 1
               OR NEW.role = 'student'
                 AND COALESCE((SELECT student FROM project_chart_access
                                WHERE project_id = NEW.project_id), 0) = 1
             )
            BEGIN
              DELETE FROM saved_chart_views
               WHERE project_id = NEW.project_id
                 AND owner_email = NEW.email
                 AND shared = 0;
            END
        """))
