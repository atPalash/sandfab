# Glossary

Terms only, no implementation detail.

- **Pipeline definition**: The complete, validated description of a pipeline — its name, ordered stages, and jobs with their scripts and inputs, plus optional secrets, timeout, and schedule. One pipeline has exactly one definition.
- **Pipeline file (`pipeline.yml`)**: The YAML rendering of a pipeline definition as stored for one pipeline. The canonical rendering contains no comments or formatting guarantees; what matters is the definition it describes.
- **Stage**: One ordered step of a pipeline definition, with a name and one or more jobs. Stages execute in the order listed, top to bottom.
- **Editor state**: The in-progress, possibly unsaved form data for the pipeline currently being created or edited in the edit view. Distinct from the stored pipeline definition until Save.
- **Apply (YAML)**: Loading a validated pipeline definition submitted as YAML text into the editor state, replacing what is there. Applying does not store anything.
- **Save**: Storing the editor state as the pipeline's definition, replacing the previously stored definition. Renaming a pipeline happens at Save, not at Apply.
- **Valid (definition)**: A pipeline definition is valid only when it satisfies every structural and cross-reference rule for definitions — parsing as YAML alone is never sufficient.
- **Secrets (of a pipeline)**: The names of environment variables a pipeline requires. A definition lists secret names only, never secret values.
- **Git completion**: Upstream `git`'s own tab-completion in an interactive shell — typing `git che` and pressing Tab suggests `git checkout`. Covers subcommands, options, branches, tags, remotes, and paths. *Avoid:* "completion" alone, "sandfab completion".
- **Sandfab completion**: Tab-completion for the `sandfab` / `./sandfab.sh` commands themselves (verbs, options, pipeline names). Distinct from **Git completion**. *Avoid:* "git completion" for this.
