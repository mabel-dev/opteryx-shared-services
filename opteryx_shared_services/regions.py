"""Regions: where a workspace's tables are read and its results are kept.

A workspace's ``$properties`` document may name a region; one that names none is in
``DEFAULT_REGION``. This table is the one statement of what each region means, and
``refusal`` is the one rule: a service reads only its own region's data.

Design: worker.opteryx/docs/aws-outpost-design.md.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

DEFAULT_REGION = "gcp-us-east1"

# Where this service runs. Read from the environment only, never the shared
# configuration document, which services in every region read.
REGION_VARIABLE = "OPTERYX_REGION"


@dataclass(frozen=True)
class Region:
    """``interactive_pool`` and ``background_pool`` are the queues its workers claim from."""

    name: str
    interactive_pool: str
    background_pool: str
    odata_url: str


REGIONS = {
    region.name: region
    for region in (
        Region(DEFAULT_REGION, "interactive", "background", "https://odata.opteryx.app"),
        # One queue until something other than our own workspace uses it.
        Region(
            "aws-us-east-1",
            "aws-us-east-1",
            "aws-us-east-1",
            "https://odata.aws-us-east-1.opteryx.app",
        ),
    )
}


def get_region(name: Optional[str]) -> Region:
    """The region called ``name``; the default one for None. ValueError if there is none."""
    region = REGIONS.get(DEFAULT_REGION if name is None else name)
    if region is None:
        raise ValueError(f"unknown region {name!r}; known: {sorted(REGIONS)}")
    return region


def own_region() -> Region:
    """The region this service runs in."""
    return get_region(os.environ.get(REGION_VARIABLE))


def refusal(subject: str, region: Optional[str]) -> Optional[str]:
    """Why this service may not read ``subject``'s data, or None if it may.

    ``region`` is the one recorded on the workspace or job. One that does not exist is
    refused too: it is not this one, and nobody can say where it is.
    """
    ours = own_region()
    try:
        theirs = get_region(region)
    except ValueError:
        return f"{subject} is in {region!r}, which isn't a region"
    if theirs == ours:
        return None
    return (
        f"{subject} is in {theirs.name} and can't be read from {ours.name}. "
        f"Read it from {theirs.odata_url}"
    )
