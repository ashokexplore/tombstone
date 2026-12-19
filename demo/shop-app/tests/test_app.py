"""Unit tests (the scanner classifies references here as 'test', not runtime use)."""


def test_import_fixture_name():
    # fixture used once during the 2023 data import; still mentioned here
    assert "tmp_import_batch".startswith("tmp_")
