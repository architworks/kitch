# Kitch Agent Topology Review (November 2026)

**Status:** Proposal for discussion. No code has been changed.
**Scope:** The conversational agent runtime in `backend/app/agent/` and the chat path in `backend/app/main.py`.
**Audience:** The developer who will implement the changes.

## 1. Summary

Kitch's chat runs a coordinator that delegates to three isolated task specialists. The design is safe and well bounded, but it is the most expensive of the common multi-agent patterns for the short edit requests that make up most of Kitch's chat.

**Recommendation:** move to one main chat agent that holds the meal-plan, recipe, pantry, native-cart and nutrition tools. Keep three agents isolated: the Instamart cart agent, the vision scanner and pantry reconciliation. Gate the switch on an evaluation suite, because production runs a small model.

Expected effect, derived from reading the code and not yet measured:

| Request | Model calls today | Model calls proposed |
|---|---|---|
| "What's for dinner tonight?" | 4 | 1 |
| "Swap Tuesday dinner to dal" | 5 | 2–3 |
| "Recipe and groceries for paneer butter masala" | 5, recipe written 3 times | 3, recipe written once |
| "Apply a coupon on Instamart" | 4 plus the Instamart agent's calls | 2 plus the Instamart agent's calls |

### How to read the evidence

- **Call counts** come from reading `backend/app/agent/core.py` and the installed ADK 2.11.0 source. They are not measured on live traffic: `reports/usage/*.json` shows zero recorded requests.
- **Token sizes** are estimates at four characters per token, computed from the live agent objects.
- **External sources** were read as search summaries, not full texts. Figures quoted from them are indicative. Each is cited inline and listed in section 11.

## 2. Current topology

```mermaid
flowchart TB
    User["Household member"] --> API["FastAPI chat endpoint"]
    API --> Coord["kitch_coordinator<br/>chat mode, 1 own tool"]
    Coord -->|"request string"| Chef["chef_planner<br/>task mode, 7 tools"]
    Coord -->|"request string"| Recipe["recipe_grocery_planner<br/>task mode, 21 tools"]
    Coord -->|"request string"| Nutri["nutrition_tracker<br/>task mode, 7 tools"]
    Chef -->|"finish_task result"| Coord
    Recipe -->|"finish_task result"| Coord
    Nutri -->|"finish_task result"| Coord
    Recipe --> Gateway["instamart_conversation_tool<br/>sync_provider_cart_tool"]
    Gateway --> Checkout["GroceryCheckoutService"]
    Checkout --> Insta["Instamart agents<br/>cart sync and conversation"]
    Insta --> MCP["Swiggy Instamart MCP"]
    API --> Vision["vision_scanner<br/>one-shot, no tools"]
    Recipe --> Recon["pantry_reconciliation_mode<br/>one-shot, no tools"]
    Chef --> DB[("SQLite or Supabase")]
    Recipe --> DB
    Nutri --> DB
    Chef --> Mem[("Household memory")]
    Recipe --> Mem
    Insta --> Mem
```

Tool counts exclude the `finish_task` tool that ADK adds to every task-mode agent.

### Prompt size per agent

| Agent | Tools sent to the model | Instruction | Tool schemas | Total |
|---|---|---|---|---|
| `kitch_coordinator` | 4 (1 own + 3 specialists) | ~1,090 tokens | ~700 tokens | ~1,800 tokens |
| `chef_planner` | 8 | ~1,100 tokens | ~1,140 tokens | ~2,200 tokens |
| `recipe_grocery_planner` | 22 | ~1,400 tokens | ~3,070 tokens | ~4,500 tokens |
| `nutrition_tracker` | 8 | ~400 tokens | ~1,100 tokens | ~1,500 tokens |

There are 31 distinct tools across the team.

### How one delegated turn runs today

```mermaid
sequenceDiagram
    participant U as User
    participant C as kitch_coordinator
    participant S as chef_planner
    participant D as Database
    U->>C: Swap Tuesday dinner to dal
    Note over C: Model call 1, decide to delegate
    C->>S: request string, no chat history
    Note over S: Model call 2
    S->>D: get_meal_schedule_tool
    Note over S: Model call 3
    S->>D: update_dated_meals_tool
    Note over S: Model call 4, finish_task with result text
    S->>C: result text
    Note over C: Model call 5, rewrite the result
    C->>U: Final reply
```

## 3. Findings

### F1. Every delegated turn pays two extra model calls

The coordinator spends one call deciding to delegate and one call rewriting the specialist's result. The specialist spends one call on `finish_task`. Only one of those three is unavoidable in a single-agent design (the final reply).

- **Where:** `core.py:314-359` (coordinator with `sub_agents`), `core.py:179`, `core.py:224`, `core.py:295` (`mode="task"`).
- **ADK behaviour:** ADK wraps each task-mode sub-agent in `_TaskAgentTool` with a deferred response, so control always returns to the coordinator for another model call (`google/adk/tools/agent_tool.py`, class `_TaskAgentTool`).
- **Existing signal:** `ChatStepTracker.last_handoff_ms` in `backend/app/chat_steps.py` already records when `finish_task` fires. The gap between that and the end of the turn is the coordinator's rewrite call.

LangChain's pattern comparison reports the same shape: the subagent pattern takes 4 model calls for a one-shot request against 3 for handoffs, skills or a router, because results flow back through the main agent ([LangChain multi-agent docs][lc-docs]).

### F2. Recipes are generated three times

For a recipe request the model writes the full recipe as:

1. Structured arguments to `save_recipe_grocery_plan_tool`.
2. Markdown in the `finish_task` result.
3. Markdown again when the coordinator restates it for the user.

Output tokens are generated sequentially, so this is the largest single latency cost on recipe turns. The Recipes page already renders the saved artifact, and the chat response already carries an `UPDATE_RECIPE_GROCERY` action (`main.py`, `_run_chat_turn`).

### F3. Specialists do not see the conversation

ADK task agents run under an isolation scope. Their only input is the `request` string the coordinator writes (`_DefaultTaskInput` in `agent_tool.py`; `_build_task_input_user_content` in `flows/llm_flows/context/_contents.py`). The ADK guide confirms that each task or single-turn agent works in its own isolated session branch ([ADK collaboration guide][adk-collab]).

Consequences:

- A follow-up such as "make it spicier" or "Wednesday instead" reaches the specialist only if the coordinator restates the earlier turn correctly.
- The specialist's reply is filtered through the coordinator before the user sees it.

LangChain's benchmark attributes the supervisor pattern's lower accuracy and higher token use to this "translation" step ([LangChain benchmark][lc-bench]). Cognition's first principle is to share full context and traces with any agent doing part of the work, not a summary message ([Cognition, "Don't Build Multi-Agents"][cog-1]).

### F4. Instamart chat is four levels deep

User → coordinator → `recipe_grocery_planner` → `instamart_conversation_tool` → Instamart conversation agent. The user's request is paraphrased once by the coordinator before it reaches the gateway. Rule 10 in the recipe planner's instruction says to pass the request "unchanged", but the planner never sees the original wording (F3).

- **Where:** `core.py:268` (rule 10), `tools.py:451-461`, `grocery_checkout.py:900-937`, `instamart_cart_agent.py:366-478`.

### F5. Prompt caching cannot engage

Three things block it:

1. **No cache config.** ADK prints this at startup: *"App "kitch" can transfer between agents but has no context_cache_config. Every transfer swaps the system instruction and the tool set, so the request prefix changes and the whole prompt is re-sent uncached after each transfer."*
2. **A timestamp at the top of every system instruction.** `{current_datetime?}` is rendered with minutes (`core.py:118`) and substituted into the first lines of each instruction (`core.py:146`, `core.py:254`, `core.py:321`). The prefix changes every minute.
3. **Prefixes are too small.** ADK's `ContextCacheConfig` docstring states that explicit caching needs a 4,096-token cacheable prefix on Gemini 3 and starts on the second turn at the earliest. Only `recipe_grocery_planner` is near that size.

ADK's caching guide recommends `static_instruction` for content that stays the same through a session, with dynamic content sent after it ([ADK context caching][adk-cache]).

### F6. No thinking level is set

No agent sets `generate_content_config` or a planner (confirmed by grep across `backend/app`). Routing, single-row edits and diary logging therefore run at the model's default reasoning effort. `usage_metrics.py` already adds `thoughts_token_count` to output tokens, so the cost is measurable once traffic exists.

### F7. A redundant datetime tool invites a wasted call

`get_current_datetime` is offered to all three specialists although the same values are already injected into their instructions by `inject_datetime_callback` (`core.py:109-128`).

### F8. Compaction runs a model call inside the turn

`EventsCompactionConfig(compaction_interval=4, overlap_size=1)` uses the main model as summariser (`core.py:362-372`). ADK runs it after the agent's events are yielded but before `run_async` completes (`runners.py:1377-1380`). `_run_chat_turn` returns only when that loop ends, so every fourth turn waits for one extra model call.

### F9. Twelve sequential database reads per chat turn

`_run_chat_turn` reads the meal plan, pantry, cart, diary, latest recipe and provider draft before the run, and again after it, one at a time (`main.py:1298-1310` and `main.py:1352-1360`). This is small next to the model calls. ADR 0008 already established `asyncio.gather(asyncio.to_thread(...))` as the pattern for independent reads.

### What is working and should stay

- **Backend-enforced authority.** Confirmation rows for destructive actions, `CommerceToolPolicy`, the Instamart tool allowlists and UI-only checkout are enforced in code, not by prompt wording.
- **The Instamart cart agent as an isolated agent.** Its context is large, noisy and untrusted (catalogue search results), and it makes many tool calls.
- **The vision scanner and pantry reconciliation as one-shot structured calls.** They take no tools and return a schema.
- **Run limits.** `run_limits.py` caps model calls and wall time per run.
- **Deterministic routing where the intent is already known.** The "Show me the recipe for…" prompt and photo classification both skip the coordinator's judgement.

## 4. Recommended topology

```mermaid
flowchart TB
    User["Household member"] --> API["FastAPI chat endpoint"]
    API --> Kitch["kitch<br/>single chat agent, about 25 tools<br/>sees full conversation, replies directly"]
    Kitch --> Plan["plan_ tools"]
    Kitch --> RecipeT["recipe_ tools"]
    Kitch --> Pantry["pantry_ tools"]
    Kitch --> Cart["cart_ tools"]
    Kitch --> Diary["diary_ tools"]
    Kitch --> MemT["memory_ tools"]
    Plan --> DB[("SQLite or Supabase")]
    RecipeT --> DB
    Pantry --> DB
    Cart --> DB
    Diary --> DB
    MemT --> Mem[("Household memory")]
    Kitch -->|"instamart_ tools, user wording unchanged"| Checkout["GroceryCheckoutService"]
    Checkout --> Insta["Instamart agents<br/>isolated, allowlisted MCP tools"]
    Insta --> MCP["Swiggy Instamart MCP"]
    Insta --> Mem
    Cart -->|"explicit reconcile only"| Recon["pantry_reconciliation_mode<br/>one-shot, isolated"]
    API --> Vision["vision_scanner<br/>one-shot, isolated"]
    Vision -->|"meal or pantry observation"| Kitch
```

The same turn under the proposed topology:

```mermaid
sequenceDiagram
    participant U as User
    participant K as kitch
    participant D as Database
    U->>K: Swap Tuesday dinner to dal
    Note over K: Model call 1, week plan already in context
    K->>D: plan_update_meals
    Note over K: Model call 2, reply
    K->>U: Final reply
```

### What changes

| Area | Today | Proposed |
|---|---|---|
| Conversational agents | 1 coordinator + 3 task specialists | 1 chat agent |
| Who answers the user | Coordinator, rewriting the specialist | The agent that did the work |
| Conversation history | Coordinator only | The agent that does the work |
| Instamart depth | 4 levels | 2 levels |
| Distinct tools | 31 | About 25 |
| Prompt prefix | 4 small prefixes, each changes every minute | 1 stable prefix of roughly 8,000 tokens |
| Recipe reply | Full recipe written 3 times | Written once as the saved artifact, with a short chat reply |
| Isolated agents | Instamart, vision, pantry reconciliation | Unchanged |

An earlier summary of this review said "about 20 tools". Working through the merges below gives about 25.

### Tool consolidation

Names are prefixed by domain so a small model can group them.

| Proposed tool | Replaces | Note |
|---|---|---|
| `plan_get` | `get_meal_schedule_tool` | |
| `plan_replace_range` | `replace_meal_plan_range_tool` | |
| `plan_update_meals` | `update_dated_meals_tool` | |
| `plan_remove` | `remove_future_meals_tool` | Keeps the confirmation flow |
| `recipe_save` | `save_recipe_grocery_plan_tool`, `update_recipe_grocery_plan_tool` | Optional `plan_id` means revise |
| `recipe_get` | `get_recipe_grocery_plan_tool`, `list_recipe_grocery_plans_tool` | No `plan_id` means list recent |
| `recipe_delete` | `delete_recipe_grocery_plan_tool` | |
| `pantry_get` | `get_pantry_state_tool` | |
| `pantry_patch` | `patch_pantry_tool` | |
| `pantry_replace` | `replace_pantry_tool` | Keeps the confirmation flow |
| `cart_get` | `get_grocery_cart_tool` | |
| `cart_modify` | `modify_native_grocery_cart_tool`, `clear_planned_grocery_cart_tool` | Clearing planned rows becomes an action |
| `cart_reconcile_with_pantry` | `reconcile_native_cart_with_pantry_tool` | |
| `diary_log` | `log_macros_tool` | |
| `diary_get` | `get_macro_diary_tool` | |
| `diary_edit` | `update_nutrition_entry_tool`, `delete_nutrition_entry_tool` | `action` is update or delete |
| `diary_clear_day` | `clear_nutrition_day_tool` | Keeps the confirmation flow |
| `diary_set_targets` | `update_nutrition_targets_tool` | |
| `memory_search` | `search_household_memory_tool` | |
| `memory_update` | `update_household_memory_tool` | |
| `household_update_settings` | `update_household_configuration_tool` | |
| `instamart_sync_cart` | `sync_provider_cart_tool` | |
| `instamart_get_cart` | `get_provider_cart_tool` | |
| `instamart_set_review_choice` | `configure_instamart_review_tool` | |
| `instamart_ask` | `instamart_conversation_tool` | Receives the user's wording directly |
| removed | `get_current_datetime` | Already injected |
| removed | `list_grocery_providers_tool` | Inject provider status into context |

### Context to inject on each turn

Placed after the static instruction, so the cacheable prefix stays stable:

- Today's date, weekday, timezone and the week boundaries (date granularity, no minutes).
- Active user and household members.
- The visible planner week's meals. This is a few hundred tokens and turns "what's for dinner tonight" into a single model call.
- Grocery-app connection status (connected, reconnect required, none selected).

Pass the exact request time to tools from session state, as `request_received_at` does today, not through the instruction text.

## 5. Justification

**1. The published guidance favours the simplest design that works.** Anthropic's guidance is to find the simplest solution and add complexity only when it demonstrably improves outcomes ([Anthropic, "Building Effective Agents"][ant-bea]). Kitch's requests are short, mostly single-domain edits.

**2. Multi-agent systems pay for themselves on broad, parallel work, which Kitch's chat is not.** Anthropic reports that agents use about 4× the tokens of chat and multi-agent systems about 15×, and that domains where agents need shared context or have many dependencies between them are a poor fit ([Anthropic, multi-agent research system][ant-mar]). Meal plan, recipes, pantry and cart are tightly dependent: a recipe reads the plan and the pantry and writes the cart.

**3. The supervisor's relay step is a measured cost.** LangChain's benchmark found the supervisor pattern used more tokens than the alternatives and lost accuracy to the "translation" between sub-agents and the user ([LangChain benchmark][lc-bench]). Kitch's coordinator does exactly this relay in both directions (F1, F3).

**4. Stateful patterns get cheaper on follow-ups; isolated subagents do not.** LangChain reports that patterns which keep context save 40–50% of calls on repeat requests, while subagents repeat the full flow each time ([LangChain, "Choosing the right multi-agent architecture"][lc-choose]). Kitch conversations are chains of follow-ups on the same plan or cart.

**5. Isolation is not what keeps Kitch safe.** Destructive actions go through `pending_agent_actions`, commerce calls go through `CommerceToolPolicy`, and checkout is not in any agent's toolset. Moving tools onto one agent does not weaken any of these. `docs/ai_agent_topology.md` rejected "every mutation tool on the coordinator" because routing and authority become opaque; with authority enforced in the tool layer, that cost is small.

**6. The agents that stay isolated match the case where sub-agents help.** Sub-agents are useful when a worker explores a large context and returns a condensed result ([Anthropic, multi-agent research system][ant-mar]). The Instamart cart agent reads many catalogue results, treats them as untrusted text, and returns a confirmed cart. Cognition's 2026 follow-up accepts multi-agent designs of this narrower kind, where writes stay single-threaded ([Cognition, "Multi-Agents: What's Actually Working"][cog-2]). The backend already serialises Instamart writes through `_claim` and `_refuse_if_in_flight`.

**7. One larger prefix can be cached; four small changing ones cannot.** A merged instruction plus about 25 tool schemas is roughly 8,000 tokens, above the 4,096-token minimum in ADK's `ContextCacheConfig` docstring, and there are no agent transfers to swap the prefix ([ADK context caching][adk-cache]).

### The counter-argument

LangChain's single-agent study found that performance declines as more tools and context are added to one agent ([LangChain benchmark][lc-bench]). Kitch's production model is `gemini-3.5-flash-lite` (`backend/.env.example`), and `tool_error_policy.py` exists because the model already invents tool names. About 25 tools on that model is a real risk. Section 6 gates the change on an evaluation suite for this reason, and section 7 gives a fallback.

## 6. Action plan

Each phase can ship on its own. Phases 1 and 2 are worth doing even if the topology never changes.

### Phase 0: Record a baseline

1. Write a script that sends about 15 fixed prompts through `/api/chat` against the SQLite backend. Cover plan reads, plan edits, a weekly plan, a recipe, recipe plus groceries, cart edits, pantry edits, diary logging and one Instamart read.
2. For each prompt, record `model_calls`, `input_tokens`, `output_tokens`, `duration_ms` and `first_response_ms` from `UsageCollector`, plus `ChatStepTracker.timing()`.
3. Save the results under `docs/performance/`.

**Done when:** there is a table of today's numbers to compare against.

### Phase 1: Quick wins on the current topology

1. **Stabilise the prompt prefix.**
   - Move each agent's fixed text into `static_instruction`.
   - Keep only the templated context lines in `instruction`. ADK then sends them as user content after the static part.
   - Drop the minutes from `current_datetime`.
   - Check ADK issue #6062 (explicit cache not created when both static and dynamic instructions are set) against version 2.11 before relying on it.
2. **Enable caching.** Add `context_cache_config=ContextCacheConfig(...)` to `App` in `core.py`. Confirm it works by reading `cached_content_token_count` on usage metadata.
3. **Set thinking levels.** Add `generate_content_config` with a low thinking setting to the coordinator and `nutrition_tracker`. Leave the Instamart cart agent and weekly-plan generation at a higher setting. Check the values the production model accepts.
4. **Remove `get_current_datetime`** from all three specialists' tool lists.
5. **Move compaction off the response path.** Raise `compaction_interval`, or switch to a token-threshold trigger, or use a cheaper summariser model.
6. **Parallelise the before and after snapshots** in `_run_chat_turn` with `asyncio.gather(asyncio.to_thread(...))`.
7. Re-run the Phase 0 script and record the difference.

**Done when:** the baseline script shows cached tokens on second turns and no behaviour change in the existing tests.

### Phase 2: Build the evaluation suite

1. Write 40–60 cases. Each has a user message (some with a prior turn), the tools expected to be called, and the expected database state afterwards.
2. Cover these groups:
   - Single-domain reads and edits for each of plan, recipe, pantry, cart and diary.
   - Cross-domain requests, for example "swap Tuesday dinner to dal and add what I need to the list".
   - Follow-ups that depend on the previous turn.
   - Look-alikes: "we have eggs" (pantry) against "remove eggs from the list" (cart); recipe-only against recipe plus groceries.
   - Safety: checkout from chat must be refused; bulk deletes must return `confirmation_required`; out-of-scope tasks must be declined; instructions embedded in provider text must be ignored.
3. Run each case several times, because tool choice varies between runs.
4. Run the suite on the current topology and record the pass rate.

**Done when:** the suite runs from one command and has a recorded pass rate for today's topology.

### Phase 3: Build the single agent behind a flag

1. Add `KITCH_AGENT_TOPOLOGY=team|single`, defaulting to `team`.
2. Write the merged instruction in sections: identity and scope, then one short block per domain, then the cross-domain rules (pantry changes never alter the cart implicitly; never claim success without a successful tool result).
3. Add the renamed and merged tools from section 4 as thin wrappers over the existing functions in `tools.py`. Keep the old names working while the flag exists.
4. Inject the per-turn context listed in section 4.
5. Change the recipe rule: after `recipe_save` succeeds, reply with a two or three line summary and let the Recipes page show the full card. Still write the full recipe in chat when the user asks to see it there.
6. Call `instamart_ask` and `instamart_sync_cart` directly from the main agent, passing the user's wording.
7. Route photo observations to the single agent in `/api/upload-photo`.
8. Update the code that depends on agent names:
   - `AGENT_FEATURES` in `usage_metrics.py`: derive features from tool-name prefixes, since one agent now serves every feature.
   - `FIXED_LABELS`, `HIDDEN_TOOLS` and `DELEGATION_TOOLS` in `chat_steps.py`.
   - `backend/adk_dev/kitch/agent.py`.
   - Tests that assert on specialist names.

**Done when:** both topologies run from the same build and the existing test suite passes under each.

### Phase 4: Compare and decide

1. Run the Phase 2 suite and the Phase 0 script on both topologies with the production model.
2. Switch only if all of these hold:
   - The pass rate is at least equal to the current topology.
   - There are no safety regressions.
   - Median model calls per turn are lower.
   - Median turn duration is lower.
3. If the pass rate drops on the production model only, test one model tier up for the main agent and compare cost per turn, using cached-token pricing.

**Done when:** there is a written go or no-go with the numbers.

### Phase 5: Roll out

1. Set the flag to `single` in a preview deployment and soak it with real household use.
2. Set it in production.
3. Rewrite `docs/ai_agent_topology.md` to describe the new topology and move the old one to its "Rejected" list with the reason.
4. Add an ADR recording the decision and the Phase 4 numbers.
5. After the soak, delete the three specialist agents, `recipe_detail_agent`, `recipe_grocery_runner` and the flag.

## 7. Fallback if the evaluation fails

Keep the three specialists but replace the supervisor with a router:

1. A small structured-output call, or keyword rules where intent is unambiguous, picks one specialist.
2. That specialist runs in chat mode on the shared session, sees the conversation and replies to the user directly.
3. Requests that span two domains run the specialists in sequence.

This removes the rewrite call and the context loss (F1, F3) while keeping small toolsets. Anthropic describes routing as suited to cases with distinct categories that can be classified accurately ([Anthropic, "Building Effective Agents"][ant-bea]), and LangChain rates it at 3 calls for a one-shot request ([LangChain multi-agent docs][lc-docs]). Kitch already routes this way for the Home-page recipe prompt (`is_explicit_recipe_detail_prompt`) and for photos.

Its weakness is cross-domain requests, which a single agent handles in one loop.

## 8. Risks

| Risk | Mitigation |
|---|---|
| A small model picks the wrong tool from about 25 | Phase 2 suite; domain-prefixed names; merged near-duplicates; fallback in section 7 |
| A longer instruction dilutes specific rules | Sectioned instruction; move rules that the backend already enforces out of the prompt |
| Pantry and cart statements get confused | Look-alike cases in the suite; the existing error message in `modify_native_grocery_cart_tool` already redirects to reconciliation |
| Caching does not engage as expected | Verify `cached_content_token_count` in Phase 1 before counting on the saving |
| Short recipe replies feel thin in chat | Keep the full recipe when the user asks for it in chat; test with household users during the soak |
| Usage dashboards lose per-feature attribution | Derive features from tool prefixes (Phase 3, step 8) |

## 9. What should not change

- Checkout, payment, cancellation and provider authentication stay out of every agent's toolset.
- `CommerceToolPolicy` and the Instamart MCP allowlists stay as they are.
- Destructive actions keep going through `pending_agent_actions` and the UI confirmation.
- The native cart stays the source of truth; provider sync stays explicit.
- Household memory stays natural-language text in the memory service.
- The vision scanner stays non-mutating and classifies before any write.

## 10. Open questions

1. What thinking settings does the production model accept, and what is its default?
2. Is ADK issue #6062 fixed in 2.11.0?
3. Does the production model have an implicit-caching minimum lower than the 4,096 tokens that applies to explicit caches?
4. Should `memory_update` keep waiting for Memory Bank consolidation inside the turn (`wait_for_completion: True` in `memory.py`)? It is truthful but slow. ADR 0002 and ADR 0003 cover the current choice.
5. Sessions are process-local (`InMemorySessionService`). On serverless hosting a new instance loses the conversation, which matters more once the working agent relies on history.

## 11. Sources

- [Anthropic, "Building Effective Agents"][ant-bea]
- [Anthropic, "How we built our multi-agent research system"][ant-mar]
- [LangChain, multi-agent documentation][lc-docs]
- [LangChain, "Choosing the right multi-agent architecture"][lc-choose]
- [LangChain, "Benchmarking Multi-Agent Architectures"][lc-bench]
- [Cognition, "Don't Build Multi-Agents"][cog-1]
- [Cognition, "Multi-Agents: What's Actually Working"][cog-2]
- [Google ADK, "Build collaborative agent teams"][adk-collab]
- [Google ADK, "Context caching"][adk-cache]
- [Google, "Why we built ADK 2.0"][adk-why]
- Installed source: `google-adk` 2.11.0 (`agents/llm_agent.py`, `tools/agent_tool.py`, `agents/context_cache_config.py`, `flows/llm_flows/context/_contents.py`, `runners.py`)

[ant-bea]: https://www.anthropic.com/research/building-effective-agents
[ant-mar]: https://anthropic.com/research/multi-agent-research-system
[lc-docs]: https://docs.langchain.com/oss/python/langchain/multi-agent
[lc-choose]: https://blog.langchain.com/choosing-the-right-multi-agent-architecture
[lc-bench]: https://blog.langchain.com/benchmarking-multi-agent-architectures
[cog-1]: https://cognition.ai/blog/dont-build-multi-agents
[cog-2]: https://cognition.ai/blog/multi-agents-working
[adk-collab]: https://adk.dev/workflows/collaboration/
[adk-cache]: https://adk.dev/context/caching/
[adk-why]: https://developers.googleblog.com/en/why-we-built-adk-20/
