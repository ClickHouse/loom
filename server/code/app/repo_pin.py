"""code.repo.pin — pin a store member's rows, or unpin them (`CodeStoreControl.pin`)."""

from __future__ import annotations

from server.code.api.models_repos import CodeRepoPinInput, CodeRepoPinOutput
from server.code.app.common import require_code_intel
from server.code.app.index import repo_registry as reg
from server.code.app.index.store_control import code_store_control
from server.code.app.index.store_control.contract import SWITCHING
from server.code.app.repo_admin import _require_same_org
from server.code.store.index import CodeRepo


async def handle_code_repo_pin(input: CodeRepoPinInput) -> CodeRepoPinOutput:
    require_code_intel()
    _require_same_org(input.org)
    await reg.read_stores()
    control = code_store_control(CodeRepo())
    toggle = control.pin if input.pinned else control.unpin
    state = await toggle(input.org, input.namespace)
    return CodeRepoPinOutput(
        namespace=input.namespace, pinned=input.pinned, settled=state != SWITCHING
    )
