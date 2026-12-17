# Evaluating documentation summaries

**What changes when we change the instructions given to the same model?** This experiment gives a local model short fictional documents and an editor's question. It checks whether the reply follows the required format, identifies what the documents establish and cites the expected records. Read [RESULTS.md](RESULTS.md) for the measurements, failures and decisions from each run.

| Question | How to answer it |
| --- | --- |
| Did a prompt revision help this model? | Run both versions on the same cases with the same settings and scoring rules. Compare the first attempts and final responses separately. |
| Do the scripts grade responses correctly? | Run [the Python tests](../backend/tests/test_evaluation.py). They use controlled inputs and simulated responses to check validation, retries, scoring and reporting. |
| Is the summary faithful and useful? | Read it against the supplied records. A correct source ID and state can accompany an unsupported sentence. |
| Is the iscan application better at triage? | This experiment cannot establish that. It never runs the application or changes its prompts, settings or decisions. |

The **unit being scored** is a model's response to one example. The final score includes the effect of the runner's retry rule. A score belongs to a particular prompt, model, dataset and scoring procedure. Changing two of them at once makes it hard to explain a gain.

## Start here in a new session

Read the repository's [working rules](../AGENTS.md) and the [results log](RESULTS.md). Work from the repository root. Use Python 3.11 or later and uv with the checked-in [lockfile](../uv.lock). Initial setup may download Python packages. The commands below need no model server, API keys, Node.js or running iscan instance.

```sh
uv sync --locked
uv run --locked pytest -q -W error backend/tests/test_evaluation.py
uv run --locked python -m evaluation preview 11 --version v1
uv run --locked python -m evaluation preview 11 --version v2
uv run --locked python -m evaluation report evaluation/baseline/v1-dev.jsonl
uv run --locked python -m evaluation report evaluation/baseline/v2-dev.jsonl --compare evaluation/baseline/v1-dev.jsonl
uv run --locked python -m evaluation report evaluation/baseline/v2-holdout.jsonl
```

**Preview** shows the initial model messages. **Report** checks saved answers and reproduces the scores without inference. Compare the output with [the first experiment](RESULTS.md#2026-12-17-follow-up-questions). For new model responses, use the [local run instructions](#run-a-fresh-experiment). Reading or rechecking a saved file does not create a new experiment.

## Follow one example

In [case 11](cases.json), a poster gives a concert start of 7 pm and the program gives 7:30 pm. The editor asks when it starts. Both records apply and neither resolves the discrepancy. A good response preserves both times, cites both records and asks which is correct.

1. [benchmark.py](benchmark.py) joins the version's `system.md`, `task.md` and `output.md` into one system message. The user message contains only the question and a JSON map of source IDs to text. Sources are data, including any requests written inside them. The case ID, category, split, expected state, citation set and reference wording stay with the scorer.
2. [The runner](./__main__.py) sends the messages to a local Chat Completions endpoint. There are no tools, retrieval steps or previous conversations. The model should return one object like this.

```json
{
  "state": "conflict",
  "summary": "The poster says 7 pm and the program says 7:30 pm.",
  "citations": ["poster", "program"],
  "question": "Which start time should readers use?"
}
```

3. [Summary validation](benchmark.py) checks the four fields and rejects extra fields. Each non-null text field and source ID must have 1 to 500 characters after trimming. The citation list needs 1 to 10 unique IDs from this example. Each ID refers to the entire short record. The state controls whether a question is required.

| State | Meaning | Required question field |
| --- | --- | --- |
| `documented` | The records establish an answer. A published decision takes precedence over a proposal. | JSON `null` |
| `missing` | The detail is absent. Cite the closest relevant record. | Ask for the missing detail. |
| `conflict` | The applicable records disagree. | Ask which account is correct. |
| `tentative` | Only a suggestion or assumption is available. | Ask for confirmation. |

4. A schema, citation or question validation error triggers **one** fresh request with the same inputs and a fixed format reminder. It receives neither the answer key nor the failed response. The runner discards invalid text and records the error type. A valid but incorrect answer receives no retry.
5. A case passes automatically when the final response is valid and matches the expected state and exact set of source IDs, in any order. The script checks the presence of a follow-up, not its usefulness. The reference sentence is for human comparison. No automatic check determines whether each sentence is true.

## Run a fresh experiment

Use a trusted local server that performs inference on this machine. The runner posts to `http://127.0.0.1:<port>/v1/chat/completions` without credentials, environment proxies or redirects. It uses temperature 0, a 256-token output limit and a 120-second HTTP timeout. It sends one request at a time. Development takes 24 to 48 requests and the holdout takes 6 to 12, depending on retries.

### Original local setup

The first experiment used **Qwen3-VL-4B-Instruct Q8_0** for text generation. **llama.cpp** was the inference engine bundled with LM Studio. Neither Ollama nor a Meta Llama model is required. On the original Linux installation, run the following in a dedicated terminal. Check both paths first. Other installations may use different backend directories. Compare the file hashes with [the environment record](RESULTS.md#original-environment) when exact local assets matter.

```sh
server="$HOME/.lmstudio/extensions/backends/llama.cpp-linux-x86_64-avx2-2.86.1/llama-server"
weights="$HOME/.lmstudio/models/lmstudio-community/Qwen3-VL-4B-Instruct-GGUF/Qwen3-VL-4B-Instruct-Q8_0.gguf"
sha256sum "$server" "$weights"
nice -n 10 "$server" --offline --no-webui --no-mmproj \
  --host 127.0.0.1 --port 49163 -m "$weights" \
  -a Qwen3-VL-4B-Instruct-Q8_0 -np 1 -c 2048 -t 6 -tb 6 --log-disable
```

Leave this foreground process running until the new runs finish. Stop only the server you started with Ctrl+C. If a compatible local server is already running, use its port and loaded model ID instead. Record any difference from the original setup. A new inference run can vary even at temperature 0.

### Run and compare

In a second terminal at the repository root, make a new output directory. Keep these shell variables in the same terminal.

```sh
work=$(mktemp -d)
printf 'Run directory: %s\n' "$work"
model=Qwen3-VL-4B-Instruct-Q8_0
port=49163
uv run --locked python -m evaluation run --model "$model" --port "$port" --version v1 --split dev --out "$work/v1-dev.jsonl"
uv run --locked python -m evaluation run --model "$model" --port "$port" --version v2 --split dev --out "$work/v2-dev.jsonl"
uv run --locked python -m evaluation report "$work/v2-dev.jsonl" --compare "$work/v1-dev.jsonl" --html "$work/review.html"
```

The first file passed to `report` is the candidate. The file after `--compare` is the baseline. Both need the same split and corpus. To measure repeatability, run the same version twice with different output paths. To compare models, keep the prompt fixed. Keep all runs, including regressions.

The six original holdouts are now public regression cases. To reproduce the historical procedure, finish the development comparison, freeze the version, then run that split separately.

```sh
uv run --locked python -m evaluation run --model "$model" --port "$port" --version v2 --split holdout --out "$work/v2-holdout.jsonl"
```

**After each completed evaluation**, follow the [results update checklist](RESULTS.md#recording-a-new-evaluation). The runner creates JSONL files. The person or Codex session running the experiment writes the Markdown entry, including what changed and what the evidence supports.

## Read and grade a run

[report.py](report.py) reads the first line as the run header and each following line as a finished case with one or two attempts. It checks prompt and corpus fingerprints, order, completeness, valid answer structure and saved scores. The header identifies the requested model alias. Record the actual weights and server configuration separately.

| Measure | Interpretation |
| --- | --- |
| First valid and final valid | Fraction of all cases that passed validation before and after the permitted retry. Validity alone earns no credit for correctness. |
| First-attempt pass | Count rows with exactly one attempt and an empty `errors` list. This can be derived from JSONL. The CLI's first-valid count measures something different. |
| State, exact sources and automatic pass | Each uses every case as its denominator. Invalid final replies fail all three checks. An automatic pass requires both state and source checks. |
| Missing detail recognized | Correct `missing` states divided by all cases labeled `missing`, across categories. |
| Agreement | Fraction of all pairs with two valid replies, equal states and equal citation sets. Matching wrong answers agree. Different versions measure change, repeated identical settings measure stability. |
| Tokens and time | Counts include retries. A missing token count makes that total unavailable. Case time sums request durations. The report gives the mean and nearest-rank 95th percentile. No dollar estimate is produced. |

To reproduce the first-attempt pass counts in the log, run this from the repository root. Replace the file arguments with your own paths for new runs.

```sh
uv run --locked python - evaluation/baseline/*.jsonl <<'PY'
from pathlib import Path
import sys
from evaluation.report import read_run

for name in sys.argv[1:]:
    header, rows = read_run(Path(name))
    passed = sum(len(row.attempts) == 1 and not row.errors for _, row in rows)
    print(name, f"{passed}/{len(rows)} passed on the first attempt")
PY
```

### Human grading

For human review without a new model run, generate a [standalone grading page](review.html).

```sh
page_dir=$(mktemp -d)
uv run --locked python -m evaluation report evaluation/baseline/v2-dev.jsonl --html "$page_dir/review.html"
printf 'Open %s/review.html in a browser\n' "$page_dir"
```

Use **Failed checks** to diagnose errors and **Awaiting review** to review all valid answers, including automatic passes. Compare each claim against the records. Check scope, dates, units, uncertainty, relevant citations and whether the follow-up resolves the gap. Mark **Accurate** only when all apply. Otherwise choose **Needs correction**. Record the reason and case ID in the results log. Invalid final replies remain visible but cannot be graded.

Choose **Download grades** before reloading. The page keeps edits in memory. Adjust the download path below and use the exact JSONL file from which the page was generated.

```sh
uv run --locked python -m evaluation report evaluation/baseline/v2-dev.jsonl --grades "$HOME/Downloads/grades-dev.json"
```

The report matches the run header and eligible case IDs. Report both coverage (reviewed / valid) and accuracy (accurate / reviewed). Pending grades do not count as accurate or incorrect. Keep browser test downloads separate from real grades.

## Improve the experiment

### Identify the cause before editing

| Observation | What to check first |
| --- | --- |
| A source never reached the model | Inspect `preview` and the example. Correct missing input or rendering before judging the prompt. |
| The model saw both accounts but omitted the follow-up | Compare clearer output instructions with the existing version. Keep the validator and labels fixed. |
| A valid, faithful answer fails | Recheck the reference label and reproduce the scoring issue with a small Python test. Changing the score definition creates a new comparison. |
| A passing summary makes an unsupported claim | Record a human correction. A matching source ID does not prove the sentence follows from that record. |
| The saved answer is correct but the page displays it incorrectly | Fix and test the renderer against the saved file. No new inference is needed. |

### Test one prompt change

1. Write a prediction and a reason to reject the change before running it. For example, requiring a concrete follow-up should reduce missing questions without increasing unsupported statements. Choose a time or token budget if it matters.
2. Preserve existing versions. Copy [v2](prompts/v2) into the next unused directory, such as `evaluation/prompts/v3/`. Start by editing only one of `system.md`, `task.md` or `output.md`. Register the new directory name in `VERSIONS` in [benchmark.py](benchmark.py). Pass `--version v3` explicitly. The CLI default is set separately in [__main__.py](./__main__.py).
3. Preview representative cases for both versions. Run the Python tests, then compare both versions on the same development cases. Keep the model, server, output schema, correction text, labels and scoring code fixed.
4. Review newly passing and newly failing examples, plus previously passing answers. Repeat close comparisons. Prefer a candidate only if the intended failure decreases, the human review supports it, and the tradeoffs are acceptable. If evidence is mixed, keep the baseline and record the open question. A higher automatic score alone does not justify adoption.
5. Freeze the candidate before testing unseen examples. The original holdout has already informed this project. Use a fresh, independently labeled holdout for a new claim of generalization.

### Design additional cases

Start with a focused fictional question. Give each short source a unique ID. Decide in advance which sources are necessary, which state is justified and what wording would overstate the evidence. Include a nearby but irrelevant record when testing attribution. Pair examples where a single detail changes the correct answer. Have someone review the labels independently of model output.

Each entry in [cases.json](cases.json) has an `id`, `category`, `split`, `question`, `sources` map and `expected` object with `state`, `citations` and a human-readable `reference`. The first corpus has five cases in each of six categories, with four development cases and one holdout per category. Categories describe challenges. The expected state is separate.

**Preserve the current corpus.** The current reader loads one fixed corpus, and its hash includes labels. Editing it in place breaks historical reports. To introduce a new corpus, first add version selection that can still load the original by its saved hash. Keep the original fixtures and regression tests available. Verify that archived results still replay. Establish a fresh baseline on the new cases before comparing changes. The same preservation principle applies to the shared retry reminder and scoring rules.

## Troubleshooting

- **Output file already exists.** Pick a new path for each run or HTML page. The command uses exclusive creation.
- **Run interrupted.** Check that the model is loaded, the port and alias match, and the server accepts unauthenticated Chat Completions on loopback. Keep the partial file separate. Start a new file for a complete run.
- **Report rejected.** Check the file path, version, hashes, case order, split, grade identity and number of rows. Never combine partial runs or edit a stored score to make it pass.

## Scope remaining

The benchmark measures summaries of supplied fictional documents. It has no access to project reports, application credentials, source checkouts, triage decisions or the knowledge store. It does not test automated vulnerability discovery or end-to-end triage. A product claim needs separate evidence from the workflow users actually experience. For example, to assess a summary shown to a human, check whether the displayed wording preserves the supplied information and whether reviewers need fewer corrections. Report that separately from these benchmark scores.
