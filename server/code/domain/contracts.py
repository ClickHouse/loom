"""Contract facts: the keys that tie a call in one repository to what another repository
defines or publishes. They are stored in `loom.code_contract_facets`, never in
`loom.code_test_facets`, whose readers (`code.tests_for`, the closest-test scoring)
must not see them."""

from __future__ import annotations

# The facet kinds `loom.code_contract_facets` holds: an HTTP client call, an IDL definition
# and a reference to it, a published package and an import from one. The server side of an
# HTTP contract is the `http_route` test facet, which stays in `loom.code_test_facets`.
CONTRACT_FACET_KINDS: frozenset[str] = frozenset(
    {"http_call", "idl_def", "idl_ref", "pkg_export", "pkg_import"}
)
