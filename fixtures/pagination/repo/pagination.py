def page(items: list[int], number: int, size: int) -> list[int]:
    start = (number - 1) * size
    stop = start + size
    if stop > len(items):
        stop = len(items) - 1
    return items[start:stop]
