"""Proposal 0006: process managers, generator side.

Validates each FEEL process manager (E1-E8, the v1 scope of §9) and renders
`process_managers.py`, the definitions the emitted engine (`shared/pm_engine.py`, a verbatim
copy of `runtime/process_manager.py`) runs. Command dispatch and the store are per target.
"""

from __future__ import annotations

from pathlib import Path

from .feel import FeelError, compile_to_python, parse, type_errors
from .model import Command, Model, ProcessManager, Reaction
from .queries import _literal

ENGINE_SOURCE = (Path(__file__).resolve().parent / "runtime" / "process_manager.py").read_text()
_ENTRIES = {"condition", "set", "emit"}


def active(model: Model) -> list[ProcessManager]:
    return [pm for pm in model.process_managers if pm.feel]


def warnings(model: Model) -> list[str]:
    out = [f"process manager {pm.name}: its rules are prose, so it is skipped (0006 §9)"
           for pm in model.process_managers if not pm.feel]
    for pm in active(model):
        for start in pm.starts_when:
            if not any(r.event == start for r in pm.reactions):
                out.append(f"process manager {pm.name}: start event {start.event} has no reaction (0006 W1)")
        for timer in pm.timers:
            armed = any(timer.name in r.set_timers for r in pm.reactions)
            handled = any(r.timer == timer.name for r in pm.reactions)
            if not armed or not handled:
                out.append(f"process manager {pm.name}: timer {timer.name} is never armed or never handled (0006 W2)")
        if not pm.state.has(pm.correlation_field):
            out.append(f"process manager {pm.name}: the state does not declare {pm.correlation_field} (0006 W4)")
    return out


def _rule(reaction: Reaction) -> dict:
    node = parse(reaction.rule)
    if node.get("t") != "ctx":
        raise FeelError("a reaction rule must be a FEEL context { condition, set, emit } (0006 E5)")
    return dict(node["entries"])


def _free(node, scope=frozenset()) -> list[tuple[str, str | None]]:
    """(root, property) pairs of every free identifier; property is set for `root.x` paths."""
    found: list[tuple[str, str | None]] = []
    if isinstance(node, dict):
        t = node.get("t")
        if t == "path" and node["target"].get("t") == "id" and node["target"]["name"] not in scope:
            return [(node["target"]["name"], node["property"])]
        if t == "id":
            return [] if node["name"] in scope else [(node["name"], None)]
        if t == "quant":
            return _free(node["collection"], scope) + _free(node["predicate"], scope | {node["variable"]})
        if t == "ctx":
            return [pair for _, value in node["entries"] for pair in _free(value, scope)]
        for value in node.values():
            found += _free(value, scope)
    elif isinstance(node, (list, tuple)):
        for value in node:
            found += _free(value, scope)
    return found


def _command(model: Model, ref) -> Command | None:
    aggregate = model.aggregate(ref.bounded_context, ref.aggregate)
    return next((c for c in aggregate.commands if c.name == ref.command), None) if aggregate else None


def _event_fields(model: Model, ref) -> set[str] | None:
    types = _event_types(model, ref)
    return None if types is None else set(types)


def _event_types(model: Model, ref) -> dict[str, str] | None:
    aggregate = model.aggregate(ref.bounded_context, ref.aggregate)
    event = aggregate.event(ref.event) if aggregate else None
    return {f.name: f.json_type for f in event.data} if event else None


def validate(model: Model) -> list[str]:
    errors: list[str] = []
    for pm in active(model):
        prefix = f"process manager {pm.name}"
        if pm.delivery != "at-least-once" or pm.idempotency_owner != "self":
            errors.append(f"{prefix}: v1 compiles at-least-once with idempotency.owner self only (0006 §9)")
        state = {f.name for f in pm.state}
        state_types = {f"state.{f.name}": f.json_type for f in pm.state}
        timers = {t.name for t in pm.timers}
        triggers = [r.event or r.timer for r in pm.reactions]
        for trigger in {str(t) for t in triggers if triggers.count(t) > 1}:
            errors.append(f"{prefix}: the trigger {trigger} appears in more than one reaction (0006 E4)")
        for ref in {*pm.starts_when, *(r.event for r in pm.reactions if r.event)}:
            fields = _event_fields(model, ref)
            if fields is None:
                errors.append(f"{prefix}: unknown event {ref.aggregate}/{ref.event}")
            elif pm.correlation_field not in fields:
                errors.append(f"{prefix}: {pm.correlation_field} is not a field of {ref.event} (0006 E1)")
        for timer in pm.timers:
            if timer.at is not None:
                field = pm.state.field(timer.at)
                if field is None or field.json_type != "string" or field.format != "date-time":
                    errors.append(f"{prefix}: timer {timer.name} reads {timer.at}, not a date-time state property (0006 E3)")
        for reaction in pm.reactions:
            for name in (*reaction.set_timers, *reaction.cancel_timers, *([reaction.timer] if reaction.timer else [])):
                if name not in timers:
                    errors.append(f"{prefix}: timer {name} is not declared (0006 E2)")
            trigger = reaction.event.event if reaction.event else f"timer {reaction.timer}"
            try:
                entries = _rule(reaction)
            except FeelError as error:
                errors.append(f"{prefix}, reaction to {trigger}: {error}")
                continue
            for key in set(entries) - _ENTRIES:
                errors.append(f"{prefix}, reaction to {trigger}: unknown entry {key} (0006 E5)")
            if "set" in entries:
                if entries["set"].get("t") != "ctx":
                    errors.append(f"{prefix}, reaction to {trigger}: set must be a context (0006 E5)")
                else:
                    for name, _ in entries["set"]["entries"]:
                        if name not in state:
                            errors.append(f"{prefix}, reaction to {trigger}: set names {name}, not a state property (0006 E5)")
            emitted = [e.command for e in reaction.emits]
            if "emit" in entries or emitted:
                keys = [k for k, _ in entries["emit"]["entries"]] if entries.get("emit", {}).get("t") == "ctx" else []
                if sorted(keys) != sorted(emitted):
                    errors.append(f"{prefix}, reaction to {trigger}: emit keys are not the emitted commands (0006 E6)")
                for ref in reaction.emits:
                    command = _command(model, ref)
                    if command is None:
                        errors.append(f"{prefix}, reaction to {trigger}: unknown command {ref.command} (0006 E6)")
                        continue
                    value = dict(entries["emit"]["entries"]).get(ref.command) if keys else None
                    if value is not None and value.get("t") == "ctx":
                        declared = {f.name for f in command.data}
                        given = {k for k, _ in value["entries"]}
                        for key in sorted(given - declared):
                            errors.append(f"{prefix}: {ref.command} has no field {key} (0006 E6)")
                        for field in command.data:
                            if field.required and field.name not in given:
                                errors.append(f"{prefix}: the mapping for {ref.command} misses {field.name} (0006 E6)")
            fields = _event_fields(model, reaction.event) if reaction.event else None
            event_types = (_event_types(model, reaction.event) or {}) if reaction.event else {}
            types = {**state_types, **{f"event.{name}": kind for name, kind in event_types.items()}}
            for value in entries.values():
                errors += [f"{prefix}, reaction to {trigger}: {e} (0006 E7)" for e in type_errors(value, types)]
            for root, prop in _free(list(entries.values())):
                if root == "state" and prop is not None and prop not in state:
                    errors.append(f"{prefix}, reaction to {trigger}: state.{prop} is not declared (0006 E7)")
                elif root == "event":
                    if reaction.event is None:
                        errors.append(f"{prefix}, reaction to {trigger}: event is not bound in a timer reaction (0006 E7)")
                    elif prop is not None and fields is not None and prop not in fields:
                        errors.append(f"{prefix}, reaction to {trigger}: event.{prop} is not a field of the event (0006 E7)")
                elif root not in ("state", "event"):
                    errors.append(f"{prefix}, reaction to {trigger}: {root} does not bind (0006 E7)")
        for end in pm.ends_when:
            try:
                node = parse(end.rule)
            except FeelError as error:
                errors.append(f"{prefix}, endsWhen {end.name}: {error} (0006 E8)")
                continue
            for root, prop in _free(node):
                if root != "state" or (prop is not None and prop not in state):
                    errors.append(f"{prefix}, endsWhen {end.name}: only state binds here (0006 E8)")
            errors += [f"{prefix}, endsWhen {end.name}: {e} (0006 E8)" for e in type_errors(node, state_types)]
    return errors


def _fn(node: dict, params: str) -> str:
    expr = compile_to_python(node, lambda name: name)[0]
    return f"lambda {params}, now=None, today=None: {expr}"


def _reaction(model: Model, reaction: Reaction) -> list[str]:
    entries = _rule(reaction)
    lines = ["Reaction("]
    if "condition" in entries:
        lines.append(f'    condition={_fn(entries["condition"], "state, event")},')
    sets = entries.get("set", {"entries": []})["entries"]
    lines.append('    set={' + ", ".join(f"{k!r}: {_fn(v, 'state, event')}" for k, v in sets) + "},")
    lines.append(f"    arm={tuple(reaction.set_timers)!r},")
    lines.append(f"    cancel={tuple(reaction.cancel_timers)!r},")
    lines.append(f"    emits={tuple(e.command for e in reaction.emits)!r},")
    types = {e.command: f"{c.domain}.{c.aggregate}.{c.name}" for e in reaction.emits if (c := _command(model, e))}
    lines.append(f"    types={types!r},")
    emits = entries.get("emit", {"entries": []})["entries"]
    lines.append('    emit={' + ", ".join(f"{k!r}: {_fn(v, 'state, event')}" for k, v in emits) + "},")
    lines.append(")")
    return lines


def _indent(lines: list[str], depth: int) -> list[str]:
    return [" " * depth + line for line in lines]


def definitions_source(model: Model) -> str:
    lines = [
        '"""Process managers (proposal 0006): the compiled reactions, timers and end conditions',
        'that `shared/pm_engine.py` runs. Generated from the model; do not edit."""',
        "",
        "from __future__ import annotations",
        "",
        "from shared.pm_engine import Definition, Reaction",
        "",
        "DEFINITIONS = [",
    ]
    for pm in active(model):
        defaults = {f.name: f.default if f.has_default else None for f in pm.state}
        feed = sorted({*(s.event for s in pm.starts_when), *(r.event.event for r in pm.reactions if r.event)})
        timers = {
            t.name: ({"at": t.at} if t.at else {"value": t.after_value, "unit": t.after_unit}) for t in pm.timers
        }
        lines += [
            "    Definition(",
            f"        name={pm.name!r},",
            f"        correlation={pm.correlation_field!r},",
            f"        defaults={_literal(defaults)},",
            f"        starts={sorted({s.event for s in pm.starts_when})!r},",
            f"        feed={feed!r},",
            f"        timers={timers!r},",
            "        on_event={",
        ]
        for reaction in pm.reactions:
            if reaction.event is None:
                continue
            body = _reaction(model, reaction)
            lines.append(f"            {reaction.event.event!r}: " + body[0])
            lines += _indent(body[1:-1], 12) + ["            " + body[-1] + ","]
        lines.append("        },")
        lines.append("        on_timer={")
        for reaction in pm.reactions:
            if reaction.timer is None:
                continue
            body = _reaction(model, reaction)
            lines.append(f"            {reaction.timer!r}: " + body[0])
            lines += _indent(body[1:-1], 12) + ["            " + body[-1] + ","]
        lines.append("        },")
        lines.append("        ends=[")
        for end in pm.ends_when:
            lines.append(f"            {_fn(parse(end.rule), 'state')},")
        lines.append("        ],")
        lines.append("    ),")
    lines.append("]")
    return "\n".join(lines) + "\n"


def emitted_commands(model: Model) -> list[Command]:
    seen: dict[str, Command] = {}
    for pm in active(model):
        for reaction in pm.reactions:
            for ref in reaction.emits:
                command = _command(model, ref)
                if command is not None:
                    seen.setdefault(command.name, command)
    return list(seen.values())
