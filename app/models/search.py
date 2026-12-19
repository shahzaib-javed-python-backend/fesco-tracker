from sqlalchemy import Column, Integer, String, DateTime, ForeignKey, Index, Text
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from app.database import Base


class SearchHistory(Base):
    """Record of every bill search."""
    __tablename__ = "search_history"
    __table_args__ = (
        Index("ix_search_history_reference_searched_at", "reference_no", "searched_at"),
        Index(
            "ix_search_history_disco_reference_searched_at",
            "disco",
            "reference_no",
            "searched_at",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    meter_id = Column(Integer, ForeignKey("meters.id"), nullable=True)
    reference_no = Column(String, index=True)
    disco = Column(String, default="fesco")
    consumer_name = Column(String, nullable=True)
    units = Column(Integer, nullable=True)
    grand_total = Column(Integer, nullable=True)
    alert_status = Column(String, nullable=True)
    searched_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    user = relationship("User", back_populates="searches")
    meter = relationship("Meter", back_populates="searches")


class CachedBill(Base):
    """Cached bill payload fetched from PITC."""
    __tablename__ = "cached_bills"
    __table_args__ = (
        Index("ix_cached_bills_reference_expires_at", "reference_no", "expires_at"),
        Index(
            "ix_cached_bills_reference_disco_expires_at",
            "reference_no",
            "disco",
            "expires_at",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    reference_no = Column(String, index=True)
    disco = Column(String, default="fesco")
    bill_data = Column(Text)  # JSON string
    fetched_at = Column(DateTime(timezone=True), server_default=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=True)
