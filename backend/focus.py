"""SQL filters for the optional spoken and young theatre view."""

from sqlalchemy import false
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col, select

from backend.models import (
    Organization,
    Person,
    Production,
    ProductionMembership,
    ProductionTag,
    ProductionText,
    TagStatus,
    Text,
    TextContribution,
)


def production_filter() -> ColumnElement[bool]:
    """Include the selected forms and young audiences, excluding opera."""
    published = select(ProductionTag.production_id).where(
        ProductionTag.status == TagStatus.PUBLISHED,
        col(ProductionTag.tag_code).in_(["form.schauspiel", "form.performance", "audience.jung"]),
    )
    opera = select(ProductionTag.production_id).where(
        ProductionTag.status == TagStatus.PUBLISHED, ProductionTag.tag_code == "form.oper"
    )
    return col(Production.id).in_(published) & col(Production.id).not_in(opera)


def entity_filter(model: type) -> ColumnElement[bool]:
    """Restrict entities to those linked to a matching production."""
    if model is Production:
        return production_filter()
    productions = select(Production.id).where(production_filter())
    if model is Organization:
        return col(Organization.id).in_(select(Production.organization_id).where(col(Production.id).in_(productions)))
    if model is Text:
        return col(Text.id).in_(
            select(ProductionText.text_id).where(col(ProductionText.production_id).in_(productions))
        )
    if model is Person:
        linked = (
            select(ProductionMembership.person_id)
            .where(col(ProductionMembership.production_id).in_(productions))
            .union(
                select(TextContribution.person_id)
                .join(ProductionText, col(ProductionText.text_id) == col(TextContribution.text_id))
                .where(col(ProductionText.production_id).in_(productions))
            )
        )
        return col(Person.id).in_(linked)
    return false()
