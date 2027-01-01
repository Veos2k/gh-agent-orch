# Design & Visual Quality Rubric

Copy this file to `DESIGN_RUBRIC.md` at the root of any UI-bearing repository managed by `gh-agent-orch`.
`DESIGN_RUBRIC.md` is protected by default (`allow-meta-change` required to edit), so PR authors cannot lower the bar.

## Layout & Alignment
- Controls in the same toolbar, header, or action row share a clean horizontal/vertical baseline (<= 4px drift).
- Spacing follows a consistent scale across cards, forms, and sections.
- No overlapping interactive elements or occluded click targets.

## Responsiveness & Overflow
- Zero horizontal page overflow at desktop (`1280x800`) and mobile (`390x844`).
- Navigation, dialogs, and primary actions remain fully visible inside the viewport without horizontal scrolling.

## Typography, Contrast & Assets
- All readable body text and button labels remain legible with clear contrast against their background.
- No clipped or unexpectedly truncated labels on buttons, tabs, or headings.
- Zero broken images (`naturalWidth === 0`) and zero unstyled fallback layouts.

## Runtime Cleanliness
- Zero uncaught `pageerror` exceptions and zero unexpected `console.error` messages on initial load.
- Changes must not visually regress existing screens compared to the default branch baseline.

## Rejection Triggers
- Reject PRs that introduce unreadable UI, broken navigation, severe layout collapse on mobile or desktop, or unrelated redesigns outside the linked issue scope.
