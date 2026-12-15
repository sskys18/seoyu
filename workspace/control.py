"""Offline evaluation and explicitly authorized dispatch of profile cron jobs.

The command-line entrypoint only evaluates schedules. Executing jobs is a
library operation that requires caller-supplied grants, registered callbacks,
and a durable dispatch store. This module never interprets profile data as a
shell command.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from mac.dispatch import DispatchResult, DispatchStore, Receipt, dispatch_slot
from ops.due_slots import Workflow, evaluate_due_slot
from ops.profile_check import HOST_KINDS, project

DEFAULT_WAKE_GRACE = timedelta(minutes=10)


class ControlError(ValueError):
    """The validated profile and caller authorization do not agree."""


@dataclass(frozen=True, slots=True)
class JobEvaluation:
    module_id: str
    inventory_id: str
    due: bool
    reason: str
    slot: datetime | None
    dispatch: DispatchResult | None = None


def _names(value: Collection[str], field: str) -> frozenset[str]:
    if isinstance(value, (str, bytes, Mapping)):
        raise ControlError(f"{field} must be a collection of exact identifiers")
    try:
        values = tuple(value)
    except TypeError as exc:
        raise ControlError(
            f"{field} must be a collection of exact identifiers"
        ) from exc
    if any(not isinstance(item, str) or not item for item in values):
        raise ControlError(f"{field} must contain non-empty identifiers")
    if len(set(values)) != len(values):
        raise ControlError(f"{field} contains duplicate identifiers")
    return frozenset(values)


def _callbacks(
    callbacks: Mapping[str, Callable[[], Receipt]] | None,
) -> dict[str, Callable[[], Receipt]]:
    if callbacks is None:
        return {}
    if not isinstance(callbacks, Mapping):
        raise ControlError("callbacks must map module IDs to registered callables")
    result = dict(callbacks)
    if any(
        not isinstance(module_id, str) or not module_id or not callable(callback)
        for module_id, callback in result.items()
    ):
        raise ControlError(
            "only registered callable callbacks are accepted; commands are not"
        )
    return result


def _workflow_name(module_id: str) -> str:
    digest = hashlib.sha256(module_id.encode("utf-8")).hexdigest()
    return "job-" + digest[:60]


def evaluate_control(
    profile_root: str | Path,
    host: str,
    release: str,
    *,
    grants: Collection[str],
    now: datetime | None = None,
    available_dependencies: Collection[str] = (),
    callbacks: Mapping[str, Callable[[], Receipt]] | None = None,
    store: DispatchStore | None = None,
    execute: bool = False,
    wake_grace: timedelta = DEFAULT_WAKE_GRACE,
) -> tuple[JobEvaluation, ...]:
    """Evaluate validated cron rows, optionally dispatching authorized jobs.

    Grants are exact inventory IDs from the validated target. Callback keys are
    exact module IDs. Only cron-triggered rows can be dispatched; manager-bound
    and external-observation rows are never converted into jobs.
    """
    if not isinstance(host, str) or host not in HOST_KINDS:
        raise ControlError("unknown profile host")
    if not isinstance(execute, bool):
        raise ControlError("execute must be a boolean")
    if execute:
        if not isinstance(store, DispatchStore):
            raise ControlError("execution requires a durable dispatch store")
    elif store is not None:
        raise ControlError("a dispatch store is accepted only for explicit execution")
    if not isinstance(wake_grace, timedelta) or wake_grace < timedelta(0):
        raise ControlError("wake_grace must be a non-negative timedelta")

    grant_ids = _names(grants, "grants")
    ready_ids = _names(available_dependencies, "available_dependencies")
    callback_map = _callbacks(callbacks)
    current = now if now is not None else datetime.now(UTC)
    if (
        not isinstance(current, datetime)
        or current.tzinfo is None
        or current.utcoffset() is None
    ):
        raise ValueError("now must be a timezone-aware datetime")

    projection = project(Path(profile_root), host, release)
    modules = projection["modules"]
    observations = projection["observations"]
    modules_by_id = {module["id"]: module for module in modules}
    modules_by_inventory = {module["inventory"]: module for module in modules}
    observations_by_id = {module["id"]: module for module in observations}
    observations_by_inventory = {module["inventory"]: module for module in observations}

    if len(modules_by_id) != len(modules) or len(modules_by_inventory) != len(modules):
        raise ControlError("validated profile contains duplicate job identities")

    scheduled = [module for module in modules if module.get("trigger") == "cron"]
    scheduled_ids = {module["id"] for module in scheduled}
    scheduled_inventories = {module["inventory"] for module in scheduled}
    all_module_ids = set(modules_by_id)
    all_inventories = set(modules_by_inventory)

    external_grants = grant_ids & set(observations_by_inventory)
    external_callbacks = set(callback_map) & set(observations_by_id)
    if external_grants or external_callbacks:
        raise ControlError("external-only profile rows cannot be granted or dispatched")

    manager_grants = grant_ids & (all_inventories - scheduled_inventories)
    manager_callbacks = set(callback_map) & (all_module_ids - scheduled_ids)
    if manager_grants or manager_callbacks:
        raise ControlError("manager-bound or non-cron rows are not dispatchable")

    if grant_ids - scheduled_inventories:
        raise ControlError("grant does not match an enabled scheduled inventory row")
    missing_grants = scheduled_inventories - grant_ids
    if missing_grants:
        raise ControlError("every scheduled inventory row requires an explicit grant")

    if set(callback_map) - scheduled_ids:
        raise ControlError("callback does not match an enabled scheduled module")
    if execute and set(callback_map) != scheduled_ids:
        raise ControlError(
            "execution requires one registered callback per scheduled module"
        )

    if ready_ids - all_module_ids:
        raise ControlError(
            "available dependency does not match an enabled profile module"
        )

    results: list[JobEvaluation] = []
    for module in scheduled:
        if not module["enabled"]:
            raise ControlError("disabled profile rows cannot be dispatched")
        workflow = Workflow(
            "cron",
            enabled=module["enabled"],
            requires=frozenset(module["requires"]),
            schedule=module["schedule"],
            timezone=module["timezone"],
        )
        decision = evaluate_due_slot(
            workflow,
            current,
            available_dependencies=ready_ids,
        )
        dispatch = None
        if execute and decision.due:
            if decision.slot is None:
                raise ControlError("due cron decision did not include its slot")
            dispatch = dispatch_slot(
                store,
                _workflow_name(module["id"]),
                decision.slot,
                wake_grace=wake_grace,
                execute=callback_map[module["id"]],
                now=current,
            )
        results.append(
            JobEvaluation(
                module_id=module["id"],
                inventory_id=module["inventory"],
                due=decision.due,
                reason=decision.reason,
                slot=decision.slot,
                dispatch=dispatch,
            )
        )
    return tuple(results)


def _instant(value: str) -> datetime:
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        result = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("--now must be an ISO-8601 instant") from exc
    if result.tzinfo is None or result.utcoffset() is None:
        raise argparse.ArgumentTypeError("--now must include a timezone")
    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile-root", type=Path, required=True)
    parser.add_argument("--host", choices=sorted(HOST_KINDS), required=True)
    parser.add_argument("--release", required=True)
    parser.add_argument(
        "--grant",
        action="append",
        default=[],
        help="exact scheduled inventory ID explicitly authorized for evaluation",
    )
    parser.add_argument(
        "--available",
        action="append",
        default=[],
        help="enabled module ID whose dependencies are ready",
    )
    parser.add_argument("--now", type=_instant)
    args = parser.parse_args(argv)
    try:
        results = evaluate_control(
            args.profile_root,
            args.host,
            args.release,
            grants=args.grant,
            available_dependencies=args.available,
            now=args.now,
        )
    except (ControlError, ValueError, OSError, UnicodeError, csv.Error):
        parser.error("control profile validation failed; no tasks launched")

    print(
        json.dumps(
            {
                "mode": "dry-evaluation",
                "host": args.host,
                "release": args.release,
                "jobs": [
                    {
                        "module": result.module_id,
                        "inventory": result.inventory_id,
                        "due": result.due,
                        "reason": result.reason,
                        "slot": result.slot.isoformat() if result.slot else None,
                    }
                    for result in results
                ],
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
