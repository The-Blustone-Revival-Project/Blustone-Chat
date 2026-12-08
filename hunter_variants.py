"""Identity links for gameplay cards and the joint Lily & Lyla card."""

VARIANTS = {
    "C026": "C004", "C034": "C024", "C038": "C021", "C059": "C001",
    "C060": "C013", "C078": "C065", "C082": "C066", "C085": "C070",
    "C086": "C056", "C087": "C067", "C088": "C046", "C091": "C071",
    "C093": "C075", "C094": "C074", "C095": "C079", "C098": "C068",
}
JOINT_PORTRAITS = {"C047": "C097", "C097": "C047"}


def identity_cards(cid):
    primary = VARIANTS.get(cid, cid)
    return (primary, *(variant for variant, base in VARIANTS.items() if base == primary))


def portrait_cards(cid):
    cards = identity_cards(cid)
    return (*cards, JOINT_PORTRAITS[cid]) if cid in JOINT_PORTRAITS else cards


def lyla_knowledge(entries):
    """Use explicit Lyla or joint observations, excluding Lily-led facts."""
    return (entry for entry in entries if entry["fact"].startswith((
        "Lyla ", "Lily and Lyla ", "Lyla and Lily ", "Both twins ", "The twins ", "Each twin ",
    )))
