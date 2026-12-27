"""Durable, installation-wide reservations for retained Virtman generations."""

from contextlib import asynccontextmanager

from sqlalchemy import select

from machines.backends.errors import ManagedError
from machines.config import settings
from machines.models.template import TemplateLifecycleState
from machines.utils.instances import instance_lock


RESOURCE_FIELDS = ("vcpus", "memory_mib", "root_disk_gib")


def record_resources(generation, cfg):
    """Caller verified cfg's digest against the generation being adopted."""
    resources = {name: cfg[name] for name in RESOURCE_FIELDS}
    if "resources" in generation and generation["resources"] != resources:
        raise ManagedError("quota_unverified")
    generation["resources"] = resources


def _generations(data):
    try:
        state = data.get("virtman") if data is not None else None
        if state is None:
            return []
        generations = [state["generation"]] if state["generation"] is not None else []
        if "replacement" in state:
            generations.append(state["replacement"]["candidate"])
        if any(not isinstance(g, dict) or not g.get("uuid") or not g.get("config") for g in generations):
            raise ValueError
        return generations
    except (TypeError, ValueError, AttributeError, KeyError):
        raise ManagedError("quota_unverified") from None


def _charge(generations, name):
    # A replacement retires its predecessor before using the new reservation.
    # Until that succeeds retain the larger amount for each dimension.
    amounts = []
    for generation in generations:
        sizes = generation.get("resources")
        amount = sizes.get(name) if isinstance(sizes, dict) else None
        if type(amount) is not int or amount <= 0:
            raise ManagedError("quota_unverified")
        amounts.append(amount)
    return max(amounts, default=0)


async def _check(session, row, proposed, limits):
    prior = _generations(row.data)
    if any(g["uuid"] == proposed["uuid"] and g["config"] == proposed["config"] for g in prior):
        # Retry of a persisted replacement, even if limits have since fallen.
        return

    # Unchanged and shrinking dimensions cannot worsen an existing overage.
    requested = proposed["resources"]
    increases = {k: limit for k, limit in limits.items() if limit and requested[k] > _charge(prior, k)}
    if prior and not increases:
        return
    environment_limit = settings.virtman_max_environments
    user_limit = settings.virtman_max_environments_per_user if row.context_id.startswith("user:") else 0
    total = local = 1
    sizes = {k: requested[k] for k in increases}
    query = select(TemplateLifecycleState.context_id, TemplateLifecycleState.data).where(
        TemplateLifecycleState.id != row.id
    )
    for context_id, data in await session.execute(query):
        occupied = _generations(data)
        if occupied:
            total += 1
            local += int(context_id == row.context_id)
            for k in increases:
                sizes[k] += _charge(occupied, k)
    if not prior and environment_limit and total > environment_limit:
        raise ManagedError("quota_exceeded", "Installation environment limit reached")
    if not prior and user_limit and local > user_limit:
        raise ManagedError("quota_exceeded", "User environment limit reached")
    for name, limit in increases.items():
        if sizes[name] > limit:
            raise ManagedError("quota_exceeded", f"Installation reservation limit reached for {name}")


@asynccontextmanager
async def admission(sessions, key, generation):
    """Hold the shared admission lock from accounting through durable allocation.

    Callers already own their instance lock. No provider calls, guest waits or
    additional instance locks are allowed inside. Retirement only reduces usage.
    """
    limits = {name: getattr(settings, f"virtman_max_{name}") for name in RESOURCE_FIELDS}
    if not (settings.virtman_max_environments or settings.virtman_max_environments_per_user or any(limits.values())):
        yield
        return
    async with instance_lock("virtman:admission"):
        async with sessions() as session:
            row = await session.get(TemplateLifecycleState, key)
            if row is None:
                raise ManagedError("invalid_state")
            try:
                await _check(session, row, generation, limits)
            except ManagedError:
                # Do not leave empty inventory rows for refused first use.
                if row.data == {}:
                    await session.delete(row)
                    await session.commit()
                raise
        yield
