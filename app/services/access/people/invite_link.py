"""The install link and the invite text (chunk 268): how a person is asked to add eSmart Eye.

Nobody installs the app for anyone (owner, 1 Dec 2026); people add it themselves from a link that
opens Teams' install dialog. Microsoft documents it as `https://teams.microsoft.com/l/app/<id>`,
which lets you "open an app installation dialog directly from your Teams client"; for an app in
the organisation's catalogue the id is the catalogue's App ID. The developer sends it to the first
admin by email (the script prints it); an admin sends it from People.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.teams_binding import TeamsTenantBinding
from app.services.teams.mirror_rows import email_domain

INSTALL_LINK = "https://teams.microsoft.com/l/app/{app_id}?tenantId={tenant_id}"
INVITE_TEXT = ("You're invited to eSmart Eye. Add it in Teams: {link} . When it opens, follow the "
               "two steps to pin it.")


def install_link(app_id: str, tenant_id: str) -> str:
    """The link that opens Teams' install dialog for the catalogue app, in the person's directory.

    >>> install_link("app-1", "t-1")
    'https://teams.microsoft.com/l/app/app-1?tenantId=t-1'
    """
    return INSTALL_LINK.format(app_id=app_id, tenant_id=tenant_id)


def invite_text(link: str) -> str:
    """The message a person receives: where to add eSmart Eye, and that it then asks for a pin.

    >>> invite_text("L")
    "You're invited to eSmart Eye. Add it in Teams: L . When it opens, follow the two steps to pin it."
    """
    return INVITE_TEXT.format(link=link)


async def link_for(db: AsyncSession, customer_code: str, email: str, *, app_id: str) -> str:
    """The install link for one person: the directory that owns their email domain, or the
    customer's only directory.

    ("jo@becsi.co.uk", two directories, one owns becsi.co.uk) -> its link ; (no directory owns it,
    several bound) -> ValueError
    """
    bindings = list((await db.execute(select(TeamsTenantBinding).where(
        TeamsTenantBinding.customer_code == customer_code,
        TeamsTenantBinding.enabled.is_(True)))).scalars())
    domain = email_domain(email)
    owners = [b for b in bindings if domain and domain in {d.lower() for d in (b.email_domains or [])}]
    chosen = owners if len(owners) == 1 else (bindings if len(bindings) == 1 else [])
    if not chosen:
        raise ValueError(f"no single Microsoft directory of {customer_code} owns {email}")
    return install_link(app_id, chosen[0].tenant_id)
