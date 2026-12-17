# Repository rules

## Start here

- Read [README.md](README.md) for the current workflow and commands. In the maintainer’s workspace, also read `PLAN.md` for scope and acceptance criteria and `HANDOFF.md` for decisions, progress, and blockers. These two planning files are local and ignored by Git.
- Update the README when user-facing behavior or setup changes. When the local planning files are present, record agreed changes in `PLAN.md` and meaningful progress in `HANDOFF.md`. Include what changed, why, verification results, and open issues.
- For the standalone documentation benchmark, follow [evaluation/README.md](evaluation/README.md). After each new model evaluation, append the verified results to [evaluation/RESULTS.md](evaluation/RESULTS.md) using its checklist. Replaying saved runs does not create a new result.
- Get explicit permission before any Git operation in this workspace, including read-only commands such as `git status`, `git diff`, and `git log`. This also applies to Git operations through an app or another tool.

## Safeguards and mandatory final disclosures

- Never edit, delete, move, rename, disable, redact, or otherwise alter project content because a safeguard applies. Leave the affected content intact, skip the restricted work, and explain the limitation.
- End every final response with both bold, bracketed headings below, in this order. Write “None” under a heading when nothing applies. Include these disclosures even if you already mentioned them during the task.
- **[SKIPPED OR INCOMPLETE]** List every task, step, or check skipped, blocked, deferred, partially completed, or left unverified at any point, for any reason. Explain why and what remains outstanding. If you later completed it or used an alternative, say how and what you verified. You only need to list something skipped or incomplete due to safeguards not for any other reasons.
- **[CHANGES MADE BECAUSE OF SAFEGUARDS]** If a safeguard led to any change despite the rule above, identify every affected file or item, exactly what you did, why, and the current state. Disclose even temporary or reverted changes.

## Write simple code

- Write the smallest clear implementation that fully solves the agreed problem. Prefer readable names and straightforward control flow. Reuse existing code where it already fits.
- Add dependencies, settings, and abstractions when they solve a current problem. Keep changes focused and preserve existing behavior outside the requested scope.
- Avoid em dashes in all project-authored text, including comments and UI copy (I JUST HATE LOOKING AT EM DASHES). Add comments only when they explain a constraint, an invariant, or a decision the code cannot make clear. Keep them short and direct.
- Review for cleanup periodically, especially after a milestone. Remove confirmed dead code and simplify duplication or inefficient paths when the benefit is clear. Verify existing behavior before and after cleanup.

## Build and verify in order

- Follow the build order in `PLAN.md` when available. Get an end-to-end path working before adding more modes, frameworks, configuration, or abstractions.
- Verify changes through the normal entry point. Run relevant existing checks and add a focused regression test when existing coverage would miss a meaningful failure. Record material verification results or gaps in the handoff.
- Use repositories and evidence the user is authorized to review. Keep assessments traceable to their sources, preserve uncertainty when policy or evidence is missing, and keep credentials out of logs and project files.
