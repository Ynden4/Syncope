"""Unit tests for shared sorting primitives (`syncope.domain.sorting`)."""

import pytest

from syncope.domain.sorting import SortOrder


class TestSortOrder:
    """`SortOrder` is the direction shared by every query filter."""

    @pytest.mark.parametrize(
        ("order", "expected"),
        [(SortOrder.ASCENDING, "ascending"), (SortOrder.DESCENDING, "descending")],
    )
    def test_values(self, order: SortOrder, expected: str) -> None:
        assert order.value == expected

    def test_has_exactly_two_members(self) -> None:
        assert set(SortOrder) == {SortOrder.ASCENDING, SortOrder.DESCENDING}

    def test_compares_with_plain_string(self) -> None:
        assert SortOrder.ASCENDING == "ascending"
        assert SortOrder.DESCENDING != "ascending"
