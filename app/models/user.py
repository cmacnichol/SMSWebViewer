import uuid
from typing import Optional, List
from sqlalchemy import Boolean, String
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.models.base import Base

class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    username: Mapped[str] = mapped_column(String, unique=True, index=True)
    password_hash: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    oidc_sub: Mapped[Optional[str]] = mapped_column(String, unique=True, nullable=True, index=True)
    role: Mapped[str] = mapped_column(String, default="user")  # 'user' or 'admin'
    # Whether the password is only for the first login, or the old default. See refuse_until_password_changed()
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")

    # Relationships
    tokens: Mapped[List["ApiToken"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    configs: Mapped[List["AppConfig"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    sms_messages: Mapped[List["SMS"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    mms_messages: Mapped[List["MMS"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    calls: Mapped[List["Call"]] = relationship(back_populates="user", cascade="all, delete-orphan")
