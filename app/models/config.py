"""Application configuration model stored in the database."""

from sqlalchemy import ForeignKey
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base


class AppConfig(Base):
    """Singleton configuration table for storing OAuth state and user settings."""

    __tablename__ = "app_config"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True, nullable=True)

    # Relationships
    user: Mapped["User"] = relationship(back_populates="configs")
    
    # OAuth Tokens. Both are encrypted, see app/core/encryption.py
    gdrive_refresh_token: Mapped[str | None] = mapped_column(default=None)
    gdrive_access_token: Mapped[str | None] = mapped_column(default=None)
    gdrive_token_expiry: Mapped[float | None] = mapped_column(default=None)
    # Different each time the user connects. Not known for connections made with version 1.3.4 or earlier
    gdrive_connection_id: Mapped[str | None] = mapped_column(default=None)
    
    # Sync Configuration
    gdrive_sync_folder_id: Mapped[str | None] = mapped_column(default=None)
    sync_schedule: Mapped[str] = mapped_column(default="0 2 * * *")
    
    # What versions before 2.0 had imported from this folder. The first sync of the folder turns that into rows of
    # DriveFile, and clears it. All files up to last_..._modified count, or none if that is empty. If it is None, those
    # up to earlier_..._time count, except for the newest of them, which has to be read once more. None count if there
    # was no sync.
    earlier_sync_folder_id: Mapped[str | None] = mapped_column(default=None)
    earlier_sms_time: Mapped[str | None] = mapped_column(default=None)
    earlier_calls_time: Mapped[str | None] = mapped_column(default=None)
    last_sms_modified: Mapped[str | None] = mapped_column(default=None)
    last_calls_modified: Mapped[str | None] = mapped_column(default=None)
    
    # UI Sync Status
    last_sync_status: Mapped[str | None] = mapped_column(default="never")
    last_sync_time: Mapped[str | None] = mapped_column(default=None)
    last_sync_error: Mapped[str | None] = mapped_column(default=None)
    last_sync_stats: Mapped[str | None] = mapped_column(default=None)

    # Notifications
    notification_urls: Mapped[str | None] = mapped_column(default=None)
    notify_on_success: Mapped[bool] = mapped_column(default=False)
    notify_on_failure: Mapped[bool] = mapped_column(default=True)
