# 0001: Apply YAML, canonical form

## Decision

The YAML modal generates canonical YAML from editor state, validates submitted text server-side with the standard definition rules, and on success only loads the definition into editor state (Apply). Persistence, renaming, and all save guards remain exclusively the existing Save action. Shown YAML is the canonical dump shape, not the stored file bytes; comments/formatting are not preserved through Apply+Save.

## Alternatives rejected

- Editing the literal stored file: loses unsaved form edits, bypasses form-state model.
- Apply+Save in one submit: bypasses Save review point and its rename/schedule guards.
- Client-side YAML handling: duplicates server rules, serialisation-quoting risk.

## Consequences

- One definition of "valid" (server rules) for files and modal.
- Round-trip lossiness is explicit and matches today's form-save behaviour (comments, blank script lines, timeout minutes rounding, schedule materialisation).
- Secrets become editable in the edit view through YAML.
