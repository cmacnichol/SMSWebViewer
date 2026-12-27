from datetime import datetime
from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column
from app.models.base import Base

class DriveAttempt(Base):
    """Someone is at Google to connect Google Drive, and hasn't come back yet. Nothing in it is secret. See auth.py"""
    __tablename__ = "drive_attempts"

    state: Mapped[str] = mapped_column(String, primary_key=True)  # Google sends it back
    browser: Mapped[str] = mapped_column(String)  # the hash of the cookie in the browser that started this
    # SQLite ignores the rule for deleted users, so delete_user() also deletes these
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    login_session_id: Mapped[str | None] = mapped_column(String)  # None without login
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
