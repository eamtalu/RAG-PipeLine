"""Whether a lookup or a settlement may be declared for one log space (chunk 305).

The pure rules live with each model (`lookup.validate`, `settle.validate`); what they cannot know is
which attributes this space approved for capture and which lookups it declares. These checks add
that, so the analytics API and the copy of a live space's rules into its test space refuse exactly
the same declarations. Used by app/api/v1/analytics.py and app/services/test_mode/rules.py.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.analytics import capture, contract, lookup_store
from app.services.analytics import lookup as lookup_model
from app.services.analytics import settle as settle_model


async def lookup_problems(db: AsyncSession, customer_code: str, declared: lookup_model.Lookup) -> list[str]:
    """Every reason this space cannot declare the lookup; empty when it can.

    (pick line naming ReportingNumber, approved here) -> [] ; (a field never approved) -> ["... approved ..."]
    """
    known = await capture.approved_attributes(db, customer_code)
    return list(lookup_model.validate(declared, fact_fields=contract.FACT_FIELDS, known_attributes=known))


async def settlement_problems(db: AsyncSession, customer_code: str,
                              declared: settle_model.Settlement) -> list[str]:
    """Every reason this space cannot declare the settlement; empty when it can.

    (pick_release over approved fields) -> [] ; (a value from an undeclared lookup) -> ["... not declared"]
    """
    # Step 1: The pure rules first, so a malformed declaration is named before the space is asked
    problems = list(settle_model.validate(declared))
    known = await capture.approved_attributes(db, customer_code)
    named = list(declared.key) + list(declared.carry) + [
        v.field for v in declared.values if v.field and v.rule is not settle_model.Rule.lookup]
    named += [m for v in declared.values for m in v.match]
    value_names = {v.name for v in declared.values}
    named += [v.left for v in declared.values
              if v.rule is settle_model.Rule.lookup and v.left and v.left not in value_names]
    # Step 2: A value read from a lookup needs that lookup and attribute declared here, otherwise
    # every settled row would carry an empty value
    lookups = await lookup_store.load(db, customer_code, enabled_only=False)
    for v in declared.values:
        if v.rule is settle_model.Rule.lookup and v.field and v.field.startswith(settle_model.LOOKUP_PREFIX):
            lookup_name, _dot, attribute = v.field[len(settle_model.LOOKUP_PREFIX):].partition(".")
            declared_lookup = lookups.get(lookup_name)
            if declared_lookup is None:
                problems.append(f"{v.field!r} names lookup {lookup_name!r}, which is not declared")
            elif declared_lookup.attribute(attribute) is None:
                problems.append(f"lookup {lookup_name!r} declares no attribute {attribute!r}")
    # Step 3: Every field named must be one the facts can hold in this space, otherwise it settles
    # to nothing without a word
    for field in named:
        if contract.is_attr_path(field) and contract.attr_key(field) not in known:
            problems.append(f"{field!r} is not an approved attribute: tick it in fact composition first")
        elif not contract.is_attr_path(field) and field not in contract.FACT_FIELDS \
                and field not in ("event_time", "business_date"):
            problems.append(f"{field!r} is not a field on the fact row")
    return problems
