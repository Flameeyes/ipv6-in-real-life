# SPDX-FileCopyrightText: 2021 Diego Elio Pettenò
#
# SPDX-License-Identifier: 0BSD

import asyncio
import dataclasses
import datetime
import logging
import random
from collections.abc import Iterable, Sequence
from typing import Any

import aiodns
import pycares
import pycountry

from . import observability

_LOGGER = logging.getLogger(__name__)

# Number of attempts for a single DNS query, including the first one.
# Only timeouts are retried: any other error (NXDOMAIN, a missing record, ...)
# is definitive and fails straight away.
_MAX_QUERY_ATTEMPTS = 3

# Base and cap for the splayed retry delay, in seconds. Each retry waits a
# random time up to base * 2**attempt (capped), so hosts that time out
# together — for instance when a whole zone's nameservers stall — do not all
# retry in lockstep and hammer the resolver again at the same instant.
_RETRY_BASE_DELAY = 1.0
_RETRY_MAX_DELAY = 8.0


async def _query_with_retries(
    resolver: aiodns.DNSResolver, hostname: str, record_type: str
) -> list[aiodns.QueryResult]:
    """Resolve one record, retrying timeouts with a splayed backoff.

    Recursive resolvers occasionally take longer than c-ares' own timeout
    to answer — e.g. when an authoritative server stalls on a cold
    delegation walk — even though the record exists. Retrying a couple of
    times a little later usually succeeds, and the randomised delay keeps
    simultaneous retries from bunching up again.
    """
    last_error: aiodns.error.DNSError | None = None
    for attempt in range(_MAX_QUERY_ATTEMPTS):
        try:
            return await resolver.query(hostname, record_type)
        except aiodns.error.DNSError as e:
            code, *_ = e.args
            if pycares.errno.errorcode[code] != "ARES_ETIMEOUT":
                raise
            last_error = e
            if attempt + 1 < _MAX_QUERY_ATTEMPTS:
                delay = random.uniform(
                    0, min(_RETRY_MAX_DELAY, _RETRY_BASE_DELAY * 2**attempt)
                )
                _LOGGER.debug(
                    "%s %s query timed out (attempt %d/%d), retrying in %.2fs",
                    hostname,
                    record_type,
                    attempt + 1,
                    _MAX_QUERY_ATTEMPTS,
                    delay,
                )
                await asyncio.sleep(delay)
    assert last_error is not None
    raise last_error


@dataclasses.dataclass
class ResolutionFailure:
    hostname: str
    record_type: str
    error: str


@dataclasses.dataclass
class Host:
    name: str
    has_ipv4_address: bool | None = None
    has_ipv6_address: bool | None = None
    resolution_failures: list[ResolutionFailure] = dataclasses.field(
        default_factory=list
    )

    async def resolve(self, resolver: aiodns.DNSResolver) -> None:
        try:
            await _query_with_retries(resolver, self.name, "A")
            self.has_ipv4_address = True
        except aiodns.error.DNSError as e:
            _LOGGER.warning(
                "%s IPv4 DNS record not found either", self.name, exc_info=True
            )
            code, *_ = e.args
            observability.Metrics.get().count_ipv4_resolution_failure(e)
            self.has_ipv4_address = False
            self.resolution_failures.append(
                ResolutionFailure(self.name, "A", pycares.errno.errorcode[code])
            )
        else:
            observability.Metrics.get().count_ipv4_resolution_success()

        try:
            all_results = await _query_with_retries(resolver, self.name, "AAAA")
            _LOGGER.debug(f"{self.name} resolved to {all_results!r}")
        except aiodns.error.DNSError as e:
            self.has_ipv6_address = False

            # The host has no IPv6 address at this point, but we want to
            # log if the error is anything that does not point at a missing
            # IPv6 host at all.
            code, *_ = e.args
            if pycares.errno.errorcode[code] != "ARES_ENODATA":
                _LOGGER.warning("%s IPv6 DNS record failed", self.name, exc_info=True)
                observability.Metrics.get().count_ipv6_resolution_failure(e)
                self.resolution_failures.append(
                    ResolutionFailure(self.name, "AAAA", pycares.errno.errorcode[code])
                )
        else:
            observability.Metrics.get().count_ipv6_resolution_success()
            valid_ipv6 = [
                result.host
                for result in all_results
                if not result.host.startswith("::ffff:")
            ]
            self.has_ipv6_address = bool(valid_ipv6)


@dataclasses.dataclass
class Entity:
    country: str
    category: str
    name: str
    main_host: Host
    additional_hosts: Sequence[Host]
    ipv6_ready: bool | None = None

    @classmethod
    def from_input(cls, input_entity: dict[str, Any]) -> "Entity":
        main_host = Host(input_entity["main_host"])

        return cls(
            input_entity["country"],
            input_entity["category"],
            input_entity.get("name", main_host.name),
            main_host,
            tuple(Host(host) for host in input_entity.get("additional_hosts", [])),
        )

    async def resolve(self, resolver: aiodns.DNSResolver) -> None:
        await self.main_host.resolve(resolver)
        await asyncio.gather(
            *(host.resolve(resolver) for host in self.additional_hosts)
        )

        self.ipv6_ready = self.main_host.has_ipv6_address and all(
            host.has_ipv6_address for host in self.additional_hosts
        )


@dataclasses.dataclass
class Category:
    category: str
    entities: list[Entity] = dataclasses.field(default_factory=list)

    def register(self, entity: Entity):
        self.entities.append(entity)

    @property
    def ready_count(self) -> int:
        return sum(1 for entity in self.entities if entity.ipv6_ready)

    @property
    def total_count(self) -> int:
        return len(self.entities)

    @property
    def ready_percentage(self) -> str:
        ready_ratio = self.ready_count / self.total_count
        return f"{ready_ratio:.0%}"


@dataclasses.dataclass
class CountryData:
    country_code: str
    categories: dict[str, Category] = dataclasses.field(default_factory=dict)

    @property
    def country_name(self):
        if self.country_code == "xx":
            return "Validation Test"

        return pycountry.countries.get(alpha_2=self.country_code).name

    def register(self, entity: Entity) -> None:
        if entity.category not in self.categories:
            self.categories[entity.category] = Category(entity.category)
        self.categories[entity.category].register(entity)


@dataclasses.dataclass
class Source:
    countries_data: dict[str, CountryData] = dataclasses.field(default_factory=dict)
    last_resolved: datetime.datetime = datetime.datetime.min

    def extend_from_input(self, input_entities: Iterable[dict[str, Any]]) -> None:
        for input_entity in input_entities:
            entity = Entity.from_input(input_entity)
            if entity.country not in self.countries_data:
                self.countries_data[entity.country] = CountryData(entity.country)

            self.countries_data[entity.country].register(entity)

    @property
    def resolution_failures(self) -> list[ResolutionFailure]:
        return [
            failure
            for country in self.countries_data.values()
            for category in country.categories.values()
            for entity in category.entities
            for host in [entity.main_host, *entity.additional_hosts]
            for failure in host.resolution_failures
        ]

    async def resolve_all(self, resolver: aiodns.DNSResolver) -> None:
        await asyncio.gather(
            *(
                entity.resolve(resolver)
                for country in self.countries_data.values()
                for category in country.categories.values()
                for entity in category.entities
            )
        )

        self.last_resolved = datetime.datetime.now()
