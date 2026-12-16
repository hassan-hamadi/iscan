# Repository rules

## Start here

- Read [PLAN.md](PLAN.md) for current scope, priorities, build order, and acceptance criteria. Read [HANDOFF.md](HANDOFF.md) for work completed, rationale, and current blockers.
- Update PLAN.md when an agreed decision changes the plan. Update HANDOFF.md after meaningful work or decisions. Record what changed, why it changed, what was verified, and what is still open.
- Get explicit permission before any Git operation in this workspace, including read-only commands such as `git status`, `git diff`, and `git log`. This also applies to Git operations through an app or another tool.

## Write simple code

- Write the smallest clear implementation that fully solves the agreed problem. Prefer readable names and straightforward control flow. Reuse existing code where it already fits.
- Add dependencies, settings, and abstractions when they solve a current problem. Keep changes focused and preserve existing behavior outside the requested scope.
- Avoid em dashes in all project-authored text, including comments and UI copy (I JUST HATE LOOKING AT EM DASHES). Add comments only when they explain a constraint, an invariant, or a decision the code cannot make clear. Keep them short and direct.
- Review for cleanup periodically, especially after a milestone. Remove confirmed dead code and simplify duplication or inefficient paths when the benefit is clear. Verify existing behavior before and after cleanup.

## Build and verify in order

- Follow the build order in PLAN.md. Get an end-to-end path working before adding more modes, frameworks, configuration, or abstractions.
- Verify changes through the normal entry point. Run relevant existing checks and add a focused regression test when existing coverage would miss a meaningful failure. Record material verification results or gaps in the handoff.
- Use repositories and evidence the user is authorized to review. Keep assessments traceable to their sources, preserve uncertainty when policy or evidence is missing, and keep credentials out of logs and project files.
