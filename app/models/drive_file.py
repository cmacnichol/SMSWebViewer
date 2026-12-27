from sqlalchemy import ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column
from app.models.base import Base

class DriveFile(Base):
    """A file in Google Drive that syncs are done with. They read it again if it changes, or if its row is deleted."""
    __tablename__ = "drive_files"

    # SQLite ignores the rule for deleted users, so delete_user() also deletes these
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    file_id: Mapped[str] = mapped_column(String, primary_key=True)
    modified: Mapped[str] = mapped_column(String)  # Google's modifiedTime
    is_backup: Mapped[bool] = mapped_column()  # if not, it was skipped
