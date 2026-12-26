-- loom:online-index loom.tasks_per_item ON loom.tasks (org, inbox, namespace, status) WHERE item_set_id <> 0
CREATE INDEX CONCURRENTLY tasks_per_item ON loom.tasks
USING btree (org COLLATE "C", inbox COLLATE "C", namespace COLLATE "C", status COLLATE "C")
WHERE item_set_id <> 0;
