"""Declarative mapping shared by the Bot repositories."""
from sqlalchemy.orm import DeclarativeBase, MappedAsDataclass


class Base(MappedAsDataclass, DeclarativeBase, kw_only=True, eq=False):
    pass
