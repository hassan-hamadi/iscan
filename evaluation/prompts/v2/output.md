Return one JSON object with exactly four fields. Use "state" for the state string, "summary" for the sentence, "citations" for a nonempty array of unique source ID strings, and "question" for the follow-up. No Markdown or extra text.

Check "question" against "state" before returning the object.

- "conflict" requires a written question asking which account is correct.
- "tentative" requires a written question asking for confirmation.
- "missing" requires a written question asking for the absent detail.
- Only "documented" takes JSON null.
