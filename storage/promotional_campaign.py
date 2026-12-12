from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, String, func
from sqlalchemy.orm import Mapped, mapped_column

from storage.base import Base


class PromotionalCampaign(Base):
    """A promotional credit campaign (e.g. "$100 for accepting cloud terms").

    Multiple campaigns can coexist; each grant row references one campaign.
    """

    __tablename__ = 'promotional_campaign'

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    amount_usd: Mapped[float] = mapped_column(Float, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
