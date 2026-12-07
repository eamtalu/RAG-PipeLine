"""The data an answer may use: the asker's customer, sites and data categories (step 45).

One door for the agent's data tools. A `DataScope` is built from a person's access record, and
`limit_session` makes a database session add that scope to every select of a classified table,
wherever the query is built. Features depend on this package; it depends only on access control
and the persistence layer.
"""

from app.services.scoped_data.registry import UnclassifiedTable, closed_tables
from app.services.scoped_data.places import (NO_COMPANY, NOT_ENABLED, SEVERAL_COMPANIES, can_read, company_for,
                                               narrow, scope_for, sites_scope, space_scope)
from app.services.scoped_data.narrowing import (OUTSIDE_YOUR_SITES, ScopeNarrowing, SelectedSiteNarrowing,
                                                SitesNarrowing, apply_narrowings)
from app.services.scoped_data.scope import DataScope, Place
from app.services.scoped_data.session import (closed_note, company_of, is_limited, is_site_limited,
                                              limit_session, open_session, scope_of, tables_read)

__all__ = ["DataScope", "Place", "ScopeNarrowing", "SelectedSiteNarrowing", "SitesNarrowing", "UnclassifiedTable",
           "apply_narrowings", "can_read", "closed_note", "closed_tables", "company_for", "company_of",
           "is_limited", "is_site_limited", "limit_session", "narrow", "open_session", "scope_for", "scope_of",
           "sites_scope", "space_scope", "tables_read", "NO_COMPANY", "NOT_ENABLED", "OUTSIDE_YOUR_SITES",
           "SEVERAL_COMPANIES"]
