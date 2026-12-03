"""Singleton, editable settings shared by the web and worker processes."""

from sqlalchemy import CheckConstraint

from webapp.extensions import db


class SiteSettings(db.Model):
    __bind_key__ = 'main'
    __tablename__ = 'site_settings'
    __table_args__ = (CheckConstraint('id = 1', name='ck_site_settings_singleton'),)

    id = db.Column(db.Integer, primary_key=True)
    proxy_firstcycling_enabled = db.Column(db.Boolean, nullable=False, default=False)
    proxy_firstcycling_url = db.Column(db.String(2048), nullable=True)
    proxy_firstcycling_token = db.Column(db.Text, nullable=True)
