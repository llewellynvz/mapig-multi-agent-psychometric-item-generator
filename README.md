# MAPIG: Multi-Agent Psychometric Item Generator

MAPIG is a research web application that drafts and screens self-report items for psychological constructs. A pipeline of language model agents gathers evidence, maps the facets of a construct, writes candidate items, reviews them and estimates the structure of the scale. It is written for researchers, psychometricians and clinicians who develop or adapt scales.

The output is a set of candidate items for expert judgement and pilot testing. Its statistics are estimates from item wording and model judgements. They do not replace data from real respondents.

![Diagram of the MAPIG pipeline in seven zones, from evidence through mapping, drafting, triple review, revision and pre-calibration to analytics](./public/mapig_arc.png)

The figure shows the main path. It leaves out mock mode, duplicate removal, the optional synthetic pilot and the optional interview questions.

[Watch the video walkthrough on YouTube](https://youtu.be/E7Hq1bwF5sk) (10 minutes). It was published in March 2026 and shows an earlier version, so some screens and steps differ.

[Getting started](#getting-started) · [Pipeline](#how-the-pipeline-works) · [Statistics](#statistics-and-quality-checks) · [Copy check](#copy-check-and-the-encrypted-library) · [Models and cost](#models-cost-and-audit-trail) · [Limitations](#reproducibility-and-limitations) · [Reference](#reference) · [How to cite](#how-to-cite)

## What goes in and what comes out

MAPIG needs four inputs.

| Input | Example |
|---|---|
| Construct name | `Workplace belonging` (Jena & Pradhan, 2018) |
| Construct definition | What the construct is, which facets it has and what it excludes |
| Target population | `Full-time employees in hybrid work` |
| Response scale | `5-point Likert: Strongly disagree to Strongly agree` |

The agents write items for the definition and not for the name. In the [replication benchmark](./research/replication_benchmark/FINDINGS.md) an incomplete definition of burnout produced items that crossed facets, so name the facets and the boundaries in the definition.

A finished run returns these results.

| Result | Content |
|---|---|
| Candidate items | Item text, facet, rationale, evidence citations and validation score |
| Review record | Comments of the linguistic, bias and content reviewers for every round |
| Estimated structure | Similarity matrix, factor loadings, item network and consistency estimates |
| Simulated judgement | Ratings by three expert roles, and by three respondent personas if that check ran |
| Comparison | One instrument for the same construct and one for a related construct |
| Audit record | Run identifiers, stop reason, warnings and cost |

The browser saves your last result and your inputs on this computer, and they come back when you open MAPIG in the same browser again. Starting another run or choosing **Edit Setup** deletes the saved result, so first download a result you want to keep as CSV, JSON or Markdown. The JSON file holds the complete result. **Clear Results** at the top of the page removes the result and keeps your inputs. On a shared computer, clear the site data of the browser when you finish.

### How many items a run writes

- The item number counts the items for each facet. It runs from 2 to 50, and the default is 5.
- A run writes at most 50 items in total. Above that limit every facet gets the same lower number, and the audit record carries a warning. Four facets with 20 requested items each get 12 each.
- A construct with several facets gets at least `min_items_per_facet` items for each facet. The default is 3. This minimum goes before your requested number. The limit of 50 goes before the minimum, and the audit record then carries a warning.
- No facet gets more items than the number set for the run. If too few good items are left for a facet, the audit record names the facet that is short.
- A single-factor construct gets the number you ask for.

## Getting started

You need Python 3.11 or 3.12, Node.js 20.9 or later and Git.

### Quick start

These commands start MAPIG in mock mode. It needs no keys and costs nothing.

```bash
git clone https://github.com/llewellynvz/mapig-multi-agent-psychometric-item-generator.git
cd mapig-multi-agent-psychometric-item-generator
python3 -m venv venv
venv/bin/python -m pip install -r requirements.txt
npm ci
APP_MODE=mock SEARCH_PROVIDER=local venv/bin/python run_dev.py
```

Open `http://localhost:3000`, fill in the four inputs and start a run. The API documentation is at `http://localhost:8000/docs`. Press Ctrl+C in the terminal to stop both servers.

On Windows, create the environment with `python -m venv venv` and use `venv\Scripts\python` in place of `venv/bin/python`. In PowerShell, run `$env:APP_MODE = "mock"` and `$env:SEARCH_PROVIDER = "local"` before you start `run_dev.py`. Open a new terminal before you switch to another mode. Values set in the terminal win over the `.env` file.

[AGENT-READ.md](./docs/AGENT-READ.md) holds the same steps in a form that a coding assistant can follow.

### Choose how to run MAPIG

| Mode | What runs | What you need | Cost | Use |
|---|---|---|---|---|
| Mock | Fixed stub answers | Nothing | None | Trying the interface and testing the code, never for research items |
| Local | Every model on your computer through Ollama, and literature search in OpenAlex | Ollama and two downloaded models | None | Drafting items without paid services |
| Paid | Claude writes and checks items, and OpenAI runs helper agents and embeddings | An OpenAI key and an Anthropic or OpenRouter key | Charged by the providers | The full pipeline with commercial models |

In paid mode your construct text and items go to the model and search providers. In local mode only the literature search goes online. The development server also downloads the page fonts from Google.

### Local mode

1. Install the packages as in the quick start. Install [Ollama](https://ollama.com).
2. Get the two models.

   ```bash
   ollama pull gemma4:e2b
   ollama pull embeddinggemma
   ollama create gemma4-e2b-mapig -f scripts/Modelfile
   ```

   The Modelfile sets a context window of 32,768 tokens. Without it, Ollama can cut long prompts short without an error.
3. Start Ollama, start MAPIG with `venv/bin/python run_dev.py` and open `http://localhost:3000`.
4. Open **API & models** in the top bar, choose local models, save and restart MAPIG.

An earlier revision of local mode was tested on Windows 11 with an 8 GB laptop GPU and 96 GB of memory. One run took about 7 minutes with `gemma4-e2b-mapig` and about 35 minutes with a 12B model.

<details>
<summary>Local mode settings and behaviour</summary>

To set local mode by hand, add one line to a file named `.env` in the main folder of the repository.

```env
LOCAL_LLM_BASE_URL=http://127.0.0.1:11434/v1
```

This setting switches MAPIG to `APP_MODE=claude`, `SEARCH_PROVIDER=openalex` and `AZURE_TEST_OVERRIDE=false`, and it blanks every paid key and paid service address for that run. The backend log names each setting it changed. It also warns when the address points to another computer.

If Ollama is closed or a model is missing, MAPIG starts but refuses to run, and **API & models** says what is missing. Local mode runs one generation at a time. It turns off automatic reloading because a reload would stop a long run.

| Setting | Default in local mode | Use |
|---|---|---|
| `LOCAL_LLM_MODEL` | `gemma4-e2b-mapig` | The Ollama chat model. Build it from a Modelfile with `num_ctx 32768`. Other models are untested apart from the 12B model named above |
| `LOCAL_EMBEDDING_MODEL` | `embeddinggemma` | The embedding model |
| `DEDUP_THRESHOLD` | `0.913` | The duplicate cut-off for `embeddinggemma`. Recalibrate it for another embedding model |
| `PIPELINE_TIME_BUDGET_SECS` | `14400` | The time limit in seconds for one run |
| `LOCAL_LLM_TIMEOUT` | `900` | The time limit in seconds for one model call |
| `LOCAL_LLM_REASONING_EFFORT` | Unset | Set `none` to turn off thinking in models that think |
| `OPENALEX_API_KEY` | Unset | A free key raises the daily search limit |

</details>

### Paid mode

Start MAPIG with `venv/bin/python run_dev.py`, open **API & models** and choose paid mode. The window saves your keys in `.env` and lets you pick the Claude models. Restart MAPIG after saving. Without a Perplexity key the literature search uses OpenAlex.

The window works only on the computer that runs `run_dev.py`. It cannot replace a key that is set in your system settings or edit an Azure setup.

<details>
<summary>Set paid mode by hand</summary>

Create `.env` in the main folder of the repository.

```env
APP_MODE=claude
CLAUDE_API_KEY=your-key
OPENAI_API_KEY=your-key
SEARCH_PROVIDER=openalex
```

To search with Perplexity, set `SEARCH_PROVIDER=perplexity` and `PERPLEXITY_API_KEY`. The literature search with Perplexity uses only the domains you allow. The web form sends its own list. For direct API calls, set `PERPLEXITY_DOMAIN_FILTER` to a list such as `doi.org,psycnet.apa.org,link.springer.com`. The search for comparison instruments and their item texts can also use other websites.

For OpenRouter, put its key in `CLAUDE_API_KEY` and add `CLAUDE_BASE_URL=https://openrouter.ai/api/v1`. The file `.env.example` lists more settings. Its keys are empty and its mode is `openai`, so do not copy it without changes.

</details>

## How the pipeline works

The workflow is a LangGraph graph with 14 nodes in [`backend/graph.py`](./backend/graph.py). Lee et al. (2026) describe a related framework for generating items with several agents. The prompt of the psychometric expert draws on standard works on scale development (AERA et al., 2014; DeVellis & Thorpe, 2021; Kline, 2015).

| Phase | What happens | Nodes |
|---|---|---|
| 1. Evidence | The input is cleaned. The retrieval agent searches `data/approved_sources`, and the literature search queries Perplexity or OpenAlex | `init_run`, `retrieve_node` |
| 2. Mapping | The facet mapper names the facets and sets the number of items for each | `facet_mapper_node` |
| 3. Drafting | The item writer drafts a few more items than needed. The copy check and the validator screen them, and weak items are rewritten. If every item passes, three simulated respondents rate the items | `item_writer_node`, `validation_node`, `regenerate_items_node` |
| 4. Triple review | A linguistic, a bias and a content reviewer comment in parallel | `reviewers_fanout_node` |
| 5. Decide and revise | The critic accepts the set or sends it to the meta editor. The loop runs for at most three rounds | `critic_node`, `meta_editor_node` |
| 6. Pre-calibration | Near-duplicates are removed and pseudo-factor analysis drops the weakest items. Three simulated experts rate the set, and one last revision and copy check follow | `pfa_pruning_node`, `expert_panel_node`, `expert_revision_node`, `finalize_node` |
| 7. Analytics | The similarity, factor, network and comparison analyses run in parallel. The synthetic pilot and the interview questions join them if you ask for them | `analytics_dispatch_node` |

<details>
<summary>Decision rules and default thresholds</summary>

- **Extra items.** The writer drafts 1.3 times the requested number and never more than 5 extra items. It drafts no extra items for sets of 12 or more.
- **Validation.** Each item gets a score from 1 to 10 on correspondence with the construct (weight 0.50), distinctiveness (0.25), clarity (0.15) and specificity (0.10). An item passes at a weighted score of 7.0. MAPIG rewrites the items below that score. It stops after three validation attempts, or after an earlier attempt once 150 seconds of the run have passed. With a time limit above 1800 seconds this point moves to one twelfth of the limit (20 minutes in local mode), and with a limit below 300 seconds it comes sooner.
- **Items that never pass.** When it stops, MAPIG drops items below 5.0 and flags the remaining items below 7.0 in the audit record. It keeps an item below 5.0 only when the set or a facet would otherwise have too few items. If the validator itself fails, items that it scored before and that were not rewritten keep their score. The others stay in the set with a placeholder score of 5.0, marked as not accepted, and the audit record says that the validation failed.
- **Reviews.** Reviewers rate each problem from 1 to 5. The meta editor receives problems rated 3 or higher.
- **Critic.** Clear cases are decided by fixed rules, and a language model decides borderline cases only. The loop also stops when the reviewers repeat largely the same comments as in the round before (a word overlap of 0.70 or more, checked from the third review on). Problems can then remain open, so read the review record in the downloaded file.
- **Duplicates.** Two items with an embedding similarity above 0.85 count as duplicates (0.913 with the default embedding model of local mode), and one is dropped. MAPIG keeps a near-duplicate only when its facet would otherwise fall below the minimum.
- **Reverse-keyed items.** All items are positively keyed. MAPIG does not follow a request for reverse-keyed items. If the writer labels an item as reverse-keyed all the same, MAPIG resets the label, and the audit record says how many items this concerns so that you can check their wording.
- **Bias types.** The bias reviewer looks for construct, linguistic, cultural reference, socioeconomic, context access, protected attribute and intersectional bias.

</details>

## Statistics and quality checks

Every statistic is computed before any respondent has answered an item. Badges in the interface show the method behind the values. When a statistic cannot be computed, MAPIG reports it as not estimable and fills in no default.

| Check | What it estimates | Source | Limits |
|---|---|---|---|
| Item similarity and pseudo-alpha | How close the item wordings are, measured by the cosine similarity of text embeddings. Pseudo-alpha applies the standardised alpha formula to that matrix | Hommel and Arslan (2025), Clark and Watson (1995) | These are not correlations between answers. MAPIG uses general embeddings and not the model that Hommel and Arslan trained, so their accuracy figures do not apply here. The band of 0.15 to 0.50 for mean similarity is borrowed from inter-item correlations as a rule of thumb |
| Pseudo-factor analysis | Factor loadings, congruence, recovery and fit in the similarity matrix | Varrasi et al. (2026), Suárez-Álvarez et al. (2026), Lorenzo-Seva and ten Berge (2006), Lorenzo-Seva et al. (2011) | The target structure is the one the facet mapper proposed. High recovery shows that the items follow that plan, and it is no evidence of construct validity. It needs at least 3 items |
| Network analysis | Item communities and pairs of items that overlap | Golino and Epskamp (2017), Christensen et al. (2023) | This network rests on embeddings and needs at least 4 items. The synthetic pilot adds a second network from simulated answers |
| Expert panel | Face and content judgement and the agreement between raters | Krippendorff (2018) | The three experts are language model roles and not people |
| Persona check | Items that different respondents may understand differently | Adapted from Keane and McNaughton (2026) | The personas are simulated. See the note on its threshold below |
| Convergent and discriminant comparison | Similarity between your items and two published instruments | Heuristic in MAPIG | It is no validity coefficient. It needs published item texts from a Perplexity search or the GPT-5.2 analytics option. Without Perplexity the instruments come from a short built-in list |
| Synthetic pilot (optional) | Cronbach's alpha, omega, parallel analysis, KMO and Bartlett's test on simulated answers | Classical test statistics | The answers come from 50 simulated respondents. Use it to sort items and never as sample evidence |

The persona check flags an item when the standard deviation of its ratings reaches 2. When all three default personas answer on the scale of 1 to 5, the largest possible value is 1.89, so the flag cannot appear. Compare the persona ratings yourself, or set `PERSONA_VALIDATOR_DISAGREEMENT_THRESHOLD=1`.

<details>
<summary>Factor and network statistics in detail</summary>

| Statistic | Meaning and cut-off used |
|---|---|
| Tucker's congruence | Agreement between the estimated loadings and the expected pattern. From 0.85 to 0.94 the similarity is fair, and above 0.95 two factors can be considered equal (Lorenzo-Seva & ten Berge, 2006). MAPIG labels the upper band excellent and starts it at 0.95 |
| Factor recovery | Share of facets where at least half of the items load highest on their own factor with a loading of 0.30 or more |
| RMSR | Average size of the residuals. Below 0.05 counts as good |
| CAF | Common part accounted for by the factors (Lorenzo-Seva et al., 2011). MAPIG reports the value and applies no cut-off |
| Pseudo-omega | Consistency estimated from the loadings. It is reported apart from pseudo-alpha |
| Identifiability | Based on the degrees of freedom of the factor model. A `saturated` model reproduces the matrix by design, so its fit values carry no information |
| Redundant pairs | Item pairs with a similarity above 0.75, or a weighted topological overlap of 0.25 or higher |
| Agreement | Krippendorff's alpha on the experts' verdicts. A warning appears below 0.60 |

- MAPIG applies these cut-offs to similarity matrices as rules of thumb. The published ones were developed for data from respondents.
- The factor analysis uses oblimin rotation. It falls back to unrotated principal components when that fails. Factor order and sign are arbitrary in this method, so MAPIG aligns both before it scores the solution (Mulaik, 2010).
- A convergent similarity above 0.85 is flagged because the items may be too close to the published instrument.
- Confidence intervals appear only in the synthetic pilot because no other analysis has a sample.
- If one analysis fails, its panel stays empty and the rest of the run finishes.

</details>

## Copy check and the encrypted library

MAPIG compares new items with published items in two ways. Both checks are off in mock mode.

- **Wording.** During the run, an item whose text is 0.80 or more similar to an item in the published library is rewritten up to two times. A last check removes any match that is left and adds a warning to the audit record.
- **Meaning.** After the run, items with an embedding similarity of 0.75 or more to a known scale are flagged. This check covers only the few scales in `data/known_instrument_items.py`, and only when one of them fits your construct.

The library ships encrypted as `data/published_item_library.json.enc` because the item texts are copyrighted. To use it, set `PUBLISHED_LIBRARY_KEY` in `.env`. The key is not public. Without it the wording check logs a warning and checks nothing.

You can use your own library instead. Save it as `data/published_item_library.json` and list the item texts under each scale name. MAPIG then uses this file and ignores the encrypted one.

```json
{"Scale name": ["First item text", "Second item text"]}
```

The file works without encryption. To encrypt it for sharing, delete the shipped encrypted file and run `venv/bin/python -m scripts.encrypt_item_library`. The script creates a key and saves it in `.env`.

**These checks do not guarantee that an item is original.** They know only the scales they are given. Compare the final items with the main published scales for your construct yourself.

## Models, cost and audit trail

| Agents | Default model | Setting |
|---|---|---|
| Facet mapper, item writer, linguistic reviewer, content reviewer, meta editor | `claude-sonnet-4-6` | `CLAUDE_MAIN_MODEL` |
| Validator | `claude-sonnet-4-6` first, then `claude-opus-4-6` for retries | `CLAUDE_MAIN_MODEL`, `VALIDATOR_MODEL` |
| Bias reviewer, critic, personas, expert panel, synthetic respondents | `gpt-5.4-mini` | `AUX_OPENAI_MODEL` |
| Three reviewers and critic when the critic option is on | `gpt-5.2` | `CHATGPT_CRITIC_MODEL` |
| Comparison judge when the analytics option is on | `gpt-5.2` | Fixed |
| Similarity and factor analysis | `text-embedding-3-large` | `EMBEDDING_MODEL`, `PFA_EMBEDDING_MODEL` |
| Literature search with Perplexity | `sonar-pro` | `PERPLEXITY_MODEL` |

The critic option (`use_chatgpt_critics`) is on by default in the web form and off by default in the API. In local mode one Ollama chat model and one embedding model do all of this work.

**Cost.** One paid run with 2 items in total cost about 0.36 USD in December 2026 with an earlier revision. Cost grows with the number of items and facets. The results of a paid run show its cost in US dollars. MAPIG uses the amount that OpenRouter bills, or the list prices of 21 December 2026 in [`backend/pricing.py`](./backend/pricing.py). The total covers the writing, review and check calls. It leaves out search, embeddings and the analytics calls. A billed call whose reply was cut off, filtered or not usable can be missing from the total for any agent, so the reported cost can be too low. A warning marks the total as partial when a model has no known price.

**Audit trail.** Every run returns an audit record with the run identifiers, the time, the number of rounds, the stop reason, the validation attempts and the cost for each group of models. It names the models that scored the items, the embedding model and the tokens used by each model that wrote, reviewed or checked items. It also lists warnings, for example for the run limit, items without a validator score, removed copies or a partial cost. The backend log adds one `LLM_CALL` line for each structured agent call. That line names the agent, the model, the time and the token counts. For the validator the token total stands in a separate line that starts with `Validated`.

## Reproducibility and limitations

- **What was tested.** This version passed its automated tests, and a complete run with local models was done on Linux during its preparation. It has not yet been run with paid models, deployed on Vercel or tested on Windows. The paid cost and the Windows run times on this page come from an earlier revision.
- **Generated items vary.** The same input can give different items on each run because model answers and search results vary. The default temperature of 0.2 lowers this variation and does not remove it. Newer Claude models receive no temperature at all.
- **Fixed parts.** Mock mode returns the same result each time. Network communities and simulated traits use a fixed random seed.
- **Models are retired.** Commit `c542278` holds the revision used for the benchmark study. Its default Claude model, `claude-sonnet-4-5`, was retired by its provider on 30 November 2026, so a rerun needs a newer model.
- **Record your settings.** The result names the mode, the embedding model and the models that wrote, reviewed and checked the items. It does not name the models behind the evidence search, the synthetic pilot, the interview questions or the optional GPT-5.2 scoring. Keep the backend log, the commit and your model settings with the exported JSON file.
- **Simulated judgement is not human judgement.** The reviewers, experts, personas and respondents are language models and can share the same blind spots. Have subject experts review the items, and test them with people from the target population.

| Folder | Content | Status |
|---|---|---|
| [`research/replication_benchmark/`](./research/replication_benchmark/FINDINGS.md) | Replication benchmark on the published items of the SWLS, Grit-S, UWES-9 and Copenhagen Burnout Inventory, with scripts, saved outputs and a report | The results date from 28 September 2026 and an earlier revision. The three scripts that save results stop while those results exist |
| [`research/expert_rating/`](./research/expert_rating/PROTOCOL.md) | Protocol, rubric and pilot forms for blinded expert ratings of generated and published items | Ratings are not included |
| [`data/benchmarks/`](./data/benchmarks/README.md) | Five items from each of five published scales. The evaluation page at `/evaluation` uses them | The improvement figures on that page compare with a fixed reference and not with a measured run |

## Reference

<details>
<summary>Configuration</summary>

MAPIG reads these settings from the environment or from `.env`. An unknown `APP_MODE` or text in place of a number stops `run_dev.py` with a message that names the setting. An unknown `SEARCH_PROVIDER` does not stop it, and MAPIG then uses only the evidence in `data/approved_sources`.

| Setting | Default | Use |
|---|---|---|
| `APP_MODE` | `mock` | `mock`, `claude`, `openai` or `azure` |
| `CLAUDE_API_KEY`, `OPENAI_API_KEY` | Unset | Keys for paid mode |
| `CLAUDE_BASE_URL` | Unset | Address of OpenRouter if you use it for Claude |
| `OPENAI_TEMPERATURE` | `0.2` | Leave it empty for models that accept only their own default |
| `SEARCH_PROVIDER` | `perplexity` | `perplexity`, `openalex`, `local` or `hybrid`. The first and last need a Perplexity key |
| `PERPLEXITY_DOMAIN_FILTER` | Empty | Domains for the literature search with Perplexity. The web form sends its own list |
| `PIPELINE_TIME_BUDGET_SECS` | `1800` | Time limit for one run. On Vercel it is always 300 |
| `DEDUP_THRESHOLD` | `0.85` | Similarity that marks two items as duplicates |
| `DERIVATIVE_GUARD_THRESHOLD` | `0.80` | Text similarity that marks an item as a copy |
| `PLAGIARISM_SIMILARITY_THRESHOLD` | `0.75` | Embedding similarity that flags an item after the run |
| `PUBLISHED_LIBRARY_KEY` | Unset | Key for the encrypted item library |
| `EXPERT_PANEL_ENABLED` | `true` | Turns the simulated expert panel on or off |
| `PERSONA_VALIDATOR_PERSONAS` | `3` | Number of personas. Use 0 to turn the check off |
| `PERSONA_VALIDATOR_DISAGREEMENT_THRESHOLD` | `2` | Standard deviation that flags an item |
| `SYNTHETIC_PILOT_ENABLED` | `false` | Turns the synthetic pilot on |
| `SYNTHETIC_N_RESPONDENTS` | `50` | Simulated respondents, at most 200 |
| `MAPIG_API_KEY` | Unset | Shared key that API calls must send. It limits cost and is no user login |
| `CORS_ORIGINS` | Ports 3000 and 9998 on this computer | Web addresses that may call the API. Add yours if you change `FRONTEND_PORT` |
| `BACKEND_PORT`, `FRONTEND_PORT` | `8000`, `3000` | Ports used by `run_dev.py`. If you change the first, set `NEXT_PUBLIC_API_URL` too |

**How the browser finds the backend.** The page calls `http://localhost:8000` on your computer and its own site on Vercel. Set `NEXT_PUBLIC_API_URL` to use another address, or `NEXT_PUBLIC_API_PROXY=1` to send calls through `/api/mapig` on the same site. Both values are built into the page, so rebuild it after a change.

**Protect the API with a key.** Set `MAPIG_API_KEY` and `NEXT_PUBLIC_API_PROXY=1`. The proxy adds the key on the server, so the browser never holds it. `MAPIG_BACKEND_URL` tells the proxy where the backend runs. The proxy forwards only run, status, evaluation, summary and health calls, and it refuses requests from other websites with status 403. If you host the page under your own web address outside Vercel, add that address to `CORS_ORIGINS`, including `https://`. It never forwards setup calls, so the **API & models** window is hidden and you set keys in `.env`.

</details>

<details>
<summary>API</summary>

| Endpoint | Purpose |
|---|---|
| `POST /v1/generate-items` | Run the pipeline and return the full result |
| `POST /v1/generate-items-stream` | Run the pipeline and stream progress as server-sent events |
| `GET /v1/runs/{thread_id}/status` | Status of a run, and its result when it is complete |
| `POST /v1/run-evaluation` | Compare generated items with the benchmark scales |
| `GET /v1/performance-summary` | Timing summary of the backend |
| `GET /healthz` | Health check |
| `GET /v1/setup-status`, `POST /v1/setup` | Used by the **API & models** window on this computer only |

The backend runs two generations at once, or one in local mode. It answers 429 when no place is free.

**Required fields.** `construct_name`, `construct_definition`, `target_population` and `response_scale`.

| Optional field | Default | Use |
|---|---|---|
| `item_count` | `5` | Items for each facet (2 to 50) |
| `min_items_per_facet` | `3` | Lowest number for each facet of a construct with several facets (1 to 10) |
| `is_unidimensional` | `false` | Set `true` for a single-factor construct |
| `constraints` | Empty | Extra writing rules. The standard rules always apply (no double-barrelled items, no idioms, low reading level, positive keying) |
| `construct_exclusions` | None | What the construct is not. It also names the construct for the discriminant comparison |
| `example_item`, `native_construct` | None | A style example and the construct name in another language |
| `cultural_group`, `language` | None, `English` | Cultural context and target language |
| `approved_domains`, `exclude_sources` | Empty | Domains for the literature search with Perplexity, and sources the search is told to avoid |
| `human_feedback`, `previous_items` | None, empty | Your comments and the items of an earlier round |
| `model_provider` | `claude` | `claude` or `openai` |
| `use_chatgpt_critics` | `false` | Runs the three reviewers and the critic on `CHATGPT_CRITIC_MODEL` |
| `use_gpt52_analytics` | `false` | Lets a GPT-5.2 judge estimate the comparison when no item texts are found |
| `include_qualitative` | `false` | Adds open interview questions for pre-testing |

| Output field | Content |
|---|---|
| `final_items` | Items with facet, polarity, rationale, citations and validation result |
| `audit` | Audit record of the run |
| `linguistic_feedback`, `bias_feedback`, `content_feedback`, `iteration_history` | Reviewer comments, in total and for each round |
| `correlation_matrix`, `pfa_result`, `ega_semantic` | Similarity, factor and network analysis |
| `expert_consensus`, `persona_validation` | Simulated expert and persona ratings |
| `comparison_instruments`, `convergent_validity_score`, `cross_construct_analysis`, `plagiarism_flags` | Comparison with published instruments |
| `synthetic_pilot`, `ega_synthetic`, `qualitative_questions` | Results of the optional steps |

</details>

<details>
<summary>Deployment on Vercel</summary>

MAPIG deploys as one Vercel project. Next.js serves the pages and `api/index.py` serves the FastAPI backend on the same domain.

Connect the repository to Vercel with the Next.js preset, add the settings of paid mode as environment variables and deploy. `NEXT_PUBLIC_API_URL` is needed only when the backend runs on another domain.

- `vercel.json` gives the backend 300 seconds for one run, so your plan must allow functions of that length. MAPIG shortens its steps when time runs out.
- Runs are kept in memory only and do not survive a restart of the function.
- Anyone who can open the site can start paid runs. Set `MAPIG_API_KEY` and `NEXT_PUBLIC_API_PROXY=1` to block direct API calls, and restrict access to the page itself with your host.
- With the proxy, each run uses two functions at once. If Vercel Deployment Protection is on, set `MAPIG_BACKEND_URL` to a domain it does not protect.

</details>

<details>
<summary>Tests and logs</summary>

The website tests and the linter ask for a newer Node.js than MAPIG itself. Use 20.19 or later in version 20, 22.13 or later in version 22, or version 24 and above.

```bash
venv/bin/python -m pip install pytest==9.0.2
APP_MODE=mock SEARCH_PROVIDER=local venv/bin/python -m pytest tests
npm run type-check
npm run lint
npx vitest run
npm run build
```

The same checks run on GitHub for every pull request.

| Log line | Content |
|---|---|
| `STEP_START`, `STEP_END` | Start, end and duration of each node |
| `LLM_CALL`, `COST_UNPRICED` | Each structured model call, and a model without a known price |
| `EVIDENCE_DEPTH`, `DERIVATIVE_GUARD` | Number of evidence passages, and results of the copy check |
| `VALIDATOR_FAIL_DETAIL`, `VALIDATION_RETRY_TRIGGER` | Scores of failed items and the reason for a rewrite |
| `CRITIC_DECISION`, `STAGNATION_CHECK` | Each decision to accept or revise |
| `PFA_VERDICT`, `EXPERT_PANEL`, `PERSONA_VALIDATOR`, `COMPARISON_PHASE` | Progress of the later checks |

</details>

<details>
<summary>Repository structure</summary>

```text
api/index.py                      Vercel entry point for the backend
backend/main.py                   FastAPI routes and progress stream
backend/graph.py                  LangGraph workflow
backend/schemas.py                Request and result models
backend/settings.py               Settings and defaults
backend/agents/                   Agents, model routing, copy check, input cleaning
backend/analytics/                Pseudo-alpha, networks, agreement, classical statistics
backend/evaluation/               Comparison with the benchmark scales
backend/prompts/                  Prompts of the agents
src/                              Next.js web interface
public/                           Pipeline diagram
data/approved_sources/            Local evidence library, open for your own Markdown files
data/                             Item library, known scales, benchmark scales, style guide
scripts/                          Library encryption and a live evaluation script
scripts/Modelfile                 Local model definition
tests/                            Backend tests
research/replication_benchmark/   Replication benchmark
research/expert_rating/           Expert rating protocol and forms
docs/decisions.md                 Reasons behind settings the code does not explain
docs/AGENT-READ.md                Setup steps for a coding assistant
run_dev.py                        Starts the backend and the web interface together
```

</details>

## How to cite

Please cite the software and name the commit you used.

> van Zyl, L. E. (2026). *MAPIG: Multi-agent psychometric item generator* [Computer software]. GitHub. https://github.com/llewellynvz/mapig-multi-agent-psychometric-item-generator

The details of the accompanying article will be added here when they are available.

## Contributors

- Llewellyn van Zyl created and maintains MAPIG ([psynalytics.com](https://www.psynalytics.com), [llewellynvanzyl.com](https://www.llewellynvanzyl.com), [@llewellynvz](https://github.com/llewellynvz))
- Leon De Beer contributed the replication benchmark, local mode, the setup window, the copy check and cost reporting

Issues and pull requests are welcome on [GitHub](https://github.com/llewellynvz/mapig-multi-agent-psychometric-item-generator/issues).

## License

Proprietary. Personal, academic, and internal research use is permitted. Redistribution and commercial use are not.

## References

- American Educational Research Association, American Psychological Association, & National Council on Measurement in Education. (2014). *Standards for educational and psychological testing*.
- Christensen, A. P., Garrido, L. E., & Golino, H. (2023). Unique variable analysis: A network psychometrics method to detect local dependence. *Multivariate Behavioral Research*, *58*(6), 1165–1182. https://doi.org/10.1080/00273171.2023.2194606
- Clark, L. A., & Watson, D. (1995). Constructing validity: Basic issues in objective scale development. *Psychological Assessment*, *7*(3), 309–319. https://doi.org/10.1037/1040-3590.7.3.309
- DeVellis, R. F., & Thorpe, C. T. (2021). *Scale development: Theory and applications* (5th ed.). Sage.
- Golino, H. F., & Epskamp, S. (2017). Exploratory graph analysis: A new approach for estimating the number of dimensions in psychological research. *PLOS ONE*, *12*(6), e0174035. https://doi.org/10.1371/journal.pone.0174035
- Hommel, B. E., & Arslan, R. C. (2025). Language models accurately infer correlations between psychological items and scales from text alone. *Advances in Methods and Practices in Psychological Science*, *8*(4), Article 25152459251377093. https://doi.org/10.1177/25152459251377093
- Jena, L. K., & Pradhan, S. (2018). Conceptualizing and validating workplace belongingness scale. *Journal of Organizational Change Management*, *31*(2), 451–462. https://doi.org/10.1108/JOCM-05-2017-0195
- Keane, D., & McNaughton, R. (2026). *Using generative AI to enhance psychometric scale development in market research*. SSRN. https://doi.org/10.2139/ssrn.7806267
- Kline, P. (2015). *A handbook of test construction: Introduction to psychometric design*. Routledge.
- Krippendorff, K. (2018). *Content analysis: An introduction to its methodology* (4th ed.). Sage.
- Lee, P., Son, M., & Jia, Z. (2026). AI-powered automatic item generation for psychological tests: A conceptual framework for an LLM-based multi-agent AIG system. *Journal of Business and Psychology*, *41*(1), 71–99. https://doi.org/10.1007/s10869-025-10067-y
- Lorenzo-Seva, U., & ten Berge, J. M. F. (2006). Tucker's congruence coefficient as a meaningful index of factor similarity. *Methodology*, *2*(2), 57–64. https://doi.org/10.1027/1614-2241.2.2.57
- Lorenzo-Seva, U., Timmerman, M. E., & Kiers, H. A. L. (2011). The Hull method for selecting the number of common factors. *Multivariate Behavioral Research*, *46*(2), 340–364. https://doi.org/10.1080/00273171.2011.564527
- Mulaik, S. A. (2010). *Foundations of factor analysis* (2nd ed.). CRC Press.
- Suárez-Álvarez, J., He, Q., Guenole, N., & D'Urso, D. (2026). Using artificial intelligence in test construction: A practical guide. *Psicothema*, *38*(1), 1–12. https://doi.org/10.70478/psicothema.2026.38.01
- Varrasi, S., Platania, G. A., Castellano, S., Ferraioli, F., Massimino, S., Vicario, C. M., Di Nuovo, S., & D'Urso, E. D. (2026). Expanding psychometrics with pretrained language models: Evaluating pseudo-factor analysis in applied and multilingual contexts. *Methods in Psychology*, *14*, 100244. https://doi.org/10.1016/j.metip.2026.100244
