"""`live.query`: a reader's calls to the approved operations of live sources."""

from server.live.api.models import LiveQueryInput, LiveQueryOutput
from server.live.app.read_receipts import receipted_live_query
from server.operations.base import Operation, Role
from server.operations.reply_shape import ReplyShape

live_query = Operation(
    name="live.query",
    maturity="stable",
    contract=1,
    input_model=LiveQueryInput,
    output_model=LiveQueryOutput,
    handler=receipted_live_query,
    idempotent=True,
    required_role=Role.VIEWER,
    # Each call names its namespace, which the handler authorizes, and a page read by its
    # handle is checked again on each stored page's namespace; one the caller cannot read
    # answers as a missing one.
    row_scoped=True,
    mcp_tool="loom_query",
    retains_no_payload=True,
    reply_shape=ReplyShape(kind="self"),
    # The longest wait, live_query_deadline_max_s (120 s by default), and its reserve.
    client_timeout_s=130,
)
OPERATIONS = [live_query]
