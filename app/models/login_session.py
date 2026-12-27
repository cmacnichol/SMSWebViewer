from datetime import datetime
from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column
from app.models.base import Base

class LoginSession(Base):
    """A login on the page that hasn't ended. The browser's cookie contains its id. See start_login_session()"""
    __tablename__ = "login_sessions"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    # SQLite ignores the rule for deleted users, so delete_user() also deletes their sessions
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
