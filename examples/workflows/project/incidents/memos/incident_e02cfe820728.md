---
name: incident_e02cfe820728
description: Tracegraph incident post-mortem for artifact sha256:e02cfe820728427b...
type: incident
metadata:
  node_type: memory
  type: incident
  artifact_digest: sha256:e02cfe820728427b3fe314b876fb8ce66a83e6e501234e1142443da2510661c1
  causal_fidelity: legacy_unknown
  links_preserved: null
  run_digest: sha256:0c6cf7c5cadf1df4
---

# Incident Post-Mortem: `incident_e02cfe820728`

## Summary
- **Trace Status**: `error`
- **Artifact Digest**: `sha256:e02cfe820728427b3fe314b876fb8ce66a83e6e501234e1142443da2510661c1`
- **Causal Fidelity**: `legacy_unknown`
- **Links Preserved**: `null`
- **Run Digest**: `sha256:0c6cf7c5cadf1df4`
- **Step Count**: 3 (Errors: 1)

## Diagnostic Findings
### Detected Patterns
- **tool-retry-failure** (v2): steps `[step_1_tool, step_2_chain, step_3_tool]`
- **tool-failure** (v1): steps `[step_3_tool]`
- **error** (v1): steps `[step_3_tool]`

### Failure Causality (Actual Recorded Predecessors)
- Failure: `step_3_tool` (status: error)
  - Direct recorded predecessors: `step_2_chain` [origin: unknown (missing)]

### Causal Ancestry Graph
- `step_2_chain` preceded by (unknown evidence) `step_1_tool` [origin: unknown (missing)]
- `step_3_tool` preceded by (unknown evidence) `step_2_chain` [origin: unknown (missing)]

## Fidelity Disclosures
- Failure candidates are investigation leads. Containment/unknown edges do not prove propagation; explicit causal ancestry is context, not proof of exception propagation.
