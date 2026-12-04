/** What a person's spelling in an add field reaches: a namespace's members and a
 * repository's readers take the same subjects through `grants.create`. */
export function SubjectHelp({ id }: { id: string }) {
  return (
    <p id={id} className="text-xs text-text-muted">
      A login handle is the name a person signs in with, shown in their account menu under Signed in as; it may be an
      email. Any other email reaches them only once they sign in with it through single sign-on, or an operator links it
      to their account. A service account is <code className="code-inline text-xs">sa:&lt;name&gt;</code>.
    </p>
  );
}
