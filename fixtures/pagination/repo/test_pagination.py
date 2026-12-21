from pagination import page


def test_partial_page():
    assert page(list(range(1, 12)), 3, 5) == [11], "PARTIAL_PAGE"


def test_empty():
    assert page([], 1, 5) == []


def test_exact_multiple():
    assert page(list(range(6)), 2, 3) == [3, 4, 5]
