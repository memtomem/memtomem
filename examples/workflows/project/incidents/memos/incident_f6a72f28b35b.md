---
name: incident_f6a72f28b35b
description: Tracegraph incident post-mortem for artifact sha256:f6a72f28b35bd0b6...
type: incident
metadata:
  node_type: memory
  type: incident
  artifact_digest: sha256:f6a72f28b35bd0b669d1e945088934a5ff0c24a99ee6abec6ada39886d1d92c7
  causal_fidelity: legacy_unknown
  links_preserved: null
  run_digest: sha256:d292aa8727b36f8b
---

# Incident Post-Mortem: `incident_f6a72f28b35b`

## Summary
- **Trace Status**: `error`
- **Artifact Digest**: `sha256:f6a72f28b35bd0b669d1e945088934a5ff0c24a99ee6abec6ada39886d1d92c7`
- **Causal Fidelity**: `legacy_unknown`
- **Links Preserved**: `null`
- **Run Digest**: `sha256:d292aa8727b36f8b`
- **Step Count**: 2 (Errors: 1)

## Diagnostic Findings
### Detected Patterns
- **timeout** (v1): steps `[step_2_tool]`
- **tool-failure** (v1): steps `[step_2_tool]`
- **error** (v1): steps `[step_2_tool]`

### Failure Causality (Actual Recorded Predecessors)
- Failure: `step_2_tool` (status: error)
  - Direct recorded predecessors: `step_1_chain` [origin: unknown (missing)]

### Causal Ancestry Graph
- `step_2_tool` preceded by (unknown evidence) `step_1_chain` [origin: unknown (missing)]

## Fidelity Disclosures
- Failure candidates are investigation leads. Containment/unknown edges do not prove propagation; explicit causal ancestry is context, not proof of exception propagation.
