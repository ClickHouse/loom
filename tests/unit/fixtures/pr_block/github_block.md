<!-- loom:decisions-start v1 keys=decision:0123456789abcdef,decision:fedcba9876543210 sha256=71efdb71720a -->
### Decisions behind this change

<details><summary><b>Decision:</b> Return Result&lt;T, E&gt;; never emit &lt;!-- comments --&gt;</summary>

**Context:** Errors from the loader's \_\_init\_\_.py \| the \[public\] API
**Why:** A panic in \_\_init\_\_.py ends the process &lt;/details&gt; and \*every\* caller loses \`state\`.
**Rejected:** Raise \~\~an exception\~\~ &amp; log it, 1. first
**Rejected:** \# Retry -- then give up --&gt;
**Loom key:** `decision:0123456789abcdef`

</details>
<details><summary><b>Decision (proposed):</b> fixes #​12 @​alice GH​-12 acme/shop#​3 https​://x www​.example.com</summary>

**Context:** closes acme/shop#​12 and resolves #​7 for @​bob
**Why:** See https​://github.com/acme/shop/issues/​12 and gh​-4; fixes #​12.
**Outcome:** Worked: Worked for @​alice in #​12
**Loom key:** `decision:fedcba9876543210`

</details>

Recorded with ClickHouse Loom: runs cc-1, mcp\_2.
<!-- loom:decisions-end
Loom-Run: cc-1
Loom-Run: mcp_2
-->
