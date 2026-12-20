# Kitch AI Agent Topology and Authority

This is the authoritative description of the Gemini + Google ADK topology, domain ownership, memory, and authority boundaries.

## Topology

```mermaid
flowchart TB
    User[Household member] --> API[FastAPI]
    API --> MainRunner[Long-lived ADK App + Runner]
    MainRunner --> Kitch[AGENT: kitch]
    Kitch --> PlanTools[TOOLS: dated meal-plan read/write/remove]
    Kitch --> KitchenTools[TOOLS: recipe, grocery list, pantry]
    Kitch --> NutritionTools[TOOLS: diary read/log/correct/delete, goals]
    Kitch --> Settings[TOOL: household settings]
    Kitch --> MemoryTools[TOOLS: household memory search/update]
    PlanTools --> Storage[(Selected structured storage)]
    KitchenTools --> Storage
    NutritionTools --> Storage
    Settings --> Storage
    MemoryTools --> Memory[(Selected ADK memory service)]
    Kitch --> ProviderTools[TOOLS: Instamart sync, read, review choice, ask]
    ProviderTools --> Checkout[GroceryCheckoutService]
    Checkout --> InstamartAgent[AGENTS: instamart_cart_agent, instamart_conversation_agent]
    InstamartAgent --> MemoryTools
    InstamartAgent --> Policy[CommerceToolPolicy]
    Policy --> InstamartMCP[Swiggy Instamart MCP]
    subgraph OneShot[One-shot non-mutating runtimes]
        Vision[AGENT: vision_scanner]
        Recon[AGENT: pantry_reconciliation_mode]
    end
    API --> Vision
    Vision -->|meal or pantry observation| Kitch
    Vision -->|ambiguous| Clarify[No mutation; ask user]
    KitchenTools -->|explicit reconcile only| Recon
```

Every box labelled `AGENT` is a Gemini-backed ADK `LlmAgent`. Tools and
services are ordinary Python. SQLite or Supabase provides durable structured
state. ADK in-memory memory or Vertex AI Memory Bank provides flexible
household context. Conversation sessions remain process-local and
intentionally temporary.

`kitch` is the only conversational agent. It sees the whole conversation, holds
every household tool, and answers the person directly. There is no coordinator
and there are no specialist sub-agents: a turn is the model's own tool loop, so
a simple edit costs two or three model calls and a follow-up such as "make it
Wednesday instead" is read with the earlier turn in view.

Agents are kept separate only where isolation earns its cost:

- The **Instamart agents** read large, untrusted catalogue results and make
  many provider calls. They run in their own session behind
  `GroceryCheckoutService` and return a condensed result.
- **`vision_scanner`** and **`pantry_reconciliation_mode`** are one-shot calls
  with no tools and a fixed output schema.

### Prompt layout

`kitch` has a static instruction with no placeholders
(`KITCH_STATIC_INSTRUCTION`). Together with the tool declarations it forms a
stable prompt prefix that the model provider can cache. Everything that
changes per turn is in `KITCH_TURN_CONTEXT`, which ADK sends after the static
part: today's date, the active user, the household, the planner week on screen,
and the meals saved from today to the end of next week. The time of day is
never written into the prompt text; tools that need the request time read it
from the turn context line or session state.

`vision_scanner` is a real agent but not part of the conversation. It is logically one-shot so image classification does not inherit chat assumptions and cannot mutate state. ADK requires a root `LlmAgent` to use `chat` mode, so isolation is provided by a unique session for every upload plus `include_contents="none"`. It returns exactly `meal`, `pantry`, or `ambiguous`, structured observations, and no confidence score. Camera and Gallery are only upload mechanisms.

`pantry_reconciliation_mode` uses the same isolated-runner pattern and is invoked only after an explicit request to update the native cart from pantry state. It reasons about real-world coverage; the backend validates exact cart IDs and nonnegative quantities before committing the cart changes.

## Capability matrix

| Agent | Reads | May mutate | Cannot do |
| --- | --- | --- | --- |
| `kitch` | Dated plans, recipes, grocery list, pantry, the active user's diary and goals, household memory, provider status and live provider cart | Future meal plans; recipes; grocery list; pantry; the active user's diary and goals; household memory; household size and timezone; reversible provider sync. Bulk deletion and full replacement only after UI confirmation | OAuth, provider selection, payment, checkout, cancellation, past meal plans, another member's diary |
| `vision_scanner` | Image and accompanying text | Nothing | Tools or persistence claims |
| `pantry_reconciliation_mode` | Supplied pantry and cart rows | Nothing; the backend applies its validated output | Tools, inventing cart IDs |
| `instamart_cart_agent` | Scoped native items, preferences and allowed MCP tools | Instamart cart during an authorized sync | Checkout, clearing carts, address mutation, provider default |
| `instamart_conversation_agent` | One request, the selected address id and allowed MCP tools | Instamart cart and coupons when the request asks | Checkout, confirmation, address or payment selection |

Authority is enforced by tools and backend state, not by which agent holds a
tool: destructive actions create `pending_agent_actions` rows, provider calls
pass `CommerceToolPolicy`, and checkout exists only in the UI Place Order
endpoint.

## Pantry model

Pantry is shared household state. Kitch reads rows, `pantry_revision`, and `pantry_reviewed_at`.

- `patch_pantry_tool` atomically applies `add`, `set`, `adjust`, and single `remove` operations.
- Kitch reads the current pantry before proposing a mutation.
  Every quantity-bearing mutation includes an explicit amount from the user or
  structured image observation; an omitted amount is rejected before storage.
- `replace_pantry_tool` creates a pending destructive action; an empty replacement means an empty pantry.
- Current-inventory photos use `set`; explicitly newly purchased stock uses `add`.
- Full replacement updates `pantry_reviewed_at`; incremental edits do not claim a full review.
- Pantry mutations never recalculate or otherwise change the native cart.
- `reconcile_native_cart_with_pantry_tool` runs only on an explicit user request. It calculates each native row’s `purchase_amount`, `purchase_unit`, and `pantry_allocation` against the current pantry.
- Cart reconciliation is its own revision-checked transaction. It invalidates provider reviews only when purchase intent actually changes.

The retired `already_stocked` and `stock_note` snapshots must not return.

## Image routing

1. FastAPI sends the same image+text payload to Vision Scanner for Camera and Gallery.
2. `meal` is sent to `kitch` as a structured observation to log in the diary.
3. `pantry` is sent to `kitch` as structured pantry changes to save.
4. `ambiguous` makes no mutation. The browser retains the file and offers “Treat as meal” and “Treat as pantry.”

## Memory

Household dietary style, food, allergy, planning style, brand, pack, and
ordering context remains natural-language ADK memory, not profile columns or
relational catalogue rules. `kitch` and the Instamart cart agent share
`search_household_memory_tool` and `update_household_memory_tool`.

In deployed mode those tools use `VertexAiMemoryBankService`, scoped by app
`kitch` and the stable household-owner profile UUID. Updates are valid ADK
user-role events and wait for Memory Bank generation/consolidation to finish.
The agent decides what durable context is worth submitting; Kitch does not
ingest every chat turn or session. Current-message context is applied directly,
so a task never depends on an immediate write-then-search round trip.

`InMemoryMemoryService` is the supported local mode and deliberately loses its
contents on backend restart. If `vertex` is selected but unavailable, memory
tools return an error and agents must not claim that context was saved or
recalled. Kitch never silently falls back to process-local memory.

Structured product state—pantry, meal plans, recipes, grocery rows, nutrition
logs and goals, factual household configuration, provider workflow state, and
checkout drafts—belongs in the selected SQLite or Supabase backend. Memory
never substitutes for failed persistence, and structured persistence never
substitutes for preference memory.

## Commerce safety

`kitch` calls `sync_provider_cart_tool`. A provider named in chat applies only to that operation; otherwise the backend uses the provider last selected in the UI. Chat never changes that selection.

The Kitch grocery list is the source of truth for what it contains. A request to add, remove or change an item "on Instamart" is applied to the list and then synchronized in the same tool call (`native_cart_changes`). The Instamart conversation agent changes the provider cart directly for items that exist there alone, or to empty the cart. Sync rebuilds only the lines it built last time and keeps every other line, so items added directly through chat are never removed by a later sync or address change. Because Instamart's `update_cart` replaces the whole cart, both agents read the cart, send the complete new cart, and confirm it with a second read. When Swiggy rejects an update, Kitch shows and logs Swiggy's own reason.

The Instamart cart is at one delivery address. Swiggy takes the address only
when the cart is updated and never reports it back, so the saved review records
the address the cart was last built at, and every path that changes the cart
updates it: Send, a chat sync, an address change and the Instamart helper. A
cart built only through chat gets a review too. The Groceries screen shows the
review's address; picking another one is a pending move that Send carries out.
In chat, a request that names an address ("add milk at Parents Jpr") passes the
person's words to the tool; Kitch matches them against Swiggy's tag, category
and address line, moves the cart there first if needed, and asks which address
was meant when several match. The Instamart helper never switches address
itself. When nothing in the cart is in stock at its address Swiggy fails the
cart read; Kitch treats that as an empty cart that can be rebuilt, not as an
error.

`sync_provider_cart_tool` refuses a request only when it asks to place or pay for an order and asks for no cart preparation. Wording such as "send my list to Instamart so I can order tonight" is ordinary cart preparation.

Provider-specific Instamart conversation requests are delegated through one
Kitch gateway to a dedicated Instamart agent. The agent calls its safe MCP
allowlist directly for reversible cart changes, coupons, and status/tracking.
The gateway is not a family of pass-through wrappers;
Kitch's only local review-state tool resolves user-facing text against choices
already returned for the current draft, then validates and persists the choice.
Checkout and confirmation are never present in the conversational toolset.

`CommerceToolPolicy` allowlists the provider tools available to Kitch and keeps checkout under separate server-owned authority. Cart mutation is reversible. Checkout is excluded from agent toolsets and permitted only in the UI Place Order endpoint after durable draft, lease, snapshot, address, payment, revalidation, and acknowledgement checks.

## Tool execution and failure handling

Agents may claim success only after a successful tool result. FastAPI also
tracks request-scoped persistence failures and returns 503 even if the agent
runtime continues generating text.

The shared tool-error callback recovers only from a model-generated tool name
that is not registered. Because no application tool ran, the model is asked to
re-read its actual toolset and try again. Exceptions from real tools—including
database and provider failures—are never converted into apparent success or an
automatic mutation retry.

## Confirmation model

Single explicitly identified deletions execute directly. Bulk deletion and complete replacement create an expiring, single-use `pending_agent_actions` row. Chat returns `CONFIRM_DESTRUCTIVE_ACTION`; the frontend shows exact impact and calls confirmation. Cancellation performs no mutation. Backend state—not prompt wording—enforces this.

## Deliberated decisions

Accepted:

- One chat agent owns the household conversation; isolation is reserved for provider catalogue work and one-shot structured calls. See `agent_topology_review_2026-11.md` for the reasoning.
- Vision is non-mutating and classifies before persistence.
- Preference memory remains flexible text.
- Household profiles contain factual identity/configuration only; nutrition
  goals and provider workflow selection have separate structured ownership.
- Native cart is the durable conduit between planning and provider projections.
- Provider sync is a reversible chat tool; ordering remains UI-only.
- Pantry mutation and pantry-to-cart reconciliation are separate explicit
  operations; changing pantry stock does not silently rewrite purchase intent.
- UI sync and explicit chat sync share the same guarded provider-cart workflow.

Rejected:

- A coordinator that delegates to isolated task specialists (the topology until November 2026): every delegated turn cost two extra model calls, specialists could not see the conversation, recipes were generated three times, and Instamart requests were paraphrased on the way down.
- Keeping nutrition inside Vision Scanner: interpretation and diary ownership differ.
- Inferring image purpose from Camera or Gallery.
- A pantry-only `clear_pantry` tool: replacement consistently covers empty, partial, and observed inventories.
- Rigid SQL preference rules for messy product catalogues.
- Diet-type enums or other semantic preference columns on household profiles;
  database durability must not substitute for the memory service.
- Deterministic unit-spelling gates for semantic pantry reasoning; the agent
  interprets real-world quantities while the application enforces only
  functionally necessary invariants such as item identity and explicit amount.
- A `grocery_ordering_agent` router before demonstrated multi-provider routing complexity.
- Provider-specific sync tools; one provider-neutral sync tool avoids a tool soup.
- Agent access to auth, saved provider default, payment, checkout, cancellation, or confirmation bypass.

Open agent-runtime defects and deferred topology work are tracked in
`known_issues_and_optimisations.md` rather than duplicated here.
