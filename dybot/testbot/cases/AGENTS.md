# Odoo Test Case Library

This package is the source library for reusable Odoo business test cases. Keep
cases grouped by Odoo add-on technical name under `modules/<module>/`.

## Case Definitions

- Define each standard case in that module's `cases.py` as a `CaseInput`-shaped
  dictionary with a stable ID, module, role, preconditions, steps, expected
  result, and explicit assertions.
- Use assertion IDs as stable machine-readable names. Every assertion recorded
  by pytest must exist in the case definition and its actual value must come
  from an Odoo read or operation performed by the test.
- Do not use the default `e2e_passed` assertion for a business check.
- Keep IDs unique across the whole library. Use `<MODULE>-<NNN>` identifiers.

## Runner Tests

- Put executable tests in `test_<module>.py`. Each file must run as a standalone
  Testbot repository script and must not import sibling files.
- Bind every test with `@pytest.mark.case("CASE-ID")` and use the managed
  `e2e_case`, `record_assertion`, `odoo_rpc`, `odoo_page`, and `e2e_context`
  fixtures as needed.
- For role-based access, pass `e2e_case.role` to `odoo_rpc` or `odoo_page`.
- Make setup data uniquely identifiable with `e2e_context.reference`. Clean up
  records created by a test whenever the tested operation permits cleanup.
- Do not put credentials, environment URLs, or fixed database IDs in this
  package. Register role credentials and company IDs in the target environment.

## Browsing And Synchronization

- The browser catalog is read-only. Make library changes in this package and
  review them as code changes.
- Synchronize one module at a time to an explicitly selected environment with:
  `uv run --locked python -m dybot.testbot.cases.sync --environment ENV --module MODULE`.
- Set `DYBOT_MCP_URL` and `DYBOT_MCP_TOKEN` for a Testbot MCP token authorized
  to edit cases in the target environment. Existing cases are compared before
  updates, and the command asks before creating a new case revision.
- A successful sync saves both the normalized cases and the standalone pytest
  module to that environment's default test repository, associated with the
  exact case revisions.
