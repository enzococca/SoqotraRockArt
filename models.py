"""
Database models for the Rock Art application.
"""
from datetime import datetime
from flask_sqlalchemy import SQLAlchemy
from flask_login import UserMixin
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from werkzeug.security import generate_password_hash, check_password_hash

db = SQLAlchemy()


ROLES = ('viewer', 'editor', 'admin')
ROLE_RANK = {'viewer': 1, 'editor': 2, 'admin': 3}


class User(UserMixin, db.Model):
    """User model for authentication + RBAC."""
    __tablename__ = 'users'

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False, index=True)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    is_active = db.Column(db.Boolean, default=True)
    role = db.Column(db.String(20), nullable=False, default='viewer')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_login_at = db.Column(db.DateTime)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    def has_role(self, min_role):
        """True if user has at least the requested role."""
        return ROLE_RANK.get(self.role, 0) >= ROLE_RANK.get(min_role, 99)

    @property
    def is_admin(self):
        return self.role == 'admin'

    @property
    def is_editor(self):
        return self.has_role('editor')

    def __repr__(self):
        return f'<User {self.username} ({self.role})>'


class AuditLog(db.Model):
    """Per-action audit trail for who did what."""
    __tablename__ = 'audit_log'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'), index=True)
    action = db.Column(db.String(64), nullable=False, index=True)
    entity_type = db.Column(db.String(32))
    entity_id = db.Column(db.Integer)
    details = db.Column(db.JSON)
    ip_address = db.Column(db.String(45))
    user_agent = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    user = db.relationship('User')


class RockArt(db.Model):
    """Rock art record model."""
    __tablename__ = 'rockart'

    id = db.Column(db.Integer, primary_key=True)
    site = db.Column(db.String(100), nullable=False, index=True)
    motif = db.Column(db.String(100), nullable=False, index=True)
    panel = db.Column(db.String(100))
    groups = db.Column(db.String(100))
    type = db.Column(db.String(100), index=True)
    date = db.Column(db.Date)
    description = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Geospatial data (optional)
    latitude = db.Column(db.Float)
    longitude = db.Column(db.Float)

    # Relationships
    images = db.relationship('Image', back_populates='record', cascade='all, delete-orphan')

    def __repr__(self):
        return f'<RockArt {self.site} - {self.motif}>'

    def to_dict(self):
        """Convert record to dictionary."""
        return {
            'id': self.id,
            'site': self.site,
            'motif': self.motif,
            'panel': self.panel,
            'groups': self.groups,
            'type': self.type,
            'date': self.date.isoformat() if self.date else None,
            'description': self.description,
            'latitude': self.latitude,
            'longitude': self.longitude,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
            'image_count': len(self.images)
        }


class Image(db.Model):
    """Image model for rock art photos."""
    __tablename__ = 'images'

    id = db.Column(db.Integer, primary_key=True)
    record_id = db.Column(db.Integer, db.ForeignKey('rockart.id'), nullable=False, index=True)
    image_path = db.Column(db.String(255), nullable=False)
    thumbnail_path = db.Column(db.String(255), nullable=False)
    original_filename = db.Column(db.String(255))
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow)

    # Relationships
    record = db.relationship('RockArt', back_populates='images')

    def __repr__(self):
        return f'<Image {self.original_filename}>'

    def to_dict(self):
        """Convert image to dictionary."""
        return {
            'id': self.id,
            'record_id': self.record_id,
            'image_path': self.image_path,
            'thumbnail_path': self.thumbnail_path,
            'original_filename': self.original_filename,
            'uploaded_at': self.uploaded_at.isoformat() if self.uploaded_at else None
        }


class TypeDescription(db.Model):
    """Type descriptions for rock art types."""
    __tablename__ = 'type_descriptions'

    id = db.Column(db.Integer, primary_key=True)
    type_name = db.Column(db.String(100), unique=True, nullable=False, index=True)
    description = db.Column(db.Text)

    def __repr__(self):
        return f'<TypeDescription {self.type_name}>'


class Tracing(db.Model):
    """Hand-traced overlay drawn on top of an existing image.

    Stores: high-res composite PNG + transparent overlay PNG + thumbnail on
    Dropbox; fabric.js JSON for re-editing; tags both at tracing level
    (global_tags) and per-region (region_tags is a denormalised flat list of
    the tags used inside `regions`, kept for fast GIN search).
    """
    __tablename__ = 'tracings'

    id = db.Column(db.Integer, primary_key=True)
    image_id = db.Column(db.Integer, db.ForeignKey('images.id', ondelete='CASCADE'))
    record_id = db.Column(db.Integer, db.ForeignKey('rockart.id', ondelete='CASCADE'),
                          nullable=False, index=True)
    composite_path = db.Column(db.String(255), nullable=False)   # original + overlay
    overlay_path = db.Column(db.String(255))                     # transparent overlay only
    thumbnail_path = db.Column(db.String(255), nullable=False)
    fabric_json = db.Column(JSONB)
    global_tags = db.Column(ARRAY(db.String), default=list)
    region_tags = db.Column(ARRAY(db.String), default=list)
    regions = db.Column(JSONB, default=list)                     # [{tag, type, bbox, color}]
    scale_pixels_per_cm = db.Column(db.Float)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.Integer, db.ForeignKey('users.id'))

    record = db.relationship('RockArt', backref=db.backref('tracings', cascade='all, delete-orphan'))
    image = db.relationship('Image')
    author = db.relationship('User')

    def to_dict(self):
        return {
            'id': self.id,
            'image_id': self.image_id,
            'record_id': self.record_id,
            'composite_path': self.composite_path,
            'thumbnail_path': self.thumbnail_path,
            'global_tags': self.global_tags or [],
            'region_tags': self.region_tags or [],
            'regions': self.regions or [],
            'scale_pixels_per_cm': self.scale_pixels_per_cm,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }


class TelegramUser(db.Model):
    """Authorized Telegram users for the field-capture bot."""
    __tablename__ = 'telegram_users'

    id = db.Column(db.Integer, primary_key=True)
    telegram_user_id = db.Column(db.BigInteger, unique=True, nullable=False, index=True)
    username = db.Column(db.String(64))
    first_name = db.Column(db.String(64))
    is_admin = db.Column(db.Boolean, default=False, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    invited_by = db.Column(db.BigInteger)  # telegram_user_id of inviter
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_seen_at = db.Column(db.DateTime)

    def __repr__(self):
        return f'<TelegramUser {self.telegram_user_id} {self.username or self.first_name or ""}>'
