"""Routing deltas delete exact keys only within the owning scope and profile."""


def test_delete_routing_delta_deduplicates_keys_and_preserves_other_scopes(backend, scope_a, scope_b):
    routing = backend.open(scope_a).routing
    other = backend.open(scope_b).routing
    entry = '{"session_id":"session"}'
    routing.replace_routing_entries({"one": entry, "two": entry}, routing_scope="a", reason="test")
    routing.replace_routing_entries({"one": entry}, routing_scope="b")
    other.replace_routing_entries({"one": entry}, routing_scope="a")
    assert routing.delete_routing_entries(iter(["one", "one", "missing"]), routing_scope="a", reason="test") == 1
    assert routing.load_routing_entries(routing_scope="a") == {"two": entry}
    assert routing.load_routing_entries(routing_scope="b") == {"one": entry}
    assert other.load_routing_entries(routing_scope="a") == {"one": entry}
    assert routing.delete_routing_entries([], routing_scope="a") == 0
    assert routing.delete_routing_entries(["one"], routing_scope="a") == 0
