from sqlalchemy import BigInteger, Boolean, Date, SmallInteger, String, TIMESTAMP, Column
from sqlalchemy.orm import DeclarativeBase

from timeutils import utc_now


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = 'user'

    # Numeric Telegram user id: unlike the username it never changes.
    id = Column(BigInteger, primary_key=True, autoincrement=False)
    username = Column(String, nullable=True)
    registered_at = Column(TIMESTAMP, default=utc_now)
    email = Column(String, nullable=True, unique=True)
    locale = Column(String, nullable=True)
    # Main currency of this user (ISO code); NULL means BASE_CURRENCY from the environment.
    currency = Column(String(3), nullable=True)
    payday = Column(SmallInteger, nullable=True)
    payday_digest = Column(Boolean, nullable=False, default=False, server_default='false')
    payday_sent_on = Column(Date, nullable=True)
    payday_card = Column(String(4), nullable=True)  # NULL selects the accounting balance
