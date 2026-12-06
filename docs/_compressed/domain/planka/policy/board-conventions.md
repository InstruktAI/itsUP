---
source_sha256: dd1ccb943a4f96419916dceb79b10bbd899086b82e4593a744996067d1b5d6cc
model: gemini-4-neon
---
- MUST represent epics (multi-step goals broken down from step zero to goal) as one card with a task list (checklist), NEVER sibling flat cards -- progress reads off the card face as completed-of-total.
- MUST hold current answer in the card description (overwritten in place as understanding improves) and timestamped narrative/history (what was considered, what changed) in comments -- prevents descriptions from turning into unreadable logs.
- MUST use only the closed title-prefix vocabulary `URGENT:`, `Parked:`, `Blocked:`; NEVER use other prefixes -- substitutes for missing priority field without decaying into private notation.
- MUST name the blocker in the title or first line of the description on any "Waiting on..." card -- keeps the list scannable without opening every card.
- MUST use position inside a list as the sole priority-ordering signal (top = most urgent); reprioritize by moving card position, NEVER add a competing scheme.
- MUST archive instead of delete cards when no longer relevant -- deletion destroys description and comment history.
- MUST store long-form material as an attachment with a one-line pointer in the description -- keeps descriptions concise.
- scope = any Planka board operated by an agent across all projects; applies to card creation, updates, and review by agents and human collaborators; no exceptions.
- enforcement = no API-level enforcement; applied by whoever touches the board; violations (unbounded description, unnamed blocker, out-of-set title prefix) are hygiene defects fixed on sight, never hard gates blocking work.
