---
name: incident_b751d757c7fd
description: Tracegraph incident post-mortem for artifact sha256:b751d757c7fd6cdf...
type: incident
metadata:
  node_type: memory
  type: incident
  artifact_digest: sha256:b751d757c7fd6cdf1b17c45abca10505a92576bb5a2fe92d1d4b180d16c0c35f
  causal_fidelity: legacy_unknown
  links_preserved: null
  run_digest: sha256:2d53173b5c1b9957
---

# Incident Post-Mortem: `incident_b751d757c7fd`

## Summary
- **Trace Status**: `error`
- **Artifact Digest**: `sha256:b751d757c7fd6cdf1b17c45abca10505a92576bb5a2fe92d1d4b180d16c0c35f`
- **Causal Fidelity**: `legacy_unknown`
- **Links Preserved**: `null`
- **Run Digest**: `sha256:2d53173b5c1b9957`
- **Step Count**: 3 (Errors: 1)

## Diagnostic Findings
### Detected Patterns
- **tool-retry-failure** (v2): steps `[step_1_tool, step_2_chain, step_3_tool]`
- **tool-failure** (v1): steps `[step_3_tool]`
- **error** (v1): steps `[step_3_tool]`

### Failure Causality (Actual Recorded Predecessors)
- Failure: `step_3_tool` (status: error)
  - Direct recorded predecessors: `step_2_chain` [origin: legacy_unknown (unknown evidence)]

### Causal Ancestry Graph
- `step_2_chain` preceded by (unknown evidence) `step_1_tool` [origin: legacy_unknown (unknown evidence)]
- `step_3_tool` preceded by (unknown evidence) `step_2_chain` [origin: legacy_unknown (unknown evidence)]

## Fidelity Disclosures
- Failure candidates are investigation leads. Containment/unknown edges do not prove propagation; explicit causal ancestry is context, not proof of exception propagation.
