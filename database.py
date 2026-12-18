# DMRX ALERT | database.py | v42 · 18 Dec 2026 · 06:34 PM IST
import os
from datetime import datetime, timezone
from sqlalchemy import (
    create_engine,
    Column,
    Integer,
    BigInteger,
    String,
    Boolean,
    DateTime,
    Text,
    ForeignKey,
    Index,
    UniqueConstraint,
    inspect as sa_inspect,
    text as sa_text,
)
from sqlalchemy.orm import declarative_base, sessionmaker, relationship

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./ajiopulse_bot.db")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
if DATABASE_URL.startswith("sqlite"):
    engine = create_engine(DATABASE_URL, connect_args=connect_args, pool_pre_ping=True)
else:
    engine = create_engine(
        DATABASE_URL,
        connect_args=connect_args,
        pool_pre_ping=True,
        pool_recycle=240,
        pool_size=5,
        max_overflow=10,
        pool_timeout=30,
    )
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def utcnow():
    return datetime.now(timezone.utc)


class Product(Base):
    __tablename__ = "products"

    id = Column(Integer, primary_key=True, index=True)
    sku = Column(String(128), unique=True, index=True, nullable=False)
    platform = Column(String(32), default="ajio", index=True)
    url = Column(Text, nullable=False)
    brand = Column(String(200), default="Ajio")
    title = Column(String(500), nullable=False)
    image_url = Column(Text, default="")
    images_json = Column(Text, default="[]")
    mrp = Column(Integer, default=0)
    current_price = Column(Integer, default=0)
    all_time_low = Column(Integer, default=0)
    all_time_high = Column(Integer, default=0)
    avg_price = Column(Integer, default=0)
    discount_pct = Column(Integer, default=0)
    coupons_json = Column(Text, default="[]")
    sizes_json = Column(Text, default="[]")
    color = Column(String(120), default="")
    colors_json = Column(Text, default="[]")
    delivery_fee = Column(Integer, default=0)
    platform_fee = Column(Integer, default=23)
    final_payable = Column(Integer, default=0)
    best_coupon_code = Column(String(100), default="")
    best_coupon_savings = Column(Integer, default=0)
    pre_sale_hike = Column(Boolean, default=False)
    consecutive_errors = Column(Integer, default=0)
    last_error = Column(String(240), default="")
    circuit_open_until = Column(DateTime(timezone=True), nullable=True)
    circuit_paused = Column(Boolean, default=False)
    last_loot_posted_at = Column(DateTime(timezone=True), nullable=True)
    last_loot_price = Column(Integer, default=0)
    last_checked_at = Column(DateTime(timezone=True), default=utcnow)
    created_at = Column(DateTime(timezone=True), default=utcnow)

    snapshots = relationship("PriceSnapshot", back_populates="product", cascade="all, delete-orphan")
    watchers = relationship("UserWatch", back_populates="product", cascade="all, delete-orphan")
    alerts = relationship("Alert", back_populates="product", cascade="all, delete-orphan")


class UserWatch(Base):
    __tablename__ = "user_watches"
    __table_args__ = (UniqueConstraint("chat_id", "product_id", name="uq_chat_product"),)

    id = Column(Integer, primary_key=True, index=True)
    chat_id = Column(BigInteger, index=True, nullable=False)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="CASCADE"), nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow)

    product = relationship("Product", back_populates="watchers")


class PriceSnapshot(Base):
    __tablename__ = "price_snapshots"
    __table_args__ = (Index("ix_snap_prod_rec", "product_id", "recorded_at"),)

    id = Column(Integer, primary_key=True, index=True)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="CASCADE"), index=True, nullable=False)
    selling_price = Column(Integer, nullable=False)
    mrp = Column(Integer, default=0)
    final_payable = Column(Integer, default=0)
    best_coupon_code = Column(String(100), default="")
    best_coupon_savings = Column(Integer, default=0)
    in_stock_sizes = Column(Text, default="[]")
    recorded_at = Column(DateTime(timezone=True), default=utcnow, index=True)

    product = relationship("Product", back_populates="snapshots")


class Alert(Base):
    __tablename__ = "alerts"
    __table_args__ = (Index("ix_alert_active_prod", "is_active", "product_id"),)

    id = Column(Integer, primary_key=True, index=True)
    chat_id = Column(BigInteger, index=True, nullable=False)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="CASCADE"), index=True, nullable=False)
    alert_type = Column(String(32), nullable=False)
    target_price = Column(Integer, nullable=True)  # 0 or None = Any price (notify on stock/restock)
    target_size = Column(String(64), nullable=True)  # "ALL" or specific size
    check_interval_min = Column(Integer, default=5)
    is_active = Column(Boolean, default=True)
    coupon_alert = Column(Boolean, default=False)
    coupon_remove_alert = Column(Boolean, default=False)
    last_seen_coupon = Column(String(100), default="")
    last_seen_coupon_savings = Column(Integer, default=0)
    last_triggered_at = Column(DateTime(timezone=True), nullable=True)
    snoozed_until = Column(DateTime(timezone=True), nullable=True)
    last_alerted_price = Column(Integer, nullable=True)
    last_alerted_payable = Column(Integer, nullable=True)
    last_alerted_coupon = Column(String(100), default="")
    last_seen_in_stock = Column(Boolean, default=False)
    created_at = Column(DateTime(timezone=True), default=utcnow)

    product = relationship("Product", back_populates="alerts")


class BotSetting(Base):
    __tablename__ = "bot_settings"

    key = Column(String(100), primary_key=True)
    value = Column(Text, nullable=False)




class BotUser(Base):
    __tablename__ = "bot_users"

    chat_id = Column(BigInteger, primary_key=True, index=True)
    username = Column(String(120), default="")
    full_name = Column(String(200), default="")
    status = Column(String(20), default="pending", index=True)  # allowed, pending, blocked
    daily_credit_limit = Column(Integer, default=100)            # 0 = unlimited
    credits_used_today = Column(Integer, default=0)
    credits_used_total = Column(Integer, default=0)
    credits_reset_date = Column(String(16), default="")
    created_at = Column(DateTime(timezone=True), default=utcnow)
    last_active_at = Column(DateTime(timezone=True), default=utcnow)


class ActivityLog(Base):
    __tablename__ = "activity_logs"

    id = Column(Integer, primary_key=True, index=True)
    event_type = Column(String(32), index=True, nullable=False)  # TRACK, AUTO_CHECK, REFRESH, SCREENSHOT, ALERT_HIT, ALERT_SAVE, BOOT, ERROR
    status = Column(String(16), index=True, default="OK")        # OK, OOS, ALERT, ERR, INFO
    site_url = Column(Text, default="")
    product_title = Column(String(250), default="")
    details = Column(Text, default="")
    chat_id = Column(BigInteger, index=True, nullable=True)
    credits_used = Column(Integer, default=0)
    created_at = Column(DateTime(timezone=True), default=utcnow, index=True)


def _auto_migrate_columns():
    """Safely adds new columns on existing SQLite/Postgres databases without losing data."""
    try:
        insp = sa_inspect(engine)
        tables = set(insp.get_table_names())
        is_pg = engine.dialect.name == "postgresql"
        ts_type = "TIMESTAMPTZ" if is_pg else "DATETIME"
        bool_false = "FALSE" if is_pg else "0"

        if "alerts" in tables:
            cols = {c["name"] for c in insp.get_columns("alerts")}
            alert_migrations = [
                ("check_interval_min", "INTEGER DEFAULT 5"),
                ("snoozed_until", f"{ts_type} NULL"),
                ("last_alerted_price", "INTEGER NULL"),
                ("last_alerted_payable", "INTEGER NULL"),
                ("last_alerted_coupon", "VARCHAR(100) DEFAULT ''"),
                ("last_seen_in_stock", f"BOOLEAN DEFAULT {bool_false}"),
                ("coupon_alert", f"BOOLEAN DEFAULT {bool_false}"),
                ("coupon_remove_alert", f"BOOLEAN DEFAULT {bool_false}"),
                ("last_seen_coupon", "VARCHAR(100) DEFAULT ''"),
                ("last_seen_coupon_savings", "INTEGER DEFAULT 0"),
            ]
            with engine.begin() as conn:
                for col_name, col_ddl in alert_migrations:
                    if col_name not in cols:
                        conn.execute(sa_text(f"ALTER TABLE alerts ADD COLUMN {col_name} {col_ddl}"))

        if "price_snapshots" in tables:
            scols = {c["name"] for c in insp.get_columns("price_snapshots")}
            with engine.begin() as conn:
                if "best_coupon_savings" not in scols:
                    conn.execute(sa_text("ALTER TABLE price_snapshots ADD COLUMN best_coupon_savings INTEGER DEFAULT 0"))

        if "products" in tables:
            pcols = {c["name"] for c in insp.get_columns("products")}
            product_migrations = [
                ("color", "VARCHAR(120) DEFAULT ''"),
                ("colors_json", "TEXT DEFAULT '[]'"),
                ("images_json", "TEXT DEFAULT '[]'"),
                ("platform", "VARCHAR(32) DEFAULT 'ajio'"),
                ("consecutive_errors", "INTEGER DEFAULT 0"),
                ("last_error", "VARCHAR(240) DEFAULT ''"),
                ("circuit_open_until", f"{ts_type} NULL"),
                ("circuit_paused", f"BOOLEAN DEFAULT {bool_false}"),
                ("last_loot_posted_at", f"{ts_type} NULL"),
                ("last_loot_price", "INTEGER DEFAULT 0"),
            ]
            with engine.begin() as conn:
                for col_name, col_ddl in product_migrations:
                    if col_name not in pcols:
                        conn.execute(sa_text(f"ALTER TABLE products ADD COLUMN {col_name} {col_ddl}"))

        if "activity_logs" in tables:
            acols = {c["name"] for c in insp.get_columns("activity_logs")}
            if "chat_id" not in acols:
                chat_ddl = "BIGINT NULL" if is_pg else "INTEGER NULL"
                with engine.begin() as conn:
                    conn.execute(sa_text(f"ALTER TABLE activity_logs ADD COLUMN chat_id {chat_ddl}"))
                    try:
                        conn.execute(sa_text("CREATE INDEX IF NOT EXISTS ix_activity_logs_chat_id ON activity_logs (chat_id)"))
                    except Exception:
                        pass
    except Exception:
        pass


def init_db():
    Base.metadata.create_all(bind=engine)
    _auto_migrate_columns()


def get_setting_str(db, key: str, default: str = "") -> str:
    row = db.query(BotSetting).filter(BotSetting.key == key).first()
    if row and row.value is not None:
        return str(row.value).strip()
    return default


def get_setting_int(db, key: str, default: int) -> int:
    val = get_setting_str(db, key, "")
    if val:
        try:
            return int(val)
        except Exception:
            pass
    return default


def set_setting(db, key: str, value: str) -> None:
    row = db.query(BotSetting).filter(BotSetting.key == key).first()
    if row:
        row.value = str(value).strip()
    else:
        db.add(BotSetting(key=key, value=str(value).strip()))
    db.commit()


_LOG_PRUNE_COUNTER = 0


def add_activity_log(
    db,
    event_type: str,
    status: str = "OK",
    site_url: str = "",
    product_title: str = "",
    details: str = "",
    credits_used: int = 0,
    max_rows: int = 2000,
    chat_id: int = None,
) -> None:
    """Persists a bot activity log entry (auto-pruned periodically to latest max_rows)."""
    global _LOG_PRUNE_COUNTER
    own_session = db is None
    sess = SessionLocal() if own_session else db
    try:
        sess.add(
            ActivityLog(
                event_type=(event_type or "INFO")[:32],
                status=(status or "OK")[:16],
                site_url=(site_url or "")[:400],
                product_title=(product_title or "")[:240],
                details=(details or "")[:400],
                chat_id=(int(chat_id) if chat_id else None),
                credits_used=max(0, int(credits_used or 0)),
                created_at=utcnow(),
            )
        )
        sess.commit()
        _LOG_PRUNE_COUNTER += 1
        if _LOG_PRUNE_COUNTER % 25 == 0:
            total = sess.query(ActivityLog).count()
            if total > max_rows:
                cutoff_row = (
                    sess.query(ActivityLog.id)
                    .order_by(ActivityLog.id.desc())
                    .offset(max_rows)
                    .first()
                )
                if cutoff_row:
                    sess.query(ActivityLog).filter(ActivityLog.id <= cutoff_row[0]).delete()
                    sess.commit()
    except Exception:
        try:
            sess.rollback()
        except Exception:
            pass
    finally:
        if own_session:
            sess.close()


def clear_activity_logs(db) -> int:
    count = db.query(ActivityLog).delete()
    db.commit()
    return count


def get_or_create_bot_user(
    db,
    chat_id: int,
    username: str = "",
    full_name: str = "",
    is_admin: bool = False,
    default_limit: int = 100,
):
    """Fetches or creates a BotUser row; auto-allows admin and refreshes profile info."""
    u = db.query(BotUser).filter(BotUser.chat_id == chat_id).first()
    now = utcnow()
    if not u:
        u = BotUser(
            chat_id=chat_id,
            username=(username or "")[:120],
            full_name=(full_name or "")[:200],
            status="allowed" if is_admin else "pending",
            daily_credit_limit=0 if is_admin else max(0, int(default_limit)),
            credits_used_today=0,
            credits_used_total=0,
            credits_reset_date="",
            created_at=now,
            last_active_at=now,
        )
        db.add(u)
        db.commit()
        db.refresh(u)
        return u, True
    changed = False
    if username and u.username != username[:120]:
        u.username = username[:120]
        changed = True
    if full_name and u.full_name != full_name[:200]:
        u.full_name = full_name[:200]
        changed = True
    if is_admin and u.status != "allowed":
        u.status = "allowed"
        changed = True
    u.last_active_at = now
    if changed:
        db.commit()
    else:
        try:
            db.commit()
        except Exception:
            db.rollback()
    return u, False


def _sync_user_daily_reset(u: BotUser, ist_today: str) -> bool:
    if u.credits_reset_date != ist_today:
        u.credits_used_today = 0
        u.credits_reset_date = ist_today
        return True
    return False


def check_user_credit_limit(db, chat_id: int, is_admin: bool, ist_today: str):
    """Returns (allowed: bool, used_today: int, daily_limit: int). Admin is always allowed."""
    if is_admin or not chat_id:
        return True, 0, 0
    u = db.query(BotUser).filter(BotUser.chat_id == chat_id).first()
    if not u:
        return True, 0, 100
    if _sync_user_daily_reset(u, ist_today):
        db.commit()
    lim = int(u.daily_credit_limit or 0)
    used = int(u.credits_used_today or 0)
    if lim > 0 and used >= lim:
        return False, used, lim
    return True, used, lim


def record_user_credits(db, chat_id: int, credits_used: int, ist_today: str) -> None:
    """Adds ScraperAPI credits spent to the user's daily and lifetime counters."""
    if not chat_id or credits_used <= 0:
        return
    try:
        u = db.query(BotUser).filter(BotUser.chat_id == chat_id).first()
        if not u:
            u = BotUser(
                chat_id=chat_id,
                status="allowed",
                credits_used_today=0,
                credits_used_total=0,
                credits_reset_date=ist_today,
                created_at=utcnow(),
                last_active_at=utcnow(),
            )
            db.add(u)
        _sync_user_daily_reset(u, ist_today)
        u.credits_used_today = int(u.credits_used_today or 0) + int(credits_used)
        u.credits_used_total = int(u.credits_used_total or 0) + int(credits_used)
        u.last_active_at = utcnow()
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
