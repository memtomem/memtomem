---
tags: [pinecrest, search, architecture]
---
# Decision: hybrid search for the card finder

> Synthetic demo note for the fictional Pinecrest Planner project.

Keyword search alone missed cards that used different wording
("invoice export" vs "billing CSV"). Embeddings alone ranked exact ticket ids
poorly.

We combine BM25 and vector results with reciprocal rank fusion (k = 60),
then boost cards updated in the last 7 days. Ticket ids such as `PC-1423`
always go through the keyword path first.
