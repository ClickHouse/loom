"""Operations over the wire models in `server.knowledge.api.models_vector_search`."""

from __future__ import annotations

from server.knowledge.api.models_vector_search import (
    VectorSearchReportInput,
    VectorSearchReportOutput,
    VectorSearchSetInput,
    VectorSearchSetOutput,
    VectorSearchStatusInput,
    VectorSearchStatusOutput,
)
from server.knowledge.app.vector_search_option import (
    handle_vector_search_set,
    handle_vector_search_status,
)
from server.knowledge.app.vector_search_report import handle_vector_search_report
from server.operations.base import Operation, Role

vector_search_status = Operation(
    name="knowledge.vector_search_status",
    maturity="experimental",
    input_model=VectorSearchStatusInput,
    output_model=VectorSearchStatusOutput,
    handler=handle_vector_search_status,
    idempotent=True,
    required_role=Role.VIEWER,
)
vector_search_set = Operation(
    name="knowledge.vector_search_set",
    maturity="experimental",
    input_model=VectorSearchSetInput,
    output_model=VectorSearchSetOutput,
    handler=handle_vector_search_set,
    idempotent=True,
    required_role=Role.ADMIN,
    audit=True,
)

# An org admin's read of its org's scopes past their method's threshold, on no namespace:
# the transport authorizes an org admin of the org it names, and the handler refuses a call
# that names none. Every org's is a platform admin's read on /v1/admin/vector_search.report,
# which the role refusal names. Its answer is the watch's list as it stands, cut to the
# caller's reach now, so the replay cache keeps none of it.
vector_search_report = Operation(
    name="knowledge.vector_search_report",
    maturity="experimental",
    input_model=VectorSearchReportInput,
    output_model=VectorSearchReportOutput,
    handler=handle_vector_search_report,
    idempotent=True,
    required_role=Role.ORG_ADMIN,
    skip_namespace_authz=True,
    replays=False,
    audit=False,
    refused_instead=(
        "An org admin reads the org's report with this operation; a platform admin reads "
        "every org's, or one org's, on POST /v1/admin/vector_search.report."
    ),
)

OPERATIONS: list[Operation] = [vector_search_status, vector_search_set, vector_search_report]
