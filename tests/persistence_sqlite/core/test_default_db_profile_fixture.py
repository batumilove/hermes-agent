"""Isolated test defaults still route by profile and retain explicit DB pins."""

from hermes_constants import get_hermes_home, reset_hermes_home_override, set_hermes_home_override
from persistence.sqlite import SQLiteBackend
from persistence_assembly import open_persistence, profile_scope, store_location


def test_default_store_follows_context_profile_home():
    profile = get_hermes_home() / "profiles" / "routed"
    profile.mkdir(parents=True)
    token = set_hermes_home_override(profile)
    try:
        with open_persistence(profile_scope(), eager=True) as store:
            assert store.scope.profile_dir == profile.resolve()
            assert store_location(store.scope) == profile / "state.db"
            assert (profile / "state.db").is_file()
    finally:
        reset_hermes_home_override(token)


def test_explicit_db_pin_wins_over_context_profile_home():
    profile = get_hermes_home() / "profiles" / "pinned"
    profile.mkdir(parents=True)
    pin = profile / "explicit.db"
    token = set_hermes_home_override(profile)
    try:
        scope = profile_scope()
        backend = SQLiteBackend({scope.hermes_home_key: pin})
        try:
            store = backend.open(scope)
            store.ready()
            assert store.holder().db_path == pin
            assert pin.is_file()
            assert not (profile / "state.db").exists()
        finally:
            backend.close()
    finally:
        reset_hermes_home_override(token)
