Finish by calling the submit_assessment tool with an object matching this exact schema (or return the same JSON object directly with no surrounding Markdown if tool calling is unavailable):

{
  "outcome": "matches_policy" | "conflicts_with_policy" | "open_question",
  "summary": "Short grounded summary of what the code permits and how it compares to confirmed policy.",
  "layers": {
    "route_middleware": {
      "status": "checked" | "not_applicable" | "unread",
      "summary": "What was found or why this layer does not apply or could not be read.",
      "evidence": [{"path": "relative/path.py", "start_line": 1, "end_line": 10}],
      "missing_target": null,
      "reason": null
    },
    "controller_view": { "...same fields..." },
    "policy_permission": { "...same fields..." },
    "model_scope": { "...same fields..." }
  },
  "policy_question": "Concrete question for the reviewer when policy is missing or ambiguous, else null.",
  "assumptions": [
    {"statement": "Inferred behavior", "scope": "Affected resource or action", "basis": "Code or finding that led to the inference"}
  ]
}

Rules before submitting:
- Every layer with status "checked" must include at least one evidence item whose path and line range were returned by read_lines or the initial finding excerpt.
- Every layer with status "unread" must set both missing_target and reason to non-empty strings.
- controller_view and model_scope must be "checked" or "unread", never "not_applicable".
- Do not include extra fields outside this schema.
