# Documentation protocol

Read the canonical [Orkest protocol](../skills/orkest/PROTOCOL.md) and
[workflow](../skills/orkest/WORKFLOW.md) before changes. The protocol has ten
rules and an explicit mapping from historical Rules 1–24; the person-decides /
mechanical-APPLY distinction and unattended limits remain mandatory.

The distribution keeps canonical resources under the registry's authoring
directory and identical skill projections in every configured harness root.
Use `harness-registry.json` to find those roots; shared roots are written once.
Project instructions and settled operator decisions take precedence. Preserve
any local protocol additions when upgrading; never replace a customized file.

Use [ORK.template.md](orkest/ORK.template.md) for new grounded trackers. Existing
`*-IMPL.md` documents remain readable during the transition; the validated
migrator moves them only after readiness and clean-tree gates pass. Do not
manually stamp a layout marker or silently convert an active tracker.
