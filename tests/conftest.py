import pytest

from analytics_agent.access.scope import AccessScope

SOURCE_DATASET = "bigquery-public-data.thelook_ecommerce"


@pytest.fixture
def manager_scope() -> AccessScope:
    return AccessScope(
        user_id="apparel_manager",
        display_name="Apparel brand manager",
        brands=frozenset({"Calvin Klein", "Levi's"}),
    )


@pytest.fixture
def ceo_scope() -> AccessScope:
    return AccessScope(user_id="ceo", display_name="CEO", brands=None)
