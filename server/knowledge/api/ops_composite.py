"""A namespace's composite reads: declared with a dry run by a namespace admin, approved
by digest by a person, listed to readers, discarded or retired."""

from typing import Final

from server.knowledge.api.models_composite import (
    CompositeApproveInput,
    CompositeApproveOutput,
    CompositeListInput,
    CompositeListOutput,
    CompositeRemoveInput,
    CompositeRemoveOutput,
    CompositeSetInput,
    CompositeSetOutput,
)
from server.knowledge.app.composites import (
    approve_audit_subject,
    handle_approve,
    handle_list,
    handle_remove,
    handle_set,
    remove_audit_subject,
    set_audit_subject,
)
from server.operations.base import Operation, Role

# The HTTP role refusal of an approval names where a person approves one.
APPROVE_INSTEAD: Final = (
    "A person who is a namespace admin approves a composite read by its digest on the "
    "dashboard's Catalogue tab under Library → Sources, or with `loom call "
    "knowledge.composite.approve`."
)

knowledge_composite_set = Operation(
    name="knowledge.composite.set",
    maturity="experimental",
    input_model=CompositeSetInput,
    output_model=CompositeSetOutput,
    handler=handle_set,
    # The same declaration set again stores the same pending digest.
    idempotent=True,
    writes=True,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=set_audit_subject,
)
knowledge_composite_list = Operation(
    name="knowledge.composite.list",
    maturity="experimental",
    input_model=CompositeListInput,
    output_model=CompositeListOutput,
    handler=handle_list,
    idempotent=True,
    required_role=Role.VIEWER,
)
knowledge_composite_approve = Operation(
    name="knowledge.composite.approve",
    maturity="experimental",
    input_model=CompositeApproveInput,
    output_model=CompositeApproveOutput,
    handler=handle_approve,
    idempotent=True,
    writes=True,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=approve_audit_subject,
    refused_instead=APPROVE_INSTEAD,
)
knowledge_composite_remove = Operation(
    name="knowledge.composite.remove",
    maturity="experimental",
    input_model=CompositeRemoveInput,
    output_model=CompositeRemoveOutput,
    handler=handle_remove,
    idempotent=False,
    writes=True,
    destructive=True,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=remove_audit_subject,
)
OPERATIONS = [
    knowledge_composite_set,
    knowledge_composite_list,
    knowledge_composite_approve,
    knowledge_composite_remove,
]
