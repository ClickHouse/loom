/** What a spelling in an add field reaches: a namespace's members and a repository's readers
 * take the same subjects through `grants.create`, and a collection also takes a group, an agent
 * and everyone. */
export function SubjectHelp({ id, collection = false }: { id: string; collection?: boolean }) {
  return (
    <p id={id} className="text-xs text-text-muted">
      A login handle is the name a person signs in with, shown in their account menu under Signed in as; it may be an
      email. Any other email reaches them only once they sign in with it through single sign-on, or an operator links it
      to their account. A service account is <code className="code-inline text-xs">sa:&lt;name&gt;</code>
      {collection ? (
        <>
          , a group <code className="code-inline text-xs">group:&lt;id&gt;</code>, an agent{" "}
          <code className="code-inline text-xs">agent:&lt;id&gt;</code> and everyone in the org{" "}
          <code className="code-inline text-xs">everyone</code>.
        </>
      ) : (
        "."
      )}
    </p>
  );
}
