"""Divide the suite between runners."""

import pytest


def pytest_addoption(parser):
    parser.addoption("--shard", help="Run one part of the suite, such as 2/3.")


def shard_items(items: list, shard: str) -> list:
    index, count = (int(part) for part in shard.split("/"))
    if not 1 <= index <= count:
        raise pytest.UsageError(
            f"--shard {shard} is outside 1/{count} to {count}/{count}"
        )
    # Slow tests sit next to each other in the same files. Dealing tests out in
    # turn spreads them evenly without a list of timings to maintain.
    return items[index - 1 :: count]


def pytest_collection_modifyitems(config, items):
    shard = config.getoption("--shard")
    if shard is None:
        return
    selected = shard_items(items, shard)
    kept = set(selected)
    config.hook.pytest_deselected(items=[item for item in items if item not in kept])
    items[:] = selected
