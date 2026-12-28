"""knowledge.search, knowledge.get, knowledge.list, knowledge.grep and knowledge.links.audit
as the ops serve them: with a read receipt.

The receipt recorder lives with the memory plane's (`server.memory.app.read_receipts`),
which an op declaration of this plane may not import, so the handlers are wrapped here
and the ops are declared with these. A handler another op calls directly records nothing
of its own: that op's receipt covers what its answer carries.
"""

from __future__ import annotations

from server.knowledge.app.document_reads import handle_knowledge_get, handle_knowledge_list
from server.knowledge.app.grep import handle_knowledge_grep
from server.knowledge.app.knowledge_search import handle_knowledge_search
from server.knowledge.app.link_audits import handle_knowledge_links_audit
from server.memory.app.read_receipts import (
    grep_items,
    knowledge_get_items,
    knowledge_items,
    knowledge_list_items,
    records_receipts,
)
from server.memory.domain.read_receipts import RECEIPT_COVERAGE_MIGRATION

receipted_knowledge_search = records_receipts(knowledge_items)(handle_knowledge_search)
# A get notes the namespace's own document it serves, and names a source's copy.
receipted_knowledge_get = records_receipts(knowledge_get_items)(handle_knowledge_get)
receipted_knowledge_list = records_receipts(knowledge_list_items)(handle_knowledge_list)
# A grep's scan notes each document whose text it read, at the revision it read.
receipted_knowledge_grep = records_receipts(grep_items, required_from=RECEIPT_COVERAGE_MIGRATION)(
    handle_knowledge_grep
)
# An audit notes each owner whose text a sample's span shows.
receipted_links_audit = records_receipts()(handle_knowledge_links_audit)
