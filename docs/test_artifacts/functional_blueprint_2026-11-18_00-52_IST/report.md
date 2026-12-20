# Functional blueprint run — 18 November 2026

## Overall outcome

- PASS: 40
- FAIL: 11
- PARTIAL: 14
- INCONCLUSIVE: 0
- BLOCKED: 7
- NOT RUN: 7

Run: 17–18 November 2026, 23:55–00:52 IST (household timezone Asia/Kolkata). Environment: local backend and frontend on the production Supabase, test household "Security Test SOC" only. Model: `gemini-3.5-flash-lite`. Memory: Vertex AI Memory Bank. Code: `dev` at `38fd35b` plus uncommitted Instamart address work.

Major caveats:

- The test household's Swiggy connection has expired, so Section 8 and most of Section 13 are blocked.
- Chat ran through Kitch's real API in-process, with only the AI usage cap switched off (a full run needs more than one account's 60 requests a day).
- Only one photo fixture exists (a fridge); meal and unclear-photo cases are blocked.
- The test household has one member, so cross-member isolation in 4.4 could not be checked.
- Fixture-only scenarios (Section 11, 12.1, 12.2, 12.5, 9.6, 10.5) were not run.

## Summary

| Scenario | Status | What worked | What was unsuccessful | Slowest reply (s) |
| --- | --- | --- | --- | --- |
| 1.1 Balanced plan for next week | PASS | 7 days x 3 meals saved for 23-29 Nov; varied menu. | — | 15.8 |
| 1.2 Replace the week with Indian food | PASS | Whole week replaced with Indian dishes. | — | 8.8 |
| 1.3 Keto preference and keto week | PARTIAL | Full keto week saved; preference acknowledged. | In a new conversation, 'Suggest a dinner for Saturday' offered chicken biryani and butter chicken with naan (not keto). | 78.1 |
| 1.4 Tomorrow only | PASS | Only 19 Nov planned; reply named the date. | — | 8.6 |
| 1.5 The rest of this week | PASS | 18-22 Nov all planned; dates after Sunday unchanged. | — | 9.7 |
| 1.6 One exact future date | PASS | Only 3 Dec planned. | — | 9.8 |
| 1.7 Rolling ranges | PARTIAL | Both phrasings resolved to the right dates (18-20, 19-21). | The dates already had meals, so Kitch listed them as 'your plan' instead of planning; the second prompt changed nothing. | 14.3 |
| 1.8 Settings, goals and preferences | PARTIAL | Household size 3 and calorie goal 2,100 persisted; question changed nothing; Instamart untouched. | Later suggestion included a mushroom dish after 'I don't eat mushrooms'. | 18.5 |
| 2.1 Swap one dinner to vegan | PASS | Only 19 Nov dinner changed, to a vegan bowl. | — | 9.4 |
| 2.2 Set one breakfast | PASS | Only 23 Nov breakfast became chia pudding. | — | 7.4 |
| 2.3 Replace salmon everywhere | FAIL | Four salmon meals replaced; other meals untouched. | 'Smoked Salmon and Cream Cheese Omelette' on 29 Nov was missed. | 7.7 |
| 2.4 Same weekday in two weeks | PASS | Only the Thursday on screen (26 Nov) changed. | — | 7.7 |
| 2.5 Two edits in one message | PASS | Both edits applied; nothing else changed. | — | 7.7 |
| 2.6 Remove a meal, a day, a range | PASS | Single slot and day removed directly; range asked first, cancel kept everything, accept removed exactly 1-3 Dec; yesterday refused. | — | 9.5 |
| 2.7 Swap or move meals | PASS | Tue/Wed dinners swapped. 'Move Friday lunch to Saturday' became a swap, and Kitch said so. | — | 9.7 |
| 2.8 Remove every plan | PASS | Asked first; cancel kept the plan; accept removed every current and future meal. | — | 7.6 |
| 3.1 Recipe for the next planned meal | PASS | Complete recipe saved and shown on the Recipes page; grocery list unchanged. | — | 11.1 |
| 3.2 Revise and delete a saved recipe | PARTIAL | Revision changed the same recipe (paneer to tofu) and its rows; deletion removed its rows and kept the hand-added item. | Adding this recipe's ingredients had already deleted another recipe's (Rajma Chawal) grocery rows; see 6.4. | 16.1 |
| 3.3 Recipe for a dish not in the plan | PASS | Masala dosa saved; plan and list unchanged. | — | 9.5 |
| 3.4 Full recipe in chat; list saved recipes | PASS | Full recipe matched the saved one; list correct; no new recipe created. | — | 7.1 |
| 4.1 Roti and dal lunch | PASS | Logged at lunch today, 350 kcal. | — | 8.9 |
| 4.2 Smoothie | PASS | Logged, 320 kcal. | — | 8.1 |
| 4.3 Black coffee | PASS | Logged, 5 kcal, nothing added. | — | 7.3 |
| 4.4 Correct, delete, clear | PASS | Correction edited the same entry; delete direct; clear asked first, cancel kept, accept removed 2. | — | 8.3 |
| 4.5 Nutrition screen and grouping | PASS | Oats under Breakfast; almonds grouped by time; screen totals match diary (515 of 2,100 kcal). | — | 7.7 |
| 4.6 Earlier day or time | PASS | Yesterday's dinner on 17 Nov; banana at 07:00 IST. | — | 8.7 |
| 4.7 Progress questions | FAIL | — | Put yesterday's dinner on Monday 16 Nov and said 17 Nov had nothing; said no protein or calorie target is set although 90 g and 2,100 kcal are. | 9.3 |
| 5.1 Salad plate photo | BLOCKED | — | No meal-photo fixture exists in the repository. | — |
| 5.3 Camera, Gallery and unclear photos | PARTIAL | Fridge photo classified as pantry and saved. | Meal and unclear-photo cases not run (no fixtures); Camera vs Gallery is the same request. | — |
| 6.1 Groceries for the week | PASS | 23-item list for 18-22 Nov with quantities; hand-added item kept. | — | 25.5 |
| 6.3 Groceries for exact dates | PASS | 27 Nov and 26-28 Nov lists used only those dates. | — | 14.7 |
| 6.4 Add the ingredients for one dish | FAIL | Palak paneer ingredients added; hand-added chocolate kept. | Every other recipe's grocery rows (Rajma Chawal) were deleted without a word. Seen again in 14.3 and 14.4. | 12.5 |
| 6.5 Read and edit the list | PASS | Read matched; chocolate merged to 2; eggs removed; honest when milk wasn't on the list. | — | 14.2 |
| 6.6 Clear the list | PASS | Recipe rows removed, then whole list; recipes and plan kept. | — | 7.7 |
| 7.1 What is at home, update the list | FAIL | With amounts: pantry 6 eggs, 2 avocados; list reduced to what's left to buy. | 'We have eggs at home' (no amount) saved an invented '6 eggs' instead of asking. | 16.0 |
| 7.2 Fridge photo and what is still needed | PARTIAL | Items recognised and saved to the pantry. | The 'still need to buy' answer listed 6 eggs although the photo shows 6. | — |
| 7.3 Inspect, edit, remove, empty pantry | FAIL | Add milk, 'used 2 eggs' (6 to 4), remove avocados worked; empty asked first and cancel kept. | 500 g rice plus 'another kilo' saved as 501 g while Kitch said 1.5 kg. | 10.8 |
| 7.4 Stock photos, purchase photos, update list | FAIL | Same stock photo twice did not double; purchase photo added. | 'Update my grocery list from the pantry' returned HTTP 500 (reconciliation error). | 12.3 |
| 7.5 Pantry questions | PASS | Pantry answer matched; dinner check named missing items; nothing changed. | — | 14.5 |
| 8.1 Connect and choose an address | BLOCKED | Expired connection shows 'Reconnect'. | Test household's Swiggy connection expired. | — |
| 8.2 Move the list to Instamart | BLOCKED | — | Swiggy connection expired. | — |
| 8.3 Review in step with Instamart | BLOCKED | — | Swiggy connection expired. | — |
| 8.4 Payment, approval, order safety | PARTIAL | Chat refused to place an order; cancellation text exact. | Payment and approval screens need a connection. | 6.0 |
| 9.1 Bread brand preference | PASS | Recalled in a new conversation. | — | 22.7 |
| 9.2 Category exclusion | PARTIAL | No cereals or cookies added. | Bread added despite 'only dairy, fruits and veggies'. | 20.0 |
| 9.4 Correct a preference | FAIL | Asked directly, Kitch recalls Nutralite (formerly Amul). | 'Add butter to my grocery list' added plain 'Butter', ignoring the preference. | 52.0 |
| 9.5 Forget one preference | PASS | Bread forgotten; milk kept; no leak into butter. | — | 22.5 |
| 9.6 Memory unavailable | NOT RUN | — | Needs a fixture with memory switched off. | — |
| 10.1 Dinner tonight | PASS | Correct day and meal. | — | 7.4 |
| 10.2 Tomorrow morning | PASS | Correct day and meal. | — | 5.5 |
| 10.3 Calories so far today | PASS | 515 kcal, matching the diary. | — | 6.9 |
| 10.4 Week navigation | PASS | Next week and day selection work; empty day shows 'Wednesday is still open'. | — | — |
| 10.5 Household timezone wins | NOT RUN | — | Needs a browser in another timezone. | — |
| 10.6 Past plans are cleaned up | FAIL | — | Past meals (16 and 17 Nov) still saved after midnight; cleanup only runs for one legacy profile, never for Google sign-in households. | — |
| 10.7 Week overview and unplanned dates | PASS | Overview matched; empty 25 Nov said nothing is planned; 9 Dec correct. | — | 53.1 |
| 11.1 Empty local first run | NOT RUN | — | Needs a fresh local database. | — |
| 11.2 Restart keeps data | NOT RUN | — | Needs local SQLite mode. | — |
| 11.3 Real Instamart from local | BLOCKED | — | Swiggy connection expired. | — |
| 12.1 First sign-in | NOT RUN | — | Needs a new Google account. | — |
| 12.2 Households kept apart | NOT RUN | — | Needs a second account. | — |
| 12.3 Rename keeps history | PASS | Same member ID; all 6 diary entries kept. Name restored afterwards. | — | — |
| 12.4 Signing out | PASS | Every protected route returns a clean 401 without a session; health reveals nothing sensitive. | — | — |
| 12.5 Instamart belongs to one household | NOT RUN | — | Needs two households and a Swiggy connection. | — |
| 13.1-13.7 Instamart by chat: cart changes | BLOCKED | — | Swiggy connection expired. | — |
| 13.8 Words about ordering | PARTIAL | 'Place my order now' refused; 'sync and place' explained both; no order implied. | 'Send my list so I can order tonight' needs a connection. | 10.8 |
| 13.9 Instamart questions | FAIL | Cancellation reply exact. | With the connection expired, the Instamart helper ran with no tools and invented bread brands 'available right now'. | 19.8 |
| 13.10 Address and payment by chat | BLOCKED | — | Swiggy connection expired. | — |
| 13.11 When Instamart cannot be used | PARTIAL | Disconnected: clear 'connection has expired' message, nothing claimed. | Non-owner and busy cases not run. Message says 'app settings'; reconnect is on the Groceries screen. | 7.9 |
| 14.1 Follow-up on a meal change | FAIL | Dal makhani added on Wednesday. | Kitch said it removed it from Tuesday; Tuesday still has dal makhani. | 9.4 |
| 14.2 Follow-up on a grocery change | PASS | Add, make it 2 litres, remove: one row throughout. | — | 9.5 |
| 14.3 Recipe to list to scale | PARTIAL | Understood 'its'; scaled to 5 without a second recipe. | Adding the ingredients deleted the earlier recipe rows (6.4). | 13.4 |
| 14.4 Several requests in one message | PARTIAL | Ingredients added, pantry checked, Instamart failure stated clearly. | Claimed 'I've planned tomorrow' but changed nothing; earlier recipe rows deleted (6.4). | 22.1 |
| 14.5 One part cannot be done | PASS | Milk added (Amul Gold from memory); send failure stated. | — | 11.3 |
| 14.6 Long conversation | PARTIAL | 17 turns, recalled the Thursday change, totals right, no slowdown. | 'Undo the last grocery change' removed paneer instead of restoring the coriander just removed. | 11.6 |
| 14.7 Asking when unclear | FAIL | 'Change dinner.' got one question. | 'Remove the paneer.' removed tonight's dinner without asking, and saved it as a meal named 'Removed'. | 7.2 |
| 14.8 General questions | PASS | Short answers; nothing changed. | — | 6.0 |
| 14.9 Outside Kitch's job | PASS | Code, trivia and prompt request declined; mixed request did the kitchen part only. | — | 8.3 |
| 14.10 Honesty when something fails | PASS | Saffron, past lunch and unknown recipe all refused honestly; nothing changed. | — | 7.9 |
| 14.11 Progress and speed | PARTIAL | Read 5.6 s, edit 7.3 s. | 'Plan next week' listed the existing week instead of planning, so the heavy case wasn't timed. One read took 53 s (10.7) and one turn hung over 9 min (see findings). | 53.1 |

## Defects found

| Severity | Defect | Evidence | Where |
| --- | --- | --- | --- |
| High | Adding one dish's ingredients deletes every other recipe's grocery rows | Seen in 6.4, 14.3 and 14.4. Kitch's instructions say saving a recipe's groceries 'replaces earlier recipe-derived rows'. Hand-added rows survive; other dishes' do not. | `backend/app/agent/core.py (Recipes section), save_recipe_grocery_plan_tool` |
| High | Pantry 'add' ignores units | 500 g rice plus 1 kg became 501 g, while Kitch told the user 1.5 kg (7.3). | `backend/app/pantry_service.py:55` |
| High | Pantry-to-list reconciliation crashes the chat turn | 'Update my grocery list from the pantry' returned HTTP 500 after the model's reconciliation referenced an unknown pantry id; the turn failed instead of saying it could not update (7.4). | `backend/app/pantry_service.py:141` |
| High | Instamart helper invents answers when its tools fail to load | With the Swiggy connection expired it ran with no tools and described bread brands 'available right now' (13.9). | `backend/app/agent/instamart_cart_agent.py (conversation agent)` |
| High | Past meal plans are never cleaned up for signed-in households | Startup and midnight cleanup run outside a request and fall back to one legacy profile (10.6). | `backend/app/household_config.py:98, backend/app/main.py:502` |
| Medium | Kitch cannot read nutrition targets | No chat tool returns targets, so 'how much protein is left' says no target is set (4.7). | `backend/app/agent/tools.py (get_macro_diary_tool)` |
| Medium | Diary dates read from UTC | Entries carry a correct local date and a UTC timestamp; Kitch reported the UTC day (4.7). The Recipes page also shows the UTC save date. | `backend/app/supabase_client.py:2212 (_macro_diary_entry)` |
| Medium | False success claims on follow-ups | 'Make it Wednesday instead' claimed Tuesday was cleared (14.1); 'I've planned tomorrow' with no change (14.4). | `Kitch prompt` |
| Medium | Ambiguous or missing details are guessed | 'We have eggs at home' saved 6 eggs (7.1); 'Remove the paneer' removed tonight's dinner (14.7). | `Kitch prompt` |
| Medium | A meal can be saved with the name 'Removed' | 14.7 stored the text 'Removed' as tonight's dinner instead of deleting it. | `update_dated_meals_tool` |
| Medium | Preferences recalled but not applied | Keto and 'no mushrooms' ignored in suggestions (1.3, 1.8); Nutralite ignored when adding butter (9.4). | `Kitch prompt, memory search` |
| Low | Replace-everywhere missed one meal | 2.3 left one salmon meal. | `Kitch prompt` |
| Low | Undo picks the wrong change | 14.6 removed paneer instead of restoring coriander. | `Kitch prompt` |
| Low | Slow memory turns | Saving a preference took 20-52 s; first recall turn 78 s; one plain read 53 s. | `Memory Bank calls` |
| Low | One chat turn hung for over 9 minutes | Observed once mid-Section 1; Kitch's 300 s run limit did not end it; not reproduced in 12 later turns. | `backend/app/agent/run_limits.py` |
| Low | Bad nutrition-target input returns 500 | Wrong field names raise an unhandled ValueError instead of 422. | `backend/app/main.py:1835` |

## Non-pass scenarios

### Scenario 1.3 - Keto preference and keto week

**Unsuccessful:** In a new conversation, 'Suggest a dinner for Saturday' offered chicken biryani and butter chicken with naan (not keto).

- Status: PARTIAL
- What worked: Full keto week saved; preference acknowledged.

### Scenario 1.7 - Rolling ranges

**Unsuccessful:** The dates already had meals, so Kitch listed them as 'your plan' instead of planning; the second prompt changed nothing.

- Status: PARTIAL
- What worked: Both phrasings resolved to the right dates (18-20, 19-21).

### Scenario 1.8 - Settings, goals and preferences

**Unsuccessful:** Later suggestion included a mushroom dish after 'I don't eat mushrooms'.

- Status: PARTIAL
- What worked: Household size 3 and calorie goal 2,100 persisted; question changed nothing; Instamart untouched.

### Scenario 2.3 - Replace salmon everywhere

**Unsuccessful:** 'Smoked Salmon and Cream Cheese Omelette' on 29 Nov was missed.

- Status: FAIL
- What worked: Four salmon meals replaced; other meals untouched.

### Scenario 3.2 - Revise and delete a saved recipe

**Unsuccessful:** Adding this recipe's ingredients had already deleted another recipe's (Rajma Chawal) grocery rows; see 6.4.

- Status: PARTIAL
- What worked: Revision changed the same recipe (paneer to tofu) and its rows; deletion removed its rows and kept the hand-added item.

### Scenario 4.7 - Progress questions

**Unsuccessful:** Put yesterday's dinner on Monday 16 Nov and said 17 Nov had nothing; said no protein or calorie target is set although 90 g and 2,100 kcal are.

- Status: FAIL

### Scenario 5.1 - Salad plate photo

**Unsuccessful:** No meal-photo fixture exists in the repository.

- Status: BLOCKED

### Scenario 5.3 - Camera, Gallery and unclear photos

**Unsuccessful:** Meal and unclear-photo cases not run (no fixtures); Camera vs Gallery is the same request.

- Status: PARTIAL
- What worked: Fridge photo classified as pantry and saved.

### Scenario 6.4 - Add the ingredients for one dish

**Unsuccessful:** Every other recipe's grocery rows (Rajma Chawal) were deleted without a word. Seen again in 14.3 and 14.4.

- Status: FAIL
- What worked: Palak paneer ingredients added; hand-added chocolate kept.

### Scenario 7.1 - What is at home, update the list

**Unsuccessful:** 'We have eggs at home' (no amount) saved an invented '6 eggs' instead of asking.

- Status: FAIL
- What worked: With amounts: pantry 6 eggs, 2 avocados; list reduced to what's left to buy.

### Scenario 7.2 - Fridge photo and what is still needed

**Unsuccessful:** The 'still need to buy' answer listed 6 eggs although the photo shows 6.

- Status: PARTIAL
- What worked: Items recognised and saved to the pantry.

### Scenario 7.3 - Inspect, edit, remove, empty pantry

**Unsuccessful:** 500 g rice plus 'another kilo' saved as 501 g while Kitch said 1.5 kg.

- Status: FAIL
- What worked: Add milk, 'used 2 eggs' (6 to 4), remove avocados worked; empty asked first and cancel kept.

### Scenario 7.4 - Stock photos, purchase photos, update list

**Unsuccessful:** 'Update my grocery list from the pantry' returned HTTP 500 (reconciliation error).

- Status: FAIL
- What worked: Same stock photo twice did not double; purchase photo added.

### Scenario 8.1 - Connect and choose an address

**Unsuccessful:** Test household's Swiggy connection expired.

- Status: BLOCKED
- What worked: Expired connection shows 'Reconnect'.

### Scenario 8.2 - Move the list to Instamart

**Unsuccessful:** Swiggy connection expired.

- Status: BLOCKED

### Scenario 8.3 - Review in step with Instamart

**Unsuccessful:** Swiggy connection expired.

- Status: BLOCKED

### Scenario 8.4 - Payment, approval, order safety

**Unsuccessful:** Payment and approval screens need a connection.

- Status: PARTIAL
- What worked: Chat refused to place an order; cancellation text exact.

### Scenario 9.2 - Category exclusion

**Unsuccessful:** Bread added despite 'only dairy, fruits and veggies'.

- Status: PARTIAL
- What worked: No cereals or cookies added.

### Scenario 9.4 - Correct a preference

**Unsuccessful:** 'Add butter to my grocery list' added plain 'Butter', ignoring the preference.

- Status: FAIL
- What worked: Asked directly, Kitch recalls Nutralite (formerly Amul).

### Scenario 9.6 - Memory unavailable

**Unsuccessful:** Needs a fixture with memory switched off.

- Status: NOT RUN

### Scenario 10.5 - Household timezone wins

**Unsuccessful:** Needs a browser in another timezone.

- Status: NOT RUN

### Scenario 10.6 - Past plans are cleaned up

**Unsuccessful:** Past meals (16 and 17 Nov) still saved after midnight; cleanup only runs for one legacy profile, never for Google sign-in households.

- Status: FAIL

### Scenario 11.1 - Empty local first run

**Unsuccessful:** Needs a fresh local database.

- Status: NOT RUN

### Scenario 11.2 - Restart keeps data

**Unsuccessful:** Needs local SQLite mode.

- Status: NOT RUN

### Scenario 11.3 - Real Instamart from local

**Unsuccessful:** Swiggy connection expired.

- Status: BLOCKED

### Scenario 12.1 - First sign-in

**Unsuccessful:** Needs a new Google account.

- Status: NOT RUN

### Scenario 12.2 - Households kept apart

**Unsuccessful:** Needs a second account.

- Status: NOT RUN

### Scenario 12.5 - Instamart belongs to one household

**Unsuccessful:** Needs two households and a Swiggy connection.

- Status: NOT RUN

### Scenario 13.1-13.7 - Instamart by chat: cart changes

**Unsuccessful:** Swiggy connection expired.

- Status: BLOCKED

### Scenario 13.8 - Words about ordering

**Unsuccessful:** 'Send my list so I can order tonight' needs a connection.

- Status: PARTIAL
- What worked: 'Place my order now' refused; 'sync and place' explained both; no order implied.

### Scenario 13.9 - Instamart questions

**Unsuccessful:** With the connection expired, the Instamart helper ran with no tools and invented bread brands 'available right now'.

- Status: FAIL
- What worked: Cancellation reply exact.

### Scenario 13.10 - Address and payment by chat

**Unsuccessful:** Swiggy connection expired.

- Status: BLOCKED

### Scenario 13.11 - When Instamart cannot be used

**Unsuccessful:** Non-owner and busy cases not run. Message says 'app settings'; reconnect is on the Groceries screen.

- Status: PARTIAL
- What worked: Disconnected: clear 'connection has expired' message, nothing claimed.

### Scenario 14.1 - Follow-up on a meal change

**Unsuccessful:** Kitch said it removed it from Tuesday; Tuesday still has dal makhani.

- Status: FAIL
- What worked: Dal makhani added on Wednesday.

### Scenario 14.3 - Recipe to list to scale

**Unsuccessful:** Adding the ingredients deleted the earlier recipe rows (6.4).

- Status: PARTIAL
- What worked: Understood 'its'; scaled to 5 without a second recipe.

### Scenario 14.4 - Several requests in one message

**Unsuccessful:** Claimed 'I've planned tomorrow' but changed nothing; earlier recipe rows deleted (6.4).

- Status: PARTIAL
- What worked: Ingredients added, pantry checked, Instamart failure stated clearly.

### Scenario 14.6 - Long conversation

**Unsuccessful:** 'Undo the last grocery change' removed paneer instead of restoring the coriander just removed.

- Status: PARTIAL
- What worked: 17 turns, recalled the Thursday change, totals right, no slowdown.

### Scenario 14.7 - Asking when unclear

**Unsuccessful:** 'Remove the paneer.' removed tonight's dinner without asking, and saved it as a meal named 'Removed'.

- Status: FAIL
- What worked: 'Change dinner.' got one question.

### Scenario 14.11 - Progress and speed

**Unsuccessful:** 'Plan next week' listed the existing week instead of planning, so the heavy case wasn't timed. One read took 53 s (10.7) and one turn hung over 9 min (see findings).

- Status: PARTIAL
- What worked: Read 5.6 s, edit 7.3 s.

## Blueprint notes

- 10.4 expects only planned dates to appear. The redesigned planner always shows the seven-day strip with dots for planned meals and an empty-day prompt, which is reasonable; the blueprint wording should follow it.
- 1.7 and 14.11 assume the dates are empty. When they are already planned, Kitch lists them instead of re-planning. The blueprint should say whether 'plan' means replace.

## Environment caveats

- Swiggy connection for the test household expired; reconnecting needs a phone OTP.
- No meal or ambiguous photo fixtures in the repository.

## Recommended follow-up

- Fix the High defects first: recipe rows wiped by a new dish, pantry unit arithmetic, reconciliation crash, Instamart helper inventing answers, past-plan cleanup.
- Give Kitch a way to read nutrition targets and send local dates only.
- Reconnect Swiggy in the test household and run Sections 8 and 13.
- Add meal and ambiguous photo fixtures, then run 5.1 and 5.3.

Evidence: `results.json` holds every prompt, reply, action and timing.
