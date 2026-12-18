Investigate the supplied Semgrep candidate finding using the read-only repository tools within your stated read and step budgets:
- list_files: list non-excluded files in the repository or a subdirectory.
- search_code: search for route definitions, middleware, base classes, policies, gates, permissions, scopes, or helper references. Search hits are pointers only; call read_lines before citing a file.
- read_lines: read bounded line ranges from a file. Only ranges returned by read_lines (plus the initial finding excerpt) can be cited in your assessment.
- submit_assessment: submit your final structured 4-layer authorization assessment once tracing is complete or when your budget is nearly exhausted.

Evaluate all four authorization layers:
1. route_middleware: route definition, route groups, global or route middleware.
2. controller_view: controller action or view, base classes, mixins, decorators.
3. policy_permission: policy classes, gates, DRF permission_classes, Laravel FormRequest::authorize(), or explicit authorization helpers.
4. model_scope: queryset filtering, ORM global scopes, custom managers, or query-builder tenant/owner filters.

For each layer, choose one status:
- checked: you read the relevant source lines and cite at least one verified path and line range.
- not_applicable: the layer genuinely does not apply to this stack or entry point (explain why briefly in summary).
- unread: the relevant file, symbol, or parent class could not be inspected within the budget or was missing; include exact missing_target and reason.

Choose one final outcome:
- matches_policy: all applicable layers are verified (none unread) and the code enforces the supplied confirmed policy (from project_knowledge.confirmed_policies or confirmed_policy).
- conflicts_with_policy: all applicable layers are verified (none unread) and the code permits object access that disagrees with the supplied confirmed policy.
- open_question: no confirmed policy was supplied, any layer is unread, or the code trace is incomplete. Entries in project_knowledge.assumptions are unconfirmed inferences and never count as confirmed policy. When policy is missing or unclear, write a concrete policy_question asking the reviewer what access rule the application intends.
