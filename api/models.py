import uuid
from datetime import date, datetime, timezone

from sqlalchemy import Date, DateTime, ForeignKey, Index, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


class Animal(Base):
    __tablename__ = "animals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    identity_key: Mapped[str] = mapped_column(String(160), unique=True, index=True)
    inzh: Mapped[str | None] = mapped_column(String(32), index=True)
    inv_no: Mapped[str | None] = mapped_column(String(64), index=True)
    name: Mapped[str | None] = mapped_column(String(200))
    sex: Mapped[str | None] = mapped_column(String(8))
    breed: Mapped[str | None] = mapped_column(String(120))
    birth_date: Mapped[date | None] = mapped_column(Date)
    mother_id: Mapped[str | None] = mapped_column(ForeignKey("animals.id"))
    mother_ref: Mapped[str | None] = mapped_column(String(120))
    father_raw: Mapped[str | None] = mapped_column(String(200))
    origin_type: Mapped[str | None] = mapped_column(String(32))
    origin_detail: Mapped[str | None] = mapped_column(Text)
    foreign_no: Mapped[str | None] = mapped_column(String(120))
    arrival_date: Mapped[date | None] = mapped_column(Date)
    group_name: Mapped[str | None] = mapped_column(String(120), index=True)
    status: Mapped[str] = mapped_column(String(24), default="in_herd", index=True)
    note: Mapped[str | None] = mapped_column(Text)
    raw_data: Mapped[dict] = mapped_column(JSON, default=dict)

    identifiers: Mapped[list["AnimalIdentifier"]] = relationship(
        back_populates="animal", cascade="all, delete-orphan"
    )
    events: Mapped[list["AnimalEvent"]] = relationship(
        back_populates="animal", cascade="all, delete-orphan"
    )


class AnimalIdentifier(Base):
    __tablename__ = "animal_identifiers"
    __table_args__ = (
        Index("ix_animal_identifiers_kind_value", "kind", "value"),
        UniqueConstraint("animal_id", "kind", "value", name="uq_animal_identifier"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    animal_id: Mapped[str] = mapped_column(ForeignKey("animals.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(24))
    value: Mapped[str] = mapped_column(String(160))
    valid_from: Mapped[date | None] = mapped_column(Date)
    valid_to: Mapped[date | None] = mapped_column(Date)
    animal: Mapped[Animal] = relationship(back_populates="identifiers")


class AnimalEvent(Base):
    __tablename__ = "animal_events"
    __table_args__ = (
        Index("ix_animal_events_animal_date", "animal_id", "event_date"),
        UniqueConstraint("event_key", name="uq_animal_event_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    animal_id: Mapped[str] = mapped_column(ForeignKey("animals.id", ondelete="CASCADE"), index=True)
    event_date: Mapped[date] = mapped_column(Date, index=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)
    title: Mapped[str] = mapped_column(String(240))
    details: Mapped[str] = mapped_column(Text, default="")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    event_key: Mapped[str] = mapped_column(String(64))
    animal: Mapped[Animal] = relationship(back_populates="events")


class ImportHistory(Base):
    __tablename__ = "import_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    content_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    filename: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(24), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    stats: Mapped[dict] = mapped_column(JSON, default=dict)
