---
tags: [pinecrest, handoff, frontend, mobile]
---
# Handoff: mobile board layout

> Synthetic demo note for the fictional Pinecrest Planner project.

Columns now scroll horizontally with scroll snapping below 640 px.
Card drag uses pointer events so it works with touch and mouse.

Open item: the column header menu is still cut off on very narrow screens.
Repro on a 360 px wide viewport with a long column name.
