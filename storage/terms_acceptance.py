from datetime import datetime
from uuid import UUID

from sqlalchemy import ForeignKey
from sqlalchemy.orm import Mapped, mapped_column

from storage.base import Base


class TermsAcceptance(Base):
    """Affirmative acceptance of the Terms and acknowledgment of the Privacy Policy."""

    __tablename__ = 'terms_acceptance'

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey('user.id', ondelete='CASCADE'), index=True
    )
    document_version: Mapped[str]
    accepted_at: Mapped[datetime]
