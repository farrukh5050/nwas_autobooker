from sqlalchemy import select

from database.pg_models import HospitalAlias, TimeAdjustment
from database.postgres import session_scope

_cache = {}


def _rules():
    """Hospital aliases and time adjustments, loaded once per process."""
    if "aliases" not in _cache:
        with session_scope() as db:
            aliases = {a.pts_name: a.ghost_name for a in db.scalars(select(HospitalAlias))}
            adjustments = {t.name: (t.address, t.minutes) for t in db.scalars(select(TimeAdjustment))}
        if not aliases:
            # Don't cache an empty set, so importing the rules later takes effect without a restart.
            print("[WARN] hospital_aliases is empty; run import_reference_data.py")
            return aliases, adjustments
        _cache["aliases"], _cache["adjustments"] = aliases, adjustments
    return _cache["aliases"], _cache["adjustments"]


def apply_ghost_name(name):
    """Return the canonical ghost name if `name` matches or contains a PTS name."""
    if not isinstance(name, str):
        return name
    aliases, _ = _rules()
    name_clean = name.strip().lower()
    if name_clean in aliases:
        return aliases[name_clean]
    for pts_name in sorted(aliases, key=len, reverse=True):
        if pts_name and pts_name in name_clean:
            return aliases[pts_name]
    return name


def get_time_adjustment(name):
    """(address, minutes) for a passenger name, or None."""
    return _rules()[1].get(name)
