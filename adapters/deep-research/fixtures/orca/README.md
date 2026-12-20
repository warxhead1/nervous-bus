Snapshots replayed by the fake Orca runner in `test_dr.py`.

`composer`, `tools_menu`, `composer_dr` and `ready_to_send` were recaptured 2026-11-27 after Gemini dropped the Deselect chip (`legacy_composer_dr.txt` keeps the old one); the account link was removed. All files except `synthetic_failed.txt` are real accessibility snapshots captured from a signed-in gemini.google.com on 2026-11-26, with the sidebar (chat titles) and account block removed and page and conversation ids replaced by placeholders. `signed_out_tools_menu.txt` was captured signed out. `report_dom_result.json` is the markdown that `REPORT_JS` extracted from the finished report. `done.txt` is cut after the report panel toolbar.

`synthetic_failed.txt` is hand-written: no failed run was observed, so its text is a guess at Gemini's failure wording (`FAILED_TEXT`).

Notebook flow, in order: `nb_splash` (first visit only), `nb_create_form`, `nb_create_form_filled`, `nb_empty_notebook`, `nb_sources_menu`, `nb_text_dialog` or `nb_links_dialog`, `nb_with_sources`.

`composer_sticky.txt` and `mode_menu.txt` were captured 2026-11-29 (account line removed; the sticky model's name is replaced by "Deeper"). `composer_auto.txt` is `composer_sticky.txt` with the picker relabelled Auto by hand.

`image_*.txt` were captured 2026-12-13 from one signed-in `dr image` flow, in order: `image_tools_menu`, `image_composer`, `image_ready`, `image_aspect_menu`, `image_aspect_set`, `image_generating`, `image_done`, `image_more_menu` (the image's own menu), `image_response_menu`, `image_thinking` (the panel that names the model). The account link was removed, the page id is `PAGE`, the conversation id is `abc123def`, and the sticky model's name is replaced by "Deeper".

`agent_*.txt` were captured 2026-12-19 from the new Gemini home ("Try your new agent", "Ask Gemini" box, "Selected model" picker, Chat/Task tabs), in order: `agent_home`, `agent_model_menu`, `agent_tools_menu` (Deep research sits under More tools), `agent_tools_menu_more`, `agent_composer_dr` (the box is renamed "What do you want to research?"). `agent_home_failed.txt` is the snapshot from the failure bundle `failed-20261219T222429Z`. `agent_home_auto.txt` is `agent_home.txt` with the picker relabelled Auto by hand. The account link was removed, image hints are `IMG`, and the sticky model's name is replaced by "Deeper".

`agent_menu_no_deep_research.txt` and `agent_canvas_on.txt` are the snapshots from the failure bundles `failed-20261220T033219Z` (tools menu open, Deep research only under More tools) and `failed-20261220T034116Z` (Canvas on: the box reads "Let's write or build together" and the chip is "Deselect Canvas"). The account block was removed, the page id is `PAGE`, image hints are `IMG`.
